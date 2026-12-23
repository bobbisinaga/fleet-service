"""The queue consumer, shaped as an AWS Lambda handler."""

from collections.abc import Callable
from typing import TYPE_CHECKING, TypedDict

from fleet_service.device_state import QueuedTelemetry, apply_message

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient


class SQSRecord(TypedDict):
    messageId: str
    body: str


class SQSEvent(TypedDict):
    """The parts used here of the event Lambda builds from a batch of messages."""

    Records: list[SQSRecord]


def create_consumer(
    dynamodb: "DynamoDBClient",
) -> Callable[[SQSEvent, object], None]:
    def handle(event: SQSEvent, _context: object) -> None:
        for record in event["Records"]:
            queued = QueuedTelemetry.model_validate_json(record["body"])
            apply_message(dynamodb, queued.device_id, queued.message)

    return handle
