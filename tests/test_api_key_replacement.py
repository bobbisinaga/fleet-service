"""Replacing a customer's API key, which only an operator can do."""

import logging
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError, ConnectionClosedError
from conftest import Device, Fleet
from test_api_key_revocation import key_of, operators_database
from test_telemetry import message

from fleet_service.secret_hash import secret_hash
from fleet_service.setup import (
    CUSTOMERS_TABLE,
    DEVICES_TABLE,
    replace_api_key,
    revoke_api_key,
)

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


def replace(fleet: Fleet, api_key: str) -> str:
    """Replace a key the way an operator does, never through the API."""
    return replace_api_key(operators_database(), api_key)


def replace_with(fleet: Fleet, api_key: str) -> str:
    """Replace a key through the client the service itself uses, faults included."""
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    return replace_api_key(  # pyright: ignore[reportArgumentType]
        database, api_key
    )


def stored_customers(fleet: Fleet) -> list[dict[str, Any]]:
    """Return every customer's record as the database holds it, hashes included."""
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    return database.scan(TableName=CUSTOMERS_TABLE, ConsistentRead=True)["Items"]


def stored_devices(fleet: Fleet) -> list[dict[str, Any]]:
    """Return every device's record as the database holds it, hashes included."""
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    return database.scan(TableName=DEVICES_TABLE, ConsistentRead=True)["Items"]


def test_the_new_key_reaches_the_same_devices(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]
    old = key_of(owner)

    new = replace(fleet, old)

    listed = fleet.http.get("/devices", headers={"Authorization": f"Bearer {new}"})
    assert listed.status_code == 200, listed.text
    assert [device["device_id"] for device in listed.json()["devices"]] == [device_id]
    named = fleet.http.put(
        f"/devices/{device_id}/name",
        headers={"Authorization": f"Bearer {new}"},
        json={"name": "Front door"},
    )
    assert named.status_code == 204, named.text
    state = fleet.http.get(
        f"/devices/{device_id}", headers={"Authorization": f"Bearer {new}"}
    )
    assert state.json()["name"] == "Front door"


def test_the_old_key_is_refused_like_an_unknown_one(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]
    old = key_of(owner)
    new = replace(fleet, old)
    assert new != old

    unknown = {"Authorization": "Bearer not-a-real-key"}
    asks: list[Any] = [
        fleet.http.get("/devices", headers={"Authorization": f"Bearer {old}"}),
        fleet.http.post("/devices", headers={"Authorization": f"Bearer {old}"}),
        fleet.http.get(
            f"/devices/{device_id}", headers={"Authorization": f"Bearer {old}"}
        ),
        fleet.http.get("/devices", headers=unknown),
    ]
    for refused in asks[:3]:
        assert refused.status_code == 401, refused.text
        assert refused.status_code == asks[3].status_code
        assert refused.content == asks[3].content
        assert refused.headers == asks[3].headers
    # The new key still works, so the refusal is about the old key alone.
    registered = fleet.http.post("/devices", headers={"Authorization": f"Bearer {new}"})
    assert registered.status_code == 201, registered.text


def test_a_revoked_key_can_be_replaced_and_stays_revoked(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]
    old = key_of(owner)
    revoke_api_key(operators_database(), old)

    new = replace(fleet, old)

    listed = fleet.http.get("/devices", headers={"Authorization": f"Bearer {new}"})
    assert listed.status_code == 200, listed.text
    assert [device["device_id"] for device in listed.json()["devices"]] == [device_id]
    refused = fleet.http.post("/devices", headers={"Authorization": f"Bearer {old}"})
    equally_refused = fleet.http.post(
        "/devices", headers={"Authorization": "Bearer not-a-real-key"}
    )
    assert refused.status_code == 401, refused.text
    assert refused.status_code == equally_refused.status_code
    assert refused.content == equally_refused.content
    assert refused.headers == equally_refused.headers
    stored = {item["api_key_hash"]["S"]: item for item in stored_customers(fleet)}
    assert stored[secret_hash(old)]["revoked"]["BOOL"] is True
    assert "revoked" not in stored[secret_hash(new)]


