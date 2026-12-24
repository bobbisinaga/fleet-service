"""Sending several messages that a device has stored, in one request."""

import pytest
from botocore.exceptions import ClientError
from conftest import Device, Fleet
from httpx2 import Response
from test_telemetry import message

VALID = message("a", sequence_number=1, temperature=20.5)


def send(fleet: Fleet, device: Device, body: object) -> Response:
    """Ask for a batch to be queued, the way a device would."""
    return fleet.http.post(
        f"/devices/{device.id}/telemetry/batch", headers=device.auth, json=body
    )


def messages(count: int, prefix: str = "message") -> list[dict[str, object]]:
    """Return `count` distinct messages from one device."""
    return [
        message(f"{prefix}-{number}", sequence_number=number, temperature=20.5 + number)
        for number in range(count)
    ]


def test_a_batch_is_queued_and_processed(fleet: Fleet) -> None:
    device = fleet.new_device()

    response = send(fleet, device, {"messages": messages(3)})

    assert response.status_code == 202
    fleet.deliver_telemetry()
    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 22.5},
        "sequence_number": 2,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 3,
    }


def test_a_batch_holds_one_to_ten_messages(fleet: Fleet) -> None:
    device = fleet.new_device()

    assert send(fleet, device, {"messages": messages(1, "first")}).status_code == 202
    assert send(fleet, device, {"messages": messages(10, "second")}).status_code == 202

    fleet.deliver_telemetry()
    assert device.state()["message_count"] == 11


@pytest.mark.parametrize("count", [0, 11])
def test_a_batch_out_of_range_is_refused_and_nothing_is_queued(
    fleet: Fleet, count: int
) -> None:
    device = fleet.new_device()

    response = send(fleet, device, {"messages": messages(count)})

    assert response.status_code == 422
    [reason, *_] = response.json()["detail"]
    assert reason["loc"] == ["body", "messages"]
    assert reason["msg"]
    assert fleet.deliver_telemetry() == []


def test_an_invalid_message_refuses_the_whole_batch_and_nothing_is_queued(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()
    batch = [
        message("first", sequence_number=1, temperature=11),
        {**VALID, "sequence_number": -1},
        message("third", sequence_number=3, temperature=33),
    ]

    response = send(fleet, device, {"messages": batch})

    assert response.status_code == 422
    [reason, *_] = response.json()["detail"]
    assert reason["loc"] == ["body", "messages", 1, "sequence_number"]
    assert reason["msg"]
    assert fleet.deliver_telemetry() == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"messages": None},
        {"messages": {"first": VALID}},
        {"messages": [VALID, "not a message"]},
        {"messages": [VALID, {"message_id": "x" * 129}]},
    ],
)
def test_a_body_that_is_not_a_list_of_messages_is_refused(
    fleet: Fleet, body: object
) -> None:
    device = fleet.new_device()

    response = send(fleet, device, body)

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"][:2] == ["body", "messages"]
    assert fleet.deliver_telemetry() == []


def test_duplicates_and_late_messages_in_a_batch_count_once(fleet: Fleet) -> None:
    device = fleet.new_device()
    resent = message("a", sequence_number=1, temperature=20.5)
    batch = [
        resent,
        message("older", sequence_number=1, temperature=11),
        message("newer", sequence_number=2, temperature=22),
        resent,
    ]

    assert send(fleet, device, {"messages": batch}).status_code == 202
    fleet.deliver_telemetry()

    state = device.state()
    assert state["message_count"] == 3
    assert state["readings"] == {"temperature": 22}


def test_a_batch_gives_the_same_result_as_sending_the_messages_one_by_one(
    fleet: Fleet,
) -> None:
    first, second = fleet.new_device(), fleet.new_device()
    batch = [
        message("newer", sequence_number=2, temperature=22),
        message("older", sequence_number=1, temperature=11),
        message("newer", sequence_number=2, temperature=22),
    ]

    for single in batch:
        first.send(single)
    assert send(fleet, second, {"messages": batch}).status_code == 202
    fleet.deliver_telemetry()

    assert second.state() == first.state() | {"device_id": second.id}


