"""Time from a task change to its event arriving at WebSocket clients, checked against a p95 target.

Connects N clients subscribed to the project, creates a probe task, then changes its status U
times, one change at a time (todo <-> in_progress). For each change it waits for the event on
every client and records arrival time minus the event's `occurred_at`. That timestamp is taken
when the change is made, just before the commit, so the figure slightly over-states
commit-to-arrival. Client and API must share a clock: run both on the same machine. The target
is a teaching target (docs/session-06/slo-and-deliverables.md). Each run leaves its probe task
in the project (the API has no task delete); `make seed` resets the data.

    uv run python -m scripts.realtime_latency --email you@example.com --password ... --project-id 1
"""

import argparse
import asyncio
import statistics
import time
from datetime import datetime

import httpx
from websockets.asyncio.client import ClientConnection

from scripts.ws_client import login, next_event, subscribe


async def _arrival(ws: ClientConnection, task_id: int, new_status: str, sent_at: float) -> float:
    """Seconds from the matching status change to its arrival on this client. Events from
    before `sent_at` are skipped: one that arrived after its own timeout must not be counted
    against a later change to the same status."""
    while True:
        event = await next_event(ws)
        occurred_at = datetime.fromisoformat(event["occurred_at"]).timestamp()
        if (
            event["task_id"] == task_id
            and event["event_type"] == "task.status_changed"
            and event["data"]["new_status"] == new_status
            and occurred_at >= sent_at
        ):
            return time.time() - occurred_at


async def run(args: argparse.Namespace) -> tuple[list[float], int]:
    latencies: list[float] = []
    lost = 0
    async with httpx.AsyncClient(base_url=args.api, timeout=10) as http:
        token = await login(http, args.email, args.password)
        headers = {"Authorization": f"Bearer {token}", "X-Workspace-ID": str(args.workspace_id)}
        me = await http.get("/api/v1/auth/me", headers=headers)
        me.raise_for_status()
        # Assigned to the caller: only a task's assignee may change its status.
        created = await http.post(
            "/api/v1/tasks",
            json={
                "title": "Real-time latency probe",
                "project_id": args.project_id,
                "assignee_id": me.json()["id"],
            },
            headers=headers,
        )
        created.raise_for_status()
        task_id = created.json()["id"]
        clients = [
            await subscribe(args.api, token, args.workspace_id, args.project_id)
            for _ in range(args.clients)
        ]
        try:
            for i in range(args.updates):
                new_status = "in_progress" if i % 2 == 0 else "todo"
                sent_at = time.time()
                response = await http.patch(
                    f"/api/v1/tasks/{task_id}/status", json={"status": new_status}, headers=headers
                )
                response.raise_for_status()
                for result in await asyncio.gather(
                    *(
                        asyncio.wait_for(_arrival(ws, task_id, new_status, sent_at), args.timeout)
                        for ws in clients
                    ),
                    return_exceptions=True,
                ):
                    if isinstance(result, float):
                        latencies.append(result)
                    else:
                        lost += 1
        finally:
            for ws in clients:
                await ws.close()
    return latencies, lost


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--email", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--project-id", type=int, required=True)
    parser.add_argument("--workspace-id", type=int, default=1)
    parser.add_argument("--clients", type=int, default=2)
    parser.add_argument("--updates", type=int, default=100)
    parser.add_argument("--timeout", type=float, default=5.0, help="seconds to wait per event")
    parser.add_argument("--p95-target-ms", type=float, default=250.0)
    args = parser.parse_args()

    print(f"{args.updates} status changes, {args.clients} clients on project {args.project_id} ...")
    started = time.monotonic()
    latencies, lost = asyncio.run(run(args))
    elapsed = time.monotonic() - started
    expected = args.updates * args.clients
    print(f"events received: {len(latencies)}/{expected}  lost: {lost}  in {elapsed:.1f}s")
    if len(latencies) < 2:
        print("Too few events to compute percentiles; is the API running?")
        return 1

    cuts = statistics.quantiles(latencies, n=100)
    p50, p95, p99 = (cuts[49] * 1000, cuts[94] * 1000, cuts[98] * 1000)
    print(
        f"change-to-arrival ms: p50 {p50:.1f}  p95 {p95:.1f}  p99 {p99:.1f}"
        f"  max {max(latencies) * 1000:.1f}"
    )
    p95_ok = p95 <= args.p95_target_ms
    print(f"target p95 <= {args.p95_target_ms:.0f} ms: {'met' if p95_ok else 'MISSED'}")
    print(f"target no lost events: {'met' if lost == 0 else 'MISSED'}")
    return 0 if p95_ok and lost == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
