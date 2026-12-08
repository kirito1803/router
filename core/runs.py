"""Durable per-run artifacts with line-by-line streaming persistence."""

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .compiler import TaskPacket


class RunLogger:
    def __init__(self, runs_dir: Path, packet: TaskPacket):
        self.runs_dir = runs_dir
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        while True:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            run_id = f"{stamp}-{uuid.uuid4().hex[:10]}"
            run_dir = self.runs_dir / run_id
            try:
                run_dir.mkdir()
                break
            except FileExistsError:
                continue
        self.run_id = run_id
        self.run_dir = run_dir
        self.output_path = run_dir / "output.txt"
        self.partial_output_path = run_dir / "partial_output.txt"
        (run_dir / "task.json").write_text(
            json.dumps(
                {
                    "task_id": packet.task_id,
                    "objective": packet.objective,
                    "user_task": packet.user_task,
                    "route": packet.route,
                    "project": packet.project,
                    "mode": packet.mode,
                    "workspace": packet.workspace,
                    "workspace_identity": packet.workspace_identity,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.write_json("packet.json", packet.to_dict())
        self.write_json("context_references.json", list(packet.context_references))
        (run_dir / "events.jsonl").write_text("", encoding="utf-8")
        self._event_lock = threading.Lock()
        self._stdout_stream = None
        self._stderr_stream = None
        self._partial_stream = None
        self._stdout_line_number = 0
        self._stderr_line_number = 0
        self._sync_counts: dict[int, int] = {}
        self._event_count = 0
        self.event("run_created", {"run_id": run_id, "created_at": datetime.now(timezone.utc).isoformat()})

    def write_json(self, name: str, value: Any) -> None:
        (self.run_dir / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    def event(self, event_type: str, data: dict[str, Any]) -> None:
        record = {"timestamp": datetime.now(timezone.utc).isoformat(), "event": event_type, **data}
        with self._event_lock:
            with (self.run_dir / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
                stream.flush()
                self._event_count += 1
                if self._event_count >= 10:
                    os.fsync(stream.fileno())
                    self._event_count = 0

    def open_streams(self) -> None:
        self._stdout_stream = (self.run_dir / "stdout.jsonl").open("w", encoding="utf-8", newline="")
        self._stderr_stream = (self.run_dir / "stderr.txt").open("w", encoding="utf-8", newline="")
        self._partial_stream = self.partial_output_path.open("w", encoding="utf-8", newline="")

    def _durable_flush(self, stream: Any) -> None:
        stream.flush()
        key = id(stream)
        count = self._sync_counts.get(key, 0) + 1
        if count >= 10:
            os.fsync(stream.fileno())
            self._sync_counts[key] = 0
        else:
            self._sync_counts[key] = count

    @staticmethod
    def _partial_text(event: dict[str, Any]) -> str:
        event_type = str(event.get("type", ""))
        if event_type == "response.output_text.delta" and isinstance(event.get("delta"), str):
            return event["delta"]
        item = event.get("item")
        if event_type == "item.completed" and isinstance(item, dict):
            if item.get("type") in {"agent_message", "message"} and isinstance(item.get("text"), str):
                return item["text"]
        return ""

    def stdout_line(self, line: str) -> dict[str, Any] | None:
        if self._stdout_stream is None:
            raise RuntimeError("stdout stream has not been opened")
        self._stdout_line_number += 1
        saved = line if line.endswith("\n") else line + "\n"
        self._stdout_stream.write(saved)
        self._durable_flush(self._stdout_stream)
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            value = None
        parsed = value if isinstance(value, dict) else None
        self.event(
            "codex_stdout",
            {"line": self._stdout_line_number, "json": parsed, "raw": None if parsed else line.rstrip("\r\n")},
        )
        if parsed and self._partial_stream is not None:
            partial = self._partial_text(parsed)
            if partial:
                self._partial_stream.write(partial)
                self._durable_flush(self._partial_stream)
        return parsed

    def stderr_line(self, line: str) -> None:
        if self._stderr_stream is None:
            raise RuntimeError("stderr stream has not been opened")
        self._stderr_line_number += 1
        saved = line if line.endswith("\n") else line + "\n"
        self._stderr_stream.write(saved)
        self._durable_flush(self._stderr_stream)
        self.event("codex_stderr", {"line": self._stderr_line_number, "text": line.rstrip("\r\n")})

    def close_streams(self) -> None:
        for stream in (self._stdout_stream, self._stderr_stream, self._partial_stream):
            if stream is not None and not stream.closed:
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()

    def write_streams(self, stdout: str, stderr: str) -> list[dict[str, Any]]:
        """Compatibility helper for callers and fixtures that already have complete streams."""
        self.open_streams()
        parsed = []
        try:
            for line in stdout.splitlines():
                event = self.stdout_line(line)
                if event is not None:
                    parsed.append(event)
            for line in stderr.splitlines():
                self.stderr_line(line)
        finally:
            self.close_streams()
        return parsed

    def write_error(self, error: str) -> None:
        (self.run_dir / "error.txt").write_text(error, encoding="utf-8")
        self.event("execution_error", {"error": error})
