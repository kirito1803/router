"""Extract Codex-reported metrics and clearly labeled Router measurements."""

from typing import Any


def _find_usage(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        for key in ("token_usage", "usage", "last_token_usage", "total_token_usage"):
            candidate = value.get(key)
            if isinstance(candidate, dict) and any(name in candidate for name in ("input_tokens", "output_tokens")):
                return candidate
        for nested in value.values():
            found = _find_usage(nested)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _find_usage(nested)
            if found:
                return found
    return None


def _cached_input(usage: dict[str, Any]) -> int | None:
    direct = usage.get("cached_input_tokens")
    if isinstance(direct, int):
        return direct
    details = usage.get("input_tokens_details")
    if isinstance(details, dict):
        cached = details.get("cached_tokens")
        if isinstance(cached, int):
            return cached
    return None


def _metric(value: Any, source: str, status: str = "measured") -> dict[str, Any]:
    return {"value": value, "source": source, "status": status}


def collect_usage(
    events: list[dict[str, Any]],
    *,
    run_id: str,
    duration_seconds: float,
    estimated_input_tokens: int,
    context_estimated_tokens: int,
    router_file_reads: int,
    context_preparation_seconds: float,
    process_returncode: int | None,
) -> dict[str, Any]:
    codex_usage = None
    codex_file_reads = None
    for event in events:
        usage = _find_usage(event)
        if usage:
            codex_usage = usage
        event_type = str(event.get("type", "")).lower()
        if "file_read" in event_type or "read_file" in event_type:
            codex_file_reads = (codex_file_reads or 0) + 1

    input_tokens = codex_usage.get("input_tokens") if codex_usage else None
    output_tokens = codex_usage.get("output_tokens") if codex_usage else None
    cached_tokens = _cached_input(codex_usage) if codex_usage else None
    return {
        "run_id": run_id,
        "execution_duration_seconds": _metric(round(duration_seconds, 3), "Router monotonic clock"),
        "context_preparation_seconds": _metric(round(context_preparation_seconds, 3), "Router monotonic clock"),
        "input_tokens": _metric(input_tokens, "Codex JSON usage event" if input_tokens is not None else "unavailable", "measured" if input_tokens is not None else "unavailable"),
        "cached_input_tokens": _metric(cached_tokens, "Codex JSON usage event" if cached_tokens is not None else "unavailable", "measured" if cached_tokens is not None else "unavailable"),
        "output_tokens": _metric(output_tokens, "Codex JSON usage event" if output_tokens is not None else "unavailable", "measured" if output_tokens is not None else "unavailable"),
        "estimated_input_tokens": _metric(estimated_input_tokens, "prompt characters divided by four", "estimated"),
        "estimated_context_tokens": _metric(context_estimated_tokens, "selected context characters divided by four", "estimated"),
        "router_file_reads": _metric(router_file_reads, "Router context, skill, index text, and hash reads"),
        "codex_file_reads": _metric(codex_file_reads, "Codex JSON events" if codex_file_reads is not None else "not exposed by this Codex CLI", "measured" if codex_file_reads is not None else "unavailable"),
        "adapter_retries": _metric(0, "Router single-attempt policy"),
        "codex_internal_retries": _metric(None, "not exposed by this Codex CLI", "unavailable"),
        "process_returncode": process_returncode,
    }
