"""Authenticated, project-scoped WebSocket connections for task activity, and the forwarder
that sends task events from Redis Pub/Sub to them."""

import asyncio
import json
import logging
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from prometheus_client import Gauge
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.websockets import WebSocketState

from app.auth.security import decode_access_token
from app.auth.workspace_context import resolve_workspace_id
from app.core.config import settings
from app.core.exceptions import AppError, NotAuthenticatedError
from app.db.redis import create_redis_client
from app.db.session import get_sessionmaker
from app.events.consumers import PubSubTaskEventConsumer, run_until_stopped
from app.events.schemas import TaskEvent
from app.repositories.membership_repository import MembershipRepository
from app.repositories.project_repository import ProjectRepository
from app.repositories.user_repository import UserRepository
from app.repositories.workspace_repository import WorkspaceRepository

MAX_MESSAGE_BYTES = 4096
MESSAGE_RATE_LIMIT = 30
MESSAGE_RATE_WINDOW_SECONDS = 10.0
AUTHENTICATION_TIMEOUT_SECONDS = 5.0
HEARTBEAT_INTERVAL_SECONDS = 20.0
HEARTBEAT_TIMEOUT_SECONDS = 10.0
HEARTBEAT_TIMEOUT_CLOSE_CODE = 4408
# A client that can't take an event this fast is closed, so it can't stall the others.
EVENT_SEND_TIMEOUT_SECONDS = 2.0
SLOW_CONSUMER_CLOSE_CODE = 1013
# "Service restart": sent when the forwarder (re)subscribes, as events may have been missed.
RESUBSCRIBED_CLOSE_CODE = 1012
# A subscribe waits this long for the forwarder to be listening to Redis, then the client is
# told to try again later (1013), so it never holds a subscription that gets no events.
SUBSCRIBE_WAIT_SECONDS = 10.0
FORWARDER_UNAVAILABLE_CLOSE_CODE = 1013
# Each access check holds a database session. Kept below the pool's 5 connections, so a busy
# project's events can't take every session from the process's REST requests.
MAX_CONCURRENT_ACCESS_CHECKS = 4

logger = logging.getLogger(__name__)

# Lives here, not in app.observability.metrics, which the Celery worker imports: a label-less
# gauge opens its multiprocess file at import time and crashed the worker (#167).
connection_gauge = Gauge(
    "taskflow_websocket_connections",
    "Number of currently open TaskFlow WebSocket connections.",
)

router = APIRouter(tags=["ws"])


@dataclass
class WebSocketConnection:
    websocket: WebSocket
    sessionmaker: async_sessionmaker[AsyncSession]
    user_id: int | None = None
    workspace_id: int | None = None
    project_id: int | None = None


