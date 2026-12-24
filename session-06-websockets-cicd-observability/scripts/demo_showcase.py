"""Loopback presenter console for the isolated Session 06 showcase stack."""

import asyncio
import json
import re
import secrets
import time
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, Sequence
from contextlib import aclosing, asynccontextmanager, contextmanager
from pathlib import Path
from statistics import median, quantiles
from typing import Annotated, Any
from urllib.parse import urlencode

import asyncpg
import httpx
from anyio import CancelScope
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from redis.exceptions import RedisError
from sqlalchemy import event, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import selectinload
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import Receive, Scope, Send
from websockets.asyncio import client as ws_client
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.cache.task_summary_cache import summary_key
from app.core.config import settings
from app.db.redis import create_redis_client
from app.models.project import Project
from app.models.task import Task
from app.models.user import User
from app.services.task_service import TaskService
from scripts.demo_end_to_end import (
    WORKSPACE_ID,
    cache_version,
    setup,
    timed,
    wait_for_notification,
)
from scripts.load_test import Results, _client

API = "http://127.0.0.1:18000"
GRAFANA = "http://127.0.0.1:13000"
FLOWER = "http://127.0.0.1:15555"
ASSETS = Path(__file__).with_name("showcase")
REQUEST_ID_PATTERN = r"^[a-zA-Z0-9-]{1,64}$"
TASK_COUNT = 50_000
COUNT_SQL = """
SELECT count(*) FROM pg_temp.showcase_task
WHERE status = 'in_progress' AND priority = 'high'
""".strip()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    database = make_url(str(settings.database_url))
    if (
        database.host != "127.0.0.1"
        or database.port != 5433
        or database.database != "taskflow_showcase"
        or database.query
        or str(settings.redis_url) != "redis://127.0.0.1:16379/0"
    ):
        raise RuntimeError("Use the isolated showcase PostgreSQL and Redis addresses.")
    app.state.engine = create_async_engine(database, connect_args={"timeout": 5})
    app.state.database = database.set(drivername="postgresql").render_as_string(hide_password=False)
    app.state.run_lock = asyncio.Lock()
    try:
        yield
    finally:
        await app.state.engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
app.mount("/assets", StaticFiles(directory=ASSETS), name="assets")


async def live_run(request: Request) -> AsyncIterator[None]:
    origin = request.headers.get("origin")
    if request.headers.get("x-taskflow-showcase") != "1" or (
        origin and origin != f"http://{request.headers.get('host')}"
    ):
        raise HTTPException(403, "Run demos from the local showcase page.")
    lock = request.app.state.run_lock
    if lock.locked():
        raise HTTPException(409, "A demo is already running.")
    async with lock:
        with demo_errors():
            yield


@contextmanager
def demo_errors() -> Iterator[None]:
    try:
        yield
    except httpx.HTTPStatusError as error:
        raise HTTPException(
            502, f"A local service returned HTTP {error.response.status_code}."
        ) from error
    except (httpx.RequestError, OSError, TimeoutError) as error:
        raise HTTPException(503, "A showcase service is unavailable or timed out.") from error
    except RedisError as error:
        raise HTTPException(503, "The showcase Redis cache is unavailable.") from error
    except (asyncpg.PostgresError, SQLAlchemyError) as error:
        raise HTTPException(503, "The showcase PostgreSQL query failed.") from error


@app.get("/")
async def page() -> FileResponse:
    return FileResponse(ASSETS / "index.html", headers={"Cache-Control": "no-store"})


async def measure(connection: asyncpg.Connection) -> dict[str, Any]:
    explain = f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) {COUNT_SQL}"
    await connection.fetchval(explain)
    runs = [json.loads(await connection.fetchval(explain))[0] for _ in range(5)]
    durations = [run["Execution Time"] for run in runs]
    middle = median(durations)
    plan = runs[durations.index(middle)]
    node = plan["Plan"]["Plans"][0]
    return {
        "ms": middle,
        "scan": node["Node Type"],
        "rows": await connection.fetchval(COUNT_SQL),
        "samples_ms": durations,
        "plan": plan,
    }


