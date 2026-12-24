"""What `GET /devices/{device_id}/commands` gives the device that asks."""

from typing import TYPE_CHECKING, Any, cast

import boto3
import pytest
from conftest import Device, Fleet
from fastapi.testclient import TestClient
from httpx2 import Response

from fleet_service.api import create_app
from fleet_service.setup import COMMANDS_TABLE

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


def send_a_command(
    fleet: Fleet, headers: dict[str, str], device_id: str, name: object
) -> Response:
    """Ask the service to send a command, the way a customer would."""
    return fleet.http.post(
        f"/devices/{device_id}/commands", headers=headers, json={"name": name}
    )


def fetch(fleet: Fleet, headers: dict[str, str], device_id: str) -> Response:
    """Ask for the commands pending for a device, the way the device would."""
    return fleet.http.get(f"/devices/{device_id}/commands", headers=headers)


def pending(fleet: Fleet, device: Device) -> list[dict[str, str]]:
    """Return what a device is given, and refuse anything but the answer."""
    answer = fetch(fleet, device.auth, device.id)
    assert answer.status_code == 200, answer.text
    return answer.json()["commands"]


def test_a_device_gets_the_command_its_customer_sent(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    given = pending(fleet, device)

    assert given == [{"command_id": command_id, "name": "restart"}]


def test_a_device_with_no_pending_commands_gets_an_empty_list(fleet: Fleet) -> None:
    device = fleet.new_device()

    assert pending(fleet, device) == []


def test_the_commands_come_oldest_first(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    sent = [
        send_a_command(fleet, owner, device.id, name).json()["command_id"]
        for name in ("restart", "reboot", "shutdown")
    ]

    assert [command["command_id"] for command in pending(fleet, device)] == sent


def test_fetching_takes_no_command_away(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    send_a_command(fleet, owner, device.id, "restart")

    first = pending(fleet, device)
    again = pending(fleet, device)

    assert first != []
    assert again == first


def test_commands_sent_in_the_same_microsecond_come_in_the_same_order(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    # A second command stored as if it had been sent in the same microsecond.
    database = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )
    stored = database.scan(
        TableName=COMMANDS_TABLE,
        FilterExpression="command_id = :command_id",
        ExpressionAttributeValues={":command_id": {"S": command_id}},
    )["Items"][0]
    database.put_item(
        TableName=COMMANDS_TABLE, Item={**stored, "command_id": {"S": "twin"}}
    )

    first = [command["command_id"] for command in pending(fleet, device)]
    again = [command["command_id"] for command in pending(fleet, device)]

    assert sorted(first) == sorted([command_id, "twin"])
    assert first == again


def test_a_device_never_sees_another_device_s_commands(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    first, other = Device(fleet.http, owner), Device(fleet.http, owner)
    send_a_command(fleet, owner, first.id, "restart")

    assert pending(fleet, other) == []
    assert [command["name"] for command in pending(fleet, first)] == ["restart"]


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_credential_is_refused(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    send_a_command(fleet, owner, device.id, "restart")

    refused = fetch(fleet, headers, device.id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    # The same answer as for a credential that never belonged to a device.
    unknown = fetch(fleet, {"Authorization": "Bearer also-not-a-real-key"}, device.id)
    assert refused.status_code == unknown.status_code
    assert refused.content == unknown.content
    assert refused.headers == unknown.headers


def test_a_customer_s_api_key_is_refused_like_an_invalid_credential(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    send_a_command(fleet, owner, device.id, "restart")

    refused = fetch(fleet, owner, device.id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert pending(fleet, device) != []


def test_a_removed_device_s_credential_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    send_a_command(fleet, owner, device.id, "restart")
    assert fleet.http.delete(f"/devices/{device.id}", headers=owner).status_code == 204

    assert fetch(fleet, device.auth, device.id).status_code == 401


def test_an_oversized_device_id_is_refused(fleet: Fleet) -> None:
    device = fleet.new_device()

    assert fetch(fleet, device.auth, "x" * 3000).status_code == 422


class PageByPage:
    """A database that answers every query with one item, so the pages are many."""

    def __init__(self, dynamodb: "DynamoDBClient") -> None:
        self._dynamodb = dynamodb

    def query(self, **query: Any) -> Any:
        """Answer the query with a single item, as if the page were full."""
        return self._dynamodb.query(Limit=1, **query)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._dynamodb, name)


def test_the_list_is_complete_when_the_table_answers_in_pages(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    sent = [
        send_a_command(fleet, owner, device.id, name).json()["command_id"]
        for name in ("restart", "reboot", "shutdown")
    ]

    database = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )
    queue = boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "sqs", region_name="eu-west-1"
    )
    http = TestClient(
        create_app(cast("DynamoDBClient", PageByPage(database)), queue, "no-such-queue")
    )
    answer = http.get(f"/devices/{device.id}/commands", headers=device.auth)

    assert answer.status_code == 200, answer.text
    assert [command["command_id"] for command in answer.json()["commands"]] == sent
