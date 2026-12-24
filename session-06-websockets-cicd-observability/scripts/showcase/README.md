# TaskFlow live showcase

Run these commands from the Session 06 directory. The Compose project uses its own
PostgreSQL, Redis and MongoDB volumes. The database comparison creates a temporary
table. Each Jobs run adds synthetic records to the showcase database.

## Start the backend

Check the ports before starting. The console uses 18765, the API uses 18000, Grafana
uses 13000, Flower uses 15555, Redis uses 16379 and PostgreSQL uses 5433. All are bound
to 127.0.0.1. Free any occupied port before starting the stack.

Set `FLOWER_BASIC_AUTH` in your shell to a demo-only user and password joined by a
colon. Use those credentials if you open Flower during the presentation.

```sh
export POSTGRES_DB=taskflow_showcase POSTGRES_USER=taskflow POSTGRES_PASSWORD=taskflow
export FLOWER_PORT=5555
export SHOWCASE_GIT_SHA=$(git rev-parse HEAD)
docker compose --env-file /dev/null -p ee-showcase -f compose.yaml -f compose.showcase.yaml up --build -d
```

## Start the console

```sh
export DATABASE_URL=postgresql+asyncpg://taskflow:taskflow@127.0.0.1:5433/taskflow_showcase
export REDIS_URL=redis://127.0.0.1:16379/0
export MONGO_URL=mongodb://127.0.0.1:27017 MONGO_DB=taskflow_showcase
uv run --locked uvicorn scripts.demo_showcase:app --host 127.0.0.1 --port 18765
```

Open <http://127.0.0.1:18765>. Run the demos in order to carry the assignment
request from Jobs into Traces. Each tab streams its progress and shows results from
the current run.

- **Database** runs the same `COUNT(*)` before and after indexing one temporary
  50,000-row fixture. It warms each plan and displays the median of five PostgreSQL
  execution times and the actual scan selected. Each side streams its own steps and displays
  the PostgreSQL plan beneath its timing.
- **Queries** creates 100 tasks across 25 projects and 25 assignees inside one
  transaction, counts the SQL statements for lazy loading, `selectinload()` and the real
  task-list service, then rolls the transaction back.
- **Jobs** measures cache reads through FastAPI, verifies the Redis cache version, and
  waits for Celery to update the notification. The worker records notification status
  in PostgreSQL. It does not send email.
- **Traces** resolves the request in Loki and verifies the trace exists in Tempo.
  Without a recent assignment, it makes a fresh project-list request.
- **WebSockets** opens the task-activity WebSocket as a new manager, authenticates and
  subscribes, then tries a project without a role, a 5 KB message, an invalid token, an
  untrusted Origin and 31 messages in 10 seconds. It reads the connection gauge from the
  API's `/metrics`. The API does not yet send task events to subscribers.
- **Load** sends `GET /api/v1/projects` from 20 clients for 10 seconds, reports throughput,
  p50/p95/p99 and errors against a 200 ms p95 and 1% error target, and compares the count
  with the API's request counter and the p95 with Prometheus.
- **Releases** shows the local API's build identity and checks the project list and
  validation error response.

## Set a new Flower login

If you forgot the demo password, set a new `FLOWER_BASIC_AUTH` in the same shell
you use for startup. Recreate just Flower after setting the startup variables above:

```sh
docker compose --env-file /dev/null -p ee-showcase -f compose.yaml -f compose.showcase.yaml up -d --no-deps flower
```

## Stop the showcase

Stop Uvicorn with Ctrl-C. To stop the showcase containers while keeping their volumes,
use the same environment as startup and run:

```sh
docker compose --env-file /dev/null -p ee-showcase -f compose.yaml -f compose.showcase.yaml stop
```
