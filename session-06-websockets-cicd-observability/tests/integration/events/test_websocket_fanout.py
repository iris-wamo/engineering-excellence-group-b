"""Task events from Redis Pub/Sub to WebSocket subscribers, on real Redis and Postgres.

Each "API process" here is what forward_task_events runs in one: its own connection registry
and its own Pub/Sub subscription feeding a TaskEventForwarder.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any, cast

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.redis import create_redis_client
from app.events.consumers import PubSubTaskEventConsumer, run_until_stopped
from app.events.publisher import TaskEventPublisher
from app.events.schemas import TaskEventType
from app.models.enums import ProjectRole, TaskStatus
from app.models.project import Project
from app.models.task import Task
from app.websockets.task_activity import (
    RESUBSCRIBED_CLOSE_CODE,
    ResyncOnSubscribe,
    TaskEventForwarder,
    WebSocketConnectionRegistry,
)
from tests.fixtures.events import make_event
from tests.fixtures.factories import DataFactory


class RecordingSocket:
    """Stands in for a client's WebSocket: keeps every frame the forwarder sends."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.close_code: int | None = None

    async def send_json(self, data: dict[str, Any]) -> None:
        self.frames.append(data)

    async def close(self, code: int = 1000) -> None:
        self.close_code = code


class SharedSession:
    """A sessionmaker stand-in over the test's rolled-back session. The lock keeps the two
    processes' access checks from using the one session at the same time."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.lock = asyncio.Lock()

    def __call__(self) -> "SharedSession":
        return self

    async def __aenter__(self) -> AsyncSession:
        await self.lock.acquire()
        return self.session

    async def __aexit__(self, *_: object) -> None:
        self.lock.release()


StartProcess = Callable[[Project, int], Awaitable[RecordingSocket]]


@pytest.fixture()
async def api_process(
    redis_client: Redis, db_session: AsyncSession
) -> AsyncGenerator[StartProcess, None]:
    """Start an API process's forwarder with one socket subscribed to `project` as `user_id`."""
    sessions = SharedSession(db_session)
    stop = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    opened: list[tuple[WebSocketConnectionRegistry, RecordingSocket]] = []

    async def _start(project: Project, user_id: int) -> RecordingSocket:
        registry = WebSocketConnectionRegistry()
        socket = RecordingSocket()
        connection = registry.add(
            cast(Any, socket), cast(async_sessionmaker[AsyncSession], sessions)
        )
        connection.user_id = user_id
        connection.workspace_id = project.workspace_id
        connection.project_id = project.id
        opened.append((registry, socket))
        ready = asyncio.Event()
        consumer = PubSubTaskEventConsumer(redis_client, TaskEventForwarder(registry))
        tasks.append(asyncio.create_task(consumer.run(stop, ready)))
        await asyncio.wait_for(ready.wait(), timeout=2)
        return socket

    yield _start
    stop.set()
    await asyncio.gather(*tasks)
    # The connections gauge is process-wide; leave it as the app's own registry has it.
    for registry, socket in opened:
        registry.remove(cast(Any, socket))


async def _frames(socket: RecordingSocket, count: int) -> list[dict[str, Any]]:
    for _ in range(100):
        if len(socket.frames) >= count:
            break
        await asyncio.sleep(0.02)
    return socket.frames


async def _project_with_task(factory: DataFactory) -> tuple[Project, Task, Any]:
    # Only a task's assignee may change its status, so the actor holds the task.
    project = await factory.project()
    actor = await factory.member(project, role=ProjectRole.manager)
    task = await factory.task(project, assignee=actor.id)
    return project, task, actor


async def test_two_api_processes_deliver_the_same_event(
    redis_client: Redis, factory: DataFactory, api_process: StartProcess
) -> None:
    project = await factory.project()
    viewer = await factory.member(project)
    first = await api_process(project, viewer.id)
    second = await api_process(project, viewer.id)
    event = make_event(TaskEventType.status_changed).model_copy(
        update={"project_id": project.id, "workspace_id": project.workspace_id}
    )

    await TaskEventPublisher(redis_client).publish(event)

    [on_first] = await _frames(first, 1)
    [on_second] = await _frames(second, 1)
    assert on_first == on_second
    assert on_first["event"]["event_id"] == str(event.event_id)


