"""Paging through the device list: `limit` and `after`."""

import pytest
from conftest import Device, Fleet

# The largest page the list can be asked for.
BIGGEST_PAGE = 100

TOO_LONG = "a" * 65


def listed(fleet: Fleet, headers: dict[str, str], **params: str) -> list[str]:
    """Return the device IDs one page shows, in the order it shows them."""
    response = fleet.http.get("/devices", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return [device["device_id"] for device in response.json()["devices"]]


def next_after(fleet: Fleet, headers: dict[str, str], **params: str) -> str | None:
    """Return where the list says the next page starts, if it says."""
    response = fleet.http.get("/devices", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json().get("next_after")


def register(fleet: Fleet, customer: dict[str, str], count: int) -> list[str]:
    """Register `count` devices and return their IDs, sorted as the list shows them."""
    return sorted(
        fleet.http.post("/devices", headers=customer).json()["device_id"]
        for _ in range(count)
    )


def test_a_page_holds_at_most_limit_devices(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 3)

    assert listed(fleet, customer, limit="2") == registered[:2]


def test_a_page_says_where_the_next_one_starts(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 3)

    assert next_after(fleet, customer, limit="2") == registered[1]


def test_a_page_that_holds_every_device_left_has_no_next_after(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    register(fleet, customer, 2)

    assert next_after(fleet, customer, limit="2") is None
    assert (
        "next_after"
        not in fleet.http.get("/devices", headers=customer, params={"limit": "2"}).text
    )


def test_a_page_that_holds_every_device_has_no_next_after(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    register(fleet, customer, 2)

    assert next_after(fleet, customer, limit=str(BIGGEST_PAGE)) is None


def test_a_customer_without_devices_gets_an_empty_page_without_a_next_after(
    fleet: Fleet,
) -> None:
    customer = fleet.new_customer()

    assert listed(fleet, customer, limit="10") == []
    assert next_after(fleet, customer, limit="10") is None


def test_a_page_starts_with_the_first_device_after_the_one_asked_about(
    fleet: Fleet,
) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 5)

    assert listed(fleet, customer, after=registered[1], limit="2") == registered[2:4]
    assert next_after(fleet, customer, after=registered[1], limit="2") == registered[3]


def test_a_page_that_reaches_the_end_has_no_next_after(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 4)

    assert listed(fleet, customer, after=registered[1], limit="2") == registered[2:4]
    assert next_after(fleet, customer, after=registered[1], limit="2") is None


def test_the_device_asked_about_is_not_on_the_page(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 3)

    assert listed(fleet, customer, after=registered[0]) == registered[1:]


def test_with_after_and_no_limit_the_page_holds_everything_that_follows(
    fleet: Fleet,
) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, BIGGEST_PAGE + 5)

    assert listed(fleet, customer) == registered
    assert listed(fleet, customer, after=registered[0]) == registered[1:]
    assert next_after(fleet, customer, after=registered[0]) is None


def test_an_after_that_is_not_ones_of_the_customers_reveals_nothing(
    fleet: Fleet,
) -> None:
    """A device ID is a place in the order, not a device to look up."""
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    theirs = Device(fleet.http, stranger)
    own = register(fleet, owner, 3)

    for after in (theirs.id, "0" * 36, "f" * 36):
        response = fleet.http.get("/devices", headers=owner, params={"after": after})
        assert response.status_code == 200, response.text
        shown = [device["device_id"] for device in response.json()["devices"]]
        assert shown == [device_id for device_id in own if device_id > after]
        assert theirs.id not in shown


def test_following_next_after_visits_every_device_exactly_once_in_order(
    fleet: Fleet,
) -> None:
    owner, stranger = fleet.new_customer(), fleet.new_customer()
    register(fleet, stranger, 2)
    registered = register(fleet, owner, BIGGEST_PAGE + 3)

    seen: list[str] = []
    after = None
    while True:
        params = {"limit": "10"} if after is None else {"limit": "10", "after": after}
        response = fleet.http.get("/devices", headers=owner, params=params)
        assert response.status_code == 200, response.text
        page = response.json()
        seen.extend(device["device_id"] for device in page["devices"])
        after = page.get("next_after")
        if after is None:
            break
        assert after in registered
        assert len(seen) <= len(registered)

    assert seen == registered


def test_the_biggest_page_is_accepted(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 3)

    assert listed(fleet, customer, limit=str(BIGGEST_PAGE)) == registered


@pytest.mark.parametrize("limit", ["0", "-1", "101", "1000", "two", "1.5", ""])
def test_a_limit_outside_1_to_100_is_refused(fleet: Fleet, limit: str) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 2)

    response = fleet.http.get("/devices", headers=customer, params={"limit": limit})

    assert response.status_code == 422, response.text
    # A refused page is not a page: without the parameters the list is whole.
    assert listed(fleet, customer) == registered


def test_an_after_longer_than_a_device_id_is_refused(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    register(fleet, customer, 1)

    response = fleet.http.get("/devices", headers=customer, params={"after": TOO_LONG})

    assert response.status_code == 422, response.text


def test_an_after_as_long_as_a_device_id_is_accepted(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    registered = register(fleet, customer, 2)

    # An ID this long is accepted, and sorts as a shorter one would.
    assert listed(fleet, customer, after="0" * 64) == registered
    assert next_after(fleet, customer, after="0" * 64) is None
    assert listed(fleet, customer, after="f" * 64) == []


def test_the_refusals_look_like_the_ones_for_a_malformed_message(fleet: Fleet) -> None:
    customer = fleet.new_customer()

    response = fleet.http.get("/devices", headers=customer, params={"limit": "0"})

    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["query", "limit"]