def test_sending_a_batch_again_counts_each_message_once(fleet: Fleet) -> None:
    device = fleet.new_device()
    batch = {"messages": [message("a", 1, temperature=20.5), message("b", 2, 21)]}

    assert send(fleet, device, batch).status_code == 202
    fleet.deliver_telemetry()
    # After an unclear answer the device sends the whole batch again.
    assert send(fleet, device, batch).status_code == 202
    fleet.deliver_telemetry()

    assert device.state()["message_count"] == 2


def test_a_message_in_a_batch_that_fails_does_not_hold_up_the_others(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()
    fleet.fail_processing("doomed", times=5)

    response = send(
        fleet,
        device,
        {"messages": [message("doomed", 1, 20.5), message("fine", 2, 22)]},
    )
    assert response.status_code == 202
    fleet.deliver_telemetry()

    assert device.state()["message_count"] == 1
    assert device.state()["readings"] == {"temperature": 22}
    assert fleet.take_dead_letters() == [
        {"device_id": device.id, "message": message("doomed", 1, 20.5)}
    ]


def test_a_batch_the_queue_did_not_take_is_refused_like_a_single_message(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()
    fleet.lose_the_queue()
    single = device.try_to_send(VALID)

    response = send(fleet, device, {"messages": [VALID, message("b", 2, 21)]})

    assert response.status_code == 503
    assert response.json() == single.json()


def test_a_batch_the_queue_took_only_partly_is_not_accepted(fleet: Fleet) -> None:
    device = fleet.new_device()
    batch = {"messages": messages(3)}
    sent: list[object] = []

    def lose_the_second(**_: object) -> None:
        sent.append(None)
        if len(sent) == 2:
            raise ClientError({"Error": {"Code": "ServiceUnavailable"}}, "SendMessage")

    # The Fleet can only lose the whole queue, so the test has to reach in for it.
    queue = fleet._sqs  # pyright: ignore[reportPrivateUsage]
    queue.meta.events.register("provide-client-params.sqs.SendMessage", lose_the_second)

    assert send(fleet, device, batch).status_code == 503
    fleet.deliver_telemetry()
    assert send(fleet, device, batch).status_code == 202
    fleet.deliver_telemetry()

    assert device.state()["message_count"] == 3


def test_a_batch_is_refused_like_a_single_message_without_the_credential(
    fleet: Fleet,
) -> None:
    device = fleet.new_device()
    single = fleet.http.post(f"/devices/{device.id}/telemetry", headers={}, json=VALID)

    batched = fleet.http.post(
        f"/devices/{device.id}/telemetry/batch", headers={}, json={"messages": [VALID]}
    )

    assert batched.status_code == single.status_code == 401
    assert batched.headers["WWW-Authenticate"] == "Bearer"
    assert batched.content == single.content


def test_a_batch_needs_the_devices_own_credential(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]

    response = fleet.http.post(
        f"/devices/{device_id}/telemetry/batch",
        headers=owner,
        json={"messages": [VALID]},
    )

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_the_largest_batch_can_be_processed(fleet: Fleet) -> None:
    device = fleet.new_device()
    # Emoji take the most bytes, and DynamoDB's limits are in bytes.
    readings = {
        f"{number:03}".ljust(64, "🍡"): -1.7976931348623157e308 for number in range(100)
    }
    batch = [
        {
            **VALID,
            "message_id": f"{number:03}" + "\U0001f361" * 125,
            "sequence_number": number + 1,
            "readings": readings,
        }
        for number in range(10)
    ]

    response = send(fleet, device, {"messages": batch})

    assert response.status_code == 202
    fleet.deliver_telemetry()
    assert device.state()["readings"] == readings
    assert device.state()["sequence_number"] == 10
    assert device.state()["message_count"] == 10
