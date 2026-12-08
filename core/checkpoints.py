"""Create, validate, list, and restore durable task checkpoints."""

import hashlib
import json
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import RouterError
from .router import ROUTES, validate_route
from .store import SQLiteStore


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_commit(workspace: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=workspace, capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def git_modified_files(workspace: Path) -> list[str]:
    paths: set[str] = set()
    commands = [
        ["git", "diff", "--name-only", "HEAD", "--"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    for command in commands:
        try:
            result = subprocess.run(command, cwd=workspace, capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            paths.update(Path(item).as_posix() for item in result.stdout.splitlines() if item.strip())
    return sorted(paths)


def create_checkpoint(
    store: SQLiteStore,
    workspace: Path,
    *,
    task_id: str,
    objective: str,
    route: str,
    mode: str,
    completed: list[str],
    pending: list[str],
    decisions: list[str],
    assumptions: list[str],
    modified_files: list[str],
    validation_results: list[str],
    next_action: str,
) -> dict[str, Any]:
    workspace = workspace.resolve()
    if not task_id.strip() or not objective.strip():
        raise RouterError("Checkpoint task_id and objective are required.")
    route = validate_route(route)
    if mode not in {"read-only", "workspace-write"}:
        raise RouterError("Checkpoint mode must be read-only or workspace-write.")
    hashes: dict[str, str | None] = {}
    normalized_files: list[str] = []
    for item in modified_files:
        candidate = (workspace / item).resolve()
        if workspace not in candidate.parents:
            raise RouterError(f"Modified file must be inside the checkpoint workspace: {item}")
        relative = candidate.relative_to(workspace).as_posix()
        if candidate.exists() and candidate.is_file():
            hashes[relative] = _hash_file(candidate)
        else:
            hashes[relative] = None
        normalized_files.append(relative)

    checkpoint = {
        "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8],
        "task_id": task_id.strip(),
        "objective": objective.strip(),
        "route": route,
        "mode": mode,
        "workspace": str(workspace),
        "completed": completed,
        "pending": pending,
        "decisions": decisions,
        "assumptions": assumptions,
        "modified_files": normalized_files,
        "git_commit": _git_commit(workspace),
        "validation_results": validation_results,
        "next_action": next_action.strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    store.save_checkpoint(checkpoint, hashes)
    checkpoint["file_hashes"] = hashes
    checkpoint["valid"] = True
    return checkpoint


def validate_checkpoint(checkpoint: dict[str, Any]) -> tuple[bool, list[str]]:
    workspace = Path(checkpoint["workspace"]).resolve()
    issues = []
    for relative, expected in checkpoint.get("file_hashes", {}).items():
        path = (workspace / relative).resolve()
        if workspace not in path.parents:
            issues.append(f"Path escaped workspace: {relative}")
        elif expected is None:
            if path.exists():
                issues.append(f"File was created after checkpoint: {relative}")
        elif not path.is_file():
            issues.append(f"File is missing: {relative}")
        elif _hash_file(path) != expected:
            issues.append(f"File changed since checkpoint: {relative}")
    return not issues, issues


def restore_checkpoint(store: SQLiteStore, checkpoint_id: str) -> dict[str, Any]:
    checkpoint = store.get_checkpoint(checkpoint_id)
    if checkpoint is None:
        raise RouterError(f"Checkpoint not found: {checkpoint_id}")
    valid, issues = validate_checkpoint(checkpoint)
    checkpoint["valid"] = valid
    checkpoint["validation_issues"] = issues
    if not valid:
        raise RouterError("Checkpoint is stale: " + "; ".join(issues))
    return checkpoint


def checkpoint_context(checkpoint: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"Task ID: {checkpoint['task_id']}",
            f"Objective: {checkpoint['objective']}",
            "Completed steps:\n" + ("\n".join(f"- {item}" for item in checkpoint["completed"]) or "- None recorded"),
            "Pending steps:\n" + ("\n".join(f"- {item}" for item in checkpoint["pending"]) or "- None recorded"),
            "Confirmed decisions:\n" + ("\n".join(f"- {item}" for item in checkpoint["decisions"]) or "- None recorded"),
            "Assumptions:\n" + ("\n".join(f"- {item}" for item in checkpoint["assumptions"]) or "- None recorded"),
            "Modified files and checkpoint hashes:\n" + json.dumps(checkpoint["file_hashes"], ensure_ascii=False),
            f"Git commit: {checkpoint.get('git_commit') or 'not available'}",
            "Validation results:\n" + ("\n".join(f"- {item}" for item in checkpoint["validation_results"]) or "- None recorded"),
            f"Next recommended action: {checkpoint['next_action']}",
        ]
    )


def latest_valid_checkpoint(store: SQLiteStore, task: str = "") -> dict[str, Any] | None:
    normalized_task = task.lower()
    for checkpoint in store.list_checkpoints():
        valid, _ = validate_checkpoint(checkpoint)
        if valid and (
            not normalized_task
            or checkpoint["task_id"].lower() in normalized_task
            or any(word in normalized_task for word in checkpoint["objective"].lower().split() if len(word) > 3)
        ):
            checkpoint["valid"] = True
            return checkpoint
    return None
