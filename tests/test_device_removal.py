from typing import Any

import boto3
import pytest
from conftest import Device, Fleet
from httpx2 import Response
from test_telemetry import message

from fleet_service.setup import DEVICES_TABLE


def remove(fleet: Fleet, headers: dict[str, str], device_id: str) -> Response:
    """Ask the service to remove a device, the way a customer would."""
    return fleet.http.delete(f"/devices/{device_id}", headers=headers)


def listed(fleet: Fleet, headers: dict[str, str]) -> list[str]:
    """Return the device IDs the list shows, in the order it shows them."""
    response = fleet.http.get("/devices", headers=headers)
    assert response.status_code == 200, response.text
    return [device["device_id"] for device in response.json()["devices"]]


def nothing_is_left_of_the_device() -> bool:
    """Look in the table itself: the API hides a leftover that has no owner."""
    database = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )
    return database.scan(TableName=DEVICES_TABLE)["Items"] == []


def test_a_customer_removes_a_device_and_gets_no_body_back(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    answer = remove(fleet, owner, device.id)

    assert answer.status_code == 204
    assert answer.content == b""


def test_a_removed_device_is_gone(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    remove(fleet, owner, device.id)

    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    assert state.status_code == 404
    assert listed(fleet, owner) == []


def test_a_removed_device_s_credential_is_refused_like_an_unknown_device_s(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    remove(fleet, owner, device.id)

    def send_as(device_id: str) -> Response:
        return fleet.http.post(
            f"/devices/{device_id}/telemetry",
            headers=device.auth,
            json=message("a", sequence_number=1, temperature=20.5),
        )

    refused, unknown = send_as(device.id), send_as("no-such-device")

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert refused.status_code == unknown.status_code
    assert refused.content == unknown.content
    assert refused.headers == unknown.headers


def test_telemetry_accepted_before_the_removal_does_not_bring_the_device_back(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    remove(fleet, owner, device.id)

    batch_sizes = fleet.deliver_telemetry()

    assert batch_sizes == [1]
    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    assert state.status_code == 404
    assert listed(fleet, owner) == []
    assert fleet.take_dead_letters() == []
    assert nothing_is_left_of_the_device()


def test_a_late_message_does_not_bring_the_device_back_partly(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("newer", sequence_number=2, temperature=22))
    fleet.deliver_telemetry()
    device.send(message("older", sequence_number=1, temperature=11))
    remove(fleet, owner, device.id)

    batch_sizes = fleet.deliver_telemetry()

    assert batch_sizes == [1]
    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    assert state.status_code == 404
    assert listed(fleet, owner) == []
    assert fleet.take_dead_letters() == []
    assert nothing_is_left_of_the_device()


def test_a_message_counted_before_the_removal_is_not_counted_again_after_it(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    resent = message("a", sequence_number=1, temperature=20.5)
    device.send(resent)
    fleet.deliver_telemetry()
    device.send(resent)  # A copy the device sent again, which is still on the queue.
    remove(fleet, owner, device.id)

    batch_sizes = fleet.deliver_telemetry()

    assert batch_sizes == [1]
    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    assert state.status_code == 404
    assert fleet.take_dead_letters() == []


def test_renaming_a_removed_device_is_refused_and_brings_nothing_back(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    remove(fleet, owner, device.id)
    answer = fleet.http.put(
        f"/devices/{device.id}/name", headers=owner, json={"name": "Front door"}
    )

    assert answer.status_code == 404
    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    assert state.status_code == 404
    assert listed(fleet, owner) == []


def test_another_customers_device_a_missing_one_and_a_removed_one_look_alike(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)

    not_theirs = remove(fleet, stranger, device.id)
    remove(fleet, owner, device.id)
    removed_again = remove(fleet, owner, device.id)
    missing = remove(fleet, stranger, "no-such-device")

    assert missing.status_code == 404
    for response in (not_theirs, removed_again):
        assert response.status_code == missing.status_code
        assert response.content == missing.content
        assert response.headers == missing.headers


def test_a_rename_that_lands_while_the_device_is_removed(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    # A second way into the same database, which the service doesn't hold, so that the
    # removal can land between the naming's read and its write.
    behind_the_service = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )

    def remove_it_during_the_naming(params: dict[str, Any], **_: object) -> None:
        if b"UpdateExpression" in params["body"]:
            behind_the_service.delete_item(
                TableName=DEVICES_TABLE, Key={"device_id": {"S": device.id}}
            )

    # The Fleet keeps its database to itself, so the test has to reach in for it.
    service_database = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    service_database.meta.events.register(
        "before-call.dynamodb", remove_it_during_the_naming
    )

    answer = fleet.http.put(
        f"/devices/{device.id}/name", headers=owner, json={"name": "Front door"}
    )

    assert answer.status_code == 404
    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    assert state.status_code == 404
    assert listed(fleet, owner) == []


def test_another_customers_device_is_not_removed(fleet: Fleet) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)

    not_theirs = remove(fleet, stranger, device.id)

    assert not_theirs.status_code == 404
    assert listed(fleet, owner) == [device.id]
    assert device.state()["has_reported"] is False


def test_the_customer_s_other_devices_are_not_affected(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    kept = Device(fleet.http, owner)
    gone = Device(fleet.http, owner)
    kept.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    remove(fleet, owner, gone.id)

    assert listed(fleet, owner) == [kept.id]
    assert kept.state() == {
        "device_id": kept.id,
        "has_reported": True,
        "readings": {"temperature": 20.5},
        "sequence_number": 1,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 1,
    }


def test_another_customer_s_devices_are_not_affected(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    stranger = fleet.new_customer()
    theirs = Device(fleet.http, stranger)

    remove(fleet, owner, device.id)

    assert listed(fleet, stranger) == [theirs.id]
    assert theirs.state() == {"device_id": theirs.id, "has_reported": False}


def test_a_device_that_has_reported_can_be_removed_too(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    silent, reporting = Device(fleet.http, owner), Device(fleet.http, owner)
    reporting.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    assert remove(fleet, owner, silent.id).status_code == 204
    assert remove(fleet, owner, reporting.id).status_code == 204
    assert listed(fleet, owner) == []


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_cannot_remove_a_device(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = remove(fleet, headers, device.id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert listed(fleet, owner) == [device.id]


def test_a_device_credential_cannot_remove_a_device(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = remove(fleet, device.auth, device.id)

    assert refused.status_code == 401
    assert listed(fleet, owner) == [device.id]


def test_an_oversized_device_id_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    refused = remove(fleet, owner, "x" * 3000)

    assert refused.status_code == 422
