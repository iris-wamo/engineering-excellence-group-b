"""Watch a project's task events over the TaskFlow WebSocket.

Logs in, subscribes to the project, loads its tasks over REST (the source of truth) and applies
each task event to that local copy. When the connection drops it reconnects, subscribes and
reloads over REST again: events sent while it was away are not replayed, so the reload is what
keeps the copy right. The client contract is in docs/session-06/realtime-events.md.

    uv run python -m scripts.ws_client --email you@example.com --password ... --project-id 1
"""

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime
from typing import Any

import httpx
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

Tasks = dict[int, dict[str, Any]]


class SubscriptionRefused(Exception):
    """The server refused the token or the project: reconnecting would not help."""


async def login(http: httpx.AsyncClient, email: str, password: str) -> str:
    response = await http.post("/api/v1/auth/login", json={"email": email, "password": password})
    response.raise_for_status()
    return str(response.json()["access_token"])


async def load_tasks(
    http: httpx.AsyncClient, token: str, workspace_id: int, project_id: int
) -> Tasks:
    headers = {"Authorization": f"Bearer {token}", "X-Workspace-ID": str(workspace_id)}
    tasks: Tasks = {}
    page = 1
    while True:
        response = await http.get(
            "/api/v1/tasks",
            params={"project_id": project_id, "page": page, "page_size": 100},
            headers=headers,
        )
        response.raise_for_status()
        body = response.json()
        tasks.update({task["id"]: task for task in body["items"]})
        if page * body["page_size"] >= body["total"]:
            return tasks
        page += 1


async def _expect(ws: ClientConnection, frame_type: str) -> dict[str, Any]:
    frame: dict[str, Any] = json.loads(await ws.recv())
    if frame.get("type") != frame_type:
        raise SubscriptionRefused(f"expected {frame_type!r}, got {frame}")
    return frame


async def subscribe(
    api_url: str, token: str, workspace_id: int, project_id: int
) -> ClientConnection:
    """Open the socket, authenticate and subscribe; return it ready for task events."""
    ws_url = api_url.replace("http", "ws", 1)
    ws = await connect(f"{ws_url}/api/v1/ws/task-activity?workspace_id={workspace_id}")
    try:
        await _expect(ws, "ready")
        await ws.send(json.dumps({"type": "authenticate", "token": token}))
        await _expect(ws, "authenticated")
        await ws.send(json.dumps({"type": "subscribe", "project_id": project_id}))
        await _expect(ws, "subscribed")
    except BaseException:
        await ws.close()
        raise
    return ws


async def next_event(ws: ClientConnection) -> dict[str, Any]:
    """The next task event. Answers the server's heartbeats on the way, or it closes us."""
    while True:
        frame: dict[str, Any] = json.loads(await ws.recv())
        if frame.get("type") == "heartbeat":
            await ws.send(json.dumps({"type": "pong", "nonce": frame["nonce"]}))
        elif frame.get("type") == "task_event":
            return dict(frame["event"])
        elif frame.get("type") == "error":
            print(f"server error: {frame}", file=sys.stderr)


def apply(tasks: Tasks, event: dict[str, Any]) -> None:
    """Update the local copy. Events carry the new value, so applying one the last reload
    already included leaves the same state; other event types change nothing here."""
    task = tasks.setdefault(event["task_id"], {"id": event["task_id"]})
    if event["event_type"] == "task.status_changed":
        task["status"] = event["data"]["new_status"]
    elif event["event_type"] in ("task.assigned", "task.unassigned"):
        task["assignee_id"] = event["data"]["new_assignee_id"]


def summary(tasks: Tasks) -> str:
    """Task count by status, to compare with the database after a reload."""
    counts = Counter(task.get("status") for task in tasks.values())
    by_status = ", ".join(f"{status} {n}" for status, n in sorted(counts.items()))
    return f"{len(tasks)} tasks ({by_status})"


def describe(event: dict[str, Any]) -> str:
    data = event["data"]
    change = {
        "task.status_changed": lambda: f"{data['previous_status']} -> {data['new_status']}",
        "task.assigned": lambda: (
            f"assignee {data['previous_assignee_id']} -> {data['new_assignee_id']}"
        ),
        "task.unassigned": lambda: f"assignee {data['previous_assignee_id']} -> none",
        "task.comment_added": lambda: f"comment {data['comment_id']}",
    }.get(event["event_type"], lambda: json.dumps(data))()
    at = datetime.fromisoformat(event["occurred_at"]).strftime("%H:%M:%S")
    return (
        f"{at} task {event['task_id']} {event['event_type']} {change} (by user {event['actor_id']})"
    )


async def watch(args: argparse.Namespace) -> None:
    delay = 1.0
    async with httpx.AsyncClient(base_url=args.api, timeout=10) as http:
        while True:
            try:
                token = await login(http, args.email, args.password)
                ws = await subscribe(args.api, token, args.workspace_id, args.project_id)
                async with ws:
                    # Reload after subscribing, so no change can fall between the reload and
                    # the first event.
                    tasks = await load_tasks(http, token, args.workspace_id, args.project_id)
                    print(f"subscribed; reloaded over REST: {summary(tasks)}", flush=True)
                    delay = 1.0
                    while True:
                        event = await next_event(ws)
                        apply(tasks, event)
                        print(describe(event), flush=True)
            except (ConnectionClosed, OSError, httpx.HTTPError) as exc:
                print(f"disconnected ({exc!r}); reconnecting in {delay:.0f}s", file=sys.stderr)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--project-id", type=int, required=True)
    parser.add_argument("--workspace-id", type=int, default=1)
    try:
        asyncio.run(watch(parser.parse_args()))
    except SubscriptionRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
