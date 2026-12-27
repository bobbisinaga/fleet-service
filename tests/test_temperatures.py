"""How warm a device has been: the average of its temperature readings."""

import pytest

from fleet_service.temperatures import average_temperature


def test_the_average_of_a_readings_with_a_missing_one() -> None:
    # A device sometimes sends a message without a temperature.
    assert average_temperature([20.0, None, 22.0]) == pytest.approx(21.0)


def test_every_reading_but_a_missing_one_counts() -> None:
    assert average_temperature([None, 15.0, 17.0, None]) == pytest.approx(16.0)


def test_a_single_reading_is_its_own_average() -> None:
    assert average_temperature([20.0]) == pytest.approx(20.0)


def test_a_reading_below_freezing_counts() -> None:
    assert average_temperature([-5.0, -1.0]) == pytest.approx(-3.0)


@pytest.mark.parametrize(
    "readings",
    [
        pytest.param([], id="no reading at all"),
        pytest.param([None], id="only a missing one"),
    ],
)
def test_without_a_reading_to_count_there_is_no_average(
    readings: list[float | None],
) -> None:
    assert average_temperature(readings) is None


def test_a_reading_of_zero_counts() -> None:
    # 0.0 °C is a reading, not a missing one.
    assert average_temperature([0.0, 10.0]) == pytest.approx(5.0)


def test_a_lone_reading_of_zero_is_its_own_average() -> None:
    assert average_temperature([0.0]) == pytest.approx(0.0)
