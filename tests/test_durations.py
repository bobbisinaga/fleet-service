import pytest

from fleet_service.durations import describe_seconds


@pytest.mark.parametrize(
    ("seconds", "words"),
    [
        (0, "0 s"),
        (59, "59 s"),
        (3660, "1 h 1 min"),
        (86_400, "1 d"),
        (90_061, "1 d 1 h 1 min 1 s"),
        (8_640_000, "100 d"),
        (8_640_000 + 3_660, "100 d 1 h 1 min"),
    ],
)
def test_a_duration_is_said_in_words(seconds: int, words: str) -> None:
    assert describe_seconds(seconds) == words


def test_a_negative_duration_is_refused() -> None:
    with pytest.raises(ValueError, match="negative"):
        describe_seconds(-1)


def test_zero_seconds_is_said_as_zero_seconds() -> None:
    assert describe_seconds(0) == "0 s"
