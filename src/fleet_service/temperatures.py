"""How warm a device has been: the average of its temperature readings."""


def average_temperature(readings: list[float | None]) -> float | None:
    """Return the average of the readings, in degrees Celsius, to one decimal.

    A missing reading is `None`, for a message a device sent without a
    temperature, and is left out. Every other reading counts, so one message
    with a temperature is enough. Without any reading to count there is no
    average, and the result is `None`.
    """
    known = [r for r in readings if r is not None]
    if not known:
        return None
    return round(sum(known) / len(known), 1)
