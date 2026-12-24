"""What `GET /devices/{device_id}/commands` gives the device that asks."""

from collections.abc import Callable
from typing import Any

import pytest
from conftest import Device, Fleet
from httpx2 import Response

from fleet_service.setup import COMMANDS_TABLE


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


def send_eight(fleet: Fleet, owner: dict[str, str], device: Device) -> list[str]:
    """Send commands and return their IDs in order.

    The table sorts by the random ID, so fewer could come back in order by luck.
    """
    return [
        send_a_command(fleet, owner, device.id, f"step-{number}").json()["command_id"]
        for number in range(8)
    ]


def before_each(
    fleet: Fleet, operation: str, change: Callable[[dict[str, Any]], None]
) -> None:
    """See, or change, what the service asks of the database."""

    def handler(params: dict[str, Any], **_: object) -> None:
        change(params)

    database = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    database.meta.events.register(
        f"provide-client-params.dynamodb.{operation}", handler
    )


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

    sent = send_eight(fleet, owner, device)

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

    def stop_the_clock(params: dict[str, Any]) -> None:
        if params["TableName"] == COMMANDS_TABLE:
            params["Item"]["sent_at"] = {"S": "2026-01-01T12:00:00.000000+00:00"}

    before_each(fleet, "PutItem", stop_the_clock)
    sent = send_eight(fleet, owner, device)

    first = [command["command_id"] for command in pending(fleet, device)]
    again = [command["command_id"] for command in pending(fleet, device)]

    assert sorted(first) == sorted(sent)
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
    invalid = fetch(fleet, {"Authorization": "Bearer not-a-real-key"}, device.id)

    assert refused.status_code == invalid.status_code == 401
    assert refused.content == invalid.content
    assert refused.headers == invalid.headers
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


def test_the_list_is_complete_when_the_table_answers_in_pages(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    sent = send_eight(fleet, owner, device)
    before_each(fleet, "Query", lambda params: params.update(Limit=1))

    assert [command["command_id"] for command in pending(fleet, device)] == sent


def test_the_commands_are_read_with_a_consistent_read(fleet: Fleet) -> None:
    """Otherwise DynamoDB may leave out a new command. Moto never does."""
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    send_a_command(fleet, owner, device.id, "restart")
    consistent: list[object] = []
    before_each(
        fleet, "Query", lambda params: consistent.append(params.get("ConsistentRead"))
    )

    assert len(pending(fleet, device)) == 1
    assert consistent == [True]
