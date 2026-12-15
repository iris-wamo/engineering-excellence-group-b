from collections.abc import AsyncGenerator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from pymongo.errors import ServerSelectionTimeoutError
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.main import app

HEALTH_URL = "/health"
READY_URL = "/ready"


@pytest.fixture()
def postgres_down() -> Iterator[None]:
    session = MagicMock(spec=AsyncSession)
    session.execute = AsyncMock(
        side_effect=OperationalError(
            "SELECT 1", {}, ConnectionRefusedError("[Errno 111] Connect call failed")
        )
    )

    async def override_get_db() -> AsyncGenerator[Any, None]:
        yield session

    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_get_db
    yield
    if previous is None:
        app.dependency_overrides.pop(get_db, None)
    else:
        app.dependency_overrides[get_db] = previous


@pytest.fixture()
def mongo_down() -> Iterator[None]:
    client = MagicMock()
    client.admin.command = AsyncMock(
        side_effect=ServerSelectionTimeoutError("mongo:27017: [Errno 111] Connection refused")
    )
    with patch("app.api.health.get_mongo_client", return_value=client):
        yield


@pytest.fixture()
def redis_down() -> Iterator[None]:
    client = MagicMock()
    client.ping = AsyncMock(
        side_effect=RedisConnectionError("Error 111 connecting to redis:6379. Connection refused.")
    )
    with patch("app.api.health.get_redis_client", return_value=client):
        yield


async def test_health_succeeds_while_the_application_is_running(client: AsyncClient) -> None:
    response = await client.get(HEALTH_URL)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.usefixtures("postgres_down", "mongo_down", "redis_down")
async def test_health_still_succeeds_when_every_dependency_is_unavailable(
    client: AsyncClient,
) -> None:
    response = await client.get(HEALTH_URL)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_succeeds_when_every_dependency_is_available(client: AsyncClient) -> None:
    response = await client.get(READY_URL)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert {name: dep["status"] for name, dep in body["dependencies"].items()} == {
        "postgres": "ok",
        "mongo": "ok",
        "redis": "ok",
    }


@pytest.mark.parametrize(
    ("outage", "unhealthy"),
    [
        ("postgres_down", "postgres"),
        ("mongo_down", "mongo"),
        ("redis_down", "redis"),
    ],
)
async def test_ready_fails_and_names_the_unavailable_dependency(
    client: AsyncClient, request: pytest.FixtureRequest, outage: str, unhealthy: str
) -> None:
    request.getfixturevalue(outage)

    response = await client.get(READY_URL)

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["dependencies"][unhealthy]["status"] == "unavailable"
    # The error says what went wrong, and the other dependencies are still reported
    assert body["dependencies"][unhealthy]["error"]
    assert [
        name for name, dep in body["dependencies"].items() if dep["status"] == "unavailable"
    ] == [unhealthy]


async def test_ready_succeeds_again_after_redis_recovers(client: AsyncClient) -> None:
    with patch("app.api.health.get_redis_client") as broken_redis:
        broken_redis.return_value.ping = AsyncMock(side_effect=RedisConnectionError("down"))
        during = await client.get(READY_URL)

    after = await client.get(READY_URL)

    assert during.status_code == 503
    assert during.json()["dependencies"]["redis"]["status"] == "unavailable"
    assert after.status_code == 200
    assert after.json()["dependencies"]["redis"]["status"] == "ok"
