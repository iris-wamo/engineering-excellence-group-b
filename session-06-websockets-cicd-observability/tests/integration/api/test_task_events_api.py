"""Task status changes, assignments and comments made through the API publish task events."""

from typing import Any

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.core.config import settings
from app.events import publisher as publisher_module
from app.events.schemas import TaskEvent, TaskEventType
from app.models.enums import ProjectRole, TaskStatus
from app.models.task import Task
from tests.fixtures.auth import auth_headers_for
from tests.fixtures.events import stream_entries, stream_events
from tests.fixtures.factories import DataFactory


async def test_status_change_publishes_status_changed_event(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    assignee = await factory.member(project)
    task = await factory.task(project, assignee=assignee.id)

    resp = await client.patch(
        f"/api/v1/tasks/{task.id}/status",
        json={"status": "in_progress"},
        headers={**assignee.headers, "X-Request-ID": "evt-test-1"},
    )

    assert resp.status_code == 200
    [event] = await stream_events(redis_client)
    assert event.event_type is TaskEventType.status_changed
    assert (event.task_id, event.project_id, event.workspace_id) == (
        task.id,
        project.id,
        project.workspace_id,
    )
    assert event.actor_id == assignee.id
    assert event.request_id == "evt-test-1"
    assert event.data == {"previous_status": "todo", "new_status": "in_progress"}


async def test_creating_an_assigned_task_publishes_assigned_event(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    manager = await factory.member(project, ProjectRole.manager)
    assignee = await factory.member(project)

    resp = await client.post(
        "/api/v1/tasks",
        json={"title": "Born assigned", "project_id": project.id, "assignee_id": assignee.id},
        headers=manager.headers,
    )

    assert resp.status_code == 201
    [event] = await stream_events(redis_client)
    assert event.event_type is TaskEventType.assigned
    assert event.task_id == resp.json()["id"]
    assert event.actor_id == manager.id
    assert event.data == {"previous_assignee_id": None, "new_assignee_id": assignee.id}


async def test_creating_an_unassigned_task_publishes_nothing(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    manager = await factory.member(project, ProjectRole.manager)

    resp = await client.post(
        "/api/v1/tasks",
        json={"title": "Nobody yet", "project_id": project.id},
        headers=manager.headers,
    )

    assert resp.status_code == 201
    assert await stream_events(redis_client) == []


async def test_rejected_status_change_publishes_nothing(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    assignee = await factory.member(project)
    task = await factory.task(project, assignee=assignee.id)

    resp = await client.patch(
        f"/api/v1/tasks/{task.id}/status", json={"status": "done"}, headers=assignee.headers
    )

    assert resp.status_code == 400
    assert await stream_events(redis_client) == []


async def test_same_status_again_publishes_nothing(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    assignee = await factory.member(project)
    task = await factory.task(project, assignee=assignee.id, status=TaskStatus.in_progress)

    resp = await client.patch(
        f"/api/v1/tasks/{task.id}/status", json={"status": "in_progress"}, headers=assignee.headers
    )

    assert resp.status_code == 200
    assert await stream_events(redis_client) == []


async def test_assignment_publishes_assigned_event(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    manager = await factory.member(project, ProjectRole.manager)
    assignee = await factory.member(project)
    task = await factory.task(project)

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/assign",
        json={"assignee_id": assignee.id},
        headers=manager.headers,
    )

    assert resp.status_code == 200
    [event] = await stream_events(redis_client)
    assert event.event_type is TaskEventType.assigned
    assert event.actor_id == manager.id
    assert event.data == {"previous_assignee_id": None, "new_assignee_id": assignee.id}


async def test_assign_with_status_change_publishes_both_events(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    manager = await factory.member(project, ProjectRole.manager)
    assignee = await factory.member(project)
    task = await factory.task(project)

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/assign",
        json={"assignee_id": assignee.id, "status": "in_progress"},
        headers=manager.headers,
    )

    assert resp.status_code == 200
    events = await stream_events(redis_client)
    assert [e.event_type for e in events] == [TaskEventType.status_changed, TaskEventType.assigned]


async def test_unassignment_publishes_unassigned_event(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    manager = await factory.member(project, ProjectRole.manager)
    assignee = await factory.member(project)
    task = await factory.task(project, assignee=assignee.id)

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/assign", json={"assignee_id": None}, headers=manager.headers
    )

    assert resp.status_code == 200
    [event] = await stream_events(redis_client)
    assert event.event_type is TaskEventType.unassigned
    assert event.data == {"previous_assignee_id": assignee.id, "new_assignee_id": None}


async def test_failed_assignment_transaction_publishes_nothing(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    manager = await factory.member(project, ProjectRole.manager)
    assignee = await factory.member(project)
    task = await factory.task(project)

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/assign",
        json={"assignee_id": assignee.id, "simulate_failure": True},
        headers=manager.headers,
    )

    assert resp.status_code >= 400
    assert await stream_events(redis_client) == []


async def test_redis_outage_does_not_fail_the_request(
    client: AsyncClient,
    factory: DataFactory,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unreachable = Redis(port=1, socket_connect_timeout=0.2)  # nothing listens on port 1
    monkeypatch.setattr(publisher_module, "get_redis_client", lambda: unreachable)
    project = await factory.project()
    assignee = await factory.member(project)
    task = await factory.task(project, assignee=assignee.id)

    resp = await client.patch(
        f"/api/v1/tasks/{task.id}/status", json={"status": "in_progress"}, headers=assignee.headers
    )
    await unreachable.aclose()

    assert resp.status_code == 200
    assert resp.json()["status"] == "in_progress"


async def test_comment_publishes_exactly_one_comment_added_event(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    author = await factory.member(project)
    task = await factory.task(project)

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/comments",
        json={"content": "This task is almost complete."},
        headers={**author.headers, "X-Request-ID": "evt-comment-1"},
    )

    assert resp.status_code == 201
    [event] = await stream_events(redis_client)
    assert event.event_type is TaskEventType.comment_added
    assert (event.task_id, event.project_id, event.workspace_id) == (
        task.id,
        project.id,
        project.workspace_id,
    )
    assert event.actor_id == author.id
    assert event.request_id == "evt-comment-1"
    assert event.data == {"comment_id": resp.json()["id"], "author_id": author.id}


async def test_comment_event_does_not_carry_the_comment_text(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:

    secret = "Customer bank details: 1234 5678."
    project = await factory.project()
    author = await factory.member(project)
    task = await factory.task(project)

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/comments", json={"content": secret}, headers=author.headers
    )

    assert resp.status_code == 201
    assert resp.json()["content"] == secret  # the author still gets it back over the API
    [(_, fields)] = await stream_entries(redis_client)
    # The whole serialized entry, so a leak anywhere in the payload fails this.
    assert secret not in fields["payload"]
    [event] = await stream_events(redis_client)
    assert "content" not in event.data


async def test_comment_event_reaches_the_pubsub_channel_too(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    author = await factory.member(project)
    task = await factory.task(project)

    async with redis_client.pubsub(ignore_subscribe_messages=True) as pubsub:
        await pubsub.subscribe(settings.task_events_channel)
        resp = await client.post(
            f"/api/v1/tasks/{task.id}/comments",
            json={"content": "Heard live."},
            headers=author.headers,
        )
        assert resp.status_code == 201
        message = None
        for _ in range(5):
            message = await pubsub.get_message(timeout=0.5)
            if message is not None:
                break

    assert message is not None
    event = TaskEvent.model_validate_json(message["data"])
    assert event.event_type is TaskEventType.comment_added
    assert event.data["comment_id"] == resp.json()["id"]


async def test_refused_comment_publishes_nothing(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    task = await factory.task(project)
    outsider = await factory.user()

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/comments",
        json={"content": "Not allowed."},
        headers=auth_headers_for(outsider.id, workspace_id=project.workspace_id),
    )

    assert resp.status_code == 403
    assert await stream_events(redis_client) == []


async def test_reading_comments_publishes_nothing(
    client: AsyncClient, factory: DataFactory, redis_client: Redis
) -> None:
    project = await factory.project()
    author = await factory.member(project)
    task = await factory.task(project)
    await factory.comment(task, author.id)

    resp = await client.get(f"/api/v1/tasks/{task.id}/comments", headers=author.headers)

    assert resp.status_code == 200
    assert await stream_events(redis_client) == []


def _simulate_concurrent_write_after_commit(
    monkeypatch: pytest.MonkeyPatch, **concurrent_values: object
) -> None:
    """Make the post-commit refresh see another request's committed change.

    Once our commit releases the row lock, a concurrent request can commit before our
    refresh runs, so the refreshed task no longer holds the values this request wrote.
    """
    real_refresh = AsyncSession.refresh

    async def refresh_then_overwrite(
        self: AsyncSession, instance: object, *args: Any, **kwargs: Any
    ) -> None:
        await real_refresh(self, instance, *args, **kwargs)
        if isinstance(instance, Task):
            for name, value in concurrent_values.items():
                set_committed_value(instance, name, value)

    monkeypatch.setattr(AsyncSession, "refresh", refresh_then_overwrite)


async def test_status_event_reflects_this_request_despite_concurrent_write(
    client: AsyncClient,
    factory: DataFactory,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await factory.project()
    assignee = await factory.member(project)
    task = await factory.task(project, assignee=assignee.id)
    _simulate_concurrent_write_after_commit(monkeypatch, status=TaskStatus.todo)

    resp = await client.patch(
        f"/api/v1/tasks/{task.id}/status", json={"status": "in_progress"}, headers=assignee.headers
    )

    assert resp.status_code == 200
    [event] = await stream_events(redis_client)
    assert event.data == {"previous_status": "todo", "new_status": "in_progress"}


async def test_assignment_events_reflect_this_request_despite_concurrent_write(
    client: AsyncClient,
    factory: DataFactory,
    redis_client: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = await factory.project()
    manager = await factory.member(project, ProjectRole.manager)
    assignee = await factory.member(project)
    task = await factory.task(project)
    _simulate_concurrent_write_after_commit(monkeypatch, status=TaskStatus.todo, assignee_id=None)

    resp = await client.post(
        f"/api/v1/tasks/{task.id}/assign",
        json={"assignee_id": assignee.id, "status": "in_progress"},
        headers=manager.headers,
    )

    assert resp.status_code == 200
    status_event, assigned_event = await stream_events(redis_client)
    assert status_event.data == {"previous_status": "todo", "new_status": "in_progress"}
    assert assigned_event.event_type is TaskEventType.assigned
    assert assigned_event.data == {"previous_assignee_id": None, "new_assignee_id": assignee.id}
