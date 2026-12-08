"""Extract Codex-reported metrics and clearly labeled Router measurements."""

from typing import Any


def _find_total_usage(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        candidate = value.get("total_token_usage")
        if isinstance(candidate, dict) and any(name in candidate for name in ("input_tokens", "output_tokens")):
            return candidate
        for nested in value.values():
            found = _find_total_usage(nested)
            if found:
                return found
    elif isinstance(value, list):
        for nested in value:
            found = _find_total_usage(nested)
            if found:
                return found
    return None


def _reported_usage(events: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str]:
    totals = [_find_total_usage(event) for event in events]
    totals = [usage for usage in totals if usage is not None]
    if totals:
        return totals[-1], "latest Codex total_token_usage snapshot"
    completed_turns = [
        event["usage"] for event in events
        if event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict)
        and any(key in event["usage"] for key in ("input_tokens", "output_tokens"))
    ]
    if len(completed_turns) == 1:
        return completed_turns[0], "single Codex turn.completed usage record"
    if len(completed_turns) > 1:
        return None, "multiple per-turn records without a cumulative total; not aggregated"
    return None, "Codex JSON usage event unavailable"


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
    codex_usage, usage_source = _reported_usage(events)
    codex_file_reads = None
    for event in events:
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
        "input_tokens": _metric(input_tokens, usage_source, "measured" if input_tokens is not None else "unavailable"),
        "cached_input_tokens": _metric(cached_tokens, usage_source, "measured" if cached_tokens is not None else "unavailable"),
        "output_tokens": _metric(output_tokens, usage_source, "measured" if output_tokens is not None else "unavailable"),
        "estimated_input_tokens": _metric(estimated_input_tokens, "prompt characters divided by four", "estimated"),
        "estimated_context_tokens": _metric(context_estimated_tokens, "selected context characters divided by four", "estimated"),
        "router_file_reads": _metric(router_file_reads, "Router context, skill, index text, and hash reads"),
        "codex_file_reads": _metric(codex_file_reads, "Codex JSON events" if codex_file_reads is not None else "not exposed by this Codex CLI", "measured" if codex_file_reads is not None else "unavailable"),
        "adapter_retries": _metric(0, "Router single-attempt policy"),
        "codex_internal_retries": _metric(None, "not exposed by this Codex CLI", "unavailable"),
        "process_returncode": process_returncode,
    }
