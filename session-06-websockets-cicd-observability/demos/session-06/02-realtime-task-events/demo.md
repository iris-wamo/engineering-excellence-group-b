# Demo 02 — Real-time Task Updates

## Loom Video
Paste Loom link here.

## Objective
Show a task change travelling API → Postgres → Redis → every subscribed WebSocket client, only
to clients authorized for that project, and show how a client that misses events (closed, API
restart, Redis outage) gets back to the database's state by reloading over REST.

## Scenario
Two teammates watch project 2 while its owner moves a task and reassigns it. A member of another
project must see nothing. Then things fail one at a time: a client closes, the API restarts,
Redis stops. Each time the question is what was lost, what was delayed, and how the client
recovers.

## Commands / Steps Used
```bash
make docker-up
make seed   # resets the database to the demo data (seed 42); users log in with password123

# Three terminals: two watchers of project 2, one of project 5
uv run python -m scripts.ws_client --email dakota.davis2@example.com --password password123 --project-id 2
uv run python -m scripts.ws_client --email morgan.moore4@example.com --password password123 --project-id 2
uv run python -m scripts.ws_client --email quinn.jones3@example.com --password password123 --project-id 5

# As Dakota (owner of project 2): create a task assigned to herself, move it, reassign it
TOKEN=$(curl -s -X POST localhost:8000/api/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"dakota.davis2@example.com","password":"password123"}' | jq -r .access_token)
H=(-H "Authorization: Bearer $TOKEN" -H "X-Workspace-ID: 1" -H 'content-type: application/json')
TID=$(curl -s "${H[@]}" -X POST localhost:8000/api/v1/tasks \
  -d '{"title":"Realtime demo task","project_id":2,"assignee_id":2}' | jq .id)
curl -s "${H[@]}" -X PATCH localhost:8000/api/v1/tasks/$TID/status -d '{"status":"in_progress"}'
curl -s "${H[@]}" -X POST localhost:8000/api/v1/tasks/$TID/assign -d '{"assignee_id":4}'

# Failures, one at a time, while changing the task's status
#   1. stop Dakota's client (Ctrl+C), make changes, start it again
#   2. docker compose restart api
#   3. docker compose stop redis; make changes; docker compose start redis
#   4. docker compose pause redis; make a change; docker compose unpause redis; make a change

# State in the database, to compare with a client's reload line
docker compose exec db psql -U taskflow -d taskflow -c \
  "select status, count(*) from task where project_id = 2 group by status"

# Latency against the target
make realtime-latency EMAIL=dakota.davis2@example.com PASSWORD=password123 PROJECT=2
```

## Expected Behavior
- Both project 2 watchers print the same events in the same order; the project 5 watcher prints
  nothing.
- A client's `reloaded over REST` line after any reconnect matches the database's counts.
- API restart and Redis outage close the sockets with `1012`; clients reconnect and reload.
- p95 change-to-arrival ≤ 250 ms with no lost events.

## Actual Findings
Run on the local Docker stack on 2026-12-18.

**Two clients, one status change and one assignment.** Dakota's and Morgan's clients printed the
same three events: `task.assigned` (the task was created assigned to Dakota),
`task.status_changed`, then `task.assigned` to Morgan. Quinn's client on project 5 printed only
its initial reload line.

**Client closed during updates.** With Dakota's client stopped, the task was reassigned and moved
to `review`, then `done`. Morgan's client printed all three live. Dakota's client, started again,
did not get them (no replay); its reload line matched the database exactly.

**API restarted during updates** (status toggled every 0.5 s). Both clients got the changes up to
the restart, then a `1012` close from uvicorn's shutdown. The 6 REST calls made during the ~3 s
restart got no response. The clients retried after 1, 2 and 4 s, so the 4 changes made after the
API was back but before they reconnected were not delivered live. Their reload line showed the
task in its final state, matching the database.

**Redis stopped during updates.** Both changes made while Redis was down returned 200 and were
committed; their events were logged as `Could not publish task events …`. The forwarder logged
`Consumer stopped on a Redis error; restarting in 2.0s`. When Redis came back it logged
`Subscribed to task events again; closed 3 sockets to reload`. All three clients reconnected
within a second, reloaded (task in `review`, as in the database), and then got the next change
live.

