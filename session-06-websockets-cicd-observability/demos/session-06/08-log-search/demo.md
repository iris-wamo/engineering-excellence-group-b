# Demo 08 — Log Search and Logs ↔ Traces in Grafana

## Loom Video
Paste Loom link here.

## Objective
Show that the API and worker log lines can be searched in Grafana (Loki), and that a log line
leads to its trace in Tempo and a span leads back to its log lines, without reading container
output by hand.

## Scenario
A user reports one failing request. With logs only on container stdout, finding its record means
`docker compose logs | grep` on each container, then copying the `trace_id` into Tempo by hand.
With Loki, it is one query and one click in the same tool.

## Commands / Steps Used
```bash
make docker-up

# A success, a domain error, and a path that matches no route
curl -s localhost:8000/api/v1/projects > /dev/null
curl -s localhost:8000/api/v1/projects/999999 > /dev/null
curl -s localhost:8000/nope/123 > /dev/null
```

Then in Grafana (<http://127.0.0.1:3000>), Explore > Loki:

1. `{service="api", logger="app.requests"}`: one record per request.
2. `{service="api", logger="app.requests"} | json | status >= 400`: only the two 404s.
3. Expand the `GET /api/v1/projects` line, then click **View trace**: Tempo opens the request
   span with its SQL spans.
4. On the request span, click **Logs for this span**: Loki shows that request's record.

Without the UI, the same checks from the shell:

```bash
docker compose exec grafana wget -qO- http://loki:3100/loki/api/v1/label/service/values
T=$(docker compose logs api --since 1m --no-log-prefix | grep '"GET /api/v1/projects"' \
  | tail -1 | grep -oE '"trace_id": "[0-9a-f]+"' | grep -oE '[0-9a-f]{32}')
docker compose exec grafana wget -qO- "http://tempo:3200/api/traces/$T" | head -c 300
```

## Expected Behavior
- The `service` label lists `api`, `celery-beat`, `celery-worker` and `flower`. It does not list
  db, mongo, redis or the observability containers.
- `level` and `logger` are labels; `request_id` and `trace_id` are not.
- A request line's **View trace** opens the same trace Tempo returns for its `trace_id`.
- **Logs for this span** finds the request record by its `trace_id`.

## Actual Findings
Checked on the local Docker stack on 2026-12-17 from the shell commands above:

- `service` values: `api`, `celery-beat`, `celery-worker`, `flower`. `level` values: `INFO`,
  `WARNING`.
- `GET /api/v1/projects` logged `trace_id` `d9d890f9…`. Tempo returned that trace with the
  `GET /api/v1/projects` server span and its `SELECT` spans. The Logs-for-span query
  (`{service=~".+"} |= "<trace_id>"`) returned exactly that request's `app.requests` line.
- Lines written before Alloy starts tailing a container are not sent: requests made while Alloy
  was still starting did not appear in Loki.

The Grafana UI steps (1–4) still need to be recorded.

## What We Learned
Fill in after recording.

## Open Questions
- How long should Loki keep request records, given they contain user and workspace IDs?
- On a shared host, should Alloy read Docker's log files instead of the Docker socket?
