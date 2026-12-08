"""Codex CLI capability checks and durable streaming execution."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .compiler import TaskPacket
from .errors import RouterError
from .runs import RunLogger
from .store import SQLiteStore
from .usage import collect_usage
from .security import require_safe_text
from .handoff import read_handoff, validate_handoff

REQUIRED_OPTIONS = (
    "--sandbox", "--json", "--output-last-message", "--cd", "--ephemeral", "--skip-git-repo-check", "--model"
)
REQUIRED_RESUME_OPTIONS = (
    "--json", "--output-last-message", "--cd", "--sandbox", "--model", "--skip-git-repo-check"
)
USAGE_EXHAUSTED_MARKERS = (
    "usage limit reached", "usage limit exceeded", "usage exhausted", "quota exceeded",
    "quota has been exceeded", "insufficient credits", "billing hard limit", "limit reached for usage",
)


@dataclass(frozen=True)
class CodexCapabilities:
    executable: str
    version: str | None
    options: dict[str, bool]
    available: bool
    detail: str = ""
    selected_model: str | None = None
    resume_options: dict[str, bool] | None = None
    native_resume_compatible: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "version": self.version,
            "options": self.options,
            "available": self.available,
            "detail": self.detail,
            "selected_model": self.selected_model,
            "resume_options": self.resume_options or {},
            "native_resume_compatible": self.native_resume_compatible,
        }


@dataclass(frozen=True)
class ExecutionResult:
    run_id: str
    run_dir: Path
    returncode: int | None
    output: str
    error: str | None
    metrics: dict[str, Any]
    status: str = "failed"
    session_id: str | None = None
    native_resumable: bool = False


class CodexAdapter:
    def __init__(self, executable: str, model: str | None = None):
        self.executable = executable
        self.model = model

    def inspect(self) -> CodexCapabilities:
        try:
            version_result = subprocess.run(
                [self.executable, "--version"], capture_output=True, text=True, timeout=15, check=False
            )
            help_result = subprocess.run(
                [self.executable, "exec", "--help"], capture_output=True, text=True, timeout=15, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return CodexCapabilities(
                self.executable, None, {item: False for item in REQUIRED_OPTIONS}, False, str(exc), self.model
            )
        try:
            resume_help = subprocess.run(
                [self.executable, "exec", "resume", "--help"], capture_output=True, text=True, timeout=15, check=False
            )
            resume_text = resume_help.stdout + "\n" + resume_help.stderr
            resume_returncode = resume_help.returncode
        except (OSError, subprocess.TimeoutExpired):
            resume_text = ""
            resume_returncode = 1
        help_text = help_result.stdout + "\n" + help_result.stderr
        options = {option: option in help_text for option in REQUIRED_OPTIONS}
        resume_options = {option: option in resume_text for option in REQUIRED_RESUME_OPTIONS}
        native_resume_compatible = resume_returncode == 0 and all(resume_options.values())
        version = (version_result.stdout or version_result.stderr).strip().splitlines()
        detail = ""
        if version_result.returncode != 0:
            detail = "Codex version command returned a non-zero status."
        elif help_result.returncode != 0:
            detail = "Codex exec --help returned a non-zero status."
        elif not all(options.values()):
            detail = "One or more required codex exec options are missing."
        return CodexCapabilities(
            self.executable,
            version[0] if version else None,
            options,
            version_result.returncode == 0 and help_result.returncode == 0 and all(options.values()),
            detail,
            self.model,
            resume_options,
            native_resume_compatible,
        )

    @staticmethod
    def _event_strings(value: Any) -> list[str]:
        strings: list[str] = []
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, dict):
            for nested in value.values():
                strings.extend(CodexAdapter._event_strings(nested))
        elif isinstance(value, list):
            for nested in value:
                strings.extend(CodexAdapter._event_strings(nested))
        return strings

    @staticmethod
    def _has_usage(value: Any) -> bool:
        if isinstance(value, dict):
            if any(key in value for key in ("usage", "token_usage", "last_token_usage", "total_token_usage")):
                return True
            return any(CodexAdapter._has_usage(child) for child in value.values())
        if isinstance(value, list):
            return any(CodexAdapter._has_usage(child) for child in value)
        return False

    @staticmethod
    def _session_id(event: dict[str, Any]) -> str | None:
        if event.get("type") == "thread.started":
            thread = event.get("thread")
            return event.get("thread_id") or (thread.get("id") if isinstance(thread, dict) else None)
        return None

    @staticmethod
    def _terminate(process: subprocess.Popen[str]) -> int | None:
        if process.poll() is None:
            try:
                if os.name == "nt":
                    process.send_signal(signal.CTRL_BREAK_EVENT)
                else:
                    os.killpg(process.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError, AttributeError):
                try:
                    process.terminate()
                except OSError:
                    pass
            try:
                return process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
        try:
            return process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            return process.poll()

    def execute(
        self,
        packet: TaskPacket,
        runs_dir: Path,
        store: SQLiteStore,
        *,
        checkpoint_callback: Callable[[str, Path, str, str | None], None] | None = None,
        checkpoint_interval_seconds: float = 30.0,
        session_strategy: str = "auto",
        resume_session_id: str | None = None,
        resume_requested: bool = False,
        ownership_check: Callable[[], None] | None = None,
    ) -> ExecutionResult:
        require_safe_text(packet.prompt, "Codex execution prompt")
        logger = RunLogger(runs_dir, packet)
        handoff_not_before_ns = time.time_ns()
        started = time.perf_counter()
        logger.event("capability_check_started", {"executable": self.executable})
        capabilities = self.inspect()
        logger.write_json("capabilities.json", capabilities.to_dict())
        if not capabilities.available:
            error = "Codex CLI is unavailable or lacks required options: " + (capabilities.detail or repr(capabilities.options))
            logger.write_error(error)
            metrics = collect_usage(
                [], run_id=logger.run_id, duration_seconds=time.perf_counter() - started,
                estimated_input_tokens=packet.estimated_tokens, context_estimated_tokens=packet.context_estimated_tokens,
                router_file_reads=packet.router_file_reads, context_preparation_seconds=packet.context_preparation_seconds,
                process_returncode=None,
            )
            metrics["execution_status"] = "failed"
            logger.write_json("usage.json", metrics)
            store.save_usage(logger.run_id, metrics)
            return ExecutionResult(logger.run_id, logger.run_dir, None, "", error, metrics, "failed")

        if session_strategy not in {"auto", "portable", "native"}:
            raise RouterError("Session strategy must be auto, portable, or native.")
        native_available = capabilities.native_resume_compatible
        use_native = session_strategy == "native" or (session_strategy == "auto" and native_available)
        if use_native and resume_requested and not native_available:
            error = "Installed Codex CLI cannot safely resume a session with the configured workspace and sandbox. Use portable restoration."
            logger.write_error(error)
            metrics = collect_usage(
                [], run_id=logger.run_id, duration_seconds=time.perf_counter() - started,
                estimated_input_tokens=packet.estimated_tokens, context_estimated_tokens=packet.context_estimated_tokens,
                router_file_reads=packet.router_file_reads, context_preparation_seconds=packet.context_preparation_seconds,
                process_returncode=None,
            )
            metrics["execution_status"] = "failed"
            logger.write_json("usage.json", metrics)
            store.save_usage(logger.run_id, metrics)
            return ExecutionResult(logger.run_id, logger.run_dir, None, "", error, metrics, "failed")
        if resume_session_id and not use_native:
            resume_session_id = None
        if resume_requested and use_native and not resume_session_id and session_strategy == "auto":
            use_native = False
        if use_native and resume_requested and resume_session_id is None and session_strategy == "native":
            error = "Native continuation requires a stored Codex session ID; this checkpoint only supports portable restoration."
            logger.write_error(error)
            metrics = collect_usage(
                [], run_id=logger.run_id, duration_seconds=time.perf_counter() - started,
                estimated_input_tokens=packet.estimated_tokens, context_estimated_tokens=packet.context_estimated_tokens,
                router_file_reads=packet.router_file_reads, context_preparation_seconds=packet.context_preparation_seconds,
                process_returncode=None,
            )
            metrics["execution_status"] = "failed"
            logger.write_json("usage.json", metrics)
            store.save_usage(logger.run_id, metrics)
            return ExecutionResult(logger.run_id, logger.run_dir, None, "", error, metrics, "failed")

        if resume_session_id:
            command = [
                self.executable, "exec", "resume", resume_session_id, "-", "--sandbox", packet.mode,
                "--cd", packet.workspace, "--json", "--output-last-message", str(logger.output_path),
                "--skip-git-repo-check",
            ]
        else:
            command = [
                self.executable, "exec", "--sandbox", packet.mode, "--cd", packet.workspace,
                "--json", "--output-last-message", str(logger.output_path), "--skip-git-repo-check",
            ]
            if not use_native:
                command.append("--ephemeral")
        if self.model:
            command.extend(["--model", self.model])
        logger.event("codex_execution_started", {"command": command, "cwd": packet.workspace})
        events: list[dict[str, Any]] = []
        event_lock = threading.Lock()
        session_id: str | None = resume_session_id
        returncode: int | None = None
        error: str | None = None
        status = "failed"
        process: subprocess.Popen[str] | None = None
        reader_errors: list[str] = []
        stderr_tail: deque[str] = deque(maxlen=100)
        string_tail: deque[str] = deque(maxlen=500)
        last_checkpoint = time.monotonic()
        stdout_thread: threading.Thread | None = None
        stderr_thread: threading.Thread | None = None
        input_thread: threading.Thread | None = None

        def read_stdout() -> None:
            nonlocal session_id
            assert process is not None and process.stdout is not None
            try:
                for line in process.stdout:
                    parsed = logger.stdout_line(line)
                    if parsed is None:
                        continue
                    strings = self._event_strings(parsed)
                    with event_lock:
                        string_tail.extend(strings)
                        if self._has_usage(parsed) or "file_read" in str(parsed.get("type", "")).lower() or "read_file" in str(parsed.get("type", "")).lower():
                            events.append(parsed)
                        session_id = self._session_id(parsed) or session_id
            except (OSError, ValueError, RuntimeError) as exc:
                reader_errors.append(f"stdout reader: {exc}")

        def read_stderr() -> None:
            assert process is not None and process.stderr is not None
            try:
                for line in process.stderr:
                    logger.stderr_line(line)
                    with event_lock:
                        stderr_tail.append(line.rstrip("\r\n"))
                        string_tail.append(line.rstrip("\r\n"))
            except (OSError, ValueError, RuntimeError) as exc:
                reader_errors.append(f"stderr reader: {exc}")

        def write_stdin() -> None:
            assert process is not None and process.stdin is not None
            try:
                process.stdin.write(packet.prompt)
                process.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        try:
            if ownership_check:
                ownership_check()
            logger.open_streams()
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=packet.workspace,
                creationflags=creationflags,
                start_new_session=(os.name != "nt"),
            )
            if checkpoint_callback:
                try:
                    checkpoint_callback(logger.run_id, logger.run_dir, "running", None)
                    logger.event("initial_checkpoint_created", {"task_id": packet.task_id})
                except Exception as exc:  # Preserve execution even if local state storage is temporarily unavailable.
                    logger.event("initial_checkpoint_failed", {"error": str(exc)})
            stdout_thread = threading.Thread(target=read_stdout, name="router-codex-stdout", daemon=True)
            stderr_thread = threading.Thread(target=read_stderr, name="router-codex-stderr", daemon=True)
            input_thread = threading.Thread(target=write_stdin, name="router-codex-stdin", daemon=True)
            stdout_thread.start()
            stderr_thread.start()
            input_thread.start()

            while True:
                if ownership_check:
                    ownership_check()
                try:
                    returncode = process.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    now = time.monotonic()
                    if checkpoint_callback and checkpoint_interval_seconds > 0 and now - last_checkpoint >= checkpoint_interval_seconds:
                        try:
                            checkpoint_callback(logger.run_id, logger.run_dir, "running", session_id if use_native else None)
                            logger.event("periodic_checkpoint_created", {"task_id": packet.task_id, "session_id": session_id})
                        except Exception as exc:  # A checkpoint failure is logged and the active execution continues.
                            logger.event("periodic_checkpoint_failed", {"error": str(exc)})
                        last_checkpoint = now
            for thread in (stdout_thread, stderr_thread, input_thread):
                if thread:
                    thread.join(timeout=5)
            if returncode == 0 and not reader_errors:
                status = "completed"
            else:
                status = "failed"
        except KeyboardInterrupt:
            status = "interrupted"
            if process is not None:
                returncode = self._terminate(process)
            error = "Codex execution was interrupted by the user; partial run artifacts were saved."
        except (OSError, subprocess.SubprocessError, RouterError) as exc:
            status = "failed"
            error = f"Could not execute Codex CLI: {exc}"
            if process is not None and process.poll() is None:
                returncode = self._terminate(process)
        finally:
            if process is not None and process.poll() is None:
                returncode = self._terminate(process)
            for thread in (stdout_thread, stderr_thread, input_thread):
                if thread and thread.is_alive():
                    thread.join(timeout=2)
            try:
                logger.close_streams()
            except OSError as exc:
                logger.event("stream_flush_failed", {"error": str(exc)})

        if reader_errors and not error:
            error = "; ".join(reader_errors)
            status = "failed"
        failure_text = "\n".join(list(stderr_tail) + list(string_tail)).lower()
        if any(marker in failure_text for marker in USAGE_EXHAUSTED_MARKERS):
            status = "usage_exhausted"
            if not error:
                error = "Codex reported an exhausted usage or quota limit. The attempt was not retried."
        elif returncode not in (0, None) and status not in {"interrupted", "usage_exhausted"}:
            status = "failed"
            if not error:
                stderr_summary = " ".join(item for item in stderr_tail if item)[-4000:]
                error = f"Codex exited with status {returncode}." + (f" {stderr_summary}" if stderr_summary else "")

        if not logger.output_path.exists():
            partial = logger.partial_output_path.read_text(encoding="utf-8", errors="replace") if logger.partial_output_path.exists() else ""
            logger.output_path.write_text(partial, encoding="utf-8")
            if status == "completed":
                status = "failed"
                error = "Codex did not create the requested final-message file; partial output was retained."
        output = logger.output_path.read_text(encoding="utf-8", errors="replace") if logger.output_path.exists() else ""
        handoff_payload, handoff_source, handoff_issues = read_handoff(
            Path(packet.workspace), packet.task_id, output, not_before_ns=handoff_not_before_ns
        )
        if handoff_payload is not None or handoff_issues:
            validated_handoff, validation_issues = validate_handoff(handoff_payload, Path(packet.workspace))
            validation_issues = handoff_issues + validation_issues
            if validated_handoff is not None and not validation_issues:
                logger.write_json("handoff.json", {**validated_handoff, "source": handoff_source})
                logger.event("agent_handoff_validated", {"source": handoff_source, "references_checked": True})
            else:
                logger.write_json(
                    "handoff_validation.json",
                    {"valid": False, "source": handoff_source, "issues": validation_issues},
                )
                logger.event("agent_handoff_rejected", {"source": handoff_source, "issues": validation_issues})
        if error:
            logger.write_error(error)

        duration = time.perf_counter() - started
        with event_lock:
            usage_events = list(events)
        metrics = collect_usage(
            usage_events,
            run_id=logger.run_id,
            duration_seconds=duration,
            estimated_input_tokens=packet.estimated_tokens,
            context_estimated_tokens=packet.context_estimated_tokens,
            router_file_reads=packet.router_file_reads,
            context_preparation_seconds=packet.context_preparation_seconds,
            process_returncode=returncode,
        )
        metrics["execution_status"] = status
        metrics["session_id"] = session_id
        logger.write_json("usage.json", metrics)
        store.save_usage(logger.run_id, metrics)
        logger.event(
            "codex_execution_finished",
            {"status": status, "returncode": returncode, "duration_seconds": round(duration, 3), "session_id": session_id},
        )
        return ExecutionResult(
            logger.run_id, logger.run_dir, returncode, output, error, metrics, status,
            session_id, use_native and capabilities.native_resume_compatible,
        )