def test_replacing_it_again_answers_with_another_key(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    first = replace(fleet, key_of(owner))

    second = replace(fleet, first)

    assert second != first
    listed = fleet.http.get("/devices", headers={"Authorization": f"Bearer {second}"})
    assert listed.status_code == 200, listed.text
    refused = fleet.http.get("/devices", headers={"Authorization": f"Bearer {first}"})
    assert refused.status_code == 401, refused.text


def test_the_new_key_is_as_hard_to_guess_as_the_first_one(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    first = key_of(owner)

    second = replace(fleet, first)
    third = replace(fleet, second)

    assert len(second) >= len(first)
    assert len(third) >= len(first)
    assert len({first, second, third}) == 3


def test_only_the_new_key_s_hash_is_stored(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    old = key_of(owner)
    new = replace(fleet, old)

    stored = stored_customers(fleet)
    hashes = {item["api_key_hash"]["S"]: item for item in stored}

    assert set(hashes) == {secret_hash(old), secret_hash(new)}
    # Both keys belong to the same customer, so their records share an ID.
    customer_ids = {item["customer_id"]["S"] for item in stored}
    assert customer_ids == {hashes[secret_hash(old)]["customer_id"]["S"]}
    assert hashes[secret_hash(old)].get("revoked", {}).get("BOOL") is True
    assert "revoked" not in hashes[secret_hash(new)]
    assert new not in repr(stored)


def test_the_devices_keep_their_credentials(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    device = Device(fleet.http, owner)
    hash_before = stored_devices(fleet)[0]["credential_hash"]["S"]

    new = replace(fleet, key_of(owner))

    assert stored_devices(fleet)[0]["credential_hash"]["S"] == hash_before
    device.send(message("a", sequence_number=1, temperature=20.5))
    assert fleet.deliver_telemetry() == [1]
    state = fleet.http.get(
        f"/devices/{device.id}", headers={"Authorization": f"Bearer {new}"}
    )
    assert state.status_code == 200, state.text
    assert state.json()["has_reported"] is True


def test_an_unknown_key_raises_and_stores_nothing(fleet: Fleet) -> None:
    owner = fleet.new_customer()
    before = stored_customers(fleet)

    with pytest.raises(ValueError) as failure:
        replace(fleet, "not-a-real-key")

    # The key itself is a secret, so the reason never carries it.
    assert "not-a-real-key" not in str(failure.value)
    assert stored_customers(fleet) == before
    assert fleet.http.get("/devices", headers=owner).status_code == 200


def test_the_key_is_never_logged(
    fleet: Fleet, caplog: pytest.LogCaptureFixture
) -> None:
    old = key_of(fleet.new_customer())

    with caplog.at_level(logging.DEBUG):
        new = replace(fleet, old)
        with pytest.raises(ValueError):
            replace(fleet, "not-a-real-key")

    assert old not in caplog.text
    assert new not in caplog.text


def test_both_writes_are_one_transaction(fleet: Fleet) -> None:
    """The new key and the revoked old one go together, or neither does."""
    old = key_of(fleet.new_customer())
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]
    transactions: list[dict[str, Any]] = []

    def note_the_transaction(params: dict[str, Any], **_: object) -> None:
        transactions.append(params)

    database.meta.events.register(
        "provide-client-params.dynamodb.TransactWriteItems", note_the_transaction
    )

    new = replace_with(fleet, old)

    assert len(transactions) == 1
    written = repr(transactions[0])
    assert secret_hash(new) in written
    assert secret_hash(old) in written


def test_a_failed_replacement_leaves_the_old_key_as_it_was(fleet: Fleet) -> None:
    """The database never takes the transaction, so it never stores either write."""
    owner = fleet.new_customer()
    device_id = fleet.http.post("/devices", headers=owner).json()["device_id"]
    old = key_of(owner)
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]

    def lose_the_request(params: dict[str, Any], **_: object) -> None:
        raise ConnectionClosedError(endpoint_url="dynamodb")

    database.meta.events.register(
        "before-call.dynamodb.TransactWriteItems", lose_the_request
    )

    with pytest.raises(ConnectionClosedError):
        replace_with(fleet, old)

    listed = fleet.http.get("/devices", headers=owner)
    assert listed.status_code == 200, listed.text
    assert [device["device_id"] for device in listed.json()["devices"]] == [device_id]
    assert len(stored_customers(fleet)) == 1


def test_a_failed_replacement_leaves_a_revoked_key_revoked(fleet: Fleet) -> None:
    old = key_of(fleet.new_customer())
    revoke_api_key(operators_database(), old)
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]

    def refuse_the_transaction(params: dict[str, Any], **_: object) -> None:
        raise database.exceptions.TransactionCanceledException(
            {
                "CancellationReasons": [
                    {"Code": "None"},
                    {"Code": "ConditionalCheckFailed"},
                ]
            },
            "TransactWriteItems",
        )

    database.meta.events.register(
        "before-call.dynamodb.TransactWriteItems", refuse_the_transaction
    )

    with pytest.raises(database.exceptions.TransactionCanceledException):
        replace_with(fleet, old)

    assert stored_customers(fleet)[0]["revoked"]["BOOL"] is True
    assert len(stored_customers(fleet)) == 1
    refused = fleet.http.post("/devices", headers={"Authorization": f"Bearer {old}"})
    assert refused.status_code == 401, refused.text


def test_a_failure_between_the_read_and_the_write_stores_nothing(fleet: Fleet) -> None:
    """The record of the old key is gone by the time the writes land."""
    owner = fleet.new_customer()
    old = key_of(owner)
    database: DynamoDBClient = fleet._dynamodb  # pyright: ignore[reportPrivateUsage]

    def remove_the_old_key(params: dict[str, Any], **_: object) -> None:
        operators_database().delete_item(
            TableName=CUSTOMERS_TABLE,
            Key={"api_key_hash": {"S": secret_hash(old)}},
        )

    database.meta.events.register(
        "provide-client-params.dynamodb.TransactWriteItems", remove_the_old_key
    )

    with pytest.raises(ClientError):
        replace_with(fleet, old)

    # Nothing was stored, so there is no customer with a new key, and the key
    # that was there is still gone rather than half replaced.
    assert stored_customers(fleet) == []
    for api_key in (old, "not-a-real-key"):
        refused = fleet.http.post(
            "/devices", headers={"Authorization": f"Bearer {api_key}"}
        )
        assert refused.status_code == 401, refused.text


def test_replacing_is_not_reachable_through_the_api(fleet: Fleet) -> None:
    paths = fleet.http.get("/openapi.json").json()["paths"]

    assert not any("api-key" in path or "replace" in path for path in paths)
