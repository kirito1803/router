"""Incrementally index repository metadata, text, and Python symbols."""

import ast
import hashlib
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from .store import SQLiteStore

TEXT_EXTENSIONS = {
    ".py", ".md", ".rst", ".txt", ".yaml", ".yml", ".json", ".toml", ".ini", ".cfg",
    ".csv", ".tsv", ".ps1", ".bat", ".cmd", ".sh", ".js", ".ts", ".tsx", ".jsx",
    ".html", ".css", ".xml", ".sql", ".c", ".h", ".cpp", ".hpp", ".java", ".cs",
}
SKIP_DIRECTORIES = {
    ".git", ".router", "__pycache__", ".venv", "venv", "node_modules", "dist", "build",
    ".mypy_cache", ".pytest_cache", ".tox", ".codex", ".codex_trace",
}
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_HASH_BYTES = 256 * 1024 * 1024


@dataclass(frozen=True)
class IndexResult:
    root: str
    changed: int
    unchanged: int
    removed: int
    file_reads: int
    hashes_calculated: int
    symbols_found: int
    fts_available: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _git_changed_paths(root: Path) -> set[str]:
    changed: set[str] = set()
    commands = [
        ["git", "diff", "--name-only", "HEAD", "--"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    for command in commands:
        try:
            result = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            changed.update(Path(line).as_posix() for line in result.stdout.splitlines() if line.strip())
    return changed


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _python_map(source: str) -> tuple[list[tuple[str, str, int, str]], list[tuple[str, int]]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], []
    symbols: list[tuple[str, str, int, str]] = []
    imports: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            try:
                signature = ast.unparse(node.args) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""
            except (AttributeError, ValueError):
                signature = ""
            kind = "class" if isinstance(node, ast.ClassDef) else "function"
            symbols.append((node.name, kind, node.lineno, signature))
        elif isinstance(node, ast.Import):
            imports.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(("." * node.level + (node.module or ""), node.lineno))
    return symbols, imports


class RepositoryIndexer:
    def refresh(
        self,
        root: Path,
        store: SQLiteStore,
        *,
        force: bool = False,
        exclude_paths: tuple[Path, ...] | list[Path] = (),
    ) -> IndexResult:
        root = root.resolve()
        excluded = [path.resolve() for path in exclude_paths]
        git_changed = _git_changed_paths(root)
        discovered: dict[str, os.stat_result] = {}
        for current, dirs, filenames in os.walk(root):
            current_path = Path(current)
            if any(current_path == item or item in current_path.parents for item in excluded):
                dirs[:] = []
                continue
            dirs[:] = sorted(
                name for name in dirs
                if name not in SKIP_DIRECTORIES
                and not any((current_path / name).resolve() == item for item in excluded)
            )
            for filename in filenames:
                path = current_path / filename
                try:
                    info = path.stat()
                except OSError:
                    continue
                discovered[path.relative_to(root).as_posix()] = info

        existing = store.index_paths()
        removed_paths = existing - set(discovered)
        for relative in removed_paths:
            store.remove_index_file(relative)

        changed_count = unchanged_count = file_reads = hashes_calculated = symbols_found = 0
        for relative, info in discovered.items():
            prior = store.indexed_file(relative)
            changed_by_git = relative in git_changed
            metadata_changed = prior is None or prior["size"] != info.st_size or prior["mtime_ns"] != info.st_mtime_ns
            new_git_change = changed_by_git and prior is not None and not prior["git_changed"]
            if prior and not force and not new_git_change and not metadata_changed:
                unchanged_count += 1
                if prior["git_changed"] != int(changed_by_git):
                    store.mark_git_changed(relative, changed_by_git)
                continue

            absolute = root / Path(relative)
            try:
                digest = _sha256(absolute) if info.st_size <= MAX_HASH_BYTES else None
            except OSError:
                digest = None
            if digest is not None:
                hashes_calculated += 1
            extension = absolute.suffix.lower()
            kind = "python" if extension == ".py" else ("text" if extension in TEXT_EXTENSIONS else "file")
            content: str | None = None
            symbols: list[tuple[str, str, int, str]] = []
            imports: list[tuple[str, int]] = []
            if extension in TEXT_EXTENSIONS and info.st_size <= MAX_TEXT_BYTES:
                try:
                    content = absolute.read_text(encoding="utf-8")
                    file_reads += 1
                except (OSError, UnicodeError):
                    content = None
            if extension == ".py" and content is not None:
                symbols, imports = _python_map(content)
                symbols_found += len(symbols)

            store.upsert_index_file(
                path=relative,
                sha256=digest,
                size=info.st_size,
                mtime_ns=info.st_mtime_ns,
                kind=kind,
                content=content,
                symbols=symbols,
                imports=imports,
                git_changed=changed_by_git,
            )
            changed_count += 1

        return IndexResult(
            root=str(root),
            changed=changed_count,
            unchanged=unchanged_count,
            removed=len(removed_paths),
            file_reads=file_reads,
            hashes_calculated=hashes_calculated,
            symbols_found=symbols_found,
            fts_available=store.fts_available,
        )
