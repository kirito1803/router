"""Read the small local YAML configuration file."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import RouterError


@dataclass(frozen=True)
class AppConfig:
    root: Path
    codex_executable: str
    codex_model: str | None
    projects_dir: Path
    skills_dir: Path
    runs_dir: Path
    routerignore_file: Path | None
    default_project: str
    default_token_budget: int
    module_aliases: dict[str, tuple[str, ...]]
    codex_session_strategy: str


def load_config(config_path: Path) -> AppConfig:
    config_path = config_path.resolve()
    if not config_path.is_file():
        raise RouterError(f"Config file not found: {config_path}. Run `python main.py init` first.")
    try:
        raw: Any = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise RouterError(f"Could not read config {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise RouterError("config.yaml must contain a YAML mapping.")

    root = config_path.parent

    def local_path(key: str, default: str) -> Path:
        value = raw.get(key, default)
        if not isinstance(value, str) or not value.strip():
            raise RouterError(f"config.yaml value {key!r} must be a non-empty path string.")
        path = Path(value).expanduser()
        return (root / path).resolve() if not path.is_absolute() else path.resolve()

    executable = raw.get("codex_executable", "codex")
    model = raw.get("codex_model")
    default_project = raw.get("default_project", "default")
    token_budget = raw.get("context_token_budget", 12000)
    ignore_value = raw.get("routerignore_file")
    if not isinstance(executable, str) or not executable.strip():
        raise RouterError("codex_executable must be a non-empty string.")
    if not isinstance(default_project, str) or not default_project.strip():
        raise RouterError("default_project must be a non-empty string.")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise RouterError("codex_model must be a non-empty string when configured.")
    if not isinstance(token_budget, int) or token_budget < 1:
        raise RouterError("context_token_budget must be a positive integer.")
    if ignore_value is not None and (not isinstance(ignore_value, str) or not ignore_value.strip()):
        raise RouterError("routerignore_file must be a non-empty path when configured.")
    raw_aliases = raw.get("module_aliases", {})
    if not isinstance(raw_aliases, dict):
        raise RouterError("module_aliases must be a YAML mapping of canonical names to alias lists.")
    module_aliases: dict[str, tuple[str, ...]] = {}
    for canonical, aliases in raw_aliases.items():
        if not isinstance(canonical, str) or not canonical.strip() or not isinstance(aliases, list):
            raise RouterError("Each module_aliases entry needs a canonical string and a list of aliases.")
        if any(not isinstance(alias, str) or not alias.strip() for alias in aliases):
            raise RouterError(f"Aliases for {canonical!r} must be non-empty strings.")
        module_aliases[canonical.strip()] = tuple(alias.strip() for alias in aliases)
    session_strategy = raw.get("codex_session_strategy", "auto")
    if session_strategy not in {"auto", "portable", "native"}:
        raise RouterError("codex_session_strategy must be auto, portable, or native.")

    return AppConfig(
        root=root,
        codex_executable=executable,
        codex_model=model,
        projects_dir=local_path("projects_dir", "projects"),
        skills_dir=local_path("skills_dir", ".agents/skills"),
        runs_dir=local_path("runs_dir", "runs"),
        routerignore_file=local_path("routerignore_file", ".routerignore") if ignore_value else None,
        default_project=default_project,
        default_token_budget=token_budget,
        module_aliases=module_aliases,
        codex_session_strategy=session_strategy,
    )
