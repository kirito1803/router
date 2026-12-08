"""Conservative local screening for files and text that must not reach Codex."""

import re
from pathlib import Path

from .errors import RouterError

_SECRET_NAME = re.compile(
    r"(?i)(?:^|[-_.])(secret|credential|credentials|token|private[-_]?key|api[-_]?key|access[-_]?key)(?:$|[-_.])"
)
_SECRET_ASSIGNMENT = re.compile(
    r"""(?im)["']?\b(?:api[_-]?key|access[_-]?key|client[_-]?secret|secret|token|password|passwd|authorization)\b["']?"""
    r"""\s*[:=]\s*(?:"[^"\r\n]{12,}"|'[^'\r\n]{12,}'|[^\s#]{12,})"""
)
_PRIVATE_KEY = re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")
_KNOWN_TOKEN = re.compile(
    r"(?i)\b(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b"
)


def is_sensitive_path(path: str | Path) -> bool:
    candidate = Path(path)
    name = candidate.name.lower()
    if name == ".env" or name.startswith(".env."):
        return True
    if name.endswith((".pem", ".key", ".p12", ".pfx", ".keystore", ".kdbx")):
        return True
    if name in {
        "id_rsa", "id_ed25519", "credentials", "credentials.json", "secrets.json", "token.json",
        "known_hosts", "auth.json", ".git-credentials", ".npmrc", ".pypirc", "netrc",
    }:
        return True
    if any(part.lower() in {".ssh", ".aws", ".azure", "keychains"} for part in candidate.parts):
        return True
    return any(_SECRET_NAME.search(part) for part in candidate.parts)


def sensitive_reasons(content: str) -> list[str]:
    reasons = []
    if _PRIVATE_KEY.search(content):
        reasons.append("private-key material")
    if _KNOWN_TOKEN.search(content):
        reasons.append("recognized credential token")
    if _SECRET_ASSIGNMENT.search(content):
        reasons.append("credential-like assignment")
    return reasons


def require_safe_text(content: str, source: str) -> None:
    reasons = sensitive_reasons(content)
    if reasons:
        labels = ", ".join(reasons)
        raise RouterError(f"Sensitive content detected in {source} ({labels}); remove or redact it before context compilation.")
