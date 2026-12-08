"""Metadata-first workspace manifests and incremental run change detection."""

import hashlib
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from .checkpoints import git_modified_files
from .errors import RouterError
from .store import SQLiteStore
from .workspace import workspace_identity

MAX_MANIFEST_HASH_BYTES = 256 * 1024 * 1024
MANIFEST_SKIP_DIRECTORIES = {".git", ".router"}


@dataclass(frozen=True)
class ManifestScan:
    created: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    files_scanned: int
    hashes_calculated: int
    scan_duration_seconds: float

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _contained(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root)
        return True
    except (OSError, ValueError):
        return False


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def refresh_workspace_manifest(
    root: Path, store: SQLiteStore, *, exclude_paths: tuple[Path, ...] | list[Path] = ()
) -> ManifestScan:
    started = time.perf_counter()
    root = root.resolve()
    if not root.is_dir():
        raise RouterError(f"Workspace manifest root is missing: {root}")
    identity = workspace_identity(root)
    excluded = [path.resolve() for path in exclude_paths]

    def is_excluded(candidate: Path) -> bool:
        return any(candidate == path or path in candidate.parents for path in excluded)

    previous = store.filesystem_manifest(identity)
    git_changed = set(git_modified_files(root))
    discovered: dict[str, os.stat_result] = {}

    def walk_error(error: OSError) -> None:
        raise RouterError(f"Could not scan workspace manifest: {error}") from error

    for current, dirs, filenames in os.walk(root, onerror=walk_error):
        current_path = Path(current)
        if not _contained(root, current_path) or is_excluded(current_path):
            dirs[:] = []
            continue
        dirs[:] = sorted(
            name for name in dirs
            if name not in MANIFEST_SKIP_DIRECTORIES
            and _contained(root, current_path / name)
            and not is_excluded(current_path / name)
        )
        filenames.sort()
        for filename in filenames:
            path = current_path / filename
            if not _contained(root, path) or is_excluded(path):
                continue
            relative = path.relative_to(root).as_posix()
            try:
                info = path.stat()
            except OSError as exc:
                raise RouterError(f"Could not inspect workspace file {relative}: {exc}") from exc
            if path.is_file():
                discovered[relative] = info

    current: dict[str, dict[str, int | str | None]] = {}
    created: list[str] = []
    modified: list[str] = []
    hashes_calculated = 0
    for relative, info in discovered.items():
        old = previous.get(relative)
        metadata_changed = old is None or old["size"] != info.st_size or old["mtime_ns"] != info.st_mtime_ns
        digest = old.get("sha256") if old and not metadata_changed else None
        if (old is not None and metadata_changed) or relative in git_changed:
            if info.st_size <= MAX_MANIFEST_HASH_BYTES:
                try:
                    digest = _hash_file(root / Path(relative))
                except OSError as exc:
                    raise RouterError(f"Could not fingerprint workspace file {relative}: {exc}") from exc
                hashes_calculated += 1
            else:
                digest = None
        current[relative] = {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": digest}
        if old is None:
            created.append(relative)
        elif metadata_changed or (
            relative in git_changed and (digest is None or digest != old.get("sha256"))
        ):
            modified.append(relative)

    deleted = sorted(previous.keys() - current.keys())
    store.save_filesystem_manifest(identity, current)
    return ManifestScan(
        created=tuple(sorted(created)),
        modified=tuple(sorted(modified)),
        deleted=tuple(deleted),
        files_scanned=len(discovered),
        hashes_calculated=hashes_calculated,
        scan_duration_seconds=round(time.perf_counter() - started, 6),
    )
