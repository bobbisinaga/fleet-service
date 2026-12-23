import pytest
from conftest import Device, Fleet


def listed(fleet: Fleet, headers: dict[str, str]) -> list[str]:
    """Return the device IDs the list shows, in the order it shows them."""
    response = fleet.http.get("/devices", headers=headers)
    assert response.status_code == 200, response.text
    return [device["device_id"] for device in response.json()["devices"]]


def test_a_customer_sees_its_devices_sorted_by_id(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = [
        fleet.http.post("/devices", headers=customer).json()["device_id"]
        for _ in range(3)
    ]

    assert listed(fleet, customer) == sorted(registered)


def test_a_device_that_has_reported_is_listed_like_one_that_has_not(
    fleet: Fleet,
) -> None:
    owner = fleet.new_customer()
    reporting = Device(fleet.http, owner)
    reporting.send(
        {
            "message_id": "a",
            "sequence_number": 1,
            "timestamp": "2026-01-01T12:00:00Z",
            "readings": {"temperature": 20.5},
        }
    )
    fleet.deliver_telemetry()
    silent = Device(fleet.http, owner)

    assert reporting.state()["has_reported"] is True
    assert listed(fleet, owner) == sorted([reporting.id, silent.id])


def test_a_customer_without_devices_gets_an_empty_list(fleet: Fleet) -> None:
    customer = fleet.new_customer()

    assert listed(fleet, customer) == []


def test_another_customers_devices_are_not_listed(fleet: Fleet) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    own = Device(fleet.http, owner)
    theirs = Device(fleet.http, stranger)

    assert listed(fleet, owner) == [own.id]
    assert listed(fleet, stranger) == [theirs.id]


def test_a_device_that_reported_often_is_still_listed_once(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    reporting = Device(fleet.http, owner)
    silent = Device(fleet.http, owner)
    for sequence_number in range(3):
        reporting.send(
            {
                "message_id": f"a-{sequence_number}",
                "sequence_number": sequence_number,
                "timestamp": "2026-01-01T12:00:00Z",
                "readings": {"temperature": 20.5},
            }
        )
    fleet.deliver_telemetry()

    assert listed(fleet, owner) == sorted([reporting.id, silent.id])


def test_the_list_shows_a_device_id_and_nothing_else(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = fleet.http.post("/devices", headers=customer).json()

    response = fleet.http.get("/devices", headers=customer)

    assert response.text == (
        f'{{"devices":[{{"device_id":"{registered["device_id"]}"}}]}}'
    )
    assert registered["credential"] not in response.text


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown"),
        pytest.param({"Authorization": "Bearer "}, id="empty"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_a_missing_or_invalid_api_key_is_refused_as_on_one_device(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    customer = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=customer).json()["device_id"]

    one = fleet.http.get(f"/devices/{device_id}", headers=headers)
    every = fleet.http.get("/devices", headers=headers)

    assert every.status_code == one.status_code == 401
    assert every.headers["WWW-Authenticate"] == one.headers["WWW-Authenticate"]
    assert every.content == one.content


def test_a_device_credential_is_not_an_api_key(fleet: Fleet) -> None:
    device = fleet.http.post("/devices", headers=fleet.new_customer()).json()

    response = fleet.http.get(
        "/devices", headers={"Authorization": f"Bearer {device['credential']}"}
    )

    assert response.status_code == 401


def test_the_list_is_complete_when_the_database_answers_in_pages(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page can end anywhere, so the request keeps asking until it has it all."""
    customer = fleet.new_customer()
    registered = sorted(
        fleet.http.post("/devices", headers=customer).json()["device_id"]
        for _ in range(3)
    )
    # A page in the real DynamoDB ends after 1 MB. This makes one end much sooner.
    monkeypatch.setattr("moto.dynamodb.models.table.RESULT_SIZE_LIMIT", 200)

    assert listed(fleet, customer) == registered