class MessageRateLimiter:
    def __init__(
        self,
        limit: int = MESSAGE_RATE_LIMIT,
        window_seconds: float = MESSAGE_RATE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = limit
        self.window_seconds = window_seconds
        self.clock = clock
        self._messages: deque[float] = deque()

    def allow(self) -> bool:
        now = self.clock()
        while self._messages and now - self._messages[0] >= self.window_seconds:
            self._messages.popleft()
        if len(self._messages) >= self.limit:
            return False
        self._messages.append(now)
        return True


class WebSocketConnectionRegistry:
    def __init__(self) -> None:
        self._connections: dict[int, WebSocketConnection] = {}
        # True while this process's forwarder is subscribed to task events.
        self.forwarding = False

    def add(
        self, websocket: WebSocket, sessionmaker: async_sessionmaker[AsyncSession]
    ) -> WebSocketConnection:
        connection = WebSocketConnection(websocket=websocket, sessionmaker=sessionmaker)
        self._connections[id(websocket)] = connection
        connection_gauge.set(len(self._connections))
        return connection

    def remove(self, websocket: WebSocket) -> None:
        self._connections.pop(id(websocket), None)
        connection_gauge.set(len(self._connections))

    @property
    def count(self) -> int:
        return len(self._connections)

    def subscribed_to(self, project_id: int) -> list[WebSocketConnection]:
        """A snapshot, so connections may come and go while events are being sent."""
        return [c for c in self._connections.values() if c.project_id == project_id]

    async def close_subscribers(self, code: int) -> int:
        """Close every subscribed socket, so its client reconnects and reloads. Returns how many."""
        subscribers = [c for c in self._connections.values() if c.project_id is not None]
        for connection in subscribers:
            self.remove(connection.websocket)
            await _close(connection.websocket, code)
        return len(subscribers)

    async def wait_until_forwarding(self, timeout: float) -> bool:
        # A flag and a short poll, not an asyncio.Event: this registry is module-level and
        # outlives any one event loop (each test runs its own).
        deadline = time.monotonic() + timeout
        while not self.forwarding:
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def authorize_event(self, websocket: WebSocket, project_id: int) -> bool:
        """Revalidate a subscriber immediately before a future event send."""
        connection = self._connections.get(id(websocket))
        if connection is None or connection.project_id != project_id:
            return False
        if await _can_access_project(connection, project_id):
            return True
        await _close(websocket, 4403)
        self.remove(websocket)
        return False


connection_registry = WebSocketConnectionRegistry()


def client_message(event: TaskEvent) -> dict[str, Any]:
    """The frame a subscriber receives. `request_id` is internal log correlation, not sent."""
    return {"type": "task_event", "event": event.model_dump(mode="json", exclude={"request_id"})}


class TaskEventForwarder:
    """Sends each task event to this process's sockets subscribed to the event's project.

    Every API process runs one, each with its own Pub/Sub subscription, so an event published
    by any process reaches the sockets held by all of them (see forward_task_events).
    """

    def __init__(self, registry: WebSocketConnectionRegistry = connection_registry) -> None:
        self.registry = registry
        self._access_checks = asyncio.Semaphore(MAX_CONCURRENT_ACCESS_CHECKS)

    async def process(self, event: TaskEvent) -> None:
        subscribers = self.registry.subscribed_to(event.project_id)
        if not subscribers:
            return
        message = client_message(event)
        results = await asyncio.gather(
            *(self._deliver(c.websocket, event.project_id, message) for c in subscribers),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.error(
                    "Could not deliver event_id=%s to a subscriber",
                    event.event_id,
                    exc_info=result,
                )

    async def _deliver(
        self, websocket: WebSocket, project_id: int, message: dict[str, Any]
    ) -> None:
        # Access is checked again right before sending: a member removed after subscribing
        # gets nothing more and is closed with 4403.
        async with self._access_checks:
            allowed = await self.registry.authorize_event(websocket, project_id)
        if not allowed:
            return
        try:
            await asyncio.wait_for(websocket.send_json(message), EVENT_SEND_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning(
                "Closing a subscriber that did not take an event within %ss",
                EVENT_SEND_TIMEOUT_SECONDS,
            )
            self.registry.remove(websocket)
            await _close(websocket, SLOW_CONSUMER_CLOSE_CODE)
        except (RuntimeError, WebSocketDisconnect, OSError):
            # Already gone; its own handler finishes the cleanup.
            self.registry.remove(websocket)


class ResyncOnSubscribe:
    """Runs the forwarder's Pub/Sub consumer. Each time it is subscribed, it closes this
    process's subscribed sockets with 1012, then lets new subscriptions through.

    run_until_stopped subscribes again after a Redis error. Events published in between were
    missed, and a client that stayed connected would never know, so it is made to reconnect
    and reload over REST. A subscribe waits while the forwarder isn't listening (see
    _handle_message), so on a normal start, even a slow one, nobody is subscribed yet and
    nothing is closed.
    """

    def __init__(
        self,
        consumer: PubSubTaskEventConsumer,
        registry: WebSocketConnectionRegistry = connection_registry,
    ) -> None:
        self.consumer = consumer
        self.registry = registry

    async def run(self, stop: asyncio.Event, ready: asyncio.Event | None = None) -> None:
        subscribed = asyncio.Event()
        resync = asyncio.create_task(self._close_subscribers_once(subscribed, ready))
        try:
            await self.consumer.run(stop, subscribed)
        finally:
            resync.cancel()
            self.registry.forwarding = False

    async def _close_subscribers_once(
        self, subscribed: asyncio.Event, ready: asyncio.Event | None
    ) -> None:
        await subscribed.wait()
        closed = await self.registry.close_subscribers(RESUBSCRIBED_CLOSE_CODE)
        self.registry.forwarding = True
        if closed:
            logger.warning("Subscribed to task events again; closed %s sockets to reload", closed)
        if ready is not None:
            ready.set()


def _log_forwarder_exit(task: asyncio.Task[None]) -> None:
    # run_until_stopped only survives Redis errors; say so at once if anything else ends it.
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error(
            "Task event forwarder stopped; WebSocket clients get no events", exc_info=error
        )


@asynccontextmanager
async def forward_task_events() -> AsyncIterator[None]:
    """Run this process's Pub/Sub to WebSocket forwarder while the block runs (app lifespan).

    run_until_stopped subscribes again after a Redis error, and ResyncOnSubscribe then makes
    the clients that may have missed events reconnect and reload over REST.
    """
    # No socket timeout: the Pub/Sub read waits on purpose (as in scripts/task_event_consumer.py).
    # The health check PINGs an idle connection, so one that died without a reset (a NAT or
    # load balancer timeout) eventually fails and is replaced, instead of going quiet forever.
    redis = create_redis_client(socket_timeout=None, health_check_interval=30)
    stop = asyncio.Event()
    consumer = ResyncOnSubscribe(PubSubTaskEventConsumer(redis, TaskEventForwarder()))
    task = asyncio.create_task(run_until_stopped(consumer, stop))
    task.add_done_callback(_log_forwarder_exit)
    try:
        yield
    finally:
        stop.set()
        try:
            await task
        finally:
            await redis.aclose()


def _origin_is_allowed(websocket: WebSocket) -> bool:
    origin = websocket.headers.get("origin")
    if not origin:
        return True

    try:
        parsed_origin = urlsplit(origin)
        _ = parsed_origin.port
    except ValueError:
        return False
    if (
        parsed_origin.scheme not in {"http", "https"}
        or not parsed_origin.hostname
        or parsed_origin.username
        or parsed_origin.password
        or parsed_origin.path not in {"", "/"}
        or parsed_origin.query
        or parsed_origin.fragment
    ):
        return False
    normalized_origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}".casefold()

    host = websocket.headers.get("host")
    if host:
        expected_scheme = "https" if websocket.url.scheme == "wss" else "http"
        if normalized_origin == f"{expected_scheme}://{host}".casefold():
            return True

    return normalized_origin in settings.websocket_allowed_origins


def _message_bytes(received: Mapping[str, Any]) -> bytes | None:
    text = received.get("text")
    if isinstance(text, str):
        return text.encode("utf-8")
    data = received.get("bytes")
    return data if isinstance(data, bytes) else None


def _decode_message(raw: bytes) -> dict[str, Any] | None:
    try:
        decoded = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return decoded if isinstance(decoded, dict) else None


async def _send_error(websocket: WebSocket, code: str, message: str) -> None:
    await websocket.send_json({"type": "error", "code": code, "message": message})


async def _close(websocket: WebSocket, code: int) -> None:
    try:
        await websocket.close(code=code)
    except (RuntimeError, WebSocketDisconnect):
        pass


async def _can_access_project(connection: WebSocketConnection, project_id: int) -> bool:
    if connection.user_id is None or connection.workspace_id is None:
        return False

    async with connection.sessionmaker() as db:
        project = await ProjectRepository.get_by_id(
            db, project_id, workspace_id=connection.workspace_id
        )
        if project is None:
            return False

        is_workspace_member = await WorkspaceRepository.is_user_in_workspace(
            db,
            workspace_id=connection.workspace_id,
            user_id=connection.user_id,
        )
        if not is_workspace_member:
            return False

        role = await MembershipRepository.get_role_in_project(
            db, user_id=connection.user_id, project_id=project_id
        )
        return role is not None


async def _receive_frame(
    websocket: WebSocket,
    *,
    timeout: float,
    limiter: MessageRateLimiter,
) -> tuple[dict[str, Any] | None, bool, bool]:
    """Return a parsed object, disconnect status, and timeout status."""
    try:
        received = await asyncio.wait_for(websocket.receive(), timeout=timeout)
    except TimeoutError:
        return None, False, True

    if received["type"] == "websocket.disconnect":
        return None, True, False

    raw = _message_bytes(received)
    if raw is None:
        await _send_error(websocket, "INVALID_MESSAGE", "Expected a JSON object message.")
        return None, False, False
    if not limiter.allow():
        await _send_error(
            websocket,
            "RATE_LIMITED",
            f"At most {MESSAGE_RATE_LIMIT} messages are allowed per "
            f"{int(MESSAGE_RATE_WINDOW_SECONDS)} seconds.",
        )
        return None, False, False
    if len(raw) > MAX_MESSAGE_BYTES:
        await _send_error(
            websocket,
            "MESSAGE_TOO_LARGE",
            f"Messages must not exceed {MAX_MESSAGE_BYTES} bytes.",
        )
        return None, False, False

    message = _decode_message(raw)
    if message is None:
        await _send_error(websocket, "INVALID_MESSAGE", "Expected a valid JSON object.")
        return None, False, False
    return message, False, False


async def _authenticate(
    websocket: WebSocket,
    connection: WebSocketConnection,
    limiter: MessageRateLimiter,
) -> bool:
    deadline = time.monotonic() + AUTHENTICATION_TIMEOUT_SECONDS
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            await _close(websocket, 4401)
            return False
        message, disconnected, timed_out = await _receive_frame(
            websocket, timeout=remaining, limiter=limiter
        )
        if disconnected:
            return False
        if timed_out:
            await _close(websocket, 4401)
            return False
        if message is None:
            continue
        if message.get("type") != "authenticate" or not isinstance(message.get("token"), str):
            await _send_error(
                websocket,
                "AUTHENTICATION_REQUIRED",
                "The first valid message must contain an access token.",
            )
            continue

        try:
            user_id = decode_access_token(message["token"])
        except NotAuthenticatedError:
            await _close(websocket, 4401)
            return False

        async with connection.sessionmaker() as db:
            user = await UserRepository.get_by_id(db, user_id)
            if user is None or not user.is_active:
                await _close(websocket, 4401)
                return False

            try:
                workspace_id = await resolve_workspace_id(
                    db, user, websocket.query_params.get("workspace_id")
                )
            except AppError as error:
                await _close(websocket, 4403 if error.status_code == 403 else 4400)
                return False

            if not await WorkspaceRepository.is_user_in_workspace(
                db, workspace_id=workspace_id, user_id=user.id
            ):
                await _close(websocket, 4403)
                return False

            connection.user_id = user.id
            connection.workspace_id = workspace_id

        await websocket.send_json({"type": "authenticated", "workspace_id": workspace_id})
        return True


async def _handle_message(
    websocket: WebSocket,
    connection: WebSocketConnection,
    message: dict[str, Any],
) -> bool:
    """Returns False when it closed the socket."""
    message_type = message.get("type")
    if message_type == "subscribe":
        project_id = message.get("project_id")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id <= 0:
            await _send_error(
                websocket, "INVALID_MESSAGE", "project_id must be a positive integer."
            )
            return True
        if not await _can_access_project(connection, project_id):
            await _send_error(
                websocket,
                "PROJECT_FORBIDDEN",
                "You are not authorized to subscribe to this project.",
            )
            return True
        # Confirm only once events will flow: the client reloads after this reply, so nothing
        # it reloads can be missed, and the forwarder's 1012 on subscribing can't hit it.
        if not await connection_registry.wait_until_forwarding(SUBSCRIBE_WAIT_SECONDS):
            logger.warning(
                "Task events unavailable for %ss; asked a subscriber to retry",
                SUBSCRIBE_WAIT_SECONDS,
            )
            await _close(websocket, FORWARDER_UNAVAILABLE_CLOSE_CODE)
            return False
        connection.project_id = project_id
        await websocket.send_json({"type": "subscribed", "project_id": project_id})
        return True

    await _send_error(websocket, "INVALID_MESSAGE", "Unknown message type.")
    return True


async def _serve_connection(
    websocket: WebSocket, connection: WebSocketConnection, limiter: MessageRateLimiter
) -> None:
    last_heartbeat = time.monotonic()
    pending_nonce: str | None = None
    heartbeat_deadline: float | None = None

    while True:
        now = time.monotonic()
        if pending_nonce is not None and heartbeat_deadline is not None:
            if now >= heartbeat_deadline:
                await _close(websocket, HEARTBEAT_TIMEOUT_CLOSE_CODE)
                return
            wait_seconds = heartbeat_deadline - now
        else:
            wait_seconds = max(0.0, HEARTBEAT_INTERVAL_SECONDS - (now - last_heartbeat))

        message, disconnected, timed_out = await _receive_frame(
            websocket, timeout=wait_seconds, limiter=limiter
        )
        if disconnected:
            return
        if timed_out:
            if pending_nonce is not None:
                await _close(websocket, HEARTBEAT_TIMEOUT_CLOSE_CODE)
                return
            if connection.project_id is not None and not await _can_access_project(
                connection, connection.project_id
            ):
                await _close(websocket, 4403)
                return
            pending_nonce = secrets.token_urlsafe(16)
            heartbeat_deadline = time.monotonic() + HEARTBEAT_TIMEOUT_SECONDS
            await websocket.send_json({"type": "heartbeat", "nonce": pending_nonce})
            continue
        if message is None:
            continue

        if message.get("type") == "pong":
            if message.get("nonce") != pending_nonce or pending_nonce is None:
                await _send_error(websocket, "INVALID_MESSAGE", "Heartbeat nonce did not match.")
                continue
            pending_nonce = None
            heartbeat_deadline = None
            last_heartbeat = time.monotonic()
            continue

        if not await _handle_message(websocket, connection, message):
            return


@router.websocket("/ws/task-activity")
async def task_activity(
    websocket: WebSocket,
    sessionmaker: Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)],
) -> None:
    """Authenticate and subscribe a client to project-scoped task activity."""
    if not _origin_is_allowed(websocket):
        await _close(websocket, 4403)
        return

    await websocket.accept()
    await websocket.send_json({"type": "ready", "requires": "authenticate"})
    connection = connection_registry.add(websocket, sessionmaker)
    limiter = MessageRateLimiter()
    close_code = 1000

    try:
        if await _authenticate(websocket, connection, limiter):
            await _serve_connection(websocket, connection, limiter)
    except WebSocketDisconnect:
        pass
    except RuntimeError:
        # The forwarder may have closed this socket (1012, 1013, 4403) while the handler was
        # busy; Starlette then refuses the handler's next send. That ends the connection, it
        # is not a server error.
        if websocket.application_state != WebSocketState.DISCONNECTED:
            close_code = 1011
            raise
    except Exception:
        close_code = 1011
        raise
    finally:
        connection_registry.remove(websocket)
        await _close(websocket, close_code)
