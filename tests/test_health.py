"""What `GET /health` tells a load balancer or an operator."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, Semaphore
from typing import TYPE_CHECKING, Any, cast

import pytest
from botocore.exceptions import ConnectionClosedError
from conftest import Fleet
from fastapi.testclient import TestClient

from fleet_service.api import create_app

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient
    from types_boto3_sqs import SQSClient


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="no header"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown key"),
        pytest.param({"Authorization": "Bearer "}, id="empty key"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_the_health_check_answers_with_or_without_a_secret(
    fleet: Fleet, headers: dict[str, str]
) -> None:
    response = fleet.http.get("/health", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert "WWW-Authenticate" not in response.headers


class Outage:
    """An AWS client that fails every call, and remembers which were made."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.calls.append(name)
        raise ConnectionClosedError(endpoint_url=name)


def test_the_health_check_calls_neither_the_database_nor_the_queue() -> None:
    outage = Outage()
    http = TestClient(
        create_app(
            cast("DynamoDBClient", outage), cast("SQSClient", outage), "no-such-queue"
        )
    )

    response = http.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert outage.calls == []


class HangingDatabase:
    """A database that answers no read until it is released."""

    def __init__(self) -> None:
        self.waiting = Semaphore(0)
        self.released = Event()

    def get_item(self, **_: object) -> dict[str, object]:
        self.waiting.release()
        self.released.wait(timeout=20)
        return {}


def test_the_health_check_answers_while_every_worker_waits_for_the_database() -> None:
    database = HangingDatabase()
    app = create_app(
        cast("DynamoDBClient", database), cast("SQSClient", Outage()), "no-such-queue"
    )
    # One client in a `with` block shares its worker threads between requests, like a
    # server does. There are 40, so the last request has to wait for one.
    with TestClient(app) as http, ThreadPoolExecutor(max_workers=42) as callers:
        stuck = [
            callers.submit(http.get, "/devices", headers={"Authorization": "Bearer x"})
            for _ in range(41)
        ]
        try:
            for _ in range(40):
                assert database.waiting.acquire(timeout=10)
            health = callers.submit(http.get, "/health").result(timeout=5)
        finally:
            database.released.set()

        assert health.status_code == 200
        assert {request.result().status_code for request in stuck} == {401}
