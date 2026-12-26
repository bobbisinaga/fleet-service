"""Naming a device while registering it, which takes one request."""

from typing import TYPE_CHECKING, Any

import pytest
from conftest import Fleet
from test_telemetry import message

from fleet_service.setup import DEVICES_TABLE

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


def register_a_device(
    fleet: Fleet, headers: dict[str, str], body: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Register a device the way a customer would, and return what it answers."""
    response = (
        fleet.http.post("/devices", headers=headers)
        if body is None
        else fleet.http.post("/devices", headers=headers, json=body)
    )
    assert response.status_code == 201, response.text
    return response.json()


def state_of(fleet: Fleet, headers: dict[str, str], device_id: str) -> dict[str, Any]:
    """Read a device's state, the way its owner would."""
    return fleet.http.get(f"/devices/{device_id}", headers=headers).json()


def test_a_device_registered_with_a_name_has_it_from_the_first_read_on(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()

    registered = register_a_device(fleet, owner, {"name": "Front door"})

    assert state_of(fleet, owner, registered["device_id"]) == {
        "device_id": registered["device_id"],
        "has_reported": False,
        "name": "Front door",
    }


def test_the_answer_still_holds_only_the_id_and_the_credential(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    registered = register_a_device(fleet, owner, {"name": "Front door"})

    assert set(registered) == {"device_id", "credential"}


def test_a_named_device_keeps_its_name_once_it_has_reported(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    registered = register_a_device(fleet, owner, {"name": "Front door"})
    device_id = registered["device_id"]
    auth = {"Authorization": f"Bearer {registered['credential']}"}

    sent = fleet.http.post(
        f"/devices/{device_id}/telemetry",
        headers=auth,
        json=message("a", sequence_number=1, temperature=20.5),
    )
    fleet.deliver_telemetry()

    assert sent.status_code == 202, sent.text
    assert state_of(fleet, owner, device_id) == {
        "device_id": device_id,
        "has_reported": True,
        "readings": {"temperature": 20.5},
        "sequence_number": 1,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 1,
        "name": "Front door",
    }


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(None, id="no body"),
        pytest.param({}, id="an empty object"),
        pytest.param({"asked_for": "a name"}, id="nothing that is a name"),
    ],
)
def test_a_body_without_a_name_registers_a_device_without_one(
    fleet: Fleet, body: dict[str, Any] | None
) -> None:
    owner = fleet.new_customer()

    registered = register_a_device(fleet, owner, body)

    assert "name" not in state_of(fleet, owner, registered["device_id"])


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("", id="empty"),
        pytest.param("x" * 65, id="too long"),
        pytest.param(None, id="null"),
        pytest.param(4, id="a number"),
        pytest.param(["Front door"], id="a list"),
        pytest.param({"Front door": 1}, id="an object"),
    ],
)
def test_a_name_that_is_not_text_of_1_to_64_characters_registers_nothing(
    fleet: Fleet, bad: object
) -> None:
    owner = fleet.new_customer()

    refused = fleet.http.post("/devices", headers=owner, json={"name": bad})

    assert refused.status_code == 422
    assert fleet.http.get("/devices", headers=owner).json() == {"devices": []}


def test_a_name_of_64_characters_is_long_enough(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    registered = register_a_device(fleet, owner, {"name": "x" * 64})

    assert state_of(fleet, owner, registered["device_id"])["name"] == "x" * 64


def test_the_name_can_be_replaced_afterwards(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    registered = register_a_device(fleet, owner, {"name": "Front door"})
    device_id = registered["device_id"]

    renamed = fleet.http.put(
        f"/devices/{device_id}/name", headers=owner, json={"name": "Back gate"}
    )

    assert renamed.status_code == 204
    assert state_of(fleet, owner, device_id)["name"] == "Back gate"


def test_the_device_and_its_name_are_stored_in_one_write(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    writes: list[bytes] = []

    def note_a_write(params: dict[str, Any], **_: object) -> None:
        if b'"devices"' in params["body"]:
            writes.append(params["body"])

    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    database.meta.events.register("before-call.dynamodb", note_a_write)

    registered = register_a_device(fleet, owner, {"name": "Front door"})

    assert len(writes) == 1, writes
    assert b'"name"' in writes[0]
    stored = database.get_item(
        TableName=DEVICES_TABLE,
        Key={"device_id": {"S": registered["device_id"]}},
        ConsistentRead=True,
    ).get("Item", {})
    assert stored.get("name") == {"S": "Front door"}


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
    ],
)
def test_a_missing_or_invalid_api_key_cannot_register_a_named_device(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device_id = register_a_device(fleet, owner)["device_id"]

    refused = fleet.http.post("/devices", headers=headers, json={"name": "Front door"})

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert "name" not in state_of(fleet, owner, device_id)
