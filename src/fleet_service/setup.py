"""Operator tasks that are deliberately not reachable through the API."""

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
    """Create the queue that holds accepted telemetry and return its URL."""
    return sqs.create_queue(QueueName="telemetry")["QueueUrl"]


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
