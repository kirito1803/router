"""Helpers for identifying a local workspace revision without mixing indexes."""

import hashlib
import os
import subprocess
from pathlib import Path


def git_revision(root: Path) -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def workspace_identity(root: Path) -> str:
    """Return a stable opaque key scoped to the canonical workspace path.

    Revision is stored and validated separately so unchanged files can be reused
    across commits after Git diff identifies the changed paths.
    """
    resolved = root.resolve()
    canonical = os.path.normcase(str(resolved))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
