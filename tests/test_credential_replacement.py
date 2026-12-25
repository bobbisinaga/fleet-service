"""Replacing a device's credential, which the old one then stops working."""

import json
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore.exceptions import ConnectionClosedError
from conftest import Device, Fleet
from httpx2 import Response
from test_telemetry import message

from fleet_service.secret_hash import secret_hash
from fleet_service.setup import DEVICES_TABLE

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


def replace_credential(
    fleet: Fleet, headers: dict[str, str], device_id: str
) -> Response:
    """Ask the service to replace a credential, the way a customer would."""
    return fleet.http.post(f"/devices/{device_id}/credential", headers=headers)


def credential_of(device: Device) -> str:
    """Return the credential a device's own headers carry."""
    return device.auth["Authorization"].removeprefix("Bearer ")


def stored_device(fleet: Fleet, device_id: str) -> dict[str, Any]:
    """Return a device's item as the database holds it, secrets included."""
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    return database.get_item(
        TableName=DEVICES_TABLE,
        Key={"device_id": {"S": device_id}},
        ConsistentRead=True,
    ).get("Item", {})


def nothing_is_left_of_a_device() -> bool:
    """Look in the table itself: the API hides a record with no owner."""
    database = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )
    return database.scan(TableName=DEVICES_TABLE)["Items"] == []


def report(fleet: Fleet, device_id: str, credential: str, message_id: str) -> Response:
    """Send telemetry the way a device with that credential would."""
    return fleet.http.post(
        f"/devices/{device_id}/telemetry",
        headers={"Authorization": f"Bearer {credential}"},
        json=message(message_id, sequence_number=1, temperature=20.5),
    )


def test_replacing_a_credential_answers_with_a_new_one(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    old = credential_of(device)

    answer = replace_credential(fleet, owner, device.id)

    assert answer.status_code == 201, answer.text
    new = answer.json()["credential"]
    assert answer.json() == {"device_id": device.id, "credential": new}
    assert new != old
    # As hard to guess as the first one.
    assert len(new) >= len(old)


def test_the_device_sends_with_the_new_credential_only(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    old = credential_of(device)
    new = replace_credential(fleet, owner, device.id).json()["credential"]

    accepted = report(fleet, device.id, new, "a")
    refused = report(fleet, device.id, old, "b")
    equally_refused = report(fleet, device.id, "not-a-real-credential", "c")

    assert accepted.status_code == 202, accepted.text
    assert fleet.deliver_telemetry() == [1]
    assert refused.status_code == 401
    assert refused.content == equally_refused.content
    assert refused.headers == equally_refused.headers


def test_replacing_it_again_answers_with_another_one(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    first = replace_credential(fleet, owner, device.id).json()["credential"]

    second = replace_credential(fleet, owner, device.id).json()["credential"]

    assert second != first


def test_only_the_new_credential_s_hash_is_stored(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    replaced = replace_credential(fleet, owner, device.id).json()

    stored = stored_device(fleet, device.id)

    assert stored["credential_hash"]["S"] == secret_hash(replaced["credential"])
    assert replaced["credential"] not in json.dumps(stored)


def test_the_new_credential_is_never_shown_again(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    new = replace_credential(fleet, owner, device.id).json()["credential"]

    state = fleet.http.get(f"/devices/{device.id}", headers=owner)
    listed = fleet.http.get("/devices", headers=owner)

    assert new not in state.text
    assert new not in listed.text


def test_replacing_a_credential_leaves_the_device_s_state_alone(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()
    named = fleet.http.put(
        f"/devices/{device.id}/name", headers=owner, json={"name": "Front door"}
    )
    assert named.status_code == 204, named.text

    answer = replace_credential(fleet, owner, device.id)

    assert answer.status_code == 201, answer.text
    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 20.5},
        "sequence_number": 1,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 1,
        "name": "Front door",
    }


def test_telemetry_accepted_before_the_replacement_is_still_processed(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))

    answer = replace_credential(fleet, owner, device.id)

    assert answer.status_code == 201, answer.text
    assert fleet.deliver_telemetry() == [1]
    assert device.state()["message_count"] == 1


def test_telemetry_sent_after_the_replacement_is_processed(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()
    new = replace_credential(fleet, owner, device.id).json()["credential"]
    device.auth = {"Authorization": f"Bearer {new}"}

    device.send(message("b", sequence_number=2, temperature=21))
    assert fleet.deliver_telemetry() == [1]

    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 21},
        "sequence_number": 2,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 2,
    }


def test_a_missing_device_is_refused_and_none_is_created(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    missing = replace_credential(fleet, owner, "no-such-device")

    assert missing.status_code == 404
    assert nothing_is_left_of_a_device()


def test_another_customers_device_looks_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)
    theirs = Device(fleet.http, stranger)

    not_theirs = replace_credential(fleet, stranger, device.id)
    missing = replace_credential(fleet, stranger, "no-such-device")

    assert missing.status_code == 404
    assert not_theirs.status_code == missing.status_code
    assert not_theirs.content == missing.content
    assert not_theirs.headers == missing.headers
    # Nothing changed, so both devices still send with the credentials they had.
    assert report(fleet, device.id, credential_of(device), "a").status_code == 202
    assert report(fleet, theirs.id, credential_of(theirs), "b").status_code == 202


def test_the_replacement_that_lands_while_the_device_is_removed(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    # A second way into the same database, which the service doesn't hold, so that the
    # removal can land between the replacement's read and its write.
    behind_the_service = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )

    def remove_it_during_the_replacement(params: dict[str, Any], **_: object) -> None:
        if b"UpdateExpression" in params["body"]:
            behind_the_service.delete_item(
                TableName=DEVICES_TABLE, Key={"device_id": {"S": device.id}}
            )

    service_database: DynamoDBClient = (
        fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    )
    service_database.meta.events.register(
        "before-call.dynamodb", remove_it_during_the_replacement
    )

    answer = replace_credential(fleet, owner, device.id)

    assert answer.status_code == 404
    assert nothing_is_left_of_a_device()


def test_the_answer_comes_only_after_the_credential_is_stored(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    old = credential_of(device)

    def lose_the_write(params: dict[str, Any], **_: object) -> None:
        if b"UpdateExpression" in params["body"]:
            raise ConnectionClosedError(endpoint_url="dynamodb")

    service_database: DynamoDBClient = (
        fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    )
    service_database.meta.events.register("before-call.dynamodb", lose_the_write)

    with pytest.raises(ConnectionClosedError):
        replace_credential(fleet, owner, device.id)

    assert stored_device(fleet, device.id)["credential_hash"]["S"] == secret_hash(old)
    assert report(fleet, device.id, old, "a").status_code == 202


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Bearer "}, id="empty"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_is_refused(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = replace_credential(fleet, headers, device.id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    # The device keeps the credential it had, which still works.
    assert report(fleet, device.id, credential_of(device), "a").status_code == 202


def test_a_device_credential_is_refused_like_an_invalid_api_key(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = replace_credential(fleet, device.auth, device.id)
    equally_refused = replace_credential(
        fleet, {"Authorization": "Bearer not-a-real-key"}, device.id
    )

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert refused.content == equally_refused.content
    assert refused.headers == equally_refused.headers
    assert report(fleet, device.id, credential_of(device), "a").status_code == 202


def test_an_oversized_device_id_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    refused = replace_credential(fleet, owner, "x" * 3000)

    assert refused.status_code == 422
