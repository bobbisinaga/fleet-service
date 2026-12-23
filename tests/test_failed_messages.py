from typing import get_args

import pytest
from conftest import Device, FaultKind, Fleet
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from test_telemetry import message


def test_only_the_message_that_failed_is_delivered_again(fleet: Fleet) -> None:
    unlucky, first, second = (fleet.new_device() for _ in range(3))
    fleet.fail_processing("unlucky", times=1)

    first.send(message("first", sequence_number=1, temperature=11))
    unlucky.send(message("unlucky", sequence_number=1, temperature=22))
    second.send(message("second", sequence_number=1, temperature=33))
    batch_sizes = fleet.deliver_telemetry()

    assert batch_sizes == [3, 1]
    for device in (first, unlucky, second):
        assert device.state()["message_count"] == 1


def test_a_message_that_fails_5_times_lands_in_the_dead_letter_queue(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()
    fleet.fail_processing("doomed", times=5)

    device.send(message("doomed", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    assert device.state() == {"device_id": device.id, "has_reported": False}
    assert fleet.take_dead_letters() == [
        {
            "device_id": device.id,
            "message": message("doomed", sequence_number=1, temperature=20.5),
        }
    ]


@pytest.mark.parametrize("kind", get_args(FaultKind))
def test_a_message_that_fails_and_later_succeeds_is_counted_once(
    fleet: Fleet, kind: FaultKind
) -> None:
    device = fleet.new_device()
    fleet.fail_processing("unlucky", times=4, kind=kind)

    device.send(message("unlucky", sequence_number=1, temperature=20.5))
    batch_sizes = fleet.deliver_telemetry()

    assert batch_sizes == [1, 1, 1, 1, 1]
    assert device.state()["message_count"] == 1
    assert fleet.take_dead_letters() == []


# How often each message fails, and how.
failures = st.lists(
    st.tuples(st.integers(0, 6), st.sampled_from(get_args(FaultKind))),
    min_size=1,
    max_size=12,
)


# Sharing the fleet between examples is safe: every example has its own devices, sets
# the faults for its own messages and leaves both queues empty.
@settings(max_examples=30, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(failures=failures)
def test_every_accepted_message_is_processed_or_in_the_dead_letter_queue(
    fleet: Fleet, failures: list[tuple[int, FaultKind]]
) -> None:
    owner = fleet.new_customer()
    # One device per message, so that its state shows whether the message was processed.
    devices = {f"message-{n}": Device(fleet.http, owner) for n in range(len(failures))}
    for (message_id, device), (times, kind) in zip(
        devices.items(), failures, strict=True
    ):
        fleet.fail_processing(message_id, times, kind)
        device.send(message(message_id, sequence_number=1, temperature=20.5))

    fleet.deliver_telemetry()

    dead = [letter["message"]["message_id"] for letter in fleet.take_dead_letters()]
    states = {message_id: device.state() for message_id, device in devices.items()}
    processed = {name for name, state in states.items() if state["has_reported"]}
    assert processed | set(dead) == set(devices)
    # Only the messages that failed 5 times are set aside, and each of them once.
    assert sorted(dead) == sorted(
        message_id
        for message_id, (times, _) in zip(devices, failures, strict=True)
        if times >= 5
    )
    assert all(states[name]["message_count"] == 1 for name in processed)


@pytest.mark.parametrize("kind", get_args(FaultKind))
@pytest.mark.parametrize("on_call", [1, 2])
def test_a_late_message_that_fails_is_not_lost(
    fleet: Fleet, kind: FaultKind, on_call: int
) -> None:
    device = fleet.new_device()
    device.send(message("newer", sequence_number=2, temperature=22))
    fleet.deliver_telemetry()

    fleet.fail_processing("late", times=1, kind=kind, on_call=on_call)
    device.send(message("late", sequence_number=1, temperature=11))
    fleet.deliver_telemetry()

    assert device.state()["message_count"] == 2
    assert device.state()["readings"] == {"temperature": 22}


def test_an_operator_has_a_week_to_act_on_an_outage_or_a_dead_letter(
    fleet: Fleet,
) -> None:
    waiting = fleet.retention_days("telemetry")
    # The time a message spent waiting counts towards its time as a dead letter.
    left_as_dead_letter = fleet.retention_days("telemetry-dead-letters") - waiting

    assert waiting >= 7
    assert left_as_dead_letter >= 7
