"""What a device last reported: how it is stored, updated and read."""

import json
import re
import time
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AwareDatetime, BaseModel, BeforeValidator, Field, FiniteFloat

from fleet_service.setup import (
    DEVICES_TABLE,
    MESSAGE_ID_MEMORY_SECONDS,
    MESSAGES_TABLE,
)

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient
    from types_boto3_dynamodb.type_defs import (
        AttributeValueTypeDef,
        TransactWriteItemTypeDef,
    )


def _written_as_a_date(value: object) -> object:
    """Refuse a bare number, which Pydantic would take as seconds or milliseconds."""
    if isinstance(value, str) and re.match(r"\d{4}-\d{2}-\d{2}[Tt ]", value):
        return value
    raise ValueError("Must be an ISO 8601 date and time, like 2026-01-01T12:00:00Z")


class TelemetryMessage(BaseModel):
    """A message as a device sends it.

    The limits keep out what DynamoDB can't store: keys over 1024 bytes, numbers over 38
    digits and items over 400 KB. Such a message could never be processed.
    """

    message_id: Annotated[str, Field(min_length=1, max_length=128)]
    sequence_number: Annotated[int, Field(strict=True, ge=0, lt=2**63)]
    timestamp: Annotated[AwareDatetime, BeforeValidator(_written_as_a_date)]
    readings: Annotated[
        dict[
            Annotated[str, Field(min_length=1, max_length=64)],
            Annotated[FiniteFloat, Field(strict=True)],
        ],
        Field(max_length=100),
    ]


class QueuedTelemetry(BaseModel):
    """What the API puts on the queue: a message and the device that sent it."""

    device_id: str
    message: TelemetryMessage


class NeverReported(BaseModel):
    device_id: str
    has_reported: Literal[False] = False
    name: str | None = None


class Reported(BaseModel):
    device_id: str
    has_reported: Literal[True] = True
    readings: dict[str, float]
    sequence_number: int
    timestamp: AwareDatetime
    message_count: int
    name: str | None = None


DeviceState = Annotated[NeverReported | Reported, Field(discriminator="has_reported")]


def device_state(
    device_id: str, device: "dict[str, AttributeValueTypeDef]"
) -> NeverReported | Reported:
    """Return the state held in a device's stored item."""
    # A device the customer hasn't named has no name, rather than an empty one.
    name = device["name"].get("S") if "name" in device else None
    if "message_count" not in device:
        return NeverReported(device_id=device_id, name=name)
    return Reported.model_validate(
        {
            "device_id": device_id,
            "readings": json.loads(device["readings"].get("S", "")),
            "sequence_number": device["sequence_number"].get("N"),
            "timestamp": device["reported_at"].get("S"),
            "message_count": device["message_count"].get("N"),
            "name": name,
        }
    )


def apply_message(
    dynamodb: "DynamoDBClient", device_id: str, message: TelemetryMessage
) -> None:
    """Count a message once, and keep its readings if they are the newest.

    Safe to repeat, and safe to call in any order. The message ID is remembered in
    the same transaction that uses the message, so a crash can't separate the two.
    """
    remember_message: TransactWriteItemTypeDef = {
        "Put": {
            "TableName": MESSAGES_TABLE,
            "Item": {
                "device_id": {"S": device_id},
                "message_id": {"S": message.message_id},
                "expires_at": {"N": str(int(time.time()) + MESSAGE_ID_MEMORY_SECONDS)},
            },
            "ConditionExpression": "attribute_not_exists(message_id)",
        }
    }
    count_and_replace: TransactWriteItemTypeDef = {
        "Update": {
            "TableName": DEVICES_TABLE,
            "Key": {"device_id": {"S": device_id}},
            "UpdateExpression": (
                "ADD message_count :one SET readings = :readings,"
                " sequence_number = :sequence_number, reported_at = :reported_at"
            ),
            # The device has to be there: a message that reaches a removed device
            # leaves it removed instead of creating a partial one without an owner.
            "ConditionExpression": (
                "attribute_exists(customer_id)"
                " AND (attribute_not_exists(sequence_number)"
                " OR sequence_number < :sequence_number)"
            ),
            "ExpressionAttributeValues": {
                ":one": {"N": "1"},
                ":readings": {"S": json.dumps(message.readings)},
                ":sequence_number": {"N": str(message.sequence_number)},
                ":reported_at": {"S": message.timestamp.isoformat()},
            },
        }
    }
    count_only: TransactWriteItemTypeDef = {
        "Update": {
            "TableName": DEVICES_TABLE,
            "Key": {"device_id": {"S": device_id}},
            "UpdateExpression": "ADD message_count :one",
            "ExpressionAttributeValues": {":one": {"N": "1"}},
            # Same as above, so that a late message can't create a partial one either.
            "ConditionExpression": "attribute_exists(customer_id)",
        }
    }

    already_seen, late = _write_together(dynamodb, remember_message, count_and_replace)
    # A late message stays late, because the stored sequence number only ever rises.
    if late and not already_seen:
        _write_together(dynamodb, remember_message, count_only)


def _write_together(
    dynamodb: "DynamoDBClient", *writes: "TransactWriteItemTypeDef"
) -> list[bool]:
    """Make every write or none, and return which writes had a condition that failed.

    Raises if the writes were refused for any other reason, such as a conflict with
    another transaction, so that the queue delivers the message again.
    """
    try:
        dynamodb.transact_write_items(TransactItems=writes)
    except dynamodb.exceptions.TransactionCanceledException as error:
        cancelled = error.response.get("CancellationReasons", [])
        reasons = [reason.get("Code") for reason in cancelled]
        if "ConditionalCheckFailed" not in reasons:
            raise
        return [reason == "ConditionalCheckFailed" for reason in reasons]
    return [False] * len(writes)
