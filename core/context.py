"""Load project YAML and Markdown context without changing source files."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import RouterError
from .store import SQLiteStore


@dataclass(frozen=True)
class ContextDocument:
    path: Path
    relative_path: str
    kind: str
    content: str


@dataclass(frozen=True)
class ProjectContext:
    name: str
    project_dir: Path
    source_workspace: Path
    write_workspace: Path | None
    metadata: dict[str, Any]
    documents: tuple[ContextDocument, ...]
    files_read: int = 0


def _resolve_configured_directory(value: Any, base: Path, key: str, *, required: bool) -> Path | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RouterError(f"Project setting {key!r} must be a non-empty directory path.")
    raw_path = Path(value).expanduser()
    resolved = (base / raw_path).resolve() if not raw_path.is_absolute() else raw_path.resolve()
    if not resolved.is_dir():
        raise RouterError(f"Project {key} directory does not exist: {resolved}")
    return resolved


def _overlaps(left: Path, right: Path) -> bool:
    return left == right or left in right.parents or right in left.parents


def load_project(projects_dir: Path, name: str, store: SQLiteStore | None = None) -> ProjectContext:
    if not name or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in name):
        raise RouterError("Project name may contain only letters, numbers, hyphens, and underscores.")
    projects_root = projects_dir.resolve()
    project_dir = (projects_root / name).resolve()
    if projects_root not in project_dir.parents:
        raise RouterError("Project path must remain inside the configured projects directory.")
    project_file = project_dir / "project.yaml"
    if not project_file.is_file():
        raise RouterError(f"Project {name!r} has no project.yaml. Run `python main.py init --project {name}`.")
    files_read = 0

    def read_text(path: Path) -> str:
        nonlocal files_read
        if store is not None:
            content, did_read = store.read_cached_text(path)
            files_read += int(did_read)
            return content
        files_read += 1
        return path.read_text(encoding="utf-8")

    try:
        project_yaml_text = read_text(project_file)
        metadata = yaml.safe_load(project_yaml_text) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise RouterError(f"Could not read {project_file}: {exc}") from exc
    if not isinstance(metadata, dict):
        raise RouterError(f"{project_file} must contain a YAML mapping.")

    source_workspace = _resolve_configured_directory(
        metadata.get("workspace", "."), project_dir, "workspace", required=True
    )
    write_workspace = _resolve_configured_directory(
        metadata.get("write_workspace"), project_dir, "write_workspace", required=False
    )
    assert source_workspace is not None
    if write_workspace is not None and _overlaps(source_workspace, write_workspace):
        raise RouterError(
            "write_workspace must be a separate directory that does not contain or sit inside workspace. "
            "Use a designated writable copy or scratch workspace."
        )

    docs: list[ContextDocument] = []
    yaml_files = sorted(project_dir.glob("*.yaml")) + sorted(project_dir.glob("*.yml"))
    for path in yaml_files:
        try:
            text = project_yaml_text if path == project_file else read_text(path)
        except OSError as exc:
            raise RouterError(f"Could not read project context {path}: {exc}") from exc
        docs.append(ContextDocument(path, str(path.relative_to(projects_root.parent)), "yaml", text))
    for path in sorted(project_dir.glob("*.md")):
        try:
            text = read_text(path)
        except OSError as exc:
            raise RouterError(f"Could not read project context {path}: {exc}") from exc
        docs.append(ContextDocument(path, str(path.relative_to(projects_root.parent)), "markdown", text))

    return ProjectContext(name, project_dir, source_workspace, write_workspace, metadata, tuple(docs), files_read)
