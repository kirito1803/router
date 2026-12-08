"""Unique per-run artifact storage and JSONL event recording."""

import json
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
        (run_dir / "task.json").write_text(
            json.dumps(
                {"user_task": packet.user_task, "route": packet.route, "project": packet.project, "mode": packet.mode},
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        self.write_json("packet.json", packet.to_dict())
        self.write_json("context_references.json", list(packet.context_references))
        (run_dir / "events.jsonl").write_text("", encoding="utf-8")
        self.event("run_created", {"run_id": run_id, "created_at": datetime.now(timezone.utc).isoformat()})

    def write_json(self, name: str, value: Any) -> None:
        (self.run_dir / name).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    def event(self, event_type: str, data: dict[str, Any]) -> None:
        record = {"timestamp": datetime.now(timezone.utc).isoformat(), "event": event_type, **data}
        with (self.run_dir / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def write_streams(self, stdout: str, stderr: str) -> list[dict[str, Any]]:
        (self.run_dir / "stdout.jsonl").write_text(stdout, encoding="utf-8")
        (self.run_dir / "stderr.txt").write_text(stderr, encoding="utf-8")
        parsed_events: list[dict[str, Any]] = []
        for line_number, line in enumerate(stdout.splitlines(), start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                value = None
            parsed = value if isinstance(value, dict) else {}
            if isinstance(value, dict):
                parsed_events.append(value)
            self.event("codex_stdout", {"line": line_number, "json": parsed if parsed else None, "raw": line})
        if stderr:
            self.event("codex_stderr", {"text": stderr})
        return parsed_events

    def write_error(self, error: str) -> None:
        (self.run_dir / "error.txt").write_text(error, encoding="utf-8")
        self.event("execution_error", {"error": error})
