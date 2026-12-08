"""Incrementally index repository metadata, text, and Python symbols."""

import ast
import fnmatch
import hashlib
import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .store import SQLiteStore
from .security import is_sensitive_path, sensitive_reasons
from .workspace import git_revision, workspace_identity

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
    workspace_identity: str
    git_revision: str | None
    changed: int
    unchanged: int
    removed: int
    file_reads: int
    hashes_calculated: int
    symbols_found: int
    fts_available: bool
    created_files: tuple[str, ...]
    modified_files: tuple[str, ...]
    deleted_files: tuple[str, ...]
    files_scanned: int
    scan_duration_seconds: float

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


def _revision_changed_paths(root: Path, previous: str | None, current: str | None) -> tuple[set[str], bool]:
    if not previous or not current or previous == current:
        return set(), True
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", previous, current, "--"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set(), False
    if result.returncode != 0:
        return set(), False
    return {Path(line).as_posix() for line in result.stdout.splitlines() if line.strip()}, True


def _git_ignored_paths(root: Path, paths: list[str]) -> tuple[set[str], bool]:
    if not paths:
        return set(), True
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-z", "--stdin"],
            cwd=root,
            input="\0".join(paths) + "\0",
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set(), False
    if result.returncode not in {0, 1}:
        return set(), False
    return {item for item in result.stdout.split("\0") if item}, True


def _fallback_gitignore_entries(root: Path) -> list[tuple[str, str]]:
    """Read a safe positive-pattern subset when a workspace has no Git repository."""
    entries: list[tuple[str, str]] = []
    for current, dirs, filenames in os.walk(root):
        base = Path(current)
        if not _contained(root, base):
            dirs[:] = []
            continue
        dirs[:] = sorted(
            name for name in dirs
            if name not in SKIP_DIRECTORIES and _contained(root, base / name) and not is_sensitive_path(base / name)
        )
        if ".gitignore" not in filenames:
            continue
        try:
            lines = (base / ".gitignore").read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        parent = "" if base == root else base.relative_to(root).as_posix()
        entries.extend(
            (parent, line.strip().lstrip("/"))
            for line in lines
            if line.strip() and not line.lstrip().startswith("#") and not line.strip().startswith("!")
        )
    return entries


def _fallback_git_ignored(relative: str, entries: list[tuple[str, str]]) -> bool:
    for parent, pattern in entries:
        if parent and relative != parent and not relative.startswith(parent + "/"):
            continue
        scoped = relative[len(parent):].lstrip("/") if parent else relative
        directory_pattern = pattern.endswith("/")
        pattern = pattern.rstrip("/")
        parts = scoped.split("/")
        if "/" not in pattern and any(fnmatch.fnmatchcase(part, pattern) for part in parts):
            return True
        if "/" in pattern and (
            fnmatch.fnmatchcase(scoped, pattern) or (directory_pattern and scoped.startswith(pattern + "/"))
        ):
            return True
    return False


def _routerignore_patterns(root: Path, ignore_file: Path | None) -> list[str]:
    path = ignore_file or (root / ".routerignore")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    return [line.strip().lstrip("/") for line in lines if line.strip() and not line.lstrip().startswith("#") and not line.strip().startswith("!")]


def _router_ignored(relative: str, patterns: list[str]) -> bool:
    parts = relative.split("/")
    for pattern in patterns:
        directory_pattern = pattern.endswith("/")
        pattern = pattern.rstrip("/")
        if not pattern:
            continue
        if "/" not in pattern:
            if any(fnmatch.fnmatchcase(part, pattern) for part in parts):
                return True
        elif fnmatch.fnmatchcase(relative, pattern) or (
            directory_pattern and relative.startswith(pattern + "/")
        ):
            return True
    return False


def _contained(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root)
        return True
    except (OSError, ValueError):
        return False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _python_map(source: str) -> tuple[list[tuple[str, str, str, int, int, str, str]], list[tuple[str, int]]]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], []
    symbols: list[tuple[str, str, str, int, int, str, str]] = []
    imports: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(("." * node.level + (node.module or ""), node.lineno))

    dependency_names = sorted({module for module, _ in imports})
    dependencies_json = json.dumps(dependency_names, ensure_ascii=False)

    def visit(nodes: list[ast.stmt], parent: str = "") -> None:
        for node in nodes:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualified = f"{parent}.{node.name}" if parent else node.name
                try:
                    signature = ast.unparse(node.args) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else ""
                except (AttributeError, ValueError):
                    signature = ""
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                symbols.append(
                    (node.name, kind, qualified, node.lineno, getattr(node, "end_lineno", node.lineno),
                     signature, dependencies_json)
                )
                visit(node.body, qualified)

    visit(tree.body)
    return symbols, imports


