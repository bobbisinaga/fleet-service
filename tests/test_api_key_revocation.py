"""Revoking a customer's API key, which only an operator can do."""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import boto3
import pytest
from botocore.exceptions import ClientError
from conftest import Device, Fleet
from httpx2 import Response
from test_telemetry import message

from fleet_service.setup import CUSTOMERS_TABLE, revoke_api_key

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


def operators_database() -> "DynamoDBClient":
    """Return the database an operator works with, which the API doesn't expose."""
    return boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name="eu-west-1"
    )


def revoke(fleet: Fleet, api_key: str) -> None:
    """Revoke a key the way an operator does, never through the API."""
    revoke_api_key(operators_database(), api_key)


def key_of(customer: dict[str, str]) -> str:
    """Return the API key a customer's headers carry."""
    return customer["Authorization"].removeprefix("Bearer ")


def test_a_revoked_api_key_is_refused_like_an_unknown_one(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]
    api_key = key_of(owner)

    revoke(fleet, api_key)

    unknown = {"Authorization": "Bearer not-a-real-key"}
    asks: list[Callable[[dict[str, str]], Response]] = [
        lambda headers: fleet.http.post("/devices", headers=headers),
        lambda headers: fleet.http.get("/devices", headers=headers),
        lambda headers: fleet.http.get(f"/devices/{device_id}", headers=headers),
        lambda headers: fleet.http.put(
            f"/devices/{device_id}/name", headers=headers, json={"name": "Front door"}
        ),
        lambda headers: fleet.http.post(
            f"/devices/{device_id}/commands", headers=headers, json={"name": "restart"}
        ),
        lambda headers: fleet.http.delete(f"/devices/{device_id}", headers=headers),
    ]
    for ask in asks:
        refused = ask(owner)
        equally_refused = ask(unknown)
        assert refused.status_code == 401, refused.text
        assert refused.status_code == equally_refused.status_code
        assert refused.content == equally_refused.content
        assert refused.headers == equally_refused.headers
        assert api_key not in refused.text


def test_a_key_is_looked_up_with_a_consistent_read(fleet: Fleet) -> None:
    """Otherwise DynamoDB may still find a revoked key valid. Moto never does."""
    owner = fleet.new_customer()
    consistent: list[object] = []

    def note_the_read(params: dict[str, Any], **_: object) -> None:
        consistent.append(params.get("ConsistentRead"))

    database = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    database.meta.events.register(
        "provide-client-params.dynamodb.GetItem", note_the_read
    )

    assert fleet.http.get("/devices", headers=owner).status_code == 200
    assert consistent == [True]


def test_the_keys_of_other_customers_still_work(fleet: Fleet) -> None:
    revoked, kept = fleet.new_customer(), fleet.new_customer()
    theirs = fleet.http.post("/devices", headers=kept).json()["device_id"]

    revoke(fleet, key_of(revoked))

    listed = fleet.http.get("/devices", headers=kept)
    assert listed.status_code == 200, listed.text
    assert [device["device_id"] for device in listed.json()["devices"]] == [theirs]
    registered = fleet.http.post("/devices", headers=kept)
    assert registered.status_code == 201, registered.text


def test_the_customers_devices_still_send_telemetry(fleet: Fleet) -> None:
    customer = fleet.new_customer()
    device = Device(fleet.http, customer)

    revoke(fleet, key_of(customer))

    device.send(message("a", sequence_number=1, temperature=20.5))
    assert fleet.deliver_telemetry() == [1]


def test_revoking_an_unknown_key_does_nothing_and_raises_no_error(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]

    revoke(fleet, "not-a-real-key")
    revoke(fleet, "not-a-real-key")

    registered = fleet.http.post("/devices", headers=owner)
    assert registered.status_code == 201, registered.text
    state = fleet.http.get(f"/devices/{device_id}", headers=owner)
    assert state.status_code == 200, state.text


def test_revoking_an_already_revoked_key_raises_no_error(fleet: Fleet) -> None:
    api_key = key_of(fleet.new_customer())
    revoke(fleet, api_key)

    revoke(fleet, api_key)

    refused = fleet.http.post(
        "/devices", headers={"Authorization": f"Bearer {api_key}"}
    )
    assert refused.status_code == 401, refused.text


def test_the_key_is_never_logged(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    api_key = key_of(fleet.new_customer())

    with caplog.at_level(logging.DEBUG):
        revoke(fleet, api_key)
        revoke(fleet, "not-a-real-key")

    assert api_key not in caplog.text


def test_a_failed_revocation_is_reported_without_the_key(fleet: Fleet) -> None:
    api_key = key_of(fleet.new_customer())
    operators_database().delete_table(TableName=CUSTOMERS_TABLE)

    with pytest.raises(ClientError) as failure:
        revoke(fleet, api_key)

    assert api_key not in str(failure.getrepr(style="native"))


def test_revoking_is_not_reachable_through_the_api(fleet: Fleet) -> None:
    paths = fleet.http.get("/openapi.json").json()["paths"]

    assert not any("revoke" in path or "api-key" in path for path in paths)
