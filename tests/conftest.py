from collections.abc import Iterator

import boto3
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from fleet_service.api import create_app
from fleet_service.setup import create_customer, create_tables


class Fleet:
    """The Fleet Service as the outside world sees it: HTTP, plus customer setup."""

    def __init__(self) -> None:
        # boto3.client is typed for every AWS service, but only DynamoDB's stubs are
        # installed, so Pyright sees the other overloads as unknown.
        self._dynamodb = boto3.client(  # pyright: ignore[reportUnknownMemberType]
            "dynamodb", region_name="eu-west-1"
        )
        create_tables(self._dynamodb)
        self.http = TestClient(create_app(self._dynamodb))

    def new_customer(self) -> dict[str, str]:
        """Create a customer and return the headers that authenticate it."""
        return {"Authorization": f"Bearer {create_customer(self._dynamodb)}"}


@pytest.fixture
def fleet() -> Iterator[Fleet]:
    with mock_aws():
        yield Fleet()
