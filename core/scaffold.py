"""Create Router directories and starter project files without overwriting."""

from pathlib import Path
import os

import yaml

from .errors import RouterError
from .store import SQLiteStore

DEFAULT_CONFIG = """codex_executable: codex
codex_model: gpt-5.6-terra
projects_dir: projects
skills_dir: .agents/skills
runs_dir: runs
default_project: default
context_token_budget: 12000
codex_session_strategy: auto
module_aliases: {}
"""


def ensure_file(path: Path, content: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return False
    path.write_text(content, encoding="utf-8")
    return True


def ensure_project(projects_dir: Path, root: Path, name: str, workspace: str | None = None) -> tuple[Path, list[Path]]:
    if not name or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in name):
        raise RouterError("Project name may contain only letters, numbers, hyphens, and underscores.")
    project_dir = (projects_dir / name).resolve()
    if projects_dir.resolve() not in project_dir.parents:
        raise RouterError("Project path must remain inside the configured projects directory.")
    project_dir.mkdir(parents=True, exist_ok=True)
    if workspace is None:
        relative_workspace = os.path.relpath(root.resolve(), project_dir).replace("\\", "/")
    else:
        path = Path(workspace).expanduser()
        if not path.is_absolute():
            path = (root / path).resolve()
        if not path.is_dir():
            raise RouterError(f"Workspace directory does not exist: {path}")
        relative_workspace = os.path.relpath(path, project_dir).replace("\\", "/")
    yaml_text = (
        f"name: {name}\n"
        f"description: Local engineering project {name}.\n"
        f"workspace: {relative_workspace}\n"
        "constraints:\n"
        "  - Preserve original engineering files; write changes only in a designated writable copy.\n"
        "  - Router never updates approved project context automatically.\n"
        "# Optional: set a separate, non-overlapping writable copy for --mode workspace-write.\n"
        "# write_workspace: C:/path/to/project-write-copy\n"
    )
    created = []
    project_yaml = project_dir / "project.yaml"
    if ensure_file(project_yaml, yaml_text):
        created.append(project_yaml)
    context_md = project_dir / "context.md"
    context_text = (
        f"# {name} project context\n\n"
        "Add approved decisions, assumptions, module relationships, interfaces, and file references here.\n"
        "Router reads this file and will not modify it automatically. Use `python main.py context --add-kind ...`\n"
        "to add durable, task-specific records to the local SQLite store.\n"
    )
    if ensure_file(context_md, context_text):
        created.append(context_md)
    with SQLiteStore(project_dir):
        pass
    return project_dir, created


def initialize(root: Path, config_path: Path, project_name: str, workspace: str | None = None) -> list[Path]:
    root.mkdir(parents=True, exist_ok=True)
    created = []
    for relative in ("core", "projects", ".agents/skills", "tools", "runs", "tests"):
        (root / relative).mkdir(parents=True, exist_ok=True)
    if ensure_file(config_path, DEFAULT_CONFIG):
        created.append(config_path)
    for relative in ("projects/.gitkeep", "runs/.gitkeep", "tools/.gitkeep"):
        if ensure_file(root / relative, ""):
            created.append(root / relative)
    config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    projects_dir = Path(config.get("projects_dir", "projects"))
    if not projects_dir.is_absolute():
        projects_dir = (root / projects_dir).resolve()
    project_dir, project_created = ensure_project(projects_dir, root, project_name, workspace)
    created.extend(project_created)
    return created