**Redis paused for 5 seconds.** The change made while paused returned 200; its publish failed
(`Could not publish task events …`). Morgan's client got nothing for it and was not closed: the
forwarder's connection survived the pause, so there was no `1012`. The next change after
`unpause` arrived live as `done -> review`, which is how the client learned the task had been
`done` in between.

**Latency.** p95 20.8 ms, all 200 events received (target p95 ≤ 250 ms: met). Repeat run p95
13.6 ms. With 10 clients: p95 24.4 ms, 1000/1000 received.

## Evidence
Client output, two clients on project 2 and one on project 5:

```
== Dakota (project 2)
subscribed; reloaded over REST: 39 tasks (done 12, in_progress 16, todo 11)
09:31:53 task 204 task.assigned assignee None -> 2 (by user 2)
09:31:53 task 204 task.status_changed todo -> in_progress (by user 2)
09:31:53 task 204 task.assigned assignee 2 -> 4 (by user 2)
== Morgan (project 2)
subscribed; reloaded over REST: 39 tasks (done 12, in_progress 16, todo 11)
09:31:53 task 204 task.assigned assignee None -> 2 (by user 2)
09:31:53 task 204 task.status_changed todo -> in_progress (by user 2)
09:31:53 task 204 task.assigned assignee 2 -> 4 (by user 2)
== Quinn (project 5)
subscribed; reloaded over REST: 37 tasks (done 16, in_progress 7, todo 14)
```

Client closed, three changes made, client started again:

```
== Dakota after reconnect
subscribed; reloaded over REST: 40 tasks (done 13, in_progress 16, todo 11)
== database, project 2
todo|11
in_progress|16
done|13
task 204: done, assignee 2
```

API restart:

```
09:39:29 task 204 task.status_changed done -> review (by user 2)
disconnected (ConnectionClosedError(Close(code=1012, reason=''), …)); reconnecting in 1s
disconnected (ReadError('')); reconnecting in 2s
disconnected (ReadError('')); reconnecting in 4s
subscribed; reloaded over REST: 40 tasks (done 13, in_progress 16, todo 11)
```

Redis stopped and started (client, then API log):

```
09:41:36 task 204 task.status_changed done -> review (by user 2)
disconnected (ConnectionClosedError(Close(code=1012, reason=''), …)); reconnecting in 1s
subscribed; reloaded over REST: 40 tasks (done 12, in_progress 16, review 1, todo 11)
09:41:42 task 204 task.status_changed review -> done (by user 2)

"message": "Consumer stopped on a Redis error; restarting in 2.0s"
"message": "Could not publish task events task.status_changed:b686b359-…"
"message": "Could not publish task events task.status_changed:9bd5307e-…"
"message": "[pubsub] Subscribed to channel taskflow:task-events"
"message": "Subscribed to task events again; closed 3 sockets to reload"
```

Redis paused (the changes in local time, then Morgan's client in UTC, then the API log):

```
15:02:25 -> review 200
15:02:25 pause redis
15:02:27 -> done 200
15:02:30 unpause redis
15:02:33 -> review 200

subscribed; reloaded over REST: 44 tasks (done 13, in_progress 16, todo 15)
10:02:25 task 204 task.status_changed done -> review (by user 2)
10:02:33 task 204 task.status_changed done -> review (by user 2)

"message": "Could not publish task events task.status_changed:75c8b51c-…"
```

Latency:

```
100 status changes, 2 clients on project 2 ...
events received: 200/200  lost: 0  in 1.8s
change-to-arrival ms: p50 7.4  p95 20.8  p99 59.8  max 60.0
target p95 <= 250 ms: met
target no lost events: met
```

## What We Learned
Fill in after recording.

## Open Questions
- At what subscriber count should the per-event access check be cached, and for how long can a
  removed member keep receiving events?
- Should a missed-publish (Redis refusing writes while subscriptions stay up) also tell clients
  to reload, for example with a periodic "reload" hint?
