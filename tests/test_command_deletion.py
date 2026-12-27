"""What `DELETE /devices/{device_id}/commands/{command_id}` does."""

from typing import Any

import boto3
import pytest
from conftest import Device, Fleet
from httpx2 import Response
from test_pending_commands import before_each

from fleet_service.setup import COMMANDS_TABLE


def send_a_command(
    fleet: Fleet, headers: dict[str, str], device_id: str, name: object
) -> Response:
    """Ask the service to send a command, the way a customer would."""
    return fleet.http.post(
        f"/devices/{device_id}/commands", headers=headers, json={"name": name}
    )


def take_back(
    fleet: Fleet, headers: dict[str, str], device_id: str, command: str
) -> Response:
    """Ask the service to take a command back, the way the customer would."""
    return fleet.http.delete(
        f"/devices/{device_id}/commands/{command}", headers=headers
    )


def read_command(
    fleet: Fleet, headers: dict[str, str], device_id: str, command: str
) -> Response:
    """Ask for one command's status, the way the customer would."""
    return fleet.http.get(f"/devices/{device_id}/commands/{command}", headers=headers)


def acknowledge(
    fleet: Fleet, headers: dict[str, str], device_id: str, command: str
) -> Response:
    """Tell the service the device has taken the command, as the device would."""
    return fleet.http.post(
        f"/devices/{device_id}/commands/{command}/acknowledgement", headers=headers
    )


def pending(fleet: Fleet, device: Device) -> list[dict[str, str]]:
    """Return what a device is given, and refuse anything but the answer."""
    answer = fleet.http.get(f"/devices/{device.id}/commands", headers=device.auth)
    assert answer.status_code == 200, answer.text
    return answer.json()["commands"]


def stored_status(fleet: Fleet, device: Device, command_id: str) -> str | None:
    """Return the status a command is stored with, which no answer shows yet.

    Let the service list the device's commands without its filter, and look at what
    the database gives it.
    """
    statuses: dict[str, str] = {}

    def drop_the_filter(params: dict[str, Any], **_: object) -> None:
        del params["FilterExpression"], params["ExpressionAttributeNames"]
        params["ExpressionAttributeValues"] = {":device_id": {"S": device.id}}

    def note_the_statuses(parsed: dict[str, Any], **_: object) -> None:
        for item in parsed["Items"]:
            statuses[item["command_id"]["S"]] = item["status"]["S"]

    database = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    events = database.meta.events
    events.register("provide-client-params.dynamodb.Query", drop_the_filter)
    events.register("after-call.dynamodb.Query", note_the_statuses)
    try:
        pending(fleet, device)
    finally:
        events.unregister("provide-client-params.dynamodb.Query", drop_the_filter)
        events.unregister("after-call.dynamodb.Query", note_the_statuses)
    return statuses.get(command_id)


