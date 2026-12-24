"""What `GET /health` tells a load balancer or an operator."""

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
        pytest.param(None, id="no secret"),
        pytest.param({}, id="no header"),
        pytest.param({"Authorization": "Bearer not-a-real-key"}, id="unknown key"),
        pytest.param({"Authorization": "Bearer "}, id="empty key"),
        pytest.param({"Authorization": "Basic bm90OmJlYXJlcg=="}, id="wrong scheme"),
    ],
)
def test_the_health_check_answers_with_or_without_a_secret(
    fleet: Fleet, headers: dict[str, str] | None
) -> None:
    if headers is None:
        response = fleet.http.get("/health")
    else:
        response = fleet.http.get("/health", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert "WWW-Authenticate" not in response.headers


class NothingWorks:
    """An AWS client that fails every call, the way an outage does."""

    def __getattr__(self, name: str) -> Any:
        raise ConnectionClosedError(endpoint_url=name)


def test_the_health_check_answers_when_the_database_and_the_queue_are_down() -> None:
    """It reads nothing, so it still says the service is running."""
    http = TestClient(
        create_app(
            cast("DynamoDBClient", NothingWorks()),
            cast("SQSClient", NothingWorks()),
            "no-such-queue",
        )
    )

    response = http.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
