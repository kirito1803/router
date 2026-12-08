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
from .workspace import git_revision, workspace_identity


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hash_text_file(path: Path) -> str:
    return hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()


def _git_commit(workspace: Path) -> str | None:
    return git_revision(workspace)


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
    project: str = "",
    dependency_fingerprints: dict[str, str | None] | None = None,
    input_fingerprints: dict[str, str | None] | None = None,
    prior_checkpoint_fingerprints: dict[str, str | None] | None = None,
    prior_checkpoint_metadata: dict[str, dict[str, int | None]] | None = None,
    force_rehash_files: set[str] | None = None,
    run_artifacts: list[str] | None = None,
    status: str = "checkpointed",
    session_id: str | None = None,
) -> dict[str, Any]:
    workspace = workspace.resolve()
    if not task_id.strip() or not objective.strip():
        raise RouterError("Checkpoint task_id and objective are required.")
    route = validate_route(route)
    if mode not in {"read-only", "workspace-write"}:
        raise RouterError("Checkpoint mode must be read-only or workspace-write.")
    hashes: dict[str, str | None] = {}
    file_metadata: dict[str, dict[str, int | None]] = {}
    normalized_files: list[str] = []
    force_rehash = force_rehash_files or set()
    for item in modified_files:
        candidate = (workspace / item).resolve()
        if workspace not in candidate.parents:
            raise RouterError(f"Modified file must be inside the checkpoint workspace: {item}")
        relative = candidate.relative_to(workspace).as_posix()
        if candidate.exists() and candidate.is_file():
            info = candidate.stat()
            old_metadata = (prior_checkpoint_metadata or {}).get(relative, {})
            old_hash = (prior_checkpoint_fingerprints or {}).get(relative)
            if (
                relative not in force_rehash
                and old_hash is not None
                and old_metadata.get("size") == info.st_size
                and old_metadata.get("mtime_ns") == info.st_mtime_ns
            ):
                hashes[relative] = old_hash
            else:
                hashes[relative] = _hash_file(candidate)
            file_metadata[relative] = {"size": info.st_size, "mtime_ns": info.st_mtime_ns}
        else:
            hashes[relative] = None
            file_metadata[relative] = {"size": None, "mtime_ns": None}
        normalized_files.append(relative)

    inputs: dict[str, str | None] = dict(input_fingerprints or {})
    dependencies: dict[str, str | None] = {}
    for item, expected in (dependency_fingerprints or {}).items():
        raw_candidate = Path(item).expanduser()
        candidate = raw_candidate.resolve() if raw_candidate.is_absolute() else (workspace / raw_candidate).resolve()
        inside_workspace = candidate == workspace or workspace in candidate.parents
        if not raw_candidate.is_absolute() and not inside_workspace:
            raise RouterError(f"Checkpoint dependency must be inside the workspace unless explicitly absolute: {item}")
        fingerprint = expected if expected is not None else (_hash_file(candidate) if candidate.is_file() else None)
        if inside_workspace:
            inputs[candidate.relative_to(workspace).as_posix()] = fingerprint
        else:
            dependencies[str(candidate)] = fingerprint

    revision = _git_commit(workspace)

    checkpoint = {
        "id": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8],
        "task_id": task_id.strip(),
        "project": project,
        "objective": objective.strip(),
        "route": route,
        "mode": mode,
        "workspace": str(workspace),
        "workspace_identity": workspace_identity(workspace),
        "workspace_revision": revision,
        "completed": completed,
        "pending": pending,
        "decisions": decisions,
        "assumptions": assumptions,
        "modified_files": normalized_files,
        "git_commit": revision,
        "validation_results": validation_results,
        "next_action": next_action.strip(),
        "input_fingerprints": inputs,
        "dependency_fingerprints": dependencies,
        "run_artifacts": list(run_artifacts or []),
        "status": status,
        "session_id": session_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    store.save_checkpoint(checkpoint, hashes, file_metadata)
    checkpoint["file_hashes"] = hashes
    checkpoint["checkpoint_fingerprints"] = dict(hashes)
    checkpoint["checkpoint_file_metadata"] = file_metadata
    checkpoint["valid"] = True
    return checkpoint


