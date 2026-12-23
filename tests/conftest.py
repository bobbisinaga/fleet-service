import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import boto3
import pytest
from botocore.exceptions import ClientError, ConnectionClosedError
from fastapi.testclient import TestClient
from httpx2 import Response
from hypothesis import settings
from moto import mock_aws

from fleet_service.api import create_app
from fleet_service.consumer import SQSRecord, create_consumer
from fleet_service.setup import create_customer, create_tables, create_telemetry_queue

if TYPE_CHECKING:
    from types_boto3_sqs.type_defs import MessageTypeDef

# The same examples on every run, so that a change can't fail the checks at random.
settings.register_profile("fixed", derandomize=True, deadline=None)
settings.load_profile("fixed")


class Device:
    """A registered device, which can report and be looked up by its owner."""

    def __init__(self, http: TestClient, owner: dict[str, str]) -> None:
        self._http = http
        self._owner = owner
        registered = http.post("/devices", headers=owner).json()
        self.id: str = registered["device_id"]
        self.auth = {"Authorization": f"Bearer {registered['credential']}"}

    def try_to_send(self, message: dict[str, object]) -> Response:
        return self._http.post(
            f"/devices/{self.id}/telemetry", headers=self.auth, json=message
        )

    def try_to_send_raw(self, body: str) -> Response:
        return self._http.post(
            f"/devices/{self.id}/telemetry",
            headers={**self.auth, "Content-Type": "application/json"},
            content=body,
        )

    def send(self, message: dict[str, object]) -> None:
        response = self.try_to_send(message)
        assert response.status_code == 202, response.text

    def state(self) -> dict[str, object]:
        response = self._http.get(f"/devices/{self.id}", headers=self._owner)
        assert response.status_code == 200, response.text
        return response.json()


# "no connection": the database never gets the request.
# "conflict": the database refuses it, because of another transaction on the same item.
# "lost answer": the database does its work, but the consumer never hears back.
FaultKind = Literal["no connection", "conflict", "lost answer"]


@dataclass
class Fault:
    kind: FaultKind
    times_left: int
    on_call: int


def refuse_what_sqs_refuses(params: dict[str, Any], **_: object) -> None:
    """Refuse the characters that SQS doesn't allow in a message, which moto lets in."""
    if re.search(
        "[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", params["MessageBody"]
    ):
        raise ClientError(
            {"Error": {"Code": "InvalidMessageContents", "Message": "Not allowed"}},
            "SendMessage",
        )


