# Session 06 — SLOs & Deliverables

## Overview
Placeholder for Session 06 objectives, targets and measured results. Targets are teaching targets, not claimed system performance; record observed results separately.

## Topics Covered
- Real-time notification latency (p95 from commit to event arrival)
- Authorization correctness for WebSocket connections and subscriptions
- CI quality enforcement and pipeline run duration
- API p95 latency and error rate under controlled load
- Incident detectability and time to detection
- Recovery and data integrity after reconnect or restore

## API health and latency (#126)

Target set before measuring. It is a teaching target for a local stack, not a production claim.

| | Value |
|---|---|
| Endpoint | `GET /api/v1/projects` (anonymous, Workspace 1) |
| Target | p95 ≤ 200 ms and error rate (5xx or failed requests) ≤ 1% |
| Workload | 20 concurrent clients, back to back, for 60 s (`make load-test`, `scripts/load_test.py`) |
| Environment | Local Docker stack on a MacBook (api: one uvicorn process with `--reload`) |
| Date | 2026-11-15 |

Observed:

| Source | Requests | p50 | p95 | p99 | Errors |
|---|---|---|---|---|---|
| Client (`make load-test`) | 25,236 (420.6/s) | 41.4 ms | **81.1 ms** | 169.6 ms | **0 (0.00%)** |
| Server (Prometheus, `taskflow_http_request_duration_seconds`) | | | 96.2 ms | | 0 5xx |

Result: **target met**. The server p95 is an estimate within histogram buckets (50–100 ms here),
so it is coarser than the client figure. The p99 at about 2× p95 is worth watching if the
workload grows.

## Real-time event latency (#121)

Target set before measuring. It is a teaching target for a local stack, not a production claim.

| | Value |
|---|---|
| Measure | Time from a task status change (`occurred_at`, taken just before the commit) to the event arriving at each WebSocket client |
| Target | p95 ≤ 250 ms, and no lost events |
| Workload | 2 clients subscribed to one project; 100 status changes on one task, one at a time (`make realtime-latency`, `scripts/realtime_latency.py`) |
| Environment | Local Docker stack on a MacBook (api: one uvicorn process with `--reload`); client and API on the same machine, so one clock |
| Date | 2026-12-18 |

Observed:

| Run | Events received | p50 | p95 | p99 | max |
|---|---|---|---|---|---|
| 2 clients | 200/200 | 7.4 ms | **20.8 ms** | 59.8 ms | 60.0 ms |
| 2 clients (repeat) | 200/200 | 7.2 ms | 13.6 ms | 21.3 ms | 21.5 ms |
| 10 clients (for context) | 1000/1000 | 12.3 ms | 24.4 ms | 39.5 ms | 55.5 ms |
| 10 clients (repeat) | 1000/1000 | 12.2 ms | 23.9 ms | 80.4 ms | 88.2 ms |

Result: **target met**, with no events lost. The figure includes the commit itself, so it
slightly over-states commit-to-arrival. Each delivery re-checks the subscriber's access in the
database, so latency will grow with many more subscribers
([realtime-events.md](realtime-events.md#limits)).