class RepositoryIndexer:
    def refresh(
        self,
        root: Path,
        store: SQLiteStore,
        *,
        force: bool = False,
        exclude_paths: tuple[Path, ...] | list[Path] = (),
        ignore_file: Path | None = None,
    ) -> IndexResult:
        scan_started = time.perf_counter()
        root = root.resolve()
        revision = git_revision(root)
        identity = workspace_identity(root)
        previous_revision = store.workspace_revision(identity)
        revision_changed, revision_diff_ok = _revision_changed_paths(root, previous_revision, revision)
        if previous_revision and previous_revision != revision and not revision_diff_ok:
            force = True
        excluded = [path.resolve() for path in exclude_paths]
        git_changed = _git_changed_paths(root) | revision_changed
        routerignore = _routerignore_patterns(root, ignore_file)
        discovered: dict[str, os.stat_result] = {}
        for current, dirs, filenames in os.walk(root):
            current_path = Path(current)
            if not _contained(root, current_path) or any(current_path == item or item in current_path.parents for item in excluded):
                dirs[:] = []
                continue
            dirs[:] = sorted(
                name for name in dirs
                if name not in SKIP_DIRECTORIES
                and not is_sensitive_path(current_path / name)
                and _contained(root, current_path / name)
                and not _router_ignored((current_path / name).relative_to(root).as_posix(), routerignore)
                and not any((current_path / name).resolve() == item for item in excluded)
            )
            filenames.sort()
            for filename in filenames:
                path = current_path / filename
                relative = path.relative_to(root).as_posix()
                if is_sensitive_path(Path(relative)) or _router_ignored(relative, routerignore) or not _contained(root, path):
                    continue
                try:
                    info = path.stat()
                except OSError:
                    continue
                discovered[relative] = info

        git_ignored, inside_git = _git_ignored_paths(root, list(discovered))
        for relative in git_ignored:
            discovered.pop(relative, None)
        if not inside_git:
            gitignore_entries = _fallback_gitignore_entries(root)
            for relative in list(discovered):
                if _fallback_git_ignored(relative, gitignore_entries):
                    discovered.pop(relative, None)

        existing = store.index_paths(identity)
        indexed_paths = {f"{identity}::{relative}" for relative in discovered}
        removed_paths = existing - indexed_paths
        for index_path in removed_paths:
            store.remove_index_file(index_path, commit=False)

        changed_count = unchanged_count = file_reads = hashes_calculated = symbols_found = 0
        modified_files: list[str] = []
        for relative, info in discovered.items():
            index_path = f"{identity}::{relative}"
            prior = store.indexed_file(index_path)
            changed_by_git = relative in git_changed
            metadata_changed = prior is None or prior["size"] != info.st_size or prior["mtime_ns"] != info.st_mtime_ns
            absolute = root / Path(relative)
            extension = absolute.suffix.lower()
            digest: str | None = None
            if prior and not force and not metadata_changed and changed_by_git and info.st_size <= MAX_HASH_BYTES:
                try:
                    digest = _sha256(absolute)
                    hashes_calculated += 1
                except OSError:
                    digest = None
                if digest == prior["sha256"]:
                    unchanged_count += 1
                    if prior["git_changed"] != int(changed_by_git):
                        store.mark_git_changed(index_path, changed_by_git, commit=False)
                    continue
            if prior and not force and not metadata_changed and not changed_by_git:
                unchanged_count += 1
                if prior["git_changed"] != 0:
                    store.mark_git_changed(index_path, False, commit=False)
                continue

            try:
                hash_eligible = (
                    info.st_size <= MAX_HASH_BYTES
                    and (prior is not None or changed_by_git or force or extension in TEXT_EXTENSIONS)
                )
                if digest is None and hash_eligible:
                    digest = _sha256(absolute)
            except OSError:
                digest = None
            if digest is not None and (not prior or metadata_changed or force or not changed_by_git):
                hashes_calculated += 1
            kind = "python" if extension == ".py" else ("text" if extension in TEXT_EXTENSIONS else "file")
            content: str | None = None
            symbols: list[tuple[str, str, str, int, int, str, str]] = []
            imports: list[tuple[str, int]] = []
            if extension in TEXT_EXTENSIONS and info.st_size <= MAX_TEXT_BYTES:
                try:
                    content = absolute.read_text(encoding="utf-8")
                    file_reads += 1
                except (OSError, UnicodeError):
                    content = None
            if content is not None and sensitive_reasons(content):
                store.remove_index_file(index_path, commit=False)
                continue
            if extension == ".py" and content is not None:
                symbols, imports = _python_map(content)
                symbols_found += len(symbols)

            store.upsert_index_file(
                path=index_path,
                sha256=digest,
                size=info.st_size,
                mtime_ns=info.st_mtime_ns,
                kind=kind,
                content=content,
                symbols=symbols,
                imports=imports,
                git_changed=changed_by_git,
                commit=False,
            )
            changed_count += 1
            if prior is not None:
                modified_files.append(relative)

        store.save_workspace_revision(identity, str(root), revision, commit=False)
        store.connection.commit()
        created_files = sorted(path.split("::", 1)[1] for path in indexed_paths - existing)
        deleted_files = sorted(path.split("::", 1)[1] for path in removed_paths)
        return IndexResult(
            root=str(root),
            workspace_identity=identity,
            git_revision=revision,
            changed=changed_count,
            unchanged=unchanged_count,
            removed=len(removed_paths),
            file_reads=file_reads,
            hashes_calculated=hashes_calculated,
            symbols_found=symbols_found,
            fts_available=store.fts_available,
            created_files=tuple(created_files),
            modified_files=tuple(sorted(modified_files)),
            deleted_files=tuple(deleted_files),
            files_scanned=len(discovered),
            scan_duration_seconds=round(time.perf_counter() - scan_started, 6),
        )
