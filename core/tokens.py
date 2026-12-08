"""Rough token estimates used only for planning, never as measured usage."""


def estimate_tokens(text: str) -> int:
    """Approximate token count from characters; tokenizer-specific counts differ."""
    return max(1, (len(text) + 3) // 4)
