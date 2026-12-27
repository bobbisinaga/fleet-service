"""A duration, said in words."""

# A duration of 100 days or more starts again at 0: the page that says it has room
# for only two digits of days.
_WRAP = 100 * 86400

# From the longest unit to the shortest, so that the words read in order.
_UNITS: tuple[tuple[str, int], ...] = (("d", 86400), ("h", 3600), ("min", 60), ("s", 1))


def describe_seconds(seconds: int) -> str:
    """Say how long `seconds` is, as days, hours, minutes and seconds.

    A unit the duration has none of is left out, so that a whole number of
    hours reads shorter than one that carries seconds as well. A duration of
    nothing is still said, as `0 s`. A duration of 100 days or more starts again
    at 0, so that the days never need more than two digits.
    """
    if seconds < 0:
        raise ValueError("A duration can't be negative")
    seconds %= _WRAP
    words: list[str] = []
    for unit, length in _UNITS:
        count, seconds = divmod(seconds, length)
        if count:
            words.append(f"{count} {unit}")
    return " ".join(words) if words else "0 s"
