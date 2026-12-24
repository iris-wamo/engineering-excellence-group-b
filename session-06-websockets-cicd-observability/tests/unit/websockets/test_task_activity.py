import asyncio
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any, cast
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.types import Message

from app.auth.security import create_access_token
from app.db.session import get_sessionmaker
from app.events.schemas import TaskEvent, TaskEventType
from app.main import app
from app.models.enums import ProjectRole
from app.repositories.membership_repository import MembershipRepository
from app.repositories.project_repository import ProjectRepository
from app.repositories.user_repository import UserRepository
from app.repositories.workspace_repository import WorkspaceRepository
from app.websockets import task_activity
from app.websockets.task_activity import (
    TaskEventForwarder,
    connection_gauge,
    connection_registry,
)
from tests.fixtures.auth import expired_token_for
from tests.fixtures.events import make_event


@dataclass
class AuthorizationState:
    users: dict[int, Any] = field(default_factory=dict)
    workspaces: set[int] = field(default_factory=lambda: {1})
    workspace_members: set[tuple[int, int]] = field(default_factory=set)
    projects: dict[int, int] = field(default_factory=dict)
    project_members: set[tuple[int, int]] = field(default_factory=set)

    def add_user(self, user_id: int, workspace_id: int) -> None:
        self.users[user_id] = type("FakeUser", (), {"id": user_id, "is_active": True})()
        self.workspace_members.add((user_id, workspace_id))

    def add_project(self, project_id: int, workspace_id: int) -> None:
        self.projects[project_id] = workspace_id


class MockSessionContext:
    async def __aenter__(self) -> AsyncMock:
        return AsyncMock(spec=AsyncSession)

    async def __aexit__(self, *_: Any) -> None:
        return None


class MockSessionFactory:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> MockSessionContext:
        self.calls += 1
        return MockSessionContext()


@pytest.fixture
def authorization_state(monkeypatch: pytest.MonkeyPatch) -> AuthorizationState:
    state = AuthorizationState()

    async def get_user(_db: Any, user_id: int) -> Any:
        return state.users.get(user_id)

    async def get_workspace(_db: Any, workspace_id: int) -> Any:
        if workspace_id not in state.workspaces:
            return None
        return type("FakeWorkspace", (), {"id": workspace_id})()

    async def is_workspace_member(_db: Any, *, workspace_id: int, user_id: int) -> bool:
        return (user_id, workspace_id) in state.workspace_members

    async def get_user_workspaces(_db: Any, user_id: int) -> list[Any]:
        return [
            type("FakeWorkspace", (), {"id": workspace_id})()
            for member_id, workspace_id in state.workspace_members
            if member_id == user_id
        ]

    async def get_project(_db: Any, project_id: int, workspace_id: int | None = None) -> Any:
        resolved_workspace_id = state.projects.get(project_id)
        if resolved_workspace_id is None or (
            workspace_id is not None and resolved_workspace_id != workspace_id
        ):
            return None
        return type(
            "FakeProject",
            (),
            {"id": project_id, "workspace_id": resolved_workspace_id},
        )()

    async def get_project_role(_db: Any, *, user_id: int, project_id: int) -> ProjectRole | None:
        return ProjectRole.member if (user_id, project_id) in state.project_members else None

    monkeypatch.setattr(UserRepository, "get_by_id", staticmethod(get_user))
    monkeypatch.setattr(WorkspaceRepository, "get_by_id", staticmethod(get_workspace))
    monkeypatch.setattr(
        WorkspaceRepository, "is_user_in_workspace", staticmethod(is_workspace_member)
    )
    monkeypatch.setattr(
        WorkspaceRepository, "get_user_workspaces", staticmethod(get_user_workspaces)
    )
    monkeypatch.setattr(ProjectRepository, "get_by_id", staticmethod(get_project))
    monkeypatch.setattr(MembershipRepository, "get_role_in_project", staticmethod(get_project_role))
    return state


@pytest.fixture
async def websocket_database() -> AsyncGenerator[MockSessionFactory, None]:
    mock_sessionmaker = MockSessionFactory()

    app.dependency_overrides[get_sessionmaker] = lambda: mock_sessionmaker
    # As if the app's forwarder were subscribed, so a subscribe is confirmed at once.
    connection_registry.forwarding = True
    yield mock_sessionmaker
    connection_registry.forwarding = False
    app.dependency_overrides.pop(get_sessionmaker, None)


