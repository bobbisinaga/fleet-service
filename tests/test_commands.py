import pytest
from conftest import Device, Fleet
from fastapi.testclient import TestClient
from httpx2 import Response


def send_a_command(
    fleet: Fleet, headers: dict[str, str], device_id: str, name: object
) -> Response:
    """Ask the service to send a command, the way a customer would."""
    return fleet.http.post(
        f"/devices/{device_id}/commands", headers=headers, json={"name": name}
    )


def test_a_customer_sends_a_command_and_sees_it_is_pending(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    answer = send_a_command(fleet, owner, device.id, "restart")

    assert answer.status_code == 201
    body = answer.json()
    assert set(body) == {"command_id", "name", "status"}
    assert body["name"] == "restart"
    assert body["status"] == "pending"
    assert isinstance(body["command_id"], str)
    assert body["command_id"]


def test_the_service_chooses_a_new_id_for_every_command(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    first = send_a_command(fleet, owner, device.id, "restart").json()
    second = send_a_command(fleet, owner, device.id, "restart").json()

    assert first["command_id"] != second["command_id"]


@pytest.mark.parametrize("name", ["x", "x" * 64])
def test_a_command_name_of_1_or_64_characters_is_accepted(
    fleet: Fleet, name: str
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    answer = send_a_command(fleet, owner, device.id, name)

    assert answer.status_code == 201
    assert answer.json()["name"] == name


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("", id="empty"),
        pytest.param("x" * 65, id="too long"),
        pytest.param(None, id="null"),
        pytest.param(4, id="a number"),
        pytest.param(["restart"], id="a list"),
        pytest.param({"restart": 1}, id="an object"),
    ],
)
def test_a_name_that_is_not_text_of_1_to_64_characters_is_refused(
    fleet: Fleet, bad: object
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = send_a_command(fleet, owner, device.id, bad)

    assert refused.status_code == 422


def test_a_body_without_a_name_is_refused(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = fleet.http.post(f"/devices/{device.id}/commands", headers=owner, json={})

    assert refused.status_code == 422


def test_another_customers_device_is_refused_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device = Device(fleet.http, owner)

    not_theirs = send_a_command(fleet, stranger, device.id, "restart")
    missing = send_a_command(fleet, stranger, "no-such-device", "restart")

    assert missing.status_code == 404
    assert not_theirs.status_code == missing.status_code
    assert not_theirs.content == missing.content
    assert not_theirs.headers == missing.headers


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_cannot_send_a_command(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)

    refused = send_a_command(fleet, headers, device.id, "restart")

    assert refused.status_code == 401
    assert refused.headers["WWW-Authenticate"] == "Bearer"


def test_a_device_credential_is_refused_like_an_invalid_api_key(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    unknown_key = {"Authorization": "Bearer not-a-real-key"}

    with_the_credential = fleet.http.post(
        f"/devices/{device.id}/commands", headers=device.auth, json={"name": "restart"}
    )
    unknown = send_a_command(fleet, unknown_key, device.id, "restart")

    assert with_the_credential.status_code == 401
    assert with_the_credential.content == unknown.content
    assert with_the_credential.headers == unknown.headers


def test_an_oversized_device_id_is_refused(fleet: Fleet) -> None:
    refused = send_a_command(fleet, fleet.new_customer(), "x" * 3000, "restart")

    assert refused.status_code == 422


def test_201_only_comes_after_the_command_is_stored(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    # The same app, but one that answers what the database broke instead of raising.
    http = TestClient(fleet.http.app, raise_server_exceptions=False)

    # Of the calls this request makes, the second is the one that stores the command.
    fleet.fail_processing(device.id, times=1, kind="no connection", on_call=2)
    refused = http.post(
        f"/devices/{device.id}/commands", headers=owner, json={"name": "restart"}
    )

    assert refused.status_code >= 500