class Fleet:
    """The Fleet Service as the outside world sees it: HTTP, plus customer setup."""

    def __init__(self) -> None:
        # boto3.client is typed for every AWS service, but only some stubs are
        # installed, so Pyright sees the other overloads as unknown.
        self._dynamodb = boto3.client(  # pyright: ignore[reportUnknownMemberType]
            "dynamodb", region_name="eu-west-1"
        )
        self._sqs = boto3.client(  # pyright: ignore[reportUnknownMemberType]
            "sqs", region_name="eu-west-1"
        )
        self._faults: dict[str, Fault] = {}
        self._calls_in_this_batch: Counter[str] = Counter()
        events = self._dynamodb.meta.events
        events.register("before-call.dynamodb", self._before_database_call)
        events.register("after-call.dynamodb", self._after_database_call)
        self._sqs.meta.events.register(
            "provide-client-params.sqs.SendMessage", refuse_what_sqs_refuses
        )
        create_tables(self._dynamodb)
        self._queue_url = create_telemetry_queue(self._sqs)
        self._consumer = create_consumer(self._dynamodb)
        self.http = TestClient(create_app(self._dynamodb, self._sqs, self._queue_url))

    def new_customer(self) -> dict[str, str]:
        """Create a customer and return the headers that authenticate it."""
        return {"Authorization": f"Bearer {create_customer(self._dynamodb)}"}

    def new_device(self) -> Device:
        return Device(self.http, self.new_customer())

    def deliver_telemetry(self) -> list[int]:
        """Pass queued messages to the consumer, as Lambda would, until none are left.

        Lambda takes up to 10 messages at a time. It deletes the ones that succeeded,
        and the queue delivers the others again. Returns the size of each batch.
        """
        batch_sizes: list[int] = []
        while messages := self._sqs.receive_message(
            QueueUrl=self._queue_url, MaxNumberOfMessages=10
        ).get("Messages", []):
            assert len(batch_sizes) < 100, "The queue never empties"
            batch_sizes.append(len(messages))
            receipts = {
                message.get("MessageId", ""): message.get("ReceiptHandle", "")
                for message in messages
            }
            failed = self._consume(messages)
            for message_id, receipt in receipts.items():
                if message_id in failed:
                    # Stands in for waiting until the visibility timeout has passed.
                    self._sqs.change_message_visibility(
                        QueueUrl=self._queue_url,
                        ReceiptHandle=receipt,
                        VisibilityTimeout=0,
                    )
                else:
                    self._sqs.delete_message(
                        QueueUrl=self._queue_url, ReceiptHandle=receipt
                    )
        return batch_sizes

    def _consume(self, messages: "list[MessageTypeDef]") -> set[str]:
        """Run the consumer on one batch and return the IDs Lambda would retry."""
        self._calls_in_this_batch.clear()
        everything = {message.get("MessageId", "") for message in messages}
        records: list[SQSRecord] = [
            {"messageId": message.get("MessageId", ""), "body": message.get("Body", "")}
            for message in messages
        ]
        try:
            response = self._consumer({"Records": records}, None)
        except Exception:
            return everything
        failed = {item["itemIdentifier"] for item in response["batchItemFailures"]}
        # Lambda retries the whole batch if it doesn't recognise an ID.
        return failed if failed <= everything else everything

    def fail_processing(
        self,
        message_id: str,
        times: int,
        kind: FaultKind = "no connection",
        *,
        on_call: int = 1,
    ) -> None:
        """Make the database fail the next times this message is processed.

        If processing it takes several database calls, on_call says which one fails.
        """
        self._faults[message_id] = Fault(kind, times, on_call)

    def _before_database_call(
        self, params: dict[str, Any], context: dict[str, Any], **_: object
    ) -> None:
        # Finds the message by its ID, wherever that is in the request. This assumes
        # only that the ID is sent to the database unchanged.
        for message_id, fault in self._faults.items():
            if json.dumps(message_id).encode() not in params["body"]:
                continue
            self._calls_in_this_batch[message_id] += 1
            if fault.times_left and (
                self._calls_in_this_batch[message_id] == fault.on_call
            ):
                fault.times_left -= 1
                if fault.kind == "no connection":
                    raise ConnectionClosedError(endpoint_url="dynamodb")
                if fault.kind == "conflict":
                    raise self._dynamodb.exceptions.TransactionCanceledException(
                        {
                            # DynamoDB gives one reason for each write.
                            "CancellationReasons": [
                                {"Code": "None"},
                                {"Code": "TransactionConflict"},
                            ]
                        },
                        "TransactWriteItems",
                    )
                context["lose_the_answer"] = True

    def _after_database_call(self, context: dict[str, Any], **_: object) -> None:
        if context.get("lose_the_answer"):
            raise ConnectionClosedError(endpoint_url="dynamodb")

    def retention_days(self, queue: str) -> float:
        """Return how long a queue keeps a message, as an operator can look up."""
        url = self._sqs.get_queue_url(QueueName=queue)["QueueUrl"]
        attributes = self._sqs.get_queue_attributes(
            QueueUrl=url, AttributeNames=["MessageRetentionPeriod"]
        )["Attributes"]
        return int(attributes["MessageRetentionPeriod"]) / (24 * 60 * 60)

    def take_dead_letters(self) -> list[Any]:
        """Empty the dead-letter queue, as an operator can, and return its messages."""
        url = self._sqs.get_queue_url(QueueName="telemetry-dead-letters")["QueueUrl"]
        dead_letters: list[Any] = []
        while messages := self._sqs.receive_message(
            QueueUrl=url, MaxNumberOfMessages=10
        ).get("Messages", []):
            for message in messages:
                dead_letters.append(json.loads(message.get("Body", "")))
                self._sqs.delete_message(
                    QueueUrl=url, ReceiptHandle=message.get("ReceiptHandle", "")
                )
        return dead_letters

    def lose_the_queue(self) -> None:
        """Make the queue unable to take messages."""
        self._sqs.delete_queue(QueueUrl=self._queue_url)


@pytest.fixture
def fleet() -> Iterator[Fleet]:
    with mock_aws():
        yield Fleet()
