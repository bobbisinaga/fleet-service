"""Operator tasks that are deliberately not reachable through the API."""

import json
import secrets
from typing import TYPE_CHECKING
from uuid import uuid4

from fleet_service.secret_hash import secret_hash

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient
    from types_boto3_dynamodb.type_defs import KeySchemaElementTypeDef
    from types_boto3_sqs import SQSClient

CUSTOMERS_TABLE = "customers"
DEVICES_TABLE = "devices"
MESSAGES_TABLE = "messages"
COMMANDS_TABLE = "commands"

TELEMETRY_QUEUE = "telemetry"
DEAD_LETTER_QUEUE = "telemetry-dead-letters"
MAX_ATTEMPTS = 5

# SQS deletes a message that waits longer than this, even if it was never tried. A dead
# letter's age includes its time in the telemetry queue. So with 14 days, the longest
# SQS allows, consumers can be down for a week and an operator still has a week to act.
TELEMETRY_RETENTION_SECONDS = 7 * 24 * 60 * 60
DEAD_LETTER_RETENTION_SECONDS = 14 * 24 * 60 * 60

# A device may resend a message for 14 days, and SQS then keeps that copy for at most
# 14 more, counting its time in a dead-letter queue. So a copy can arrive 28 days after
# the first. Moving messages back out of a dead-letter queue by hand restarts SQS's 14
# days, so it must be done before these IDs expire.
MESSAGE_ID_MEMORY_SECONDS = 30 * 24 * 60 * 60


def create_tables(dynamodb: "DynamoDBClient") -> None:
    _create_table(dynamodb, CUSTOMERS_TABLE, "api_key_hash")
    _create_table(dynamodb, DEVICES_TABLE, "device_id")
    # The messages already counted. The key includes the device, so that one device's
    # message IDs can't collide with another's.
    _create_table(dynamodb, MESSAGES_TABLE, "device_id", "message_id")
    # The key includes the device, so that the commands of one device can be read on
    # their own. They come back in no useful order: sort them by `sent_at`.
    _create_table(dynamodb, COMMANDS_TABLE, "device_id", "command_id")
    dynamodb.update_time_to_live(
        TableName=MESSAGES_TABLE,
        TimeToLiveSpecification={"Enabled": True, "AttributeName": "expires_at"},
    )


def _create_table(
    dynamodb: "DynamoDBClient", table: str, key: str, sort_key: str | None = None
) -> None:
    schema: list[KeySchemaElementTypeDef] = [{"AttributeName": key, "KeyType": "HASH"}]
    if sort_key is not None:
        schema.append({"AttributeName": sort_key, "KeyType": "RANGE"})
    dynamodb.create_table(
        TableName=table,
        KeySchema=schema,
        AttributeDefinitions=[
            {"AttributeName": part["AttributeName"], "AttributeType": "S"}
            for part in schema
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    dynamodb.get_waiter("table_exists").wait(TableName=table)


def create_telemetry_queue(sqs: "SQSClient") -> str:
    """Create the queue that holds accepted telemetry and return its URL.

    A message that keeps failing moves to a dead-letter queue, where an operator can
    look at it.
    """
    dead_letter_queue_url = sqs.create_queue(
        QueueName=DEAD_LETTER_QUEUE,
        Attributes={"MessageRetentionPeriod": str(DEAD_LETTER_RETENTION_SECONDS)},
    )["QueueUrl"]
    dead_letter_queue_arn = sqs.get_queue_attributes(
        QueueUrl=dead_letter_queue_url, AttributeNames=["QueueArn"]
    )["Attributes"]["QueueArn"]
    redrive_policy = {
        "deadLetterTargetArn": dead_letter_queue_arn,
        "maxReceiveCount": MAX_ATTEMPTS,
    }
    return sqs.create_queue(
        QueueName=TELEMETRY_QUEUE,
        Attributes={
            "MessageRetentionPeriod": str(TELEMETRY_RETENTION_SECONDS),
            "RedrivePolicy": json.dumps(redrive_policy),
        },
    )["QueueUrl"]


def create_customer(dynamodb: "DynamoDBClient") -> str:
    """Create a customer and return its API key, which can't be recovered later."""
    api_key = secrets.token_urlsafe(32)
    dynamodb.put_item(
        TableName=CUSTOMERS_TABLE,
        Item={
            "api_key_hash": {"S": secret_hash(api_key)},
            "customer_id": {"S": str(uuid4())},
        },
    )
    return api_key


def revoke_api_key(dynamodb: "DynamoDBClient", api_key: str) -> None:
    """Revoke a customer's API key, which every operation then refuses.

    Like `create_customer`, this is a task for an operator: it isn't reachable
    through the API, because a customer must not be able to switch their own key
    off. The customer's devices keep their own credentials, which this leaves
    alone.

    Revoking a key that isn't there, or one that is already revoked, does
    nothing. The customer's record stays, so that the customer can be issued a
    new key later.

    Only the key's hash reaches the database, so a database error can't name the key.
    """
    try:
        dynamodb.update_item(
            TableName=CUSTOMERS_TABLE,
            Key={"api_key_hash": {"S": secret_hash(api_key)}},
            UpdateExpression="SET revoked = :revoked",
            # Only a key that was issued can be revoked, so that an unknown one
            # isn't turned into a record of a revocation that never happened.
            ConditionExpression=(
                "attribute_exists(api_key_hash) AND attribute_not_exists(revoked)"
            ),
            ExpressionAttributeValues={":revoked": {"BOOL": True}},
        )
    except dynamodb.exceptions.ConditionalCheckFailedException:
        pass  # Unknown, or already revoked: there is nothing to switch off.