def validate_checkpoint(checkpoint: dict[str, Any]) -> tuple[bool, list[str]]:
    workspace = Path(checkpoint["workspace"]).resolve()
    issues = []
    if not workspace.is_dir():
        return False, [f"Checkpoint workspace is missing: {workspace}"]
    revision = _git_commit(workspace)
    stored_identity = checkpoint.get("workspace_identity", "")
    if not stored_identity:
        issues.append("Checkpoint predates workspace identity validation; review and recreate it before restoration.")
    elif stored_identity != workspace_identity(workspace):
        issues.append("Workspace identity or Git revision changed since checkpoint.")
    if checkpoint.get("workspace_revision") != revision:
        issues.append("Git revision changed since checkpoint; review dependent files before restoration.")
    checkpoint_fingerprints = checkpoint.get("checkpoint_fingerprints", checkpoint.get("file_hashes", {}))
    for relative, expected in checkpoint_fingerprints.items():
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
    for relative, expected in checkpoint.get("input_fingerprints", {}).items():
        if relative in checkpoint_fingerprints:
            continue
        path = (workspace / relative).resolve()
        if workspace not in path.parents:
            issues.append(f"Input dependency path escaped workspace: {relative}")
        elif expected is None:
            if path.exists():
                issues.append(f"Input dependency appeared since checkpoint: {relative}")
        elif not path.is_file():
            issues.append(f"Input dependency is missing: {relative}")
        elif (("text:" + _hash_text_file(path)) if expected.startswith("text:") else _hash_file(path)) != expected:
            issues.append(f"Input dependency changed since checkpoint: {relative}")
    for relative, expected in checkpoint.get("dependency_fingerprints", {}).items():
        raw_path = Path(relative)
        path = raw_path.resolve() if raw_path.is_absolute() else (workspace / raw_path).resolve()
        if not raw_path.is_absolute() and workspace not in path.parents:
            issues.append(f"Dependency path escaped workspace: {relative}")
        elif expected is None:
            if path.exists():
                issues.append(f"Dependency file appeared since checkpoint: {relative}")
        elif not path.is_file():
            issues.append(f"Dependency file is missing: {relative}")
        elif (("text:" + _hash_text_file(path)) if expected.startswith("text:") else _hash_file(path)) != expected:
            issues.append(f"Dependency file changed since checkpoint: {relative}")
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
            "Current checkpoint fingerprints:\n" + json.dumps(
                checkpoint.get("checkpoint_fingerprints", checkpoint["file_hashes"]), ensure_ascii=False
            ),
            "Original input fingerprints:\n" + json.dumps(checkpoint.get("input_fingerprints", {}), ensure_ascii=False),
            "External dependency fingerprints:\n" + json.dumps(checkpoint.get("dependency_fingerprints", {}), ensure_ascii=False),
            f"Git commit: {checkpoint.get('git_commit') or 'not available'}",
            f"Checkpoint status: {checkpoint.get('status', 'legacy')}",
            "Run artifacts:\n" + ("\n".join(f"- {item}" for item in checkpoint.get("run_artifacts", [])) or "- None recorded"),
            "Validation results:\n" + ("\n".join(f"- {item}" for item in checkpoint["validation_results"]) or "- None recorded"),
            f"Next recommended action: {checkpoint['next_action']}",
        ]
    )


def latest_valid_checkpoint(store: SQLiteStore, task_id: str | None = None) -> dict[str, Any] | None:
    """Automatically restore only an exact task ID; objective similarity is not identity."""
    if not task_id:
        return None
    checkpoints = store.list_checkpoints(task_id)
    if not checkpoints:
        return None
    checkpoint = checkpoints[0]
    valid, issues = validate_checkpoint(checkpoint)
    checkpoint["valid"] = valid
    checkpoint["validation_issues"] = issues
    if not valid:
        raise RouterError("Checkpoint for this exact task ID requires review: " + "; ".join(issues))
    return checkpoint
