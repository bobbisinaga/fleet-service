"""Taking a device's name away, which leaves it as it was before it had one."""

from typing import TYPE_CHECKING, Any

import boto3
import pytest
from conftest import Device, Fleet
from httpx2 import Response
from test_telemetry import message

from fleet_service.setup import DEVICES_TABLE

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


def take_the_name_away(
    fleet: Fleet, headers: dict[str, str], device_id: str
) -> Response:
    """Ask the service to take a device's name away, the way a customer would."""
    return fleet.http.delete(f"/devices/{device_id}/name", headers=headers)


def give_a_name(
    fleet: Fleet, headers: dict[str, str], device_id: str, name: object
) -> Response:
    """Ask the service to name a device, the way a customer would."""
    return fleet.http.put(
        f"/devices/{device_id}/name", headers=headers, json={"name": name}
    )


def what_the_state_says(state: dict[str, object]) -> dict[str, object]:
    """Return a device's state without its ID, which only says which device it is."""
    return {key: value for key, value in state.items() if key != "device_id"}


def listed(fleet: Fleet, headers: dict[str, str]) -> list[str]:
    """Return the device IDs the list shows, in the order it shows them."""
    response = fleet.http.get("/devices", headers=headers)
    assert response.status_code == 200, response.text
    return [device["device_id"] for device in response.json()["devices"]]


def stored_device(fleet: Fleet, device_id: str) -> dict[str, Any]:
    """Return a device's item as the database holds it, secrets included."""
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    return database.get_item(
        TableName=DEVICES_TABLE,
        Key={"device_id": {"S": device_id}},
        ConsistentRead=True,
    ).get("Item", {})


def test_a_customer_takes_a_device_s_name_away_and_gets_no_body_back(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    answer = take_the_name_away(fleet, owner, device.id)

    assert answer.status_code == 204
    assert answer.content == b""


def test_the_device_is_left_as_it_was_before_it_had_a_name(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")
    never_named = Device(fleet.http, owner)

    take_the_name_away(fleet, owner, device.id)

    assert "name" not in device.state()
    assert what_the_state_says(device.state()) == what_the_state_says(
        never_named.state()
    )


def test_the_name_is_taken_away_from_a_reporting_device_too(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()
    give_a_name(fleet, owner, device.id, "Front door")
    unnamed = Device(fleet.http, owner)
    unnamed.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    take_the_name_away(fleet, owner, device.id)

    assert "name" not in device.state()
    assert what_the_state_says(device.state()) == what_the_state_says(unnamed.state())


def test_a_device_without_a_name_also_loses_nothing(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    answer = take_the_name_away(fleet, owner, device.id)

    assert answer.status_code == 204
    assert answer.content == b""
    assert device.state() == {"device_id": device.id, "has_reported": False}


def test_the_readings_and_message_count_are_left_alone(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()
    give_a_name(fleet, owner, device.id, "Front door")

    take_the_name_away(fleet, owner, device.id)
    device.send(message("b", sequence_number=2, temperature=21.5))
    fleet.deliver_telemetry()

    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 21.5},
        "sequence_number": 2,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 2,
    }


def test_the_device_keeps_its_credential_and_its_name_can_be_given_back(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    take_the_name_away(fleet, owner, device.id)

    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()
    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 20.5},
        "sequence_number": 1,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 1,
    }
    give_a_name(fleet, owner, device.id, "Back gate")
    assert device.state()["name"] == "Back gate"


def test_the_credential_the_device_holds_still_authenticates_it(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    take_the_name_away(fleet, owner, device.id)

    assert stored_device(fleet, device.id).get("credential_hash", {}).get("S")
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()
    assert device.state()["message_count"] == 1


def test_another_customers_device_a_missing_one_and_a_removed_one_look_alike(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    not_theirs = take_the_name_away(fleet, stranger, device.id)
    missing = take_the_name_away(fleet, stranger, "no-such-device")
    assert device.state()["name"] == "Front door"
    fleet.http.delete(f"/devices/{device.id}", headers=owner)
    removed = take_the_name_away(fleet, owner, device.id)

    assert missing.status_code == 404
    for response in (not_theirs, removed):
        assert response.status_code == missing.status_code
        assert response.content == missing.content
        assert response.headers == missing.headers


def test_taking_a_name_away_creates_nothing_for_a_missing_device(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    answer = take_the_name_away(fleet, owner, "no-such-device")

    assert answer.status_code == 404
    assert listed(fleet, owner) == []


def test_a_take_away_that_lands_while_the_device_is_removed(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")
    # A second way into the same database, which the service doesn't hold, so that the
    # removal can land while the take-away is writing.
    behind_the_service = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )

    def remove_it_during_the_take_away(params: dict[str, Any], **_: object) -> None:
        if b"UpdateExpression" in params["body"]:
            behind_the_service.delete_item(
                TableName=DEVICES_TABLE, Key={"device_id": {"S": device.id}}
            )

    # The Fleet keeps its database to itself, so the test has to reach in for it.
    service_database = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    service_database.meta.events.register(
        "before-call.dynamodb", remove_it_during_the_take_away
    )

    answer = take_the_name_away(fleet, owner, device.id)

    assert answer.status_code == 404
    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    assert state.status_code == 404
    assert listed(fleet, owner) == []


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_cannot_take_a_name_away(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    refused = take_the_name_away(fleet, headers, device.id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert device.state()["name"] == "Front door"


def test_a_device_credential_cannot_take_a_name_away(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    refused = take_the_name_away(fleet, device.auth, device.id)
    invalid_key = take_the_name_away(
        fleet, {"Authorization": "Bearer not-a-real-key"}, device.id
    )

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert refused.status_code == invalid_key.status_code
    assert refused.content == invalid_key.content
    assert refused.headers == invalid_key.headers
    assert device.state()["name"] == "Front door"


def test_an_oversized_device_id_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    refused = take_the_name_away(fleet, owner, "x" * 3000)

    assert refused.status_code == 422
