"""The Fleet Service's HTTP API."""

import json
import secrets
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Literal, NoReturn
from uuid import uuid4

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, BeforeValidator, Field

from fleet_service.device_state import (
    DeviceState,
    QueuedTelemetry,
    TelemetryMessage,
    device_state,
)
from fleet_service.secret_hash import secret_hash
from fleet_service.setup import COMMANDS_TABLE, CUSTOMERS_TABLE, DEVICES_TABLE

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient
    from types_boto3_dynamodb.type_defs import (
        AttributeValueTypeDef,
        QueryInputTypeDef,
        ScanInputTypeDef,
    )
    from types_boto3_sqs import SQSClient


class RegisteredDevice(BaseModel):
    device_id: str
    credential: str


class ListedDevice(BaseModel):
    """A device as a list shows it: its ID, and nothing about its credential."""

    device_id: str


class DeviceList(BaseModel):
    """A page of a customer's devices.

    `next_after` is the last device ID on the page when more devices follow, and is
    left out otherwise, so a page that holds everything has no `next_after`.
    """

    devices: list[ListedDevice]
    next_after: str | None = None


# A name: text of 1 to 64 characters, the same limits in every request that carries
# one, so that a device can be named when it is registered or afterwards.
DeviceNameField = Annotated[str, Field(min_length=1, max_length=64)]


class DeviceName(BaseModel):
    """What a request to name a device carries, and the limits a name obeys."""

    name: DeviceNameField


def refuse_a_null_name(value: object) -> object:
    """Refuse `null`, which isn't a name rather than none.

    A request carries no name by leaving the field out, so `null` can only be a
    mistake, and it gets the same refusal as any other name that isn't text.
    """
    if value is None:
        raise ValueError("Must be text of 1 to 64 characters")
    return value


class OptionalDeviceName(BaseModel):
    """What a request to register a device may carry: no name, or one.

    A body that isn't there, or that carries no name, `{}` included, registers a
    device the customer hasn't named yet. A name obeys the same limits as in a
    request to name the device afterwards, and one that breaks them registers
    nothing at all.
    """

    name: Annotated[DeviceNameField | None, BeforeValidator(refuse_a_null_name)] = None


# The most messages one request can take, which bounds how long it runs.
MAX_BATCH = 10


class TelemetryBatch(BaseModel):
    """What a request to send several messages at once carries.

    A device that was offline has stored messages and sends them all in one request.
    Each one is shaped like the single message, so a device sends the same thing
    however many it has.
    """

    messages: Annotated[
        list[TelemetryMessage], Field(min_length=1, max_length=MAX_BATCH)
    ]


class Health(BaseModel):
    """What the health check says while the service is running."""

    status: Literal["ok"]


class CommandName(BaseModel):
    """What a request to send a command carries, and the limits its name obeys."""

    name: Annotated[str, Field(min_length=1, max_length=64)]


# What a command can be stored as: it stays pending until the device takes it.
CommandStatus = Literal["pending", "acknowledged"]


class StoredCommand(BaseModel):
    """A command the service holds, as a customer sent it and as it stands now."""

    command_id: str
    name: str
    status: CommandStatus


class PendingCommand(BaseModel):
    """A command waiting for a device: what it is, and what to do."""

    command_id: str
    name: str


class PendingCommands(BaseModel):
    """Every command waiting for a device, oldest first."""

    commands: list[PendingCommand]


def sent_at() -> str:
    """Return the time in UTC, always to the microsecond, so that text sorts by time."""
    return datetime.now(UTC).isoformat(timespec="microseconds")


# DynamoDB rejects keys over 2048 bytes, so stop them here.
DeviceId = Annotated[str, Path(max_length=64)]

# A command ID is part of an item's key as well, so the same limit applies to it.
CommandId = Annotated[str, Path(max_length=64)]

# How many devices a page of the list can hold, so a customer with thousands of them
# doesn't have to take them all at once.
MAX_PAGE = 100

# How many commands may wait for one device at a time, so that a device which stays
# offline doesn't collect them without end, and never gets more than this in one
# answer. Acknowledged commands no longer count.
MAX_PENDING_COMMANDS = 100

