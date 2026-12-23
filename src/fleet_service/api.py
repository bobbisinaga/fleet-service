"""The Fleet Service's HTTP API."""

import secrets
from typing import TYPE_CHECKING, Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Path
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from fleet_service.secret_hash import secret_hash
from fleet_service.setup import CUSTOMERS_TABLE, DEVICES_TABLE

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


class RegisteredDevice(BaseModel):
    device_id: str
    credential: str


class DeviceState(BaseModel):
    device_id: str
    has_reported: bool


# auto_error is off so that a missing key and an unknown one get the same refusal.
api_key_header = HTTPBearer(auto_error=False, description="A customer's API key")


def create_app(dynamodb: "DynamoDBClient") -> FastAPI:
    app = FastAPI(title="Fleet Service")

    def authenticated_customer(
        api_key: Annotated[
            HTTPAuthorizationCredentials | None, Depends(api_key_header)
        ],
    ) -> str:
        """Return the ID of the customer whose API key came with the request."""
        if api_key is not None:
            customer = dynamodb.get_item(
                TableName=CUSTOMERS_TABLE,
                Key={"api_key_hash": {"S": secret_hash(api_key.credentials)}},
            ).get("Item", {})
            customer_id = customer.get("customer_id", {}).get("S")
            if customer_id is not None:
                return customer_id
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    @app.post("/devices", status_code=201)
    def register_device(
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> RegisteredDevice:
        device_id = str(uuid4())
        credential = secrets.token_urlsafe(32)
        dynamodb.put_item(
            TableName=DEVICES_TABLE,
            Item={
                "device_id": {"S": device_id},
                "customer_id": {"S": customer_id},
                "credential_hash": {"S": secret_hash(credential)},
            },
        )
        return RegisteredDevice(device_id=device_id, credential=credential)

    @app.get("/devices/{device_id}")
    def read_device_state(
        # DynamoDB rejects keys over 2048 bytes, so stop them here.
        device_id: Annotated[str, Path(max_length=64)],
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> DeviceState:
        # A consistent read, so a device can be read as soon as it is registered.
        device = dynamodb.get_item(
            TableName=DEVICES_TABLE,
            Key={"device_id": {"S": device_id}},
            ConsistentRead=True,
        ).get("Item", {})
        # One refusal for both cases, so nobody can discover another's devices.
        if device.get("customer_id", {}).get("S") != customer_id:
            raise HTTPException(status_code=404, detail="Device not found")
        return DeviceState(device_id=device_id, has_reported=False)

    return app
