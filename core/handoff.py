"""Validate optional agent-reported task handoffs and their workspace references."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any


_HANDOFF_FIELDS = {
    "completed_steps",
    "pending_steps",
    "proposed_decisions",
    "confirmed_decisions",
    "rejected_variants",
    "relevant_artifacts",
    "validation_evidence",
    "next_action",
}


def handoff_path(workspace: Path, task_id: str) -> Path:
    task_key = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
    return workspace / ".router" / "handoffs" / task_key / "handoff.json"


def _validate_referenced_path(value: str, workspace: Path, label: str, issues: list[str]) -> None:
    if not value.strip():
        issues.append(f"{label} must not be empty.")
        return
    candidate = Path(value)
    if candidate.is_absolute():
        issues.append(f"{label} must be a workspace-relative path: {value}")
        return
    resolved = (workspace / candidate).resolve()
    if workspace != resolved and workspace not in resolved.parents:
        issues.append(f"{label} escapes the workspace: {value}")
    elif not resolved.exists():
        issues.append(f"{label} does not exist: {value}")


def validate_handoff(payload: Any, workspace: Path) -> tuple[dict[str, Any] | None, list[str]]:
    issues: list[str] = []
    if not isinstance(payload, dict):
        return None, ["Handoff must be a JSON object."]
    missing = _HANDOFF_FIELDS - payload.keys()
    extra = payload.keys() - _HANDOFF_FIELDS
    if missing:
        issues.append("Missing fields: " + ", ".join(sorted(missing)))
    if extra:
        issues.append("Unknown fields: " + ", ".join(sorted(extra)))
    for field in _HANDOFF_FIELDS - {"next_action", "relevant_artifacts", "validation_evidence"}:
        value = payload.get(field)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            issues.append(f"{field} must be an array of strings.")
        elif any(not item.strip() for item in value):
            issues.append(f"{field} entries must not be empty.")
    if not isinstance(payload.get("next_action"), str):
        issues.append("next_action must be a string.")
    elif not payload["next_action"].strip():
        issues.append("next_action must not be empty.")
    artifacts = payload.get("relevant_artifacts")
    if not isinstance(artifacts, list) or any(not isinstance(item, str) for item in artifacts):
        issues.append("relevant_artifacts must be an array of workspace-relative paths.")
    else:
        for path in artifacts:
            _validate_referenced_path(path, workspace, "relevant_artifacts path", issues)
    evidence = payload.get("validation_evidence")
    if not isinstance(evidence, list):
        issues.append("validation_evidence must be an array of objects.")
    else:
        for index, item in enumerate(evidence):
            label = f"validation_evidence[{index}]"
            if not isinstance(item, dict) or set(item) - {"claim", "path", "command", "result"}:
                issues.append(f"{label} must contain only claim, path, command, and result fields.")
                continue
            if not isinstance(item.get("claim"), str) or not item["claim"].strip():
                issues.append(f"{label}.claim must be a non-empty string.")
            for key in ("path", "command", "result"):
                if key in item and not isinstance(item[key], str):
                    issues.append(f"{label}.{key} must be a string.")
            if isinstance(item.get("path"), str):
                _validate_referenced_path(item["path"], workspace, f"{label}.path", issues)
    if issues:
        return None, issues
    clean = {field: payload[field] for field in sorted(_HANDOFF_FIELDS)}
    clean["progress_source"] = "agent-reported"
    clean["evidence_status"] = "not independently verified"
    return clean, []


def read_handoff(
    workspace: Path, task_id: str, output: str, *, not_before_ns: int | None = None
) -> tuple[Any | None, str | None, list[str]]:
    path = handoff_path(workspace, task_id)
    if path.is_file():
        try:
            if not_before_ns is None or path.stat().st_mtime_ns >= not_before_ns:
                return json.loads(path.read_text(encoding="utf-8")), str(path), []
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return None, str(path), [f"Could not read handoff JSON: {exc}"]
    match = re.search(r"```router-handoff\s*(.*?)\s*```", output, flags=re.DOTALL | re.IGNORECASE)
    if not match:
        return None, None, []
    try:
        return json.loads(match.group(1)), "Codex final response", []
    except json.JSONDecodeError as exc:
        return None, "Codex final response", [f"Could not parse router-handoff JSON: {exc}"]
