"""Operator tasks that are deliberately not reachable through the API."""

import secrets
from typing import TYPE_CHECKING
from uuid import uuid4

from fleet_service.secret_hash import secret_hash

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient

CUSTOMERS_TABLE = "customers"
DEVICES_TABLE = "devices"


def create_tables(dynamodb: "DynamoDBClient") -> None:
    for table, key in (
        (CUSTOMERS_TABLE, "api_key_hash"),
        (DEVICES_TABLE, "device_id"),
    ):
        dynamodb.create_table(
            TableName=table,
            KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        dynamodb.get_waiter("table_exists").wait(TableName=table)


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
