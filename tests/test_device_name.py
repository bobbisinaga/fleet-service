import pytest
from conftest import Device, Fleet
from httpx2 import Response
from test_telemetry import message


def give_a_name(
    fleet: Fleet, headers: dict[str, str], device_id: str, name: object
) -> Response:
    """Ask the service to name a device, the way a customer would."""
    return fleet.http.put(
        f"/devices/{device_id}/name", headers=headers, json={"name": name}
    )


def test_a_customer_names_a_device_and_gets_no_body_back(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    answer = give_a_name(fleet, owner, device.id, "Front door")

    assert answer.status_code == 204
    assert answer.content == b""


def test_the_name_shows_up_before_the_device_has_reported(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    assert device.state() == {
        "device_id": device.id,
        "has_reported": False,
        "name": "Front door",
    }


def test_the_name_shows_up_once_the_device_has_reported(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()
    give_a_name(fleet, owner, device.id, "Front door")

    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 20.5},
        "sequence_number": 1,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 1,
        "name": "Front door",
    }


def test_a_device_that_was_never_named_leaves_the_name_out(fleet: Fleet) -> None:
    silent = fleet.new_device()
    reporting = fleet.new_device()
    reporting.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    assert "name" not in silent.state()
    assert "name" not in reporting.state()


def test_a_name_replaces_the_one_the_device_had(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    give_a_name(fleet, owner, device.id, "Back gate")

    assert device.state()["name"] == "Back gate"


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
def test_a_name_that_is_not_text_of_1_to_64_characters_is_refused(
    fleet: Fleet, bad: object
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    refused = give_a_name(fleet, owner, device.id, bad)

    assert refused.status_code == 422
    assert device.state()["name"] == "Front door"


def test_a_name_of_64_characters_is_long_enough(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    answer = give_a_name(fleet, owner, device.id, "x" * 64)

    assert answer.status_code == 204
    assert device.state()["name"] == "x" * 64


def test_a_body_without_a_name_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = fleet.http.put(f"/devices/{device.id}/name", headers=owner, json={})

    assert refused.status_code == 422


def test_the_list_still_shows_only_ids(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    listing = fleet.http.get("/devices", headers=owner)

    assert listing.status_code == 200
    assert listing.json() == {"devices": [{"device_id": device.id}]}


def test_another_customers_device_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    not_theirs = give_a_name(fleet, stranger, device.id, "Back gate")
    missing = give_a_name(fleet, stranger, "no-such-device", "Back gate")

    assert missing.status_code == 404
    assert not_theirs.status_code == missing.status_code
    assert not_theirs.content == missing.content
    assert not_theirs.headers == missing.headers
    assert device.state()["name"] == "Front door"


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_cannot_name_a_device(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = give_a_name(fleet, headers, device.id, "Front door")

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"
    assert "name" not in device.state()


def test_a_device_credential_cannot_name_a_device(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = give_a_name(fleet, device.auth, device.id, "Front door")

    assert refused.status_code == 401
    assert "name" not in device.state()


def test_a_name_survives_the_device_s_first_telemetry(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 20.5},
        "sequence_number": 1,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 1,
        "name": "Front door",
    }


def test_naming_leaves_the_readings_and_message_count_alone(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    give_a_name(fleet, owner, device.id, "Front door")
    device.send(message("b", sequence_number=2, temperature=21.5))
    fleet.deliver_telemetry()

    assert device.state() == {
        "device_id": device.id,
        "has_reported": True,
        "readings": {"temperature": 21.5},
        "sequence_number": 2,
        "timestamp": "2026-01-01T12:00:00Z",
        "message_count": 2,
        "name": "Front door",
    }


def test_an_oversized_device_id_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()

    refused = give_a_name(fleet, owner, "x" * 3000, "Front door")

    assert refused.status_code == 422


def test_a_name_survives_a_late_message(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    device.send(message("b", sequence_number=2, temperature=21.5))
    fleet.deliver_telemetry()
    give_a_name(fleet, owner, device.id, "Front door")

    device.send(message("a", sequence_number=1, temperature=20.5))
    fleet.deliver_telemetry()

    state = fleet.http.get(f"/devices/{device.id}", headers=owner).json()
    assert state["name"] == "Front door"
    assert state["message_count"] == 2


def test_a_customer_reads_only_the_name(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    answer = fleet.http.get(f"/devices/{device.id}/name", headers=owner)

    assert answer.json() == {"name": "Front door"}


def test_the_name_of_another_customers_device_is_not_found(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    give_a_name(fleet, owner, device.id, "Front door")

    answer = fleet.http.get(f"/devices/{device.id}/name", headers=fleet.new_customer())

    assert answer.status_code == 404
    assert answer.json() == {"detail": "Device not found"}