def test_a_customer_takes_a_pending_command_back_and_gets_no_body(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    answer = take_back(fleet, owner, device.id, command_id)

    assert answer.status_code == 204
    assert answer.content == b""


def test_a_taken_back_command_never_reaches_the_device(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    assert take_back(fleet, owner, device.id, command_id).status_code == 204

    assert pending(fleet, device) == []


def test_a_taken_back_command_is_read_like_one_never_sent(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    assert take_back(fleet, owner, device.id, command_id).status_code == 204

    refused = read_command(fleet, owner, device.id, command_id)
    missing = read_command(fleet, owner, device.id, "no-such-command")

    assert refused.status_code == 404
    assert refused.status_code == missing.status_code
    assert refused.content == missing.content
    assert refused.headers == missing.headers
    assert stored_status(fleet, device, command_id) is None


def test_the_device_s_other_commands_stay_as_they_were(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    other_id = send_a_command(fleet, owner, device.id, "reboot").json()["command_id"]

    assert take_back(fleet, owner, device.id, command_id).status_code == 204

    assert pending(fleet, device) == [{"command_id": other_id, "name": "reboot"}]
    assert stored_status(fleet, device, other_id) == "pending"


def test_an_acknowledged_command_cannot_be_taken_back(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert acknowledge(fleet, device.auth, device.id, command_id).status_code == 204

    refused = take_back(fleet, owner, device.id, command_id)

    assert refused.status_code == 409
    assert "acknowledged" in refused.json()["detail"]
    assert stored_status(fleet, device, command_id) == "acknowledged"
    assert read_command(fleet, owner, device.id, command_id).json()["status"] == (
        "acknowledged"
    )


def test_an_acknowledgement_that_lands_during_the_taking_back_keeps_the_command(
    fleet: Fleet,
) -> None:
    """The device may take the command between the check and the deletion."""
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    # A second way into the same database, which the service doesn't hold, so that the
    # acknowledgement can land between the taking back's read and its deletion.
    behind_the_service = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )

    def acknowledge_it_during_the_deletion(params: dict[str, Any], **_: object) -> None:
        assert params["TableName"] == COMMANDS_TABLE
        behind_the_service.update_item(
            TableName=COMMANDS_TABLE,
            Key={
                "device_id": {"S": device.id},
                "command_id": {"S": command_id},
            },
            # "status" is a DynamoDB reserved word, so it goes in by name.
            UpdateExpression="SET #status = :acknowledged",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":acknowledged": {"S": "acknowledged"}},
        )

    # The Fleet keeps its database to itself, so the test has to reach in for it.
    service_database = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    service_database.meta.events.register(
        "provide-client-params.dynamodb.DeleteItem", acknowledge_it_during_the_deletion
    )

    refused = take_back(fleet, owner, device.id, command_id)

    assert refused.status_code == 409
    assert stored_status(fleet, device, command_id) == "acknowledged"
    assert read_command(fleet, owner, device.id, command_id).json()["status"] == (
        "acknowledged"
    )


def test_a_deletion_that_lands_during_the_taking_back_keeps_it_taken_back(
    fleet: Fleet,
) -> None:
    """A command that is gone by the time the deletion lands was never there."""
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    # A second way into the same database, which the service doesn't hold, so that
    # another taking back can land between this one's read and its deletion.
    behind_the_service = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )

    def take_it_back_during_the_deletion(params: dict[str, Any], **_: object) -> None:
        assert params["TableName"] == COMMANDS_TABLE
        behind_the_service.delete_item(
            TableName=COMMANDS_TABLE,
            Key={"device_id": {"S": device.id}, "command_id": {"S": command_id}},
        )

    # The Fleet keeps its database to itself, so the test has to reach in for it.
    service_database = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    service_database.meta.events.register(
        "provide-client-params.dynamodb.DeleteItem", take_it_back_during_the_deletion
    )

    refused = take_back(fleet, owner, device.id, command_id)
    missing = take_back(fleet, owner, device.id, "no-such-command")

    assert refused.status_code == 404
    assert refused.status_code == missing.status_code
    assert refused.content == missing.content
    assert refused.headers == missing.headers
    assert stored_status(fleet, device, command_id) is None


def test_a_device_gets_nothing_for_a_command_taken_back(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert take_back(fleet, owner, device.id, command_id).status_code == 204

    refused = acknowledge(fleet, device.auth, device.id, command_id)

    assert refused.status_code == 404
    assert refused.json() == {"detail": "Command not found"}
    assert stored_status(fleet, device, command_id) is None


def test_another_customers_device_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    not_theirs = take_back(fleet, stranger, device.id, command_id)
    missing = take_back(fleet, stranger, "no-such-device", command_id)

    assert missing.status_code == 404
    assert not_theirs.status_code == missing.status_code
    assert not_theirs.content == missing.content
    assert not_theirs.headers == missing.headers
    # The command still waits for the device it was sent to.
    assert pending(fleet, device) == [{"command_id": command_id, "name": "restart"}]


def test_a_removed_device_s_command_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert fleet.http.delete(f"/devices/{device.id}", headers=owner).status_code == 204

    removed = take_back(fleet, owner, device.id, command_id)
    missing = take_back(fleet, owner, "no-such-device", command_id)

    assert missing.status_code == 404
    assert removed.status_code == missing.status_code
    assert removed.content == missing.content
    assert removed.headers == missing.headers


def test_a_missing_command_is_refused_and_nothing_changes(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    other_id = send_a_command(fleet, owner, device.id, "reboot").json()["command_id"]

    refused = take_back(fleet, owner, device.id, "no-such-command")

    assert refused.status_code == 404
    assert refused.json() == {"detail": "Command not found"}
    assert pending(fleet, device) == [{"command_id": other_id, "name": "reboot"}]


def test_a_command_already_taken_back_is_refused_like_one_that_is_not_there(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert take_back(fleet, owner, device.id, command_id).status_code == 204

    refused = take_back(fleet, owner, device.id, command_id)
    missing = take_back(fleet, owner, device.id, "no-such-command")

    assert refused.status_code == 404
    assert refused.status_code == missing.status_code
    assert refused.content == missing.content
    assert refused.headers == missing.headers


def test_a_command_of_another_device_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device, other = Device(fleet.http, owner), Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, other.id, "restart").json()["command_id"]

    refused = take_back(fleet, owner, device.id, command_id)
    missing = take_back(fleet, owner, device.id, "no-such-command")

    assert missing.status_code == 404
    assert refused.status_code == missing.status_code
    assert refused.content == missing.content
    assert refused.headers == missing.headers
    # The command still waits for the device it was sent to.
    assert pending(fleet, other) == [{"command_id": command_id, "name": "restart"}]


@pytest.mark.parametrize(
    "command_id",
    [pytest.param("x" * 65, id="65 characters"), pytest.param("x" * 3000, id="3000")],
)
def test_an_oversized_command_id_is_refused(fleet: Fleet, command_id: str) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = take_back(fleet, owner, device.id, command_id)

    assert refused.status_code == 422


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_cannot_take_a_command_back(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    refused = take_back(fleet, headers, device.id, command_id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    # The command still waits for the device it was sent to.
    assert pending(fleet, device) == [{"command_id": command_id, "name": "restart"}]


def test_a_device_credential_is_refused_like_an_invalid_api_key(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    unknown_key = {"Authorization": "Bearer not-a-real-key"}

    with_the_credential = take_back(fleet, device.auth, device.id, command_id)
    unknown = take_back(fleet, unknown_key, device.id, command_id)

    assert with_the_credential.status_code == 401
    assert with_the_credential.content == unknown.content
    assert with_the_credential.headers == unknown.headers
    # The command still waits for the device it was sent to.
    assert pending(fleet, device) == [{"command_id": command_id, "name": "restart"}]


def test_the_command_is_read_with_a_consistent_read(fleet: Fleet) -> None:
    """Otherwise the deletion may miss an acknowledgement that was promised."""
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    consistent: list[object] = []

    def note(params: dict[str, Any]) -> None:
        if params["TableName"] == COMMANDS_TABLE:
            consistent.append(params.get("ConsistentRead"))

    before_each(fleet, "GetItem", note)

    assert take_back(fleet, owner, device.id, command_id).status_code == 204
    assert consistent == [True]
