"""Supported Codex CLI capability checks and non-interactive execution."""

import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .compiler import TaskPacket
from .errors import RouterError
from .runs import RunLogger
from .store import SQLiteStore
from .usage import collect_usage

REQUIRED_OPTIONS = (
    "--sandbox", "--json", "--output-last-message", "--cd", "--ephemeral", "--skip-git-repo-check", "--model"
)


@dataclass(frozen=True)
class CodexCapabilities:
    executable: str
    version: str | None
    options: dict[str, bool]
    available: bool
    detail: str = ""
    selected_model: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "version": self.version,
            "options": self.options,
            "available": self.available,
            "detail": self.detail,
            "selected_model": self.selected_model,
        }


@dataclass(frozen=True)
class ExecutionResult:
    run_id: str
    run_dir: Path
    returncode: int | None
    output: str
    error: str | None
    metrics: dict[str, Any]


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
        help_text = help_result.stdout + "\n" + help_result.stderr
        options = {option: option in help_text for option in REQUIRED_OPTIONS}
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
        )

    def execute(self, packet: TaskPacket, runs_dir: Path, store: SQLiteStore) -> ExecutionResult:
        logger = RunLogger(runs_dir, packet)
        started = time.perf_counter()
        logger.event("capability_check_started", {"executable": self.executable})
        capabilities = self.inspect()
        logger.write_json("capabilities.json", capabilities.to_dict())
        if not capabilities.available:
            error = "Codex CLI is unavailable or lacks required options: " + (capabilities.detail or repr(capabilities.options))
            logger.write_error(error)
            returncode = None
            metrics = collect_usage(
                [], run_id=logger.run_id, duration_seconds=time.perf_counter() - started,
                estimated_input_tokens=packet.estimated_tokens, context_estimated_tokens=packet.context_estimated_tokens,
                router_file_reads=packet.router_file_reads, context_preparation_seconds=packet.context_preparation_seconds,
                process_returncode=returncode,
            )
            logger.write_json("usage.json", metrics)
            store.save_usage(logger.run_id, metrics)
            return ExecutionResult(logger.run_id, logger.run_dir, returncode, "", error, metrics)

        command = [
            self.executable,
            "exec",
            "--sandbox", packet.mode,
            "--cd", packet.workspace,
            "--json",
            "--output-last-message", str(logger.output_path),
            "--ephemeral",
            "--skip-git-repo-check",
        ]
        if self.model:
            command.extend(["--model", self.model])
        logger.event("codex_execution_started", {"command": command, "cwd": packet.workspace})
        stdout = ""
        stderr = ""
        returncode: int | None = None
        error: str | None = None
        events: list[dict[str, Any]] = []
        try:
            result = subprocess.run(
                command,
                input=packet.prompt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=packet.workspace,
                check=False,
            )
            stdout, stderr, returncode = result.stdout, result.stderr, result.returncode
            events = logger.write_streams(stdout, stderr)
            if not logger.output_path.exists():
                logger.output_path.write_text("", encoding="utf-8")
                error = "Codex did not create the requested final-message file. See stdout.jsonl and stderr.txt."
            if returncode != 0:
                exit_error = f"Codex exited with status {returncode}."
                if stderr.strip():
                    exit_error += " " + stderr.strip()
                error = f"{error} {exit_error}" if error else exit_error
        except KeyboardInterrupt:
            returncode = 130
            error = "Codex execution was interrupted by the user. The run artifacts have been saved."
            logger.write_streams(stdout, stderr)
        except (OSError, subprocess.SubprocessError) as exc:
            error = f"Could not execute Codex CLI: {exc}"
            logger.write_streams(stdout, stderr)

        duration = time.perf_counter() - started
        output = logger.output_path.read_text(encoding="utf-8", errors="replace") if logger.output_path.exists() else ""
        if error:
            logger.write_error(error)
        metrics = collect_usage(
            events,
            run_id=logger.run_id,
            duration_seconds=duration,
            estimated_input_tokens=packet.estimated_tokens,
            context_estimated_tokens=packet.context_estimated_tokens,
            router_file_reads=packet.router_file_reads,
            context_preparation_seconds=packet.context_preparation_seconds,
            process_returncode=returncode,
        )
        logger.write_json("usage.json", metrics)
        store.save_usage(logger.run_id, metrics)
        logger.event("codex_execution_finished", {"returncode": returncode, "duration_seconds": round(duration, 3)})
        return ExecutionResult(logger.run_id, logger.run_dir, returncode, output, error, metrics)
