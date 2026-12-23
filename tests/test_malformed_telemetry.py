import json

import pytest
from conftest import Fleet
from test_telemetry import message

VALID = message("a", sequence_number=1, temperature=20.5)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("message_id", None),
        ("message_id", ""),
        ("message_id", "x" * 129),
        ("message_id", "\ud800"),  # Half of a surrogate pair, which isn't text.
        ("sequence_number", "seven"),
        ("sequence_number", "7"),
        ("sequence_number", True),
        ("sequence_number", 1.5),
        ("sequence_number", -1),
        ("sequence_number", 2**63),
        ("timestamp", "yesterday"),
        ("timestamp", "2026-01-01T12:00:00"),  # No time zone.
        ("timestamp", 1767268800),  # Could be seconds or milliseconds.
        ("timestamp", "1767268800"),
        ("timestamp", float("inf")),
        ("readings", None),
        ("readings", {"temperature": "warm"}),
        ("readings", {"temperature": "20.5"}),
        ("readings", {"temperature": True}),
        ("readings", {"temperature": float("inf")}),
        ("readings", {"temperature": float("nan")}),
        ("readings", {"temperature": 10**400}),
        ("readings", {"": 1}),
        ("readings", {"x" * 65: 1}),
        ("readings", {"\ud800": 1}),
        ("readings", {f"sensor-{number}": 1 for number in range(101)}),
    ],
)
def test_malformed_telemetry_is_refused_with_a_reason_and_never_queued(
    fleet: Fleet, field: str, value: object
) -> None:
    device = fleet.new_device()

    # json.dumps writes Infinity and NaN, which aren't valid JSON but do get sent.
    response = device.try_to_send_raw(json.dumps({**VALID, field: value}))

    assert response.status_code == 422
    [reason, *_] = response.json()["detail"]
    assert reason["loc"][:2] == ["body", field]
    assert reason["msg"]
    assert fleet.deliver_telemetry() == []


@pytest.mark.parametrize("field", list(VALID))
def test_telemetry_with_a_missing_field_is_refused(fleet: Fleet, field: str) -> None:
    device = fleet.new_device()
    incomplete = {name: value for name, value in VALID.items() if name != field}

    response = device.try_to_send(incomplete)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert fleet.deliver_telemetry() == []


def test_telemetry_that_is_not_json_is_refused(fleet: Fleet) -> None:
    response = fleet.new_device().try_to_send_raw("{")

    assert response.status_code == 422
    assert response.json()["detail"]
    assert fleet.deliver_telemetry() == []


def test_the_largest_accepted_message_can_be_processed(fleet: Fleet) -> None:
    device = fleet.new_device()
    # Emoji take the most bytes, and DynamoDB's limits are in bytes.
    readings = {
        f"{number:03}".ljust(64, "🌡"): -1.7976931348623157e308 for number in range(100)
    }
    largest = {
        **VALID,
        "message_id": "🌡" * 128,
        "sequence_number": 2**63 - 1,
        "readings": readings,
    }

    device.send(largest)
    fleet.deliver_telemetry()

    assert device.state()["readings"] == readings
    assert device.state()["sequence_number"] == 2**63 - 1


def test_any_character_in_a_message_id_survives_the_queue(fleet: Fleet) -> None:
    device = fleet.new_device()

    device.send({**VALID, "message_id": "\uffff\x00"})
    fleet.deliver_telemetry()

    assert device.state()["message_count"] == 1