class WebSocketProbe:
    def __init__(
        self,
        *,
        workspace_id: str | int | None = None,
        origin: str | None = "http://testserver",
    ) -> None:
        query = urlencode({"workspace_id": workspace_id}) if workspace_id is not None else ""
        headers = [(b"host", b"testserver")]
        if origin is not None:
            headers.append((b"origin", origin.encode()))
        self.scope: dict[str, Any] = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "scheme": "ws",
            "server": ("testserver", 80),
            "client": ("testclient", 12345),
            "root_path": "",
            "path": "/api/v1/ws/task-activity",
            "raw_path": b"/api/v1/ws/task-activity",
            "query_string": query.encode(),
            "headers": headers,
            "subprotocols": [],
            "state": {},
        }
        self.incoming: asyncio.Queue[Message] = asyncio.Queue()
        self.outgoing: asyncio.Queue[Message] = asyncio.Queue()
        self.closed = False
        self._sent_connect = False
        self.task: asyncio.Task[None] | None = None

    async def _receive(self) -> Message:
        if not self._sent_connect:
            self._sent_connect = True
            return {"type": "websocket.connect"}
        return await self.incoming.get()

    async def _send(self, message: Message) -> None:
        if self.closed:
            raise RuntimeError("The WebSocket has already closed.")
        if message["type"] == "websocket.close":
            self.closed = True
        await self.outgoing.put(message)

    async def start(self) -> dict[str, Any]:
        self.task = asyncio.create_task(app(self.scope, self._receive, self._send))
        first_event = await asyncio.wait_for(self.outgoing.get(), timeout=1)
        if first_event["type"] == "websocket.close":
            return {"handshake_status": 403}
        assert first_event["type"] == "websocket.accept"
        return await self.next_frame()

    async def send(self, message: str | bytes) -> None:
        if isinstance(message, str):
            frame: Message = {"type": "websocket.receive", "text": message}
        else:
            frame = {"type": "websocket.receive", "bytes": message}
        await self.incoming.put(frame)

    async def send_json(self, message: dict[str, Any]) -> None:
        await self.send(json.dumps(message))

    async def next_frame(self) -> dict[str, Any]:
        frame = await asyncio.wait_for(self.outgoing.get(), timeout=1)
        if frame["type"] == "websocket.send":
            decoded = json.loads(frame["text"])
            if isinstance(decoded, dict):
                return {key: value for key, value in decoded.items() if isinstance(key, str)}
            return {}
        if frame["type"] == "websocket.close":
            return {"close_code": frame["code"]}
        return dict(frame)

    async def authenticate(self, token: str) -> dict[str, Any]:
        await self.send_json({"type": "authenticate", "token": token})
        return await self.next_frame()

    async def disconnect(self) -> None:
        if self.task is not None and not self.task.done():
            await self.incoming.put({"type": "websocket.disconnect", "code": 1000})
        if self.task is not None:
            await self.task


async def authenticate_and_subscribe(
    probe: WebSocketProbe, user_id: int, project_id: int, workspace_id: int
) -> None:
    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(create_access_token(user_id)) == {
        "type": "authenticated",
        "workspace_id": workspace_id,
    }
    await probe.send_json({"type": "subscribe", "project_id": project_id})
    assert await probe.next_frame() == {"type": "subscribed", "project_id": project_id}


@pytest.mark.parametrize("origin", ["https://attacker.example", "http://[invalid"])
async def test_missing_or_cross_origin_is_rejected(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    origin: str | None,
) -> None:
    probe = WebSocketProbe(origin=origin)

    assert await probe.start() == {"handshake_status": 403}
    await probe.disconnect()

    assert connection_registry.count == 0
    assert connection_gauge._value.get() == 0


