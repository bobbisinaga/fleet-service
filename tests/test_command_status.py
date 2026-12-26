"""What `GET /devices/{device_id}/commands/{command_id}` does."""

from typing import Any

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


def test_a_customer_reads_a_command_and_sees_it_is_pending(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    answer = read_command(fleet, owner, device.id, command_id)

    assert answer.status_code == 200
    body = answer.json()
    assert set(body) == {"command_id", "name", "status"}
    assert body["command_id"] == command_id
    assert body["name"] == "restart"
    assert body["status"] == "pending"


def test_an_acknowledged_command_is_read_as_acknowledged(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert acknowledge(fleet, device.auth, device.id, command_id).status_code == 204

    answer = read_command(fleet, owner, device.id, command_id)

    assert answer.status_code == 200
    assert answer.json() == {
        "command_id": command_id,
        "name": "restart",
        "status": "acknowledged",
    }


def test_204_shows_in_the_next_read(fleet: Fleet) -> None:
    """The acknowledgement is stored before it is answered, so the read sees it."""
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert acknowledge(fleet, device.auth, device.id, command_id).status_code == 204

    consistent: list[object] = []

    def note(params: dict[str, Any]) -> None:
        if params["TableName"] == COMMANDS_TABLE:
            consistent.append(params.get("ConsistentRead"))

    before_each(fleet, "GetItem", note)
    answer = read_command(fleet, owner, device.id, command_id)

    assert answer.json()["status"] == "acknowledged"
    assert consistent == [True]


def test_reading_takes_no_command_away(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    assert read_command(fleet, owner, device.id, command_id).status_code == 200
    again = read_command(fleet, owner, device.id, command_id)

    assert again.status_code == 200
    assert again.json()["status"] == "pending"
    assert pending(fleet, device) == [{"command_id": command_id, "name": "restart"}]


def test_a_missing_command_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = read_command(fleet, owner, device.id, "no-such-command")

    assert refused.status_code == 404
    assert refused.json() == {"detail": "Command not found"}


def test_another_device_s_command_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device, other = Device(fleet.http, owner), Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, other.id, "restart").json()["command_id"]

    refused = read_command(fleet, owner, device.id, command_id)
    missing = read_command(fleet, owner, device.id, "no-such-command")

    assert missing.status_code == 404
    assert refused.status_code == missing.status_code
    assert refused.content == missing.content
    assert refused.headers == missing.headers
    # The command still waits for the device it was sent to.
    assert pending(fleet, other) == [{"command_id": command_id, "name": "restart"}]


def test_another_customers_device_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    not_theirs = read_command(fleet, stranger, device.id, command_id)
    missing = read_command(fleet, stranger, "no-such-device", command_id)

    assert missing.status_code == 404
    assert not_theirs.status_code == missing.status_code
    assert not_theirs.content == missing.content
    assert not_theirs.headers == missing.headers
    # The command still waits for the device it was sent to.
    assert pending(fleet, device) != []


def test_a_removed_device_s_command_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert fleet.http.delete(f"/devices/{device.id}", headers=owner).status_code == 204

    removed = read_command(fleet, owner, device.id, command_id)
    missing = read_command(fleet, owner, "no-such-device", command_id)

    assert missing.status_code == 404
    assert removed.status_code == missing.status_code
    assert removed.content == missing.content
    assert removed.headers == missing.headers


@pytest.mark.parametrize(
    "command_id",
    [pytest.param("x" * 65, id="65 characters"), pytest.param("x" * 3000, id="3000")],
)
def test_an_oversized_command_id_is_refused(fleet: Fleet, command_id: str) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = read_command(fleet, owner, device.id, command_id)

    assert refused.status_code == 422


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_cannot_read_a_command(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    refused = read_command(fleet, headers, device.id, command_id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"


def test_a_device_credential_is_refused_like_an_invalid_api_key(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    unknown_key = {"Authorization": "Bearer not-a-real-key"}

    with_the_credential = read_command(fleet, device.auth, device.id, command_id)
    unknown = read_command(fleet, unknown_key, device.id, command_id)

    assert with_the_credential.status_code == 401
    assert with_the_credential.content == unknown.content
    assert with_the_credential.headers == unknown.headers


def test_another_device_s_credential_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device, other = Device(fleet.http, owner), Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    refused = read_command(fleet, other.auth, device.id, command_id)
    unknown = read_command(
        fleet, {"Authorization": "Bearer not-a-real-key"}, device.id, command_id
    )

    assert refused.status_code == 401
    assert refused.content == unknown.content
    assert refused.headers == unknown.headers
