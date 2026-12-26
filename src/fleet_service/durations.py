"""Says a duration in words a person can read."""

_UNITS = [("d", 86_400), ("h", 3_600), ("min", 60), ("s", 1)]


def describe_seconds(seconds: int) -> str:
    if seconds < 0:
        raise ValueError("a duration can't be negative")
    seconds %= 8_640_000
    parts: list[str] = []
    for name, size in _UNITS:
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count} {name}")
    return " ".join(parts) if parts else "0 s"
