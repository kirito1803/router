"""Discover and select reusable skills from SKILL.md definitions."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .errors import RouterError
from .store import SQLiteStore


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    routes: tuple[str, ...]
    path: Path
    content: str
    disk_read: bool = True


def _parse_skill(path: Path, store: SQLiteStore | None = None) -> Skill:
    if store is None:
        content = path.read_text(encoding="utf-8")
        disk_read = True
    else:
        content, disk_read = store.read_cached_text(path)
    metadata: dict[str, Any] = {}
    if content.startswith("---\n"):
        parts = content.split("---", 2)
        if len(parts) == 3:
            try:
                loaded = yaml.safe_load(parts[1]) or {}
            except yaml.YAMLError as exc:
                raise RouterError(f"Invalid YAML front matter in {path}: {exc}") from exc
            if not isinstance(loaded, dict):
                raise RouterError(f"Skill front matter in {path} must be a YAML mapping.")
            metadata = loaded
    name = metadata.get("name", path.parent.name)
    description = metadata.get("description", "Reusable task guidance.")
    routes_value = metadata.get("routes", ["all"])
    if not isinstance(name, str) or not isinstance(description, str):
        raise RouterError(f"Skill name and description must be strings in {path}.")
    if isinstance(routes_value, str):
        routes_value = [routes_value]
    if not isinstance(routes_value, list) or any(not isinstance(item, str) for item in routes_value):
        raise RouterError(f"Skill routes must be a list of strings in {path}.")
    return Skill(name, description, tuple(item.lower() for item in routes_value), path, content, disk_read)


def discover_skills(skills_dir: Path, store: SQLiteStore | None = None) -> list[Skill]:
    if not skills_dir.is_dir():
        return []
    skills = []
    for path in sorted(skills_dir.rglob("SKILL.md")):
        try:
            skills.append(_parse_skill(path, store))
        except OSError as exc:
            raise RouterError(f"Could not read skill {path}: {exc}") from exc
    return skills


def select_skills(skills: list[Skill], route: str) -> list[Skill]:
    return [skill for skill in skills if "all" in skill.routes or route in skill.routes]
