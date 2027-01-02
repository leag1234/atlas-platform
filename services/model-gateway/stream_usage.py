"""Dependency-free validation shared by the gateway and installation probe."""


def cached_tokens(usage: object) -> int:
    """How much of the prompt the provider took from its cache, as it reports it
    (prompt_tokens_details.cached_tokens); 0 when it says nothing usable."""
    details = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    count = details.get("cached_tokens") if isinstance(details, dict) else None
    return count if type(count) is int and count > 0 else 0


def validate_usage(
    usage: dict[str, object], previous: dict[str, object] | None
) -> None:
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        if name == "total_tokens" and name not in usage:
            continue
        count = usage.get(name)
        if type(count) is not int or count < 0:
            raise ValueError("invalid_usage")
        before = (previous or {}).get(name)
        if type(before) is int and count < before:
            raise ValueError("decreasing_usage")