# auto_error is off so that a missing secret and a wrong one get the same refusal.
api_key_header = HTTPBearer(
    auto_error=False, scheme_name="API key", description="A customer's API key"
)
credential_header = HTTPBearer(
    auto_error=False,
    scheme_name="Device credential",
    description="The credential a device was given at registration",
)


def not_found(error: Exception) -> NoReturn:
    """Refuse a device the customer doesn't have like one that doesn't exist."""
    # One refusal for both cases, so nobody can discover another's devices.
    raise HTTPException(status_code=404, detail="Device not found") from error


def unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401, detail=detail, headers={"WWW-Authenticate": "Bearer"}
    )


def refuse_malformed(_request: Request, error: RequestValidationError) -> Response:
    """Say what is wrong with a request, without repeating what was sent.

    FastAPI's own handler repeats it, and crashes on input that JSON can't hold, such as
    an infinite reading.
    """
    reasons = [
        {"type": reason["type"], "loc": reason["loc"], "msg": reason["msg"]}
        for reason in error.errors()
    ]
    # A location can include a name the device chose. json.dumps escapes any that isn't
    # valid text, where JSONResponse would crash.
    return Response(
        json.dumps({"detail": reasons}), status_code=422, media_type="application/json"
    )


def create_app(
    dynamodb: "DynamoDBClient", sqs: "SQSClient", telemetry_queue_url: str
) -> FastAPI:
    app = FastAPI(title="Fleet Service")
    app.exception_handler(RequestValidationError)(refuse_malformed)

    @app.get("/health")
    async def health() -> Health:
        """Say that the service is running.

        Needs no secret and doesn't call the database or the queue. An answer says
        nothing about whether they work.
        """
        # `async`, because the other operations share a limited number of threads, and
        # can take them all while the database hangs.
        return Health(status="ok")

    def customer_of(api_key: str) -> str | None:
        """Return the ID of the customer whose API key it is, or None otherwise.

        A consistent read, so that a key works as soon as it is created, and one
        that has just been revoked stops working just as soon.
        """
        customer = dynamodb.get_item(
            TableName=CUSTOMERS_TABLE,
            Key={"api_key_hash": {"S": secret_hash(api_key)}},
            ConsistentRead=True,
        ).get("Item", {})
        # A revoked key counts as no key at all, so that every operation that
        # takes an API key refuses it in the same way as an unknown one.
        if customer.get("revoked", {}).get("BOOL", False):
            return None
        return customer.get("customer_id", {}).get("S")

    def authenticated_customer(
        api_key: Annotated[
            HTTPAuthorizationCredentials | None, Depends(api_key_header)
        ],
    ) -> str:
        """Return the ID of the customer whose API key came with the request."""
        if api_key is not None:
            customer_id = customer_of(api_key.credentials)
            if customer_id is not None:
                return customer_id
        raise unauthorized("Missing or invalid API key")

    def stored_device(device_id: str) -> "dict[str, AttributeValueTypeDef]":
        """Return the device's stored item, or an empty one if it doesn't exist."""
        # A consistent read, so a device can be used as soon as it is registered.
        return dynamodb.get_item(
            TableName=DEVICES_TABLE,
            Key={"device_id": {"S": device_id}},
            ConsistentRead=True,
        ).get("Item", {})

    def stored_command(
        device_id: str, command_id: str
    ) -> "dict[str, AttributeValueTypeDef]":
        """Return the command's stored item, or an empty one if there is none."""
        # A consistent read, so that an acknowledgement shows as soon as the device's
        # `204` has promised it.
        return dynamodb.get_item(
            TableName=COMMANDS_TABLE,
            Key={"device_id": {"S": device_id}, "command_id": {"S": command_id}},
            ConsistentRead=True,
        ).get("Item", {})

    def customers_devices(customer_id: str) -> list[str]:
        """Return the IDs of a customer's devices, sorted by ID.

        The devices table is keyed by device ID, so only a scan can find a customer's
        devices. A consistent read keeps a device just registered on the list, and
        reading page after page keeps the list whole when the table answers in pages.
        """
        scan: ScanInputTypeDef = {
            "TableName": DEVICES_TABLE,
            "FilterExpression": "customer_id = :customer_id",
            "ExpressionAttributeValues": {":customer_id": {"S": customer_id}},
            "ConsistentRead": True,
        }
        device_ids: list[str] = []
        while True:
            page = dynamodb.scan(**scan)
            device_ids.extend(
                item["device_id"].get("S", "") for item in page.get("Items", [])
            )
            after = page.get("LastEvaluatedKey")
            if after is None:
                return sorted(device_ids)
            scan["ExclusiveStartKey"] = after

    def pending_commands(device_id: str) -> list[tuple[str, str, str]]:
        """Return a device's pending commands as (sent at, ID, name).

        The commands table is keyed by command ID, so the order they were sent in
        is only in `sent_at`: sort on it. Reading page after page keeps the list
        whole when the table answers in pages, and a consistent read keeps a
        command on it as soon as the service has taken it.
        """
        query: QueryInputTypeDef = {
            "TableName": COMMANDS_TABLE,
            "KeyConditionExpression": "device_id = :device_id",
            # Leave out acknowledged commands. DynamoDB filters after it has read a
            # page, so a page can be empty with more to come.
            "FilterExpression": "#status = :pending",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": {
                ":device_id": {"S": device_id},
                ":pending": {"S": "pending"},
            },
            "ConsistentRead": True,
        }
        commands: list[tuple[str, str, str]] = []
        while True:
            page = dynamodb.query(**query)
            commands.extend(
                (
                    item.get("sent_at", {}).get("S", ""),
                    item["command_id"].get("S", ""),
                    item["name"].get("S", ""),
                )
                for item in page.get("Items", [])
            )
            after = page.get("LastEvaluatedKey")
            if after is None:
                return commands
            query["ExclusiveStartKey"] = after

    def count_pending_commands(device_id: str) -> int:
        """Count the commands still waiting for a device.

        Acknowledged ones are left out, so that a command the device has taken makes
        room for another. Every page the table answers with is read, so that the count
        isn't short of the pending commands an earlier page didn't hold.
        """
        return len(pending_commands(device_id))

    def authenticated_device(
        device_id: DeviceId,
        credential: Annotated[
            HTTPAuthorizationCredentials | None, Depends(credential_header)
        ],
    ) -> str:
        """Return the device ID in the path if the request has its credential."""
        if credential is not None:
            stored_hash = stored_device(device_id).get("credential_hash", {}).get("S")
            if stored_hash == secret_hash(credential.credentials):
                return device_id
        # One refusal for every case, so a device can't discover which others exist.
        raise unauthorized("Missing or invalid device credential")

    @app.post("/devices", status_code=201)
    def register_device(
        customer_id: Annotated[str, Depends(authenticated_customer)],
        name: OptionalDeviceName | None = None,
    ) -> RegisteredDevice:
        """Register a device, with the name the body carries if it carries one.

        The answer holds only the ID and the credential, as it does for a device
        that is registered without a name.
        """
        device_id = str(uuid4())
        credential = secrets.token_urlsafe(32)
        item: dict[str, AttributeValueTypeDef] = {
            "device_id": {"S": device_id},
            "customer_id": {"S": customer_id},
            "credential_hash": {"S": secret_hash(credential)},
        }
        if name is not None and name.name is not None:
            # The name is stored in the same write as the device, so that a device
            # on the list has the name the customer gave it, or none at all.
            item["name"] = {"S": name.name}
        dynamodb.put_item(TableName=DEVICES_TABLE, Item=item)
        return RegisteredDevice(device_id=device_id, credential=credential)

    def queue_telemetry(queued: QueuedTelemetry) -> None:
        """Put one message on the queue, and refuse what the queue refuses."""
        # SQS refuses a few Unicode characters, so send them escaped.
        body = queued.model_dump_json(ensure_ascii=True)
        try:
            sqs.send_message(QueueUrl=telemetry_queue_url, MessageBody=body)
        except (BotoCoreError, ClientError) as error:
            # The queue may have taken it all the same. Sending again is safe.
            raise HTTPException(
                status_code=503, detail="Telemetry not accepted, send it again"
            ) from error

    @app.post("/devices/{device_id}/telemetry", status_code=202)
    def send_telemetry(
        device_id: Annotated[str, Depends(authenticated_device)],
        message: TelemetryMessage,
    ) -> None:
        queue_telemetry(QueuedTelemetry(device_id=device_id, message=message))

    @app.post("/devices/{device_id}/telemetry/batch", status_code=202)
    def send_telemetry_batch(
        device_id: Annotated[str, Depends(authenticated_device)],
        batch: TelemetryBatch,
    ) -> None:
        """Queue every message of a device that was offline, in one request.

        Each message goes on the queue on its own, so that a batch is processed just
        like the same messages sent one by one.
        """
        for message in batch.messages:
            queue_telemetry(QueuedTelemetry(device_id=device_id, message=message))

    @app.post("/devices/{device_id}/commands", status_code=201)
    def send_command(
        device_id: DeviceId,
        command: CommandName,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> StoredCommand:
        """Store the command in the body as pending."""
        device = stored_device(device_id)
        # One refusal for both cases, so nobody can discover another's devices.
        if device.get("customer_id", {}).get("S") != customer_id:
            raise HTTPException(status_code=404, detail="Device not found")
        # A device that never takes its commands would collect them without end, so
        # stop taking more once the limit is full. Acknowledged ones are no longer
        # waiting, so they leave room. The command isn't stored, so that a device
        # never gets one its customer was refused.
        if count_pending_commands(device_id) >= MAX_PENDING_COMMANDS:
            raise HTTPException(status_code=409, detail="Too many pending commands")
        command_id = str(uuid4())
        # The command is stored before it is answered, so that a device gets every
        # command a `201` promised. A removal that lands between the read and this
        # write can only leave a command behind, which the device never takes.
        dynamodb.put_item(
            TableName=COMMANDS_TABLE,
            Item={
                "device_id": {"S": device_id},
                "command_id": {"S": command_id},
                "name": {"S": command.name},
                "status": {"S": "pending"},
                "sent_at": {"S": sent_at()},
            },
        )
        return StoredCommand(command_id=command_id, name=command.name, status="pending")

    @app.get("/devices/{device_id}/commands/{command_id}")
    def read_command(
        device_id: DeviceId,
        command_id: CommandId,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> StoredCommand:
        """Return one command as the service holds it, with its status.

        `status` stays `pending` until the device acknowledges the command, and is
        `acknowledged` from then on. Reading it changes nothing, so the device still
        gets a command its customer has looked at.
        """
        device = stored_device(device_id)
        # One refusal for both cases, so nobody can discover another's devices.
        if device.get("customer_id", {}).get("S") != customer_id:
            raise HTTPException(status_code=404, detail="Device not found")
        command = stored_command(device_id, command_id)
        # One refusal for both cases, so nobody can discover another's commands.
        if not command:
            raise HTTPException(status_code=404, detail="Command not found")
        return StoredCommand.model_validate(
            {
                "command_id": command_id,
                "name": command.get("name", {}).get("S", ""),
                "status": command.get("status", {}).get("S", "pending"),
            }
        )

    @app.delete("/devices/{device_id}/commands/{command_id}", status_code=204)
    def delete_command(
        device_id: DeviceId,
        command_id: CommandId,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> None:
        """Take a command the device hasn't taken yet back.

        The device then never gets it, and reading it is refused like that of a
        command that was never sent. A command the device has already taken can't
        be taken back: the customer is told so, and the command stays as it is.
        """
        device = stored_device(device_id)
        # One refusal for both cases, so nobody can discover another's devices.
        if device.get("customer_id", {}).get("S") != customer_id:
            raise HTTPException(status_code=404, detail="Device not found")
        command = stored_command(device_id, command_id)
        # One refusal for both cases, so nobody can discover another's commands.
        if not command:
            raise HTTPException(status_code=404, detail="Command not found")
        if command.get("status", {}).get("S", "pending") == "acknowledged":
            raise HTTPException(status_code=409, detail="Command already acknowledged")
        try:
            dynamodb.delete_item(
                TableName=COMMANDS_TABLE,
                Key={"device_id": {"S": device_id}, "command_id": {"S": command_id}},
                # "status" is a DynamoDB reserved word, so it goes in by name. Only
                # a command still waiting can go, so that one the device has taken
                # since the read above is kept and refused instead.
                ConditionExpression=(
                    "attribute_exists(command_id) AND #status = :pending"
                ),
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={":pending": {"S": "pending"}},
            )
        except dynamodb.exceptions.ConditionalCheckFailedException as error:
            # The device may have taken the command between the read and this
            # deletion, so ask again what it is now: one it has taken is refused,
            # and one that isn't there any more like one that never was.
            if stored_command(device_id, command_id):
                raise HTTPException(
                    status_code=409, detail="Command already acknowledged"
                ) from error
            raise HTTPException(status_code=404, detail="Command not found") from error

    @app.get("/devices/{device_id}/commands")
    def read_pending_commands(
        device_id: Annotated[str, Depends(authenticated_device)],
    ) -> PendingCommands:
        """Return every command the device has yet to take, oldest first.

        Reading them leaves them pending, so a device that never heard the answer
        can ask again and get the same commands.
        """
        # The order is (sent at, ID), so that commands sent in the same microsecond
        # always come in the same one, whichever page the table put them on.
        return PendingCommands(
            commands=[
                PendingCommand(command_id=command_id, name=name)
                for _sent_at, command_id, name in sorted(pending_commands(device_id))
            ]
        )

    @app.post(
        "/devices/{device_id}/commands/{command_id}/acknowledgement", status_code=204
    )
    def acknowledge_command(
        device_id: Annotated[str, Depends(authenticated_device)],
        command_id: CommandId,
    ) -> None:
        """Record that the device has taken the command, so it doesn't get it again.

        A missing command and another device's are both refused with `404`. A device
        that never heard the answer can safely ask again.
        """
        try:
            dynamodb.update_item(
                TableName=COMMANDS_TABLE,
                Key={"device_id": {"S": device_id}, "command_id": {"S": command_id}},
                # "status" is a DynamoDB reserved word, so it goes in by name.
                UpdateExpression="SET #status = :acknowledged",
                ExpressionAttributeNames={"#status": "status"},
                # Only a command that was sent can be acknowledged, so that one of
                # another device and one that never was get the same refusal, and
                # nothing is written for either.
                ConditionExpression="attribute_exists(command_id)",
                ExpressionAttributeValues={":acknowledged": {"S": "acknowledged"}},
            )
        except dynamodb.exceptions.ConditionalCheckFailedException as error:
            raise HTTPException(status_code=404, detail="Command not found") from error

    @app.get("/devices", response_model_exclude_none=True)
    def list_devices(
        customer_id: Annotated[str, Depends(authenticated_customer)],
        limit: Annotated[int | None, Query(ge=1, le=MAX_PAGE)] = None,
        after: Annotated[str | None, Query(max_length=64)] = None,
    ) -> DeviceList:
        """Return a page of the customer's devices.

        Without `limit` and `after`, the page holds every device. `after` starts the
        page at the first device that sorts after it, and `limit` cuts the page off.
        `after` need not be one of your devices.
        """
        # The whole list is still read, and the page is taken out of it.
        device_ids = customers_devices(customer_id)
        if after is not None:
            device_ids = [device_id for device_id in device_ids if device_id > after]
        page = device_ids if limit is None else device_ids[:limit]
        more_devices_follow = limit is not None and len(device_ids) > limit
        return DeviceList(
            devices=[ListedDevice(device_id=device_id) for device_id in page],
            next_after=page[-1] if more_devices_follow else None,
        )

    @app.get("/devices/{device_id}", response_model_exclude_none=True)
    def read_device_state(
        device_id: DeviceId,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> DeviceState:
        device = stored_device(device_id)
        # One refusal for both cases, so nobody can discover another's devices.
        if device.get("customer_id", {}).get("S") != customer_id:
            raise HTTPException(status_code=404, detail="Device not found")
        return device_state(device_id, device)

    @app.put("/devices/{device_id}/name", status_code=204)
    def name_device(
        device_id: DeviceId,
        name: DeviceName,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> None:
        """Give the device the name in the body, replacing any it had."""
        device = stored_device(device_id)
        # One refusal for both cases, so nobody can discover another's devices.
        if device.get("customer_id", {}).get("S") != customer_id:
            raise HTTPException(status_code=404, detail="Device not found")
        # "name" is a DynamoDB reserved word, so it goes into the expression by name.
        try:
            dynamodb.update_item(
                TableName=DEVICES_TABLE,
                Key={"device_id": {"S": device_id}},
                UpdateExpression="SET #name = :name",
                ExpressionAttributeNames={"#name": "name"},
                # The device is still there, so that a removal that lands between the
                # read and this write leaves it removed, not a record with only a name.
                ConditionExpression="customer_id = :customer_id",
                ExpressionAttributeValues={
                    ":name": {"S": name.name},
                    ":customer_id": {"S": customer_id},
                },
            )
        except dynamodb.exceptions.ConditionalCheckFailedException as error:
            not_found(error)

    @app.delete("/devices/{device_id}/name", status_code=204)
    def take_the_name_away(
        device_id: DeviceId,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> None:
        """Take the device's name away, leaving it as it was before it had one.

        A device that has no name is left as it is, and still answers `204`, so
        that a customer who asks twice can't tell the difference.
        """
        try:
            dynamodb.update_item(
                TableName=DEVICES_TABLE,
                Key={"device_id": {"S": device_id}},
                # Taking the name away rather than writing an empty one, so that the
                # device's state shows no name at all, like a never-named one's.
                UpdateExpression="REMOVE #name",
                # "name" is a DynamoDB reserved word, so it goes into the expression
                # by name.
                ExpressionAttributeNames={"#name": "name"},
                # Only the customer's own device, so that another customer's, a missing
                # one and one already removed all get the same refusal, and nothing is
                # written for any of them.
                ConditionExpression="customer_id = :customer_id",
                ExpressionAttributeValues={":customer_id": {"S": customer_id}},
            )
        except dynamodb.exceptions.ConditionalCheckFailedException as error:
            not_found(error)

    @app.post("/devices/{device_id}/credential", status_code=201)
    def replace_credential(
        device_id: DeviceId,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> RegisteredDevice:
        """Give the device a new credential, and return the new one.

        The old one stops working at once, so a device that goes on sending with
        it is refused like one with an invalid credential.
        """
        device = stored_device(device_id)
        # One refusal for both cases, so nobody can discover another's devices.
        if device.get("customer_id", {}).get("S") != customer_id:
            raise HTTPException(status_code=404, detail="Device not found")
        credential = secrets.token_urlsafe(32)
        try:
            dynamodb.update_item(
                TableName=DEVICES_TABLE,
                Key={"device_id": {"S": device_id}},
                UpdateExpression="SET credential_hash = :hash",
                # The device is still there, so that a removal that lands between
                # the read and this write leaves it removed, not a record with
                # nothing but a hash.
                ConditionExpression="customer_id = :customer_id",
                ExpressionAttributeValues={
                    ":hash": {"S": secret_hash(credential)},
                    ":customer_id": {"S": customer_id},
                },
            )
        except dynamodb.exceptions.ConditionalCheckFailedException as error:
            not_found(error)
        # The new credential is stored before it is answered, so that a `201`
        # never takes the old one out of use without a replacement behind it.
        return RegisteredDevice(device_id=device_id, credential=credential)

    @app.delete("/devices/{device_id}", status_code=204)
    def remove_device(
        device_id: DeviceId,
        customer_id: Annotated[str, Depends(authenticated_customer)],
    ) -> None:
        """Remove the device, which takes its credential out of use with it."""
        try:
            dynamodb.delete_item(
                TableName=DEVICES_TABLE,
                Key={"device_id": {"S": device_id}},
                # Only the customer's own device, so that another customer's, a missing
                # one and one already removed all get the same refusal.
                ConditionExpression="customer_id = :customer_id",
                ExpressionAttributeValues={":customer_id": {"S": customer_id}},
            )
        except dynamodb.exceptions.ConditionalCheckFailedException as error:
            not_found(error)

    return app