async def test_status_change_and_assignment_reach_a_subscriber(
    client: AsyncClient, factory: DataFactory, api_process: StartProcess
) -> None:
    project, task, actor = await _project_with_task(factory)
    viewer = await factory.member(project)
    socket = await api_process(project, viewer.id)

    status = await client.patch(
        f"/api/v1/tasks/{task.id}/status", json={"status": "in_progress"}, headers=actor.headers
    )
    assign = await client.post(
        f"/api/v1/tasks/{task.id}/assign", json={"assignee_id": viewer.id}, headers=actor.headers
    )

    assert status.status_code == 200, status.text
    assert assign.status_code == 200, assign.text
    first, second = [frame["event"] for frame in await _frames(socket, 2)]
    assert (first["event_type"], first["data"]) == (
        "task.status_changed",
        {"previous_status": "todo", "new_status": "in_progress"},
    )
    assert (second["event_type"], second["data"]) == (
        "task.assigned",
        {"previous_assignee_id": actor.id, "new_assignee_id": viewer.id},
    )
    assert {first["task_id"], second["task_id"]} == {task.id}
    assert first["actor_id"] == actor.id


async def test_no_event_for_a_change_that_rolled_back(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    db_session: AsyncSession,
    factory: DataFactory,
    api_process: StartProcess,
) -> None:
    project, task, actor = await _project_with_task(factory)
    socket = await api_process(project, actor.id)
    commit = db_session.commit

    async def failing_commit() -> None:
        raise RuntimeError("commit failed")

    monkeypatch.setattr(db_session, "commit", failing_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        await client.patch(
            f"/api/v1/tasks/{task.id}/status", json={"status": "in_progress"}, headers=actor.headers
        )
    monkeypatch.setattr(db_session, "commit", commit)
    await asyncio.sleep(0.2)
    assert socket.frames == []
    await db_session.refresh(task)
    assert task.status == TaskStatus.todo

    # The same subscriber does get the change once it commits, so the silence above was the
    # rollback, not a broken pipeline.
    retry = await client.patch(
        f"/api/v1/tasks/{task.id}/status", json={"status": "in_progress"}, headers=actor.headers
    )
    assert retry.status_code == 200, retry.text
    [frame] = await _frames(socket, 1)
    assert frame["event"]["data"]["new_status"] == "in_progress"


async def test_client_that_missed_events_reloads_current_state_over_rest(
    client: AsyncClient, factory: DataFactory, api_process: StartProcess
) -> None:
    project, task, actor = await _project_with_task(factory)
    # Disconnected: no subscriber while the task moves on, so these events are not replayed.
    for status in ("in_progress", "review"):
        response = await client.patch(
            f"/api/v1/tasks/{task.id}/status", json={"status": status}, headers=actor.headers
        )
        assert response.status_code == 200, response.text

    socket = await api_process(project, actor.id)
    reloaded = await client.get(f"/api/v1/tasks/{task.id}", headers=actor.headers)

    await asyncio.sleep(0.2)
    assert socket.frames == []
    assert reloaded.status_code == 200
    assert reloaded.json()["status"] == "review"


async def test_subscribers_reload_after_the_subscription_breaks(
    redis_client: Redis, db_session: AsyncSession, factory: DataFactory
) -> None:
    project = await factory.project()
    viewer = await factory.member(project)
    registry = WebSocketConnectionRegistry()
    forwarder_redis = create_redis_client(socket_timeout=None, client_name="ws-forwarder-test")
    consumer = ResyncOnSubscribe(
        PubSubTaskEventConsumer(forwarder_redis, TaskEventForwarder(registry)), registry
    )
    stop = asyncio.Event()
    running = asyncio.create_task(run_until_stopped(consumer, stop, retry_delay=0.05))
    socket = RecordingSocket()
    try:
        await _wait_for_subscriber(redis_client, "ws-forwarder-test")
        # Subscribed after the forwarder, like any client of a running API.
        connection = registry.add(
            cast(Any, socket), cast(async_sessionmaker[AsyncSession], SharedSession(db_session))
        )
        connection.user_id, connection.workspace_id = viewer.id, project.workspace_id
        connection.project_id = project.id
        event = make_event().model_copy(
            update={"project_id": project.id, "workspace_id": project.workspace_id}
        )
        await TaskEventPublisher(redis_client).publish(event)
        assert len(await _frames(socket, 1)) == 1
        assert socket.close_code is None

        # Drop the forwarder's Pub/Sub connection, as a Redis restart would.
        for client in await redis_client.client_list(_type="pubsub"):
            if client["name"] == "ws-forwarder-test":
                await redis_client.client_kill_filter(_id=client["id"])

        for _ in range(100):
            if socket.close_code is not None:
                break
            await asyncio.sleep(0.02)
        assert socket.close_code == RESUBSCRIBED_CLOSE_CODE
        assert registry.count == 0
    finally:
        stop.set()
        await running
        await forwarder_redis.aclose()
        registry.remove(cast(Any, socket))


async def _wait_for_subscriber(redis: Redis, name: str) -> None:
    for _ in range(100):
        if any(c["name"] == name for c in await redis.client_list(_type="pubsub")):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"{name} never subscribed")
