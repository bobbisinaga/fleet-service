"""The queue consumer, shaped as an AWS Lambda handler."""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, TypedDict

from fleet_service.device_state import QueuedTelemetry, apply_message

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient

logger = logging.getLogger(__name__)


class SQSRecord(TypedDict):
    messageId: str
    body: str


class SQSEvent(TypedDict):
    """The parts used here of the event Lambda builds from a batch of messages."""

    Records: list[SQSRecord]


class BatchItemFailure(TypedDict):
    itemIdentifier: str


class SQSBatchResponse(TypedDict):
    """Tells Lambda which messages to deliver again. It deletes all the others.

    Lambda ignores this unless the queue's event source mapping is set to
    ReportBatchItemFailures.
    """

    batchItemFailures: list[BatchItemFailure]


def create_consumer(
    dynamodb: "DynamoDBClient",
) -> Callable[[SQSEvent, object], SQSBatchResponse]:
    def handle(event: SQSEvent, _context: object) -> SQSBatchResponse:
        failures: list[BatchItemFailure] = []
        for record in event["Records"]:
            try:
                queued = QueuedTelemetry.model_validate_json(record["body"])
                apply_message(dynamodb, queued.device_id, queued.message)
            except Exception:
                # Whatever went wrong, only this message should be tried again.
                logger.exception("Could not process message %s", record["messageId"])
                failures.append({"itemIdentifier": record["messageId"]})
        return {"batchItemFailures": failures}

    return handle
