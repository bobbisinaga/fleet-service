"""How many commands may wait for one device at a time."""

from typing import Any

from conftest import Device, Fleet
from httpx2 import Response
from test_pending_commands import before_each

# How many commands the service takes for one device, which the README states.
LIMIT = 100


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


def fill_to_the_limit(fleet: Fleet, owner: dict[str, str], device: Device) -> list[str]:
    """Send the most commands the device may have waiting, and return their IDs."""
    sent = [
        send_a_command(fleet, owner, device.id, f"step-{number}").json()["command_id"]
        for number in range(LIMIT)
    ]
    # The last one is accepted, and the device gets every one of them.
    assert [command["command_id"] for command in pending(fleet, device)] == sent
    return sent


def stored_commands(fleet: Fleet, device: Device) -> dict[str, str]:
    """Return every command stored for the device, by ID, with its status.

    The device's own list leaves acknowledged commands out, so look in the database.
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
    return statuses


def test_the_100th_pending_command_is_still_accepted(fleet: Fleet) -> None:
    """The limit leaves room for one last command, which the device then gets."""
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    fill_to_the_limit(fleet, owner, device)

    assert [command["name"] for command in pending(fleet, device)] == [
        f"step-{number}" for number in range(LIMIT)
    ]


def test_the_101st_command_is_refused_with_a_reason_and_nothing_is_stored(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    sent = fill_to_the_limit(fleet, owner, device)

    refused = send_a_command(fleet, owner, device.id, "one too many")

    assert refused.status_code == 409
    # A reason, so that the customer knows it isn't the command's name that is wrong.
    assert refused.json()["detail"]
    # Nothing is stored for it, so the device gets only what was accepted.
    assert [command["command_id"] for command in pending(fleet, device)] == sent
    assert len(stored_commands(fleet, device)) == LIMIT


def test_an_acknowledged_command_leaves_room_for_another(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    sent = fill_to_the_limit(fleet, owner, device)
    assert send_a_command(fleet, owner, device.id, "one too many").status_code == 409

    taken = sent[0]
    assert acknowledge(fleet, device.auth, device.id, taken).status_code == 204

    accepted = send_a_command(fleet, owner, device.id, "restart")
    assert accepted.status_code == 201
    # The acknowledged one is no longer waiting, so the device gets the new one.
    assert len(pending(fleet, device)) == LIMIT
    assert stored_commands(fleet, device)[taken] == "acknowledged"


def test_each_device_has_its_own_limit(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    first, second = Device(fleet.http, owner), Device(fleet.http, owner)
    fill_to_the_limit(fleet, owner, first)

    too_many = send_a_command(fleet, owner, first.id, "one too many")
    for_the_other = send_a_command(fleet, owner, second.id, "restart")

    assert too_many.status_code == 409
    assert for_the_other.status_code == 201
    assert [command["command_id"] for command in pending(fleet, second)] == [
        for_the_other.json()["command_id"]
    ]


def test_the_count_reaches_the_limit_over_every_page(fleet: Fleet) -> None:
    """The database hands the pending commands over in pages, one item at a time."""
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    fill_to_the_limit(fleet, owner, device)
    before_each(fleet, "Query", lambda params: params.update(Limit=1))

    refused = send_a_command(fleet, owner, device.id, "one too many")

    assert refused.status_code == 409


def test_another_customers_device_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)
    fill_to_the_limit(fleet, owner, device)

    not_theirs = send_a_command(fleet, stranger, device.id, "restart")
    missing = send_a_command(fleet, stranger, "no-such-device", "restart")

    assert missing.status_code == 404
    assert not_theirs.status_code == missing.status_code
    assert not_theirs.content == missing.content
    assert not_theirs.headers == missing.headers
    # Nothing is stored for either, and the limit is left as it was.
    assert len(stored_commands(fleet, device)) == LIMIT


def test_a_command_name_that_is_too_long_is_still_refused_with_422(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    fill_to_the_limit(fleet, owner, device)

    assert send_a_command(fleet, owner, device.id, "x" * 65).status_code == 422
