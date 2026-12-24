import asyncio
import json
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient, Request, Response
from starlette.requests import ClientDisconnect
from starlette.types import Message

from scripts import demo_showcase


@pytest.mark.parametrize(
    "headers",
    [{}, {"X-TaskFlow-Showcase": "1", "Origin": "https://untrusted.example"}],
)
async def test_run_rejects_requests_outside_showcase_page(headers: dict[str, str]) -> None:
    transport = ASGITransport(app=demo_showcase.app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        response = await client.post("/demo/jobs", headers=headers)
    assert response.status_code == 403


async def test_rejects_database_url_query_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        demo_showcase,
        "settings",
        SimpleNamespace(
            database_url=(
                "postgresql+asyncpg://taskflow@127.0.0.1:5433/taskflow_showcase?host=192.0.2.20"
            ),
            redis_url="redis://127.0.0.1:16379/0",
        ),
    )
    with pytest.raises(RuntimeError, match="isolated showcase PostgreSQL"):
        async with demo_showcase.lifespan(demo_showcase.app):
            pytest.fail("The query override must be rejected before opening an engine.")


@pytest.mark.parametrize("index_fails", [False, True])
async def test_database_stream_reports_each_plan_and_releases_connection(
    monkeypatch: pytest.MonkeyPatch, index_fails: bool
) -> None:
    lock = asyncio.Lock()

    async def execute(sql: str, *_: object) -> None:
        assert lock.locked()
        if index_fails and "CREATE INDEX" in sql:
            raise asyncpg.PostgresError("unpublished database detail")

    connection = SimpleNamespace(execute=execute, terminate=Mock())
    before = {"scan": "Seq Scan", "rows": 42}
    after = {"scan": "Index Only Scan", "rows": 42}
    monkeypatch.setattr(demo_showcase.app.state, "run_lock", lock, raising=False)
    monkeypatch.setattr(demo_showcase.app.state, "database", "unused", raising=False)
    monkeypatch.setattr(demo_showcase.asyncpg, "connect", AsyncMock(return_value=connection))
    monkeypatch.setattr(demo_showcase, "measure", AsyncMock(side_effect=[before, after]))

    transport = ASGITransport(app=demo_showcase.app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        response = await client.post(
            "/demo/database?live=true", headers={"X-TaskFlow-Showcase": "1"}
        )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/x-ndjson"
    events = [json.loads(line) for line in response.text.splitlines()]
    phases = [(event["phase"], event["measurement"]) for event in events if "measurement" in event]
    if index_fails:
        assert phases == [("before", before)]
        assert events[-1] == {"error": "The showcase PostgreSQL query failed."}
    else:
        assert phases == [("before", before), ("after", after)]
        assert events[-1]["result"]["after"] == after
    connection.terminate.assert_called_once()
    assert not lock.locked()


@pytest.mark.parametrize("valid_error", [True, False])
async def test_release_stream_reports_the_actual_read_only_checks(
    monkeypatch: pytest.MonkeyPatch, valid_error: bool
) -> None:
    lock = asyncio.Lock()
    identity = {"version": "dev", "git_sha": "1234567890", "environment": "development"}
    api = AsyncMock()
    api.__aenter__.return_value = api
    api.get.side_effect = [
        Response(200, request=Request("GET", "http://test/version"), json=identity),
        Response(200, json={"items": []}),
        Response(422, json={"error": {"code": "INVALID", "message": "", "details": []}})
        if valid_error
        else Response(422, text="invalid response"),
    ]
    monkeypatch.setattr(demo_showcase.app.state, "run_lock", lock, raising=False)
    monkeypatch.setattr(demo_showcase.httpx, "AsyncClient", lambda **_: api)

    transport = ASGITransport(app=demo_showcase.app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:18765") as client:
        response = await client.post(
            "/demo/releases?live=true", headers={"X-TaskFlow-Showcase": "1"}
        )

    assert response.status_code == 200
    events = [json.loads(line) for line in response.text.splitlines()]
    assert [call.args[0] for call in api.get.await_args_list] == [
        "/version",
        "/api/v1/projects",
        "/api/v1/projects?page=0",
    ]
    assert events[-2]["message"] == "Invalid page returned HTTP 422"
    assert events[-1]["result"]["passed"] is valid_error
    api.__aexit__.assert_awaited_once()
    assert not lock.locked()


@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
async def test_live_response_closes_steps_when_a_client_disconnects_during_send(
    asgi_version: str,
) -> None:
    cleanup = asyncio.Event()
    sending = asyncio.Event()

    async def steps() -> AsyncGenerator[dict[str, Any]]:
        try:
            yield {"message": "First stage"}
        finally:
            cleanup.set()

    async def receive() -> Message:
        await sending.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.body":
            if asgi_version == "2.4":
                raise OSError("Client disconnected")
            sending.set()
            await asyncio.Future[None]()

    response = demo_showcase.LiveDemoResponse(steps())
    scope = {"type": "http", "asgi": {"spec_version": asgi_version}}
    async with asyncio.timeout(2):
        if asgi_version == "2.4":
            with pytest.raises(ClientDisconnect):
                await response(scope, receive, send)
        else:
            await response(scope, receive, send)
    assert cleanup.is_set()


def test_sum_metric_adds_only_samples_with_matching_labels() -> None:
    text = "\n".join(
        [
            "# HELP taskflow_http_requests_total Requests.",
            'taskflow_http_requests_total{method="GET",route="/api/v1/projects",status="200"} 14.0',
            'taskflow_http_requests_total{method="GET",route="/api/v1/projects",status="422"} 3.0',
            'taskflow_http_requests_total{method="POST",route="/api/v1/projects",status="201"} 5.0',
            'taskflow_http_requests_total_created{method="GET",route="/api/v1/projects"} 1.7e9',
            "taskflow_websocket_connections 2.0",
        ]
    )
    route = {"method": "GET", "route": "/api/v1/projects"}
    assert demo_showcase.sum_metric(text, "taskflow_http_requests_total", **route) == 17.0
    assert demo_showcase.sum_metric(text, "taskflow_websocket_connections") == 2.0
    assert demo_showcase.sum_metric(text, "taskflow_missing") == 0.0


def test_loaded_counts_statements_by_what_they_load() -> None:
    statements = [
        "SELECT task.id, task.project_id FROM task WHERE task.id IN ($1, $2)",
        "SELECT project.id AS project_id FROM project WHERE project.id = $1",
        "SELECT project.id AS project_id FROM project WHERE project.id = $1",
        'SELECT "user".id AS user_id FROM "user" WHERE "user".id = $1',
        "SELECT task_1.id, project.id FROM task AS task_1 JOIN project ON project.id = $1",
    ]
    assert demo_showcase.loaded(statements) == {"tasks": 1, "projects": 3, "assignees": 1}
