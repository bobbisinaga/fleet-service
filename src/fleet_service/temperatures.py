"""How warm a device has been: the average of its temperature readings."""


def average_temperature(readings: list[float | None]) -> float | None:
    """Return the average of the readings, in degrees Celsius.

    A missing reading is `None`, for a message a device sent without a
    temperature, and is left out. Every other reading counts, so one message
    with a temperature is enough. Without any reading to count there is no
    average, and the result is `None`.
    """
    counted = [reading for reading in readings if reading is not None]
    if not counted:
        return None
    return sum(counted) / len(counted)