async def database_connection(request: Request) -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(request.app.state.database, timeout=5, command_timeout=10)
    try:
        yield connection
    finally:
        connection.terminate()


async def database_steps(connection: asyncpg.Connection) -> AsyncGenerator[dict[str, Any]]:
    yield {"phase": "before", "message": "Preparing the 50,000-row temporary fixture…"}
    await connection.execute("""
        CREATE TEMP TABLE showcase_task (
            id int NOT NULL, status text NOT NULL, priority text NOT NULL
        )
    """)
    await connection.execute(
        """
        INSERT INTO pg_temp.showcase_task
        SELECT id,
               CASE WHEN id % 3 = 0 THEN 'in_progress' ELSE 'todo' END,
               CASE WHEN id % 4 = 0 THEN 'high' ELSE 'medium' END
        FROM generate_series(1, $1::int) AS id
        """,
        TASK_COUNT,
    )
    await connection.execute("VACUUM (ANALYZE) pg_temp.showcase_task")
    yield {"phase": "before", "message": "Running EXPLAIN ANALYZE without an index…"}
    before = await measure(connection)
    yield {"phase": "before", "measurement": before}
    yield {"phase": "after", "message": "Creating the index on the same temporary table…"}
    await connection.execute("""
        CREATE INDEX ON pg_temp.showcase_task (status, priority, id DESC)
    """)
    yield {"phase": "after", "message": "Running the same query with the index available…"}
    after = await measure(connection)
    yield {"phase": "after", "measurement": after}
    if before["rows"] != after["rows"]:
        raise HTTPException(502, "The two runs returned different row counts.")
    yield {"result": {"before": before, "after": after, "tasks": TASK_COUNT, "sql": COUNT_SQL}}


async def stream_steps(steps: AsyncGenerator[dict[str, Any]]) -> AsyncGenerator[str]:
    try:
        with demo_errors():
            async with aclosing(steps):
                async for step in steps:
                    yield json.dumps(step) + "\n"
    except HTTPException as error:
        yield json.dumps({"error": error.detail}) + "\n"


