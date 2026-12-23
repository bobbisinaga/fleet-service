import pytest
from conftest import Fleet


def test_a_customer_registers_a_device_and_sees_it_has_never_reported(
    fleet: Fleet,
) -> None:
    customer = fleet.new_customer()

    registered = fleet.http.post("/devices", headers=customer)
    assert registered.status_code == 201
    device_id = registered.json()["device_id"]

    state = fleet.http.get(f"/devices/{device_id}", headers=customer)
    assert state.status_code == 200
    assert state.json() == {"device_id": device_id, "has_reported": False}


def test_a_device_credential_is_shown_only_at_registration(fleet: Fleet) -> None:
    customer = fleet.new_customer()

    first = fleet.http.post("/devices", headers=customer).json()
    second = fleet.http.post("/devices", headers=customer).json()
    assert len(first["credential"]) >= 32
    assert first["credential"] != second["credential"]

    state = fleet.http.get(f"/devices/{first['device_id']}", headers=customer)
    assert first["credential"] not in state.text


def test_another_customers_device_looks_like_one_that_does_not_exist(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]

    not_theirs = fleet.http.get(f"/devices/{device_id}", headers=stranger)
    missing = fleet.http.get("/devices/no-such-device", headers=stranger)

    assert missing.status_code == 404
    assert not_theirs.status_code == missing.status_code
    assert not_theirs.content == missing.content
    assert not_theirs.headers == missing.headers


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
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]

    for response in (
        fleet.http.post("/devices", headers=headers),
        fleet.http.get(f"/devices/{device_id}", headers=headers),
    ):
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_a_device_credential_is_not_an_api_key(fleet: Fleet) -> None:
    device = fleet.http.post("/devices", headers=fleet.new_customer()).json()

    response = fleet.http.get(
        f"/devices/{device['device_id']}",
        headers={"Authorization": f"Bearer {device['credential']}"},
    )

    assert response.status_code == 401


def test_an_oversized_device_id_is_refused(fleet: Fleet) -> None:
    response = fleet.http.get(f"/devices/{'x' * 3000}", headers=fleet.new_customer())

    assert response.status_code == 422
