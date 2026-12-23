from collections.abc import Iterator

import boto3
import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from hypothesis import settings
from moto import mock_aws

from fleet_service.api import create_app
from fleet_service.consumer import create_consumer
from fleet_service.setup import create_customer, create_tables, create_telemetry_queue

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

    def send(self, message: dict[str, object]) -> None:
        response = self.try_to_send(message)
        assert response.status_code == 202, response.text

    def state(self) -> dict[str, object]:
        response = self._http.get(f"/devices/{self.id}", headers=self._owner)
        assert response.status_code == 200, response.text
        return response.json()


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
        create_tables(self._dynamodb)
        self._queue_url = create_telemetry_queue(self._sqs)
        self._consumer = create_consumer(self._dynamodb)
        self.http = TestClient(create_app(self._dynamodb, self._sqs, self._queue_url))

    def new_customer(self) -> dict[str, str]:
        """Create a customer and return the headers that authenticate it."""
        return {"Authorization": f"Bearer {create_customer(self._dynamodb)}"}

    def new_device(self) -> Device:
        return Device(self.http, self.new_customer())

    def deliver_telemetry(self) -> None:
        """Pass every queued message to the consumer, as Lambda would.

        Lambda takes up to 10 messages at a time and deletes them only once the
        consumer has returned without an error.
        """
        while messages := self._sqs.receive_message(
            QueueUrl=self._queue_url, MaxNumberOfMessages=10
        ).get("Messages", []):
            self._consumer(
                {
                    "Records": [
                        {
                            "messageId": message.get("MessageId", ""),
                            "body": message.get("Body", ""),
                        }
                        for message in messages
                    ]
                },
                None,
            )
            for message in messages:
                self._sqs.delete_message(
                    QueueUrl=self._queue_url,
                    ReceiptHandle=message.get("ReceiptHandle", ""),
                )

    def lose_the_queue(self) -> None:
        """Make the queue unable to take messages."""
        self._sqs.delete_queue(QueueUrl=self._queue_url)


@pytest.fixture
def fleet() -> Iterator[Fleet]:
    with mock_aws():
        yield Fleet()
