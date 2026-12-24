"""What `POST /devices/{device_id}/commands/{command_id}/acknowledgement` does."""

from typing import Any

import pytest
from conftest import Device, Fleet
from fastapi.testclient import TestClient
from httpx2 import Response
from test_pending_commands import before_each


def send_a_command(
    fleet: Fleet, headers: dict[str, str], device_id: str, name: object
) -> Response:
    """Ask the service to send a command, the way a customer would."""
    return fleet.http.post(
        f"/devices/{device_id}/commands", headers=headers, json={"name": name}
    )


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


def test_a_device_acknowledges_a_command_and_no_longer_gets_it(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    assert pending(fleet, device) != []
    answered = acknowledge(fleet, device.auth, device.id, command_id)

    assert answered.status_code == 204
    assert answered.content == b""
    assert pending(fleet, device) == []
    assert stored_status(fleet, device, command_id) == "acknowledged"


def test_the_device_s_other_commands_stay_pending(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    other_id = send_a_command(fleet, owner, device.id, "reboot").json()["command_id"]

    assert acknowledge(fleet, device.auth, device.id, command_id).status_code == 204

    assert pending(fleet, device) == [{"command_id": other_id, "name": "reboot"}]
    assert stored_status(fleet, device, other_id) == "pending"


def test_a_pending_command_is_found_behind_acknowledged_ones(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    sent = [
        send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
        for _ in range(3)
    ]
    # The table sorts by ID, so the first two pages have nothing left after the filter.
    *acknowledged, waiting = sorted(sent)
    for command_id in acknowledged:
        acknowledge(fleet, device.auth, device.id, command_id)
    before_each(fleet, "Query", lambda params: params.update(Limit=1))

    assert [command["command_id"] for command in pending(fleet, device)] == [waiting]


def test_acknowledging_again_answers_204_and_changes_nothing(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    assert acknowledge(fleet, device.auth, device.id, command_id).status_code == 204

    again = acknowledge(fleet, device.auth, device.id, command_id)

    assert again.status_code == 204
    assert again.content == b""
    assert stored_status(fleet, device, command_id) == "acknowledged"
    assert pending(fleet, device) == []


def test_a_missing_command_is_refused_and_nothing_is_stored(fleet: Fleet) -> None:
    device = fleet.new_device()
    # As long as an ID can be.
    command_id = "x" * 64

    refused = acknowledge(fleet, device.auth, device.id, command_id)

    assert refused.status_code == 404
    assert refused.json() == {"detail": "Command not found"}
    assert stored_status(fleet, device, command_id) is None


def test_another_device_s_command_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device, other = Device(fleet.http, owner), Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, other.id, "restart").json()["command_id"]

    refused = acknowledge(fleet, device.auth, device.id, command_id)
    missing = acknowledge(fleet, device.auth, device.id, "no-such-command")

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
    device = fleet.new_device()

    refused = acknowledge(fleet, device.auth, device.id, command_id)

    assert refused.status_code == 422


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
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    refused = acknowledge(fleet, headers, device.id, command_id)

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    unknown = acknowledge(
        fleet, {"Authorization": "Bearer also-not-a-real-key"}, device.id, command_id
    )
    assert refused.content == unknown.content
    assert refused.headers == unknown.headers


def test_another_device_s_credential_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device, other = Device(fleet.http, owner), Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    refused = acknowledge(fleet, other.auth, device.id, command_id)

    assert refused.status_code == 401
    assert pending(fleet, device) != []


def test_a_customer_s_api_key_is_refused_like_an_invalid_credential(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]

    refused = acknowledge(fleet, owner, device.id, command_id)
    invalid = acknowledge(
        fleet, {"Authorization": "Bearer not-a-real-key"}, device.id, command_id
    )

    assert refused.status_code == invalid.status_code == 401
    assert refused.content == invalid.content
    assert refused.headers == invalid.headers
    assert pending(fleet, device) != []


def test_204_only_comes_after_the_acknowledgement_is_stored(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    command_id = send_a_command(fleet, owner, device.id, "restart").json()["command_id"]
    # The same app, but one that answers what the database broke instead of raising.
    http = TestClient(fleet.http.app, raise_server_exceptions=False)

    fleet.fail_processing(command_id, times=1, kind="no connection")
    refused = http.post(
        f"/devices/{device.id}/commands/{command_id}/acknowledgement",
        headers=device.auth,
    )

    assert refused.status_code >= 500
    assert stored_status(fleet, device, command_id) == "pending"
    assert pending(fleet, device) != []
