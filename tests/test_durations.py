"""What `describe_seconds` says about a number of seconds."""

import pytest

from fleet_service.durations import describe_seconds


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        pytest.param(0, "0 s", id="nothing"),
        pytest.param(1, "1 s", id="a second"),
        pytest.param(59, "59 s", id="under a minute"),
        pytest.param(60, "1 min", id="a minute"),
        pytest.param(3600, "1 h", id="an hour"),
        pytest.param(3660, "1 h 1 min", id="an hour, with nothing after it"),
        pytest.param(86399, "23 h 59 min 59 s", id="just under a day"),
        pytest.param(86400, "1 d", id="a day"),
        pytest.param(90061, "1 d 1 h 1 min 1 s", id="every unit once"),
        pytest.param(7327443, "84 d 19 h 24 min 3 s", id="every unit, unevenly"),
        pytest.param(8640000, "0 s", id="a hundred days, starting again"),
        pytest.param(8726400, "1 d", id="a hundred days and a day"),
        pytest.param(34560000, "0 s", id="four hundred days, starting again"),
    ],
)
def test_it_says_a_duration_in_words(seconds: int, expected: str) -> None:
    assert describe_seconds(seconds) == expected


@pytest.mark.parametrize(
    "seconds", [-1, -60, -90061], ids=["a second", "a minute", "a day"]
)
def test_it_refuses_a_negative_duration(seconds: int) -> None:
    with pytest.raises(ValueError, match="negative"):
        describe_seconds(seconds)