class LiveDemoResponse(StreamingResponse):
    def __init__(self, steps: AsyncGenerator[dict[str, Any]]) -> None:
        self.stream = stream_steps(steps)
        super().__init__(
            self.stream,
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-store"},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A disconnect during send leaves Starlette's async iterator suspended.
            with CancelScope(shield=True):
                await self.stream.aclose()


async def demo_response(steps: AsyncGenerator[dict[str, Any]], live: bool) -> Response:
    if live:
        return LiveDemoResponse(steps)
    async with aclosing(steps):
        async for step in steps:
            if "result" in step:
                return JSONResponse(step["result"])
    raise HTTPException(502, "The demo did not finish.")


@app.post("/demo/database", dependencies=[Depends(live_run, scope="request")])
async def database_comparison(
    connection: Annotated[asyncpg.Connection, Depends(database_connection, scope="request")],
    live: bool = False,
) -> Response:
    return await demo_response(database_steps(connection), live)


async def read_summary(api: httpx.AsyncClient) -> tuple[dict[str, Any], float]:
    response, duration = await timed(api.get("/api/v1/tasks/summary?external_delay=0"))
    response.raise_for_status()
    return dict(response.json()), duration


@app.post("/demo/jobs", dependencies=[Depends(live_run, scope="request")])
async def run_jobs(request: Request, live: bool = False) -> Response:
    return await demo_response(job_steps(request), live)


async def job_steps(request: Request) -> AsyncGenerator[dict[str, Any]]:
    engine = request.app.state.engine
    yield {"message": "Creating a task for the demo…"}
    async with (
        httpx.AsyncClient(base_url=API, timeout=8, trust_env=False) as api,
        create_redis_client() as redis,
    ):
        demo = await setup(api, engine, due_today=False)
        task_id = demo["task_id"]
        yield {"message": f"Task #{task_id} created. Checking Redis for its workspace summary…"}
        cache = await cache_version(redis)
        key = summary_key(WORKSPACE_ID, cache)
        if await redis.exists(key):
            raise HTTPException(409, "The summary was already cached. Run again with a fresh task.")
        first, miss_ms = await read_summary(api)
        first_ttl = await redis.pttl(key)
        if first_ttl <= 0:
            raise HTTPException(502, "The first summary read did not populate Redis.")
        yield {
            "message": f"Cache miss · {miss_ms:.2f} ms",
            "detail": f"GET /api/v1/tasks/summary stored cache version {cache} "
            f"with {first_ttl} ms left on its TTL.",
        }
        second, hit_ms = await read_summary(api)
        second_ttl = await redis.pttl(key)
        if not (
            first["assigned_count"] == second["assigned_count"]
            and 0 < second_ttl <= first_ttl
            and cache == await cache_version(redis)
        ):
            raise HTTPException(502, "Could not verify the cache miss and hit in Redis.")

        yield {
            "message": f"Cache hit · {hit_ms:.2f} ms",
            "detail": f"Same cache version {cache}. Remaining TTL {second_ttl} ms.",
        }
        yield {"message": f"Assigning task #{task_id}…"}
        assignment, assign_ms = await timed(
            api.post(
                f"/api/v1/tasks/{task_id}/assign",
                headers=demo["users"]["manager"]["headers"],
                json={"assignee_id": demo["users"]["developer"]["id"]},
            )
        )
        assignment.raise_for_status()
        request_id = assignment.headers.get("x-request-id")
        yield {
            "message": f"Assignment returned HTTP {assignment.status_code} · {assign_ms:.2f} ms",
            "detail": f"POST /api/v1/tasks/{task_id}/assign · Request ID {request_id or 'missing'}",
        }
        updated_version = await cache_version(redis)
        updated, _ = await read_summary(api)
        if updated_version <= cache or updated["assigned_count"] != first["assigned_count"] + 1:
            raise HTTPException(502, "The refreshed summary did not confirm the assignment.")

        yield {
            "message": "Cache invalidated and refreshed",
            "detail": f"Version {cache} → {updated_version} · Assigned tasks "
            f"{first['assigned_count']} → {updated['assigned_count']}",
        }
        yield {"message": "Waiting for Celery to update the notification…"}
        status = "not observed"
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            notification = await wait_for_notification(engine, task_id, "TASK_ASSIGNED", 0)
            if notification is not None and notification.status != status:
                status = notification.status
                yield {"message": f"Notification {status}", "detail": f"Task #{task_id}"}
                if status != "pending":
                    break
            await asyncio.sleep(0.25)

    if status in {"not observed", "pending"}:
        yield {"message": f"Worker observation window ended · Notification {status}"}
    yield {
        "result": {
            "task_id": task_id,
            "request_id": request_id,
            "miss_ms": miss_ms,
            "hit_ms": hit_ms,
            "assign_ms": assign_ms,
            "notification_status": status,
            "assigned_before": first["assigned_count"],
            "assigned_after": updated["assigned_count"],
            "cache_version_before": cache,
            "cache_version_after": updated_version,
            "ttl_ms": [first_ttl, second_ttl],
            "flower_url": FLOWER,
        }
    }


@app.post("/demo/traces", dependencies=[Depends(live_run, scope="request")])
async def find_trace(
    request_id: Annotated[str | None, Query(pattern=REQUEST_ID_PATTERN)] = None,
    live: bool = False,
) -> Response:
    return await demo_response(trace_steps(request_id), live)


async def trace_steps(request_id: str | None) -> AsyncGenerator[dict[str, Any]]:
    if request_id is None:
        yield {"message": "Sending a new project-list request…"}
        async with httpx.AsyncClient(base_url=API, timeout=5, trust_env=False) as api:
            response = await api.get("/api/v1/projects")
            response.raise_for_status()
            request_id = response.headers.get("x-request-id")
    if not request_id or not re.fullmatch(REQUEST_ID_PATTERN, request_id):
        raise HTTPException(502, "TaskFlow did not return a usable request ID.")

    yield {"message": "Searching Loki for the request log…", "detail": f"Request ID {request_id}"}
    query = f'{{service="api", logger="app.requests"}} | json | request_id = "{request_id}"'
    start = time.time_ns() - 300_000_000_000
    deadline = time.monotonic() + 15
    log = None
    trace_id = None
    async with httpx.AsyncClient(base_url=GRAFANA, timeout=4, trust_env=False) as grafana:
        while time.monotonic() < deadline:
            if log is None:
                logs = await grafana.get(
                    "/api/datasources/proxy/uid/loki/loki/api/v1/query_range",
                    params={"query": query, "start": start, "limit": 1},
                )
                logs.raise_for_status()
                matches = logs.json()["data"]["result"]
                if matches:
                    log = json.loads(matches[0]["values"][0][1])
                    yield {"message": "Matching request log found", "detail": log.get("message")}
                    trace_id = log.get("trace_id")
                    if not trace_id or not re.fullmatch(r"[a-f0-9]{32}", trace_id):
                        raise HTTPException(502, f"Loki found no usable trace ID for {request_id}.")
                    yield {"message": "Looking up the trace in Tempo…", "detail": trace_id}
            if trace_id is not None:
                trace = await grafana.get(f"/api/datasources/proxy/uid/tempo/api/traces/{trace_id}")
                if trace.status_code == 200:
                    yield {"message": "Trace confirmed in Tempo", "detail": trace_id}
                    yield {
                        "result": {
                            "request_id": request_id,
                            "trace_id": trace_id,
                            "log": log,
                            "grafana_url": f"{GRAFANA}/explore?"
                            + urlencode(
                                {
                                    "schemaVersion": 1,
                                    "panes": json.dumps(
                                        {
                                            "trace": {
                                                "datasource": "tempo",
                                                "queries": [
                                                    {
                                                        "refId": "A",
                                                        "queryType": "traceql",
                                                        "query": trace_id,
                                                    }
                                                ],
                                                "range": {"from": "now-15m", "to": "now"},
                                            },
                                        }
                                    ),
                                }
                            ),
                        }
                    }
                    return
                if trace.status_code != 404:
                    trace.raise_for_status()
            await asyncio.sleep(0.5)
    evidence = (
        "Loki found the log, but Tempo did not return its trace."
        if log
        else ("Loki did not return a matching log. Check Alloy and try again.")
    )
    raise HTTPException(504, f"{evidence} Request ID {request_id}.")


@app.post("/demo/releases", dependencies=[Depends(live_run, scope="request")])
async def verify_release(live: bool = False) -> Response:
    return await demo_response(release_steps(), live)


async def release_steps() -> AsyncGenerator[dict[str, Any]]:
    async with httpx.AsyncClient(base_url=API, timeout=5, trust_env=False) as api:
        yield {"message": "Reading the identity of the running build…", "detail": "GET /version"}
        version = await api.get("/version")
        version.raise_for_status()
        identity = version.json()
        yield {
            "message": f"Build {identity['version']} · {identity['environment']}",
            "detail": identity["git_sha"],
        }
        yield {"message": "Checking the project list…", "detail": "GET /api/v1/projects"}
        projects = await api.get("/api/v1/projects")
        yield {"message": f"Project list returned HTTP {projects.status_code}"}
        yield {
            "message": "Checking the validation error contract…",
            "detail": "GET /api/v1/projects?page=0",
        }
        invalid = await api.get("/api/v1/projects?page=0")
        try:
            body = invalid.json() if invalid.status_code == 422 else None
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        valid_error = isinstance(error, dict) and {"code", "message", "details"} <= error.keys()
        yield {
            "message": f"Invalid page returned HTTP {invalid.status_code}",
            "detail": "Error envelope verified."
            if valid_error
            else "Expected error envelope missing.",
        }
        yield {
            "result": {
                "version": identity["version"],
                "revision": identity["git_sha"],
                "environment": identity["environment"],
                "projects_status": projects.status_code,
                "invalid_status": invalid.status_code,
                "passed": projects.status_code == 200
                and invalid.status_code == 422
                and valid_error,
            }
        }


WS_URL = "ws://127.0.0.1:18000/api/v1/ws/task-activity"
DASHBOARD = f"{GRAFANA}/d/taskflow-overview?from=now-15m&to=now"


async def metric_values(api: httpx.AsyncClient, name: str, **labels: str) -> float:
    """Sum one metric's samples on the API's /metrics, filtered by exact label values."""
    response = await api.get("/metrics")
    response.raise_for_status()
    return sum_metric(response.text, name, **labels)


def sum_metric(text: str, name: str, **labels: str) -> float:
    total = 0.0
    for line in text.splitlines():
        match = re.fullmatch(rf"{re.escape(name)}(?:\{{(.*)\}})? (\S+)", line)
        if match is None:
            continue
        found = dict(re.findall(r'(\w+)="([^"]*)"', match.group(1) or ""))
        if all(found.get(key) == value for key, value in labels.items()):
            total += float(match.group(2))
    return total


async def receive_json(socket: ClientConnection) -> dict[str, Any]:
    return dict(json.loads(await asyncio.wait_for(socket.recv(), timeout=5)))


def ws_connect(**options: Any) -> Any:
    return ws_client.connect(WS_URL, open_timeout=5, proxy=None, **options)


@app.post("/demo/websockets", dependencies=[Depends(live_run, scope="request")])
async def run_websockets(request: Request, live: bool = False) -> Response:
    return await demo_response(websocket_steps(request), live)


async def websocket_steps(request: Request) -> AsyncGenerator[dict[str, Any]]:
    engine = request.app.state.engine
    checks: list[dict[str, Any]] = []

    def check(name: str, expected: str, observed: str) -> dict[str, Any]:
        checks.append(
            {
                "name": name,
                "expected": expected,
                "observed": observed,
                "passed": observed == expected,
            }
        )
        return {"message": f"{name} · {observed}", "detail": f"Expected {expected}"}

    yield {"message": "Creating a manager and a project for the demo…"}
    async with httpx.AsyncClient(base_url=API, timeout=8, trust_env=False) as api:
        demo = await setup(api, engine, due_today=False)
        token = demo["users"]["manager"]["headers"]["Authorization"].removeprefix("Bearer ")
        project_id = demo["project_id"]
        async with engine.connect() as connection:
            other = await connection.scalar(
                select(Project.id)
                .where(Project.workspace_id == WORKSPACE_ID, Project.id != project_id)
                .order_by(Project.id.desc())
                .limit(1)
            )
        # A project from an earlier run belongs to other users; without one, use an unknown ID.
        forbidden_id = other or 2_147_483_647
        before = await metric_values(api, "taskflow_websocket_connections")
        yield {"message": "Opening the task-activity WebSocket…", "detail": WS_URL}

        async with ws_connect() as socket:
            ready = await receive_json(socket)
            started = time.perf_counter()
            await socket.send(json.dumps({"type": "authenticate", "token": token}))
            authenticated = await receive_json(socket)
            auth_ms = (time.perf_counter() - started) * 1000
            yield check(
                "Valid token in the first message", "authenticated", str(authenticated.get("type"))
            )
            await socket.send(json.dumps({"type": "subscribe", "project_id": project_id}))
            subscribed = await receive_json(socket)
            yield check(
                f"Subscribe to own project #{project_id}", "subscribed", str(subscribed.get("type"))
            )
            during = await metric_values(api, "taskflow_websocket_connections")
            yield {
                "message": f"Open connections on the API · {during:g}",
                "detail": "taskflow_websocket_connections from /metrics",
            }
            await socket.send(json.dumps({"type": "subscribe", "project_id": forbidden_id}))
            forbidden = await receive_json(socket)
            yield check(
                f"Subscribe to project #{forbidden_id} without a role",
                "PROJECT_FORBIDDEN",
                str(forbidden.get("code")),
            )
            await socket.send(json.dumps({"type": "subscribe", "padding": "x" * 5000}))
            too_large = await receive_json(socket)
            yield check("Send a 5 KB message", "MESSAGE_TOO_LARGE", str(too_large.get("code")))

        async with ws_connect() as socket:
            await receive_json(socket)
            await socket.send(json.dumps({"type": "authenticate", "token": "not-a-token"}))
            try:
                await receive_json(socket)
                observed = "no close"
            except ConnectionClosed as closed:
                observed = f"close {closed.rcvd.code if closed.rcvd else 'none'}"
        yield check("Authenticate with an invalid token", "close 4401", observed)

        try:
            async with ws_connect(origin="http://untrusted.example"):
                observed = "accepted"
        except InvalidStatus as refused:
            observed = f"HTTP {refused.response.status_code}"
        yield check("Connect from an untrusted Origin", "HTTP 403", observed)

        async with ws_connect() as socket:
            await receive_json(socket)
            codes = []
            for _ in range(31):
                await socket.send(json.dumps({"type": "noop"}))
                codes.append((await receive_json(socket)).get("code"))
        yield check("Send 31 messages within 10 seconds", "RATE_LIMITED", str(codes[-1]))

        await asyncio.sleep(0.3)
        after = await metric_values(api, "taskflow_websocket_connections")
        yield {"message": f"All sockets closed · open connections {after:g}"}
    yield {
        "result": {
            "ready": ready.get("requires"),
            "auth_ms": auth_ms,
            "workspace_id": authenticated.get("workspace_id"),
            "project_id": project_id,
            "connections": [before, during, after],
            "checks": checks,
            "passed": all(item["passed"] for item in checks),
            "grafana_url": DASHBOARD,
        }
    }


LOAD_ROUTE = "/api/v1/projects"
LOAD_CLIENTS = 20
LOAD_SECONDS = 10
P95_TARGET_MS = 200.0
ERROR_TARGET = 0.01


def percentiles(latencies: list[float]) -> tuple[float, float, float]:
    cuts = quantiles(latencies, n=100)
    return cuts[49] * 1000, cuts[94] * 1000, cuts[98] * 1000


@app.post("/demo/load", dependencies=[Depends(live_run, scope="request")])
async def run_load(live: bool = False) -> Response:
    return await demo_response(load_steps(), live)


async def load_steps() -> AsyncGenerator[dict[str, Any]]:
    async with httpx.AsyncClient(base_url=API, timeout=5, trust_env=False) as api:
        counted_before = await metric_values(
            api, "taskflow_http_requests_total", method="GET", route=LOAD_ROUTE
        )
        yield {
            "message": f"Starting {LOAD_CLIENTS} clients for {LOAD_SECONDS} s…",
            "detail": f"GET {LOAD_ROUTE} · target p95 ≤ {P95_TARGET_MS:.0f} ms, errors ≤ 1%",
        }
        results = Results()
        deadline = time.perf_counter() + LOAD_SECONDS
        limits = httpx.Limits(max_connections=LOAD_CLIENTS)
        async with httpx.AsyncClient(timeout=10, limits=limits, trust_env=False) as client:
            load = asyncio.gather(
                *(_client(client, API + LOAD_ROUTE, deadline, results) for _ in range(LOAD_CLIENTS))
            )
            started = time.perf_counter()
            try:
                while not load.done():
                    await asyncio.wait([load], timeout=1)
                    seen = list(results.latencies)
                    elapsed = time.perf_counter() - started
                    if len(seen) >= 2:
                        yield {
                            "message": f"{len(seen):,} responses · {len(seen) / elapsed:.0f} req/s",
                            "detail": f"p95 so far {percentiles(seen)[1]:.1f} ms · "
                            f"errors {results.server_errors + results.failed}",
                        }
                await load
            finally:
                load.cancel()
        requests = len(results.latencies)
        if requests < 2:
            raise HTTPException(502, "The API returned too few responses to measure.")
        p50, p95, p99 = percentiles(results.latencies)

        yield {"message": "Comparing with the API's own request counter…", "detail": "/metrics"}
        await asyncio.sleep(0.5)
        counted = (
            await metric_values(api, "taskflow_http_requests_total", method="GET", route=LOAD_ROUTE)
            - counted_before
        )
        yield {
            "message": f"API counted {counted:,.0f} requests",
            "detail": f"Clients sent {requests:,}",
        }

    yield {"message": "Waiting for Prometheus to scrape the API…", "detail": "Scrape interval 5 s"}
    await asyncio.sleep(6)
    query = (
        "histogram_quantile(0.95, sum by (le) (rate("
        f'taskflow_http_request_duration_seconds_bucket{{route="{LOAD_ROUTE}"}}[30s])))'
    )
    async with httpx.AsyncClient(base_url=GRAFANA, timeout=4, trust_env=False) as grafana:
        response = await grafana.get(
            "/api/datasources/proxy/uid/prometheus/api/v1/query", params={"query": query}
        )
        response.raise_for_status()
        samples = response.json()["data"]["result"]
    prometheus_p95 = float(samples[0]["value"][1]) * 1000 if samples else None
    yield {
        "message": "Prometheus p95 "
        + (f"{prometheus_p95:.1f} ms" if prometheus_p95 is not None else "not available yet"),
        "detail": query,
    }
    yield {
        "result": {
            "route": LOAD_ROUTE,
            "clients": LOAD_CLIENTS,
            "seconds": LOAD_SECONDS,
            "requests": requests,
            "rps": requests / LOAD_SECONDS,
            "p50_ms": p50,
            "p95_ms": p95,
            "p99_ms": p99,
            "errors": results.server_errors + results.failed,
            "error_rate": results.error_rate,
            "client_errors": results.client_errors,
            "p95_target_ms": P95_TARGET_MS,
            "error_target": ERROR_TARGET,
            "server_counted": counted,
            "prometheus_p95_ms": prometheus_p95,
            "grafana_url": DASHBOARD,
        }
    }


FIXTURE_PROJECTS = 25
FIXTURE_TASKS = 100


@contextmanager
def counting(connection: AsyncConnection) -> Iterator[list[str]]:
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        statements.append(" ".join(statement.split()))

    event.listen(connection.sync_connection, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(connection.sync_connection, "before_cursor_execute", record)


def grouped(statements: list[str]) -> list[dict[str, Any]]:
    return [{"sql": sql, "times": times} for sql, times in Counter(statements).items()]


def loaded(statements: list[str]) -> dict[str, int]:
    """Count statements by what they load, read from each statement's FROM clause."""
    kinds = Counter[str]()
    for sql in statements:
        clause = sql.split(" FROM ", 1)[-1]
        if clause.startswith('"user"'):
            kinds["assignees"] += 1
        elif re.search(r"\bproject\b", clause):
            kinds["projects"] += 1
        else:
            kinds["tasks"] += 1
    return {kind: kinds[kind] for kind in ("tasks", "projects", "assignees")}


def describe(kinds: dict[str, int]) -> str:
    return " · ".join(f"{count} for {kind}" for kind, count in kinds.items())


@app.post("/demo/queries", dependencies=[Depends(live_run, scope="request")])
async def run_queries(request: Request, live: bool = False) -> Response:
    return await demo_response(query_steps(request.app.state.engine), live)


async def query_steps(engine: AsyncEngine) -> AsyncGenerator[dict[str, Any]]:
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            session = AsyncSession(
                bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
            )
            yield {
                "message": f"Creating {FIXTURE_TASKS} tasks across {FIXTURE_PROJECTS} projects "
                f"and {FIXTURE_PROJECTS} assignees…",
                "detail": "Inside one transaction that is rolled back at the end",
            }
            suffix = secrets.token_hex(4)
            projects = [
                Project(
                    name=f"Fixture {i}", slug=f"fixture-{suffix}-{i}", workspace_id=WORKSPACE_ID
                )
                for i in range(FIXTURE_PROJECTS)
            ]
            users = [
                User(name=f"Fixture {i}", email=f"fixture-{suffix}-{i}@example.test")
                for i in range(FIXTURE_PROJECTS)
            ]
            session.add_all([*projects, *users])
            await session.flush()
            tasks = [
                Task(
                    title=f"Fixture task {i}",
                    workspace_id=WORKSPACE_ID,
                    project_id=projects[i % FIXTURE_PROJECTS].id,
                    assignee_id=users[i % FIXTURE_PROJECTS].id,
                )
                for i in range(FIXTURE_TASKS)
            ]
            session.add_all(tasks)
            await session.flush()
            ids = [task.id for task in tasks]
            session.expunge_all()

            def read_relationships(_: Any, rows: Sequence[Task]) -> None:
                for row in rows:
                    _ = row.project.name, row.assignee.name if row.assignee else None

            yield {"message": "Reading each task's project and assignee with lazy loading…"}
            with counting(connection) as lazy:
                rows = (await session.scalars(select(Task).where(Task.id.in_(ids)))).all()
                await session.run_sync(read_relationships, rows)
            yield {
                "message": f"Lazy loading ran {len(lazy)} SQL statements",
                "detail": describe(loaded(lazy)),
            }
            session.expunge_all()

            yield {"message": "Reading the same tasks with selectinload()…"}
            with counting(connection) as eager:
                rows = (
                    await session.scalars(
                        select(Task)
                        .where(Task.id.in_(ids))
                        .options(selectinload(Task.project), selectinload(Task.assignee))
                    )
                ).all()
                await session.run_sync(read_relationships, rows)
            yield {
                "message": f"selectinload() ran {len(eager)} SQL statements",
                "detail": describe(loaded(eager)),
            }
            session.expunge_all()

            yield {
                "message": "Listing tasks through the real service at two page sizes…",
                "detail": "TaskService.list_tasks · GET /api/v1/tasks",
            }
            endpoint = []
            for page_size in (10, FIXTURE_TASKS):
                with counting(connection) as statements:
                    await TaskService.list_tasks(
                        session, page=1, page_size=page_size, workspace_id=WORKSPACE_ID
                    )
                endpoint.append(len(statements))
            yield {
                "message": f"Real endpoint · {endpoint[0]} statements for 10 tasks, "
                f"{endpoint[1]} for {FIXTURE_TASKS}"
            }
            await session.close()
        finally:
            await transaction.rollback()
    yield {"message": "Fixture rolled back · nothing was saved"}
    yield {
        "result": {
            "tasks": FIXTURE_TASKS,
            "projects": FIXTURE_PROJECTS,
            "assignees": FIXTURE_PROJECTS,
            "lazy": {"count": len(lazy), "loaded": loaded(lazy), "statements": grouped(lazy)},
            "eager": {"count": len(eager), "loaded": loaded(eager), "statements": grouped(eager)},
            "endpoint": endpoint,
        }
    }
