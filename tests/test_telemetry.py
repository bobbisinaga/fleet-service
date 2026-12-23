import pytest
from conftest import Fleet
from httpx2 import Response
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st


def message(
    message_id: str,
    sequence_number: int,
    temperature: float,
    timestamp: str = "2026-01-01T12:00:00Z",
) -> dict[str, object]:
    return {
        "message_id": message_id,
        "sequence_number": sequence_number,
        "timestamp": timestamp,
        "readings": {"temperature": temperature},
    }


def test_a_customer_sees_what_a_device_reported_once_it_is_processed(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()

    device.send(message("a", sequence_number=1, temperature=20.5))
    assert device.state() == {"device_id": device.id, "has_reported": False}

    fleet.deliver_telemetry()
    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 20.5},
        "sequence_number": 1,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 1,
    }


def test_a_message_delivered_twice_counts_once(fleet: Fleet) -> None:
    device = fleet.new_device()
    resent = message("a", sequence_number=1, temperature=20.5)

    device.send(resent)
    device.send(resent)  # Both copies reach the consumer in one batch.
    fleet.deliver_telemetry()
    device.send(resent)  # This one arrives after the first was processed.
    fleet.deliver_telemetry()

    assert device.state()["message_count"] == 1


def test_a_late_message_is_counted_but_does_not_replace_newer_readings(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()

    device.send(message("newer", sequence_number=2, temperature=22))
    device.send(message("older", sequence_number=1, temperature=11))
    fleet.deliver_telemetry()

    state = device.state()
    assert state["readings"] == {"temperature": 22}
    assert state["sequence_number"] == 2
    assert state["message_count"] == 2


def test_order_comes_from_the_sequence_number_not_the_devices_clock(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()

    device.send(message("a", 1, temperature=11, timestamp="2030-01-01T00:00:00Z"))
    device.send(message("b", 2, temperature=22, timestamp="2020-01-01T00:00:00Z"))
    fleet.deliver_telemetry()

    state = device.state()
    assert state["readings"] == {"temperature": 22}
    assert state["timestamp"] == "2020-01-01T00:00:00Z"


def test_two_devices_can_use_the_same_message_id(fleet: Fleet) -> None:
    first, second = fleet.new_device(), fleet.new_device()

    first.send(message("a", sequence_number=1, temperature=11))
    second.send(message("a", sequence_number=1, temperature=22))
    fleet.deliver_telemetry()

    assert first.state()["readings"] == {"temperature": 11}
    assert second.state()["readings"] == {"temperature": 22}


def test_a_device_cannot_report_as_another_device(fleet: Fleet) -> None:
    device, victim = fleet.new_device(), fleet.new_device()

    def report_as(device_id: str) -> Response:
        return fleet.http.post(
            f"/devices/{device_id}/telemetry",
            headers=device.auth,
            json=message("a", sequence_number=1, temperature=99),
        )

    refused, missing = report_as(victim.id), report_as("no-such-device")
    fleet.deliver_telemetry()

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    # The same answer, so that a device can't discover which others exist.
    assert missing.status_code == refused.status_code
    assert missing.content == refused.content
    assert victim.state() == {"device_id": victim.id, "has_reported": False}


@pytest.mark.parametrize("kind", ["no credential", "the owner's API key"])
def test_telemetry_needs_the_devices_own_credential(fleet: Fleet, kind: str) -> None:
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]

    response = fleet.http.post(
        f"/devices/{device_id}/telemetry",
        headers={} if kind == "no credential" else owner,
        json=message("a", sequence_number=1, temperature=20.5),
    )

    assert response.status_code == 401


def test_a_message_the_queue_did_not_take_is_not_accepted(fleet: Fleet) -> None:
    device = fleet.new_device()
    fleet.lose_the_queue()

    response = device.try_to_send(message("a", sequence_number=1, temperature=20.5))

    assert response.status_code == 503


@st.composite
def deliveries(draw: st.DrawFn) -> list[dict[str, object]]:
    """Distinct messages from one device, some of them resent, in any order."""
    sequence_numbers = draw(
        st.lists(st.integers(0, 1000), min_size=1, max_size=4, unique=True)
    )
    # The clock is drawn separately, so it often disagrees with the sequence number.
    messages = [
        message(
            f"message-{number}",
            number,
            temperature=draw(st.integers(-50, 50)),
            timestamp=f"{draw(st.integers(2000, 2040))}-01-01T00:00:00Z",
        )
        for number in sequence_numbers
    ]
    resent = draw(st.lists(st.sampled_from(messages), max_size=3))
    return draw(st.permutations(messages + resent))


# Sharing the fleet between examples is safe, because each one has its own device.
# Examples are few and small because each delivery is slow, and two or three messages
# are enough to break a rule about order.
@settings(max_examples=50, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(sent=deliveries(), data=st.data())
def test_state_depends_only_on_which_messages_were_sent(
    fleet: Fleet, sent: list[dict[str, object]], data: st.DataObject
) -> None:
    device = fleet.new_device()

    for telemetry in sent:
        device.send(telemetry)
        if data.draw(st.booleans(), label="deliver now"):
            fleet.deliver_telemetry()
    fleet.deliver_telemetry()

    distinct = {str(telemetry["message_id"]): telemetry for telemetry in sent}
    newest = max(distinct.values(), key=lambda m: int(str(m["sequence_number"])))
    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": newest["readings"],
        "sequence_number": newest["sequence_number"],
        "timestamp": newest["timestamp"],
        "message_count": len(distinct),
    }
