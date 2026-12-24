# Real-time Task Events

How a task change reaches connected clients (#121):

```
PATCH /tasks/{id}/status ─▶ Postgres commit ─▶ publish TaskEvent ─▶ Redis Pub/Sub channel
                                                                        │
                                ┌───────────────────────────────────────┼──────────────┐
                                ▼                                       ▼              ▼
                     API process A: forwarder               API process B: forwarder   …
                                │                                       │
                    its sockets subscribed to             its sockets subscribed to
                    the event's project                   the event's project
```

The REST API stays the source of truth. Events tell a client that something changed; a
client that may have missed some reloads over REST.

## Client contract

Connect to `/api/v1/ws/task-activity?workspace_id=<id>`, authenticate with the access token
in the first frame, then subscribe to one project. The handshake, heartbeat and close codes are
in [websocket-security.md](websocket-security.md). After `subscribed`, every task event for that
project arrives as:

```json
{
  "type": "task_event",
  "event": {
    "event_id": "6f1c…",
    "event_type": "task.status_changed",
    "schema_version": 1,
    "occurred_at": "2026-12-18T10:15:02.114Z",
    "task_id": 42,
    "workspace_id": 1,
    "project_id": 7,
    "actor_id": 3,
    "data": {"previous_status": "todo", "new_status": "in_progress"}
  }
}
```

| Field | Meaning |
|---|---|
| `event_id` | Unique per event. Use it to drop a duplicate. |
| `event_type` | Every `TaskEventType` is forwarded, so new types (such as `task.comment_added` from #122) arrive without changes here. Ignore types you don't know. |
| `schema_version` | Version of the `event` shape. Additive changes keep `1`; a breaking change raises it. |
| `occurred_at` | When the change was made (UTC), just before its commit. |
| `actor_id` | Who made the change; `null` if unknown. |
| `data` | Per type: `previous_status`/`new_status`; `previous_assignee_id`/`new_assignee_id` (assigned, unassigned); `comment_id`/`author_id` (comment added). |

`request_id` exists on the server-side event for log correlation and is not sent to clients.

**Client rules** (implemented in `scripts/ws_client.py`):

1. Subscribe first, then load the project's tasks over REST, then apply events. Loading after
   subscribing means no change can fall between the load and the first event.
2. Apply events as "the new value is X". An event the load already included then changes
   nothing, so replays and duplicates are harmless.
3. On any disconnect, reconnect with backoff, subscribe, and reload over REST. Events sent while
   disconnected are not replayed. The server closes with `1012` when the client may have missed
   events (see below) and with `1013` when it was too slow or events are unavailable; both mean
   "reconnect and reload".
4. Answer every `heartbeat` with its `pong`, or the server closes the socket with `4408`.

## Fan-out across API processes

Each API process holds only its own sockets, so an event must reach every process. At startup
each process runs `forward_task_events()` (`app/websockets/task_activity.py`, started in
`app/main.py`'s lifespan). It subscribes to the Redis Pub/Sub channel and hands each event to a
`TaskEventForwarder`, which:

- picks this process's sockets subscribed to the event's project (`subscribed_to`),
- checks each one's access again right before sending (`authorize_event`: workspace membership
  and project role, from the database). A member removed after subscribing gets nothing more and
  is closed with `4403`. At most 4 checks run at once per process, so a busy project can't take
  every database session from the process's REST requests (the pool holds 5),
- sends to all of them concurrently, each with a 2-second limit. A send that blocks that long is
  closed with `1013`, so it can't hold up the others; the client reconnects and reloads. With
  uvicorn's default WebSocket implementation a send is buffered rather than blocking, so a client
  that simply stops reading is closed by the heartbeat instead (`4408`, within 30 seconds).

`run_until_stopped` subscribes again after a Redis error, every 2 seconds until Redis is back.
Events published in between never reach this process, and a client that stayed connected would
not know. So each time the forwarder is subscribed (`ResyncOnSubscribe`), it closes this process's
subscribed sockets with `1012`, and those clients reconnect and reload.

While the forwarder is not subscribed (the API is starting, or Redis is slow or down), a
`subscribe` is held open: the server sends `subscribed` only once the forwarder is listening,
so the client's reload after it can't miss anything, and the forwarder's `1012` never hits a
client that has just subscribed. So a slow start closes nobody. If events are still unavailable
after 10 seconds, the client is closed with `1013` and retries with its backoff.

The forwarder's Redis client PINGs every 30 seconds (`health_check_interval`). A connection that
died without a reset (a NAT or load balancer idle timeout) then fails once the OS gives up on it,
and is replaced as above, instead of staying silent for good. If the forwarder stops on anything
other than a Redis error, it is logged at once (`Task event forwarder stopped`).

**In-process broadcast vs Redis fan-out.** Broadcasting from the request that made the change
(a loop over the registry, no Redis) is simpler and has no extra hop. It only reaches sockets on
the same process, though: with two uvicorn workers or two containers, half the clients would
miss each change. Redis Pub/Sub delivers every message to every subscriber, which is exactly
"every process gets every event". The cost is a Redis round trip and one more component that
can fail (see below).

## Delivery guarantees

| Property | What TaskFlow provides |
|---|---|
| Rolled-back changes | Never sent. Events are published only after the commit. |
| Delivery | At most once. An event can be lost (see below) but not invented. |
| Duplicates | None expected: each event is published once and sent once per socket. `event_id` is unique, so a client can drop one it has already seen. |
| Order | Each forwarder sends events one at a time, in the order Redis delivers them. Changes made at the same moment (concurrent requests, or different API processes) have no guaranteed order between them. Compare `occurred_at` if it matters; the REST reload is the tie-breaker. |
| Missed events | Not replayed. The client reloads over REST after reconnecting, and the server closes sockets that may have missed events (`1012`). |

Where an event can be lost:

- **Publish fails after the commit** (Redis down at that moment). The change is committed, the
  request still succeeds, and the event is logged as unpublished
  ([redis-pubsub-vs-streams.md](../session-05/redis-pubsub-vs-streams.md) explains this gap).
- **An API process is not subscribed** (Redis down or restarting). Pub/Sub keeps no copy for
  absent subscribers.
- **A client is disconnected**, or was closed for being slow.

In every case the client recovers the same way: reconnect, subscribe, reload over REST. When
Redis is unreachable, the forwarders' subscriptions break too, so once Redis is back every
process closes its subscribers with `1012` and they reload. One case is not covered: a publish
that fails while the subscription stays up (Redis refusing writes, say, but still delivering).
Clients then learn of the change at their next reload.

## What happens when something fails

Checked on the local Docker stack on 2026-12-18 (`demos/session-06/02-realtime-task-events/demo.md`
has the commands and output):

| Failure | Lost | Delayed | Recovered |
|---|---|---|---|
| A client closes during updates | The events while it was away; they are not replayed. | Nothing else. | On reconnect its reload matched the database exactly (40 tasks, same counts by status). |
| The API container restarts during updates | Events for changes made while clients were reconnecting. | The REST calls made during the ~3 s restart got no response. | uvicorn closed the sockets with `1012`; clients retried with backoff (1, 2, 4 s) and reloaded the current state. |
| Redis stops during updates | Both events for the 2 changes made while it was down (logged `Could not publish`). The changes themselves committed (200). | The forwarder retried every 2 s. | Once Redis was back, the forwarder resubscribed and closed 3 sockets with `1012`; they reloaded, then got the next change live. |
| Redis paused for 5 s (`docker compose pause redis`) | The event for the change made while paused (logged `Could not publish`); the change committed (200). | Nothing else. | Not noticed: the forwarder's connection survived, so no `1012` and no reload. The client caught up only when the next event for the task arrived. |


## Pub/Sub vs the stream

Session 05 publishes each event to both the Pub/Sub channel (`taskflow:task-events`) and the
stream (`taskflow:task-events:stream`). The
WebSocket fan-out reads Pub/Sub on purpose:

- Every process needs every event. A stream consumer group splits entries between its
  consumers, so each process would see only some of them. Giving each process its own group
  would work, but then each group needs its own cleanup, and a restarted process would replay
  a backlog to sockets that already reloaded over REST.
- Live notifications are only useful now. A stream's durability buys replay, which clients
  don't need because they reload over REST.

The stream stays where durability matters: consumers that must process every event (the
session-05 processor, dead letters and retries).

## WebSockets vs Server-Sent Events vs polling

| | WebSocket (chosen) | Server-Sent Events | Polling |
|---|---|---|---|
| Direction | Both ways: the client also sends subscribe and pong | Server to client only; changing subscription needs a new request | Client asks |
| Auth | Token in the first frame, never in a URL | `EventSource` can't set headers, so the token tends to end up in the URL or a cookie | Normal request headers |
| Latency | Push, sub-second | Push, sub-second | Up to the poll interval |
| Reconnect | Up to the client (`scripts/ws_client.py`) | Built into `EventSource`, with `Last-Event-ID` | Nothing to reconnect |
| Load | One long-lived connection per client | Same | A request per client per interval, even when nothing changed |

SSE would also fit a read-only feed and gets reconnect for free. WebSockets were chosen because
#120 already built the authenticated, project-scoped socket (token in the first frame, per-event
re-authorization, heartbeats), and the client sends messages too. Polling stays the fallback:
it's the REST reload in rule 3.

## Latency

Target (set before measuring): **p95 ≤ 250 ms** from a change to its event arriving, with 2
clients and 100 status changes on the local Docker stack. Measured with
`scripts/realtime_latency.py` (`make realtime-latency`): **p95 20.8 ms, no events lost**. With 10
clients p95 was 24.4 ms. Full results are in
[slo-and-deliverables.md](slo-and-deliverables.md#real-time-event-latency-121).

## Limits

- Each delivery checks access in the database (three small queries per subscriber per event),
  at most 4 at a time per process so a busy project can't drain the connection pool. That keeps
  revocation immediate, but the cost grows with subscribers: 10 clients measured fine (p95
  24.4 ms), hundreds per project would not be. A short-lived cache of the check would be the next
  step.
- A send that blocks delays the next event for everyone on its process by up to 2 seconds
  before that client is closed.
- A Redis connection that dies without a reset is only noticed when the OS gives up on it (the
  PING write fails), which can take minutes. A short pause of Redis (`docker compose pause
  redis` for 5 seconds, tested) is not noticed by the forwarder: its connection survives, so no
  `1012` is sent. The change made meanwhile still returned 200, its publish failed (`Could not
  publish task events`), and clients missed that event without being told; they caught up only
  when the next event for that task arrived.
- Subscribers are found by scanning this process's open sockets for each event. That's fine
  for hundreds of sockets per process; an index by project would be the next step.
