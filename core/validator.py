"""Report execution and artifact checks without claiming domain correctness."""

from pathlib import Path
from typing import Any

from .executor import ExecutionResult


def validate_execution(result: ExecutionResult) -> dict[str, Any]:
    checks = [
        {"name": "codex_process_completed", "passed": result.returncode == 0, "detail": result.returncode},
        {"name": "task_packet_saved", "passed": (result.run_dir / "packet.json").is_file()},
        {"name": "execution_events_saved", "passed": (result.run_dir / "events.jsonl").is_file()},
        {"name": "output_file_saved", "passed": (result.run_dir / "output.txt").is_file()},
        {"name": "error_file_saved_when_needed", "passed": not result.error or (result.run_dir / "error.txt").is_file()},
    ]
    return {
        "status": "passed" if all(check["passed"] for check in checks) else "failed",
        "checks": checks,
        "engineering_correctness": "not evaluated; human/domain validation required",
        "limitations": [
            "A successful Codex process does not validate engineering facts, calculations, geometry, or safety.",
            "Only metrics exposed by the Codex JSON interface are reported as measured.",
        ],
    }


def write_validation(result: ExecutionResult) -> dict[str, Any]:
    report = validate_execution(result)
    import json

    (result.run_dir / "validation.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def load_validation(run_dir: Path) -> dict[str, Any] | None:
    path = run_dir / "validation.json"
    if not path.is_file():
        return None
    import json

    return json.loads(path.read_text(encoding="utf-8"))