@pytest.mark.unit
async def test_missing_origin_is_allowed(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    probe = WebSocketProbe(origin=None)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    await probe.disconnect()

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_configured_cross_origin_is_allowed(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        task_activity.settings, "websocket_allowed_origins", ["http://localhost:3000"]
    )
    probe = WebSocketProbe(origin="http://localhost:3000")

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    await probe.disconnect()

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_missing_token_is_rejected_and_registry_gauge_returns_to_zero(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_activity, "AUTHENTICATION_TIMEOUT_SECONDS", 0.01)
    probe = WebSocketProbe()

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.next_frame() == {"close_code": 4401}
    await probe.disconnect()

    assert connection_registry.count == 0
    assert connection_gauge._value.get() == 0


@pytest.mark.unit
async def test_invalid_jwt_is_rejected(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    probe = WebSocketProbe(workspace_id=1)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate("not-a-valid-jwt") == {"close_code": 4401}
    await probe.disconnect()

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_expired_jwt_is_rejected(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    authorization_state.add_user(10, 1)
    probe = WebSocketProbe(workspace_id=1)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(expired_token_for(10)) == {"close_code": 4401}
    await probe.disconnect()

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_inactive_user_is_rejected(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    authorization_state.add_user(11, 1)
    authorization_state.users[11].is_active = False
    probe = WebSocketProbe(workspace_id=1)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(create_access_token(11)) == {"close_code": 4401}
    await probe.disconnect()

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_user_from_another_workspace_is_rejected(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    authorization_state.workspaces.add(2)
    authorization_state.add_user(20, 2)
    probe = WebSocketProbe(workspace_id=1)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(create_access_token(20)) == {"close_code": 4403}
    await probe.disconnect()

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_invalid_workspace_selection_is_rejected(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    authorization_state.add_user(21, 1)
    probe = WebSocketProbe(workspace_id="invalid")

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(create_access_token(21)) == {"close_code": 4400}
    await probe.disconnect()

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_nonmember_cannot_subscribe_to_project(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    authorization_state.add_user(30, 1)
    authorization_state.add_project(300, 1)
    probe = WebSocketProbe(workspace_id=1)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(create_access_token(30)) == {
        "type": "authenticated",
        "workspace_id": 1,
    }
    await probe.send_json({"type": "subscribe", "project_id": 300})
    assert await probe.next_frame() == {
        "type": "error",
        "code": "PROJECT_FORBIDDEN",
        "message": "You are not authorized to subscribe to this project.",
    }

    await probe.disconnect()
    assert connection_registry.count == 0
    assert connection_gauge._value.get() == 0


@pytest.mark.unit
async def test_project_membership_is_rechecked_before_event_authorization(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    authorization_state.add_user(40, 1)
    authorization_state.add_project(400, 1)
    authorization_state.project_members.add((40, 400))
    probe = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(probe, 40, 400, 1)
    assert websocket_database.calls == 2

    authorization_state.project_members.remove((40, 400))
    connection = next(iter(connection_registry._connections.values()))

    assert not await connection_registry.authorize_event(connection.websocket, 400)
    assert websocket_database.calls == 3
    assert await probe.next_frame() == {"close_code": 4403}
    assert connection_registry.count == 0
    assert connection_gauge._value.get() == 0

    await probe.disconnect()


@pytest.mark.unit
async def test_invalid_and_oversized_messages_do_not_disconnect_other_clients(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    authorization_state.add_user(50, 1)
    authorization_state.add_project(500, 1)
    authorization_state.project_members.add((50, 500))
    first = WebSocketProbe(workspace_id=1)
    second = WebSocketProbe(workspace_id=1)

    await authenticate_and_subscribe(first, 50, 500, 1)
    await authenticate_and_subscribe(second, 50, 500, 1)
    await first.send("not-json")
    assert await first.next_frame() == {
        "type": "error",
        "code": "INVALID_MESSAGE",
        "message": "Expected a valid JSON object.",
    }
    await first.send("x" * (task_activity.MAX_MESSAGE_BYTES + 1))
    assert await first.next_frame() == {
        "type": "error",
        "code": "MESSAGE_TOO_LARGE",
        "message": f"Messages must not exceed {task_activity.MAX_MESSAGE_BYTES} bytes.",
    }

    await second.send_json({"type": "subscribe", "project_id": 500})
    assert await second.next_frame() == {"type": "subscribed", "project_id": 500}
    assert connection_registry.count == 2
    assert connection_gauge._value.get() == 2

    await first.disconnect()
    await second.disconnect()
    assert connection_registry.count == 0
    assert connection_gauge._value.get() == 0


@pytest.mark.unit
async def test_missed_heartbeat_closes_and_removes_stale_connection(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_activity, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(task_activity, "HEARTBEAT_TIMEOUT_SECONDS", 0.01)
    authorization_state.add_user(60, 1)
    probe = WebSocketProbe(workspace_id=1)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(create_access_token(60)) == {
        "type": "authenticated",
        "workspace_id": 1,
    }
    assert (await probe.next_frame())["type"] == "heartbeat"
    assert await probe.next_frame() == {"close_code": task_activity.HEARTBEAT_TIMEOUT_CLOSE_CODE}
    await probe.disconnect()

    assert connection_registry.count == 0
    assert connection_gauge._value.get() == 0


@pytest.mark.unit
async def test_project_revocation_is_rechecked_on_heartbeat(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_activity, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    authorization_state.add_user(70, 1)
    authorization_state.add_project(700, 1)
    authorization_state.project_members.add((70, 700))
    probe = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(probe, 70, 700, 1)

    authorization_state.project_members.remove((70, 700))
    assert await probe.next_frame() == {"close_code": 4403}
    await probe.disconnect()

    assert connection_registry.count == 0
    assert connection_gauge._value.get() == 0


@pytest.mark.unit
async def test_matching_pong_keeps_connection_alive(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_activity, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    authorization_state.add_user(80, 1)
    probe = WebSocketProbe(workspace_id=1)

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.authenticate(create_access_token(80)) == {
        "type": "authenticated",
        "workspace_id": 1,
    }
    heartbeat = await probe.next_frame()
    assert heartbeat["type"] == "heartbeat"
    assert isinstance(heartbeat["nonce"], str)

    await probe.send_json({"type": "pong", "nonce": heartbeat["nonce"]})
    await probe.disconnect()

    assert await probe.next_frame() == {"close_code": 1000}
    assert connection_registry.count == 0


@pytest.mark.unit
async def test_unexpected_error_closes_with_server_error_code(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_authentication(*_: Any) -> bool:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(task_activity, "_authenticate", fail_authentication)
    probe = WebSocketProbe()

    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert await probe.next_frame() == {"close_code": 1011}
    assert probe.task is not None
    with pytest.raises(RuntimeError, match="database unavailable"):
        await probe.task

    assert connection_registry.count == 0


@pytest.mark.unit
async def test_metrics_endpoint_exposes_websocket_gauge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(task_activity.settings, "metrics_token", None)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get("/metrics")

    assert response.status_code == 200
    assert b"taskflow_websocket_connections" in response.content


@pytest.mark.unit
def test_message_rate_limiter_rejects_bursts_and_recovers() -> None:
    now = [0.0]
    limiter = task_activity.MessageRateLimiter(limit=2, window_seconds=10, clock=lambda: now[0])

    assert limiter.allow()
    assert limiter.allow()
    assert not limiter.allow()
    now[0] = 10.0
    assert limiter.allow()


def _project_member(state: AuthorizationState, user_id: int, project_id: int) -> None:
    state.add_user(user_id, 1)
    state.add_project(project_id, 1)
    state.project_members.add((user_id, project_id))


def _event_for(project_id: int, event_type: TaskEventType) -> TaskEvent:
    return make_event(event_type, task_id=9).model_copy(update={"project_id": project_id})


async def _assert_no_frame(probe: WebSocketProbe) -> None:
    await asyncio.sleep(0.05)
    assert probe.outgoing.empty()


@pytest.mark.unit
@pytest.mark.parametrize("event_type", list(TaskEventType))
async def test_event_reaches_its_project_subscribers_in_the_client_format(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    event_type: TaskEventType,
) -> None:
    _project_member(authorization_state, 50, 500)
    probe = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(probe, 50, 500, 1)
    event = _event_for(500, event_type)

    await TaskEventForwarder().process(event)

    assert await probe.next_frame() == {
        "type": "task_event",
        "event": {
            "event_id": str(event.event_id),
            "event_type": event_type.value,
            "schema_version": 1,
            "occurred_at": event.occurred_at.isoformat().replace("+00:00", "Z"),
            "task_id": 9,
            "workspace_id": 1,
            "project_id": 500,
            "actor_id": 2,
            "data": event.data,
        },
    }
    await probe.disconnect()


@pytest.mark.unit
async def test_event_does_not_reach_other_projects_or_unsubscribed_sockets(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    _project_member(authorization_state, 51, 501)
    _project_member(authorization_state, 52, 502)
    _project_member(authorization_state, 53, 501)
    same_project = WebSocketProbe(workspace_id=1)
    other_project = WebSocketProbe(workspace_id=1)
    not_subscribed = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(same_project, 51, 501, 1)
    await authenticate_and_subscribe(other_project, 52, 502, 1)
    assert await not_subscribed.start() == {"type": "ready", "requires": "authenticate"}
    assert (await not_subscribed.authenticate(create_access_token(53)))["type"] == "authenticated"

    await TaskEventForwarder().process(_event_for(501, TaskEventType.status_changed))

    assert (await same_project.next_frame())["type"] == "task_event"
    await _assert_no_frame(other_project)
    await _assert_no_frame(not_subscribed)
    for probe in (same_project, other_project, not_subscribed):
        await probe.disconnect()


@pytest.mark.unit
async def test_member_removed_after_subscribing_gets_no_event_and_is_closed(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    _project_member(authorization_state, 54, 504)
    probe = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(probe, 54, 504, 1)
    authorization_state.project_members.remove((54, 504))

    await TaskEventForwarder().process(_event_for(504, TaskEventType.assigned))

    assert await probe.next_frame() == {"close_code": 4403}
    assert connection_registry.count == 0
    await probe.disconnect()


class StalledProbe(WebSocketProbe):
    """A client whose socket never accepts a task event, like one that stopped reading."""

    async def _send(self, message: Message) -> None:
        if message["type"] == "websocket.send" and '"task_event"' in message.get("text", ""):
            await asyncio.Event().wait()
        await super()._send(message)


@pytest.mark.unit
async def test_stalled_subscriber_is_closed_without_holding_up_the_others(
    monkeypatch: pytest.MonkeyPatch,
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
) -> None:
    monkeypatch.setattr(task_activity, "EVENT_SEND_TIMEOUT_SECONDS", 0.05)
    _project_member(authorization_state, 55, 505)
    _project_member(authorization_state, 56, 505)
    stalled = StalledProbe(workspace_id=1)
    healthy = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(stalled, 55, 505, 1)
    await authenticate_and_subscribe(healthy, 56, 505, 1)

    await TaskEventForwarder().process(_event_for(505, TaskEventType.status_changed))

    assert (await healthy.next_frame())["type"] == "task_event"
    assert await stalled.next_frame() == {"close_code": task_activity.SLOW_CONSUMER_CLOSE_CODE}
    assert connection_registry.count == 1
    await stalled.disconnect()
    await healthy.disconnect()


class SubscribesAndWaits:
    """Stands in for the Pub/Sub consumer: subscribed at once, then idle until stopped."""

    async def run(self, stop: asyncio.Event, ready: asyncio.Event | None = None) -> None:
        assert ready is not None
        ready.set()
        await stop.wait()


@pytest.mark.unit
async def test_subscribing_closes_project_subscribers_so_they_reload(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    _project_member(authorization_state, 57, 507)
    _project_member(authorization_state, 58, 508)
    subscriber = WebSocketProbe(workspace_id=1)
    not_subscribed = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(subscriber, 57, 507, 1)
    assert await not_subscribed.start() == {"type": "ready", "requires": "authenticate"}
    assert (await not_subscribed.authenticate(create_access_token(58)))["type"] == "authenticated"
    stop, ready = asyncio.Event(), asyncio.Event()
    resync = task_activity.ResyncOnSubscribe(cast(Any, SubscribesAndWaits()))

    running = asyncio.create_task(resync.run(stop, ready))
    await asyncio.wait_for(ready.wait(), timeout=1)

    assert await subscriber.next_frame() == {"close_code": task_activity.RESUBSCRIBED_CLOSE_CODE}
    await _assert_no_frame(not_subscribed)
    assert connection_registry.count == 1
    stop.set()
    await running
    await subscriber.disconnect()
    await not_subscribed.disconnect()


class SubscribesLater:
    """Stands in for the Pub/Sub consumer when Redis is slow: subscribed only when told."""

    def __init__(self) -> None:
        self.go = asyncio.Event()

    async def run(self, stop: asyncio.Event, ready: asyncio.Event | None = None) -> None:
        assert ready is not None
        await self.go.wait()
        ready.set()
        await stop.wait()


@pytest.mark.unit
async def test_subscribe_waits_for_a_slow_forwarder_instead_of_being_closed(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    _project_member(authorization_state, 61, 511)
    connection_registry.forwarding = False
    consumer = SubscribesLater()
    stop, ready = asyncio.Event(), asyncio.Event()
    running = asyncio.create_task(
        task_activity.ResyncOnSubscribe(cast(Any, consumer)).run(stop, ready)
    )
    probe = WebSocketProbe(workspace_id=1)
    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert (await probe.authenticate(create_access_token(61)))["type"] == "authenticated"
    await probe.send_json({"type": "subscribe", "project_id": 511})
    await _assert_no_frame(probe)

    consumer.go.set()
    await asyncio.wait_for(ready.wait(), timeout=1)

    assert await probe.next_frame() == {"type": "subscribed", "project_id": 511}
    await _assert_no_frame(probe)
    stop.set()
    await running
    assert not connection_registry.forwarding
    await probe.disconnect()


@pytest.mark.unit
async def test_subscribe_asks_the_client_to_retry_when_events_stay_unavailable(
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _project_member(authorization_state, 62, 512)
    connection_registry.forwarding = False
    monkeypatch.setattr(task_activity, "SUBSCRIBE_WAIT_SECONDS", 0.1)
    probe = WebSocketProbe(workspace_id=1)
    assert await probe.start() == {"type": "ready", "requires": "authenticate"}
    assert (await probe.authenticate(create_access_token(62)))["type"] == "authenticated"

    await probe.send_json({"type": "subscribe", "project_id": 512})

    assert await probe.next_frame() == {
        "close_code": task_activity.FORWARDER_UNAVAILABLE_CLOSE_CODE
    }
    await probe.disconnect()
    assert connection_registry.count == 0


class DroppedProbe(WebSocketProbe):
    """A client whose connection dropped without the server noticing yet: closing it fails
    the way uvicorn's ClientDisconnected (an OSError) does. Starlette turns that into
    WebSocketDisconnect, which _close ignores, so the other subscribers are still closed."""

    async def _send(self, message: Message) -> None:
        if message["type"] == "websocket.close":
            raise OSError("client disconnected")
        await super()._send(message)


@pytest.mark.unit
async def test_a_socket_that_fails_to_close_does_not_stop_the_others_reloading(
    websocket_database: MockSessionFactory, authorization_state: AuthorizationState
) -> None:
    _project_member(authorization_state, 59, 509)
    _project_member(authorization_state, 60, 509)
    dropped = DroppedProbe(workspace_id=1)
    healthy = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(dropped, 59, 509, 1)
    await authenticate_and_subscribe(healthy, 60, 509, 1)

    assert await connection_registry.close_subscribers(task_activity.RESUBSCRIBED_CLOSE_CODE) == 2

    assert await healthy.next_frame() == {"close_code": task_activity.RESUBSCRIBED_CLOSE_CODE}
    assert connection_registry.count == 0
    await dropped.disconnect()
    await healthy.disconnect()


@pytest.mark.unit
async def test_handler_ends_quietly_after_the_forwarder_closes_its_socket(
    monkeypatch: pytest.MonkeyPatch,
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
) -> None:
    # The probe never answers the close, so the handler is still running when its heartbeat
    # comes due, and its send then hits an already-closed socket.
    monkeypatch.setattr(task_activity, "HEARTBEAT_INTERVAL_SECONDS", 0.01)
    _project_member(authorization_state, 61, 511)
    probe = WebSocketProbe(workspace_id=1)
    await authenticate_and_subscribe(probe, 61, 511, 1)

    await connection_registry.close_subscribers(task_activity.RESUBSCRIBED_CLOSE_CODE)
    assert await probe.next_frame() == {"close_code": task_activity.RESUBSCRIBED_CLOSE_CODE}

    assert probe.task is not None
    await asyncio.wait_for(probe.task, timeout=1)
    assert connection_registry.count == 0


@pytest.mark.unit
async def test_access_checks_for_one_event_share_a_bounded_number_of_db_sessions(
    monkeypatch: pytest.MonkeyPatch,
    websocket_database: MockSessionFactory,
    authorization_state: AuthorizationState,
) -> None:
    probes = []
    for user_id in range(70, 78):
        _project_member(authorization_state, user_id, 520)
        probe = WebSocketProbe(workspace_id=1)
        await authenticate_and_subscribe(probe, user_id, 520, 1)
        probes.append(probe)
    running = peak = 0

    async def slow_access_check(_connection: Any, _project_id: int) -> bool:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return True

    monkeypatch.setattr(task_activity, "_can_access_project", slow_access_check)

    await TaskEventForwarder().process(_event_for(520, TaskEventType.status_changed))

    assert peak == task_activity.MAX_CONCURRENT_ACCESS_CHECKS
    for probe in probes:
        assert (await probe.next_frame())["type"] == "task_event"
        await probe.disconnect()


@pytest.mark.unit
async def test_forwarder_that_stops_on_an_unexpected_error_is_logged_at_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def crash() -> None:
        raise ValueError("bug in the forwarder")

    task = asyncio.create_task(crash())
    with pytest.raises(ValueError):
        await task
    task_activity._log_forwarder_exit(task)

    [record] = [r for r in caplog.records if "forwarder stopped" in r.getMessage()]
    assert record.levelname == "ERROR"
    assert record.exc_info is not None
