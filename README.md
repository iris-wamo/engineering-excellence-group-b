# engineering-excellence-group-b
A production-minded FastAPI backend demonstrating clean REST API design, validation, consistent response models, pagination, filtering, and maintainable architecture.

This repo is organized as a series of engineering exercises, one directory per session, each building on the last.

## Sessions

### Session 01 — API Design ([`session-01-api-design/`](session-01-api-design/))

Build the base version of TaskFlow — a team work-management backend — with clean API contracts. This session established:

- A layered architecture (`endpoint → service → repository → model`) with a shared error envelope for every error response.
- SQLAlchemy models and Alembic migrations for the core data model: `user`, `project`, `task`, and the `project_user` membership join.
- CRUD APIs for Users, Projects, and Tasks, each with validation, pagination, and consistent error handling.

See [`session-01-api-design/README.md`](session-01-api-design/README.md) for setup instructions.

### Session 02 — Dockerization & Code Quality ([`session-02-dockerization-and-code-quality/`](session-02-dockerization-and-code-quality/))

Take the Session 01 API and harden it for production use. This session covers:

- Migrating the database layer from synchronous to async SQLAlchemy, so the API is non-blocking end-to-end.
- Dockerizing the application.
- Code-quality tooling: mypy type checking, pre-commit hooks, and a Makefile for common project commands.
- Reviewing and tightening exception handling for environment-specific behavior.

See [`session-02-dockerization-and-code-quality/README.md`](session-02-dockerization-and-code-quality/README.md) for setup instructions.


### Session 03 — Database Correctness, Transactions, Migrations, and Query Performance ([`session-03-db-transactions-migrations/`](session-03-db-transactions-migrations/))

Take the Session 02 API forward with a focus on database correctness, transactions, migrations, and query performance.

See [`session-03-db-transactions-migrations/README.md`](session-03-db-transactions-migrations/README.md) for setup instructions.


### Session 04 — CSR, Shared Backend Package, Domain Workflow Refactor, and RBAC ([`session-04-shared-backend-domain-rbac/`](session-04-shared-backend-domain-rbac/))

Take the Session 03 API forward with a focus on codebase separation, a reusable shared backend package, domain workflows, authentication/RBAC, and raw data normalization into relational models.

See [`session-04-shared-backend-domain-rbac/README.md`](session-04-shared-backend-domain-rbac/README.md) for setup instructions.


### Session 05 — Async Programming, Redis Caching & Channeling, Celery Background Jobs & Monitoring ([`session-05-async-redis-celery/`](session-05-async-redis-celery/))

Move TaskFlow from a basic API into an asynchronous backend workflow. This session covers:

- Non-blocking async endpoints vs. blocking I/O and external calls.
- Redis caching with explicit TTL, key namespacing, and cache invalidation strategies.
- Redis Pub/Sub vs. Redis Streams for event channeling, offline consumers, and delivery guarantees.
- Celery background workers with retry policies, error handling, and worker-down resilience.
- Celery Beat for periodic scheduled tasks and overlap prevention.
- Flower dashboard for real-time Celery worker, task, and retry monitoring.

See [`session-05-async-redis-celery/README.md`](session-05-async-redis-celery/README.md) for setup instructions.


### Session 06 — WebSockets, CI/CD, Observability, and the Backend Capstone ([`session-06-websockets-cicd-observability/`](session-06-websockets-cicd-observability/))

Close the backend track by delivering real-time updates, enforcing quality automatically, and diagnosing the running system. This session covers:

- Authenticated WebSocket connections with per-project access and real-time task updates fanned out through Redis.
- A GitHub Actions PR quality gate, tagged image builds, and a staged release and rollback.
- Structured logs, Prometheus metrics, request tracing, and a Grafana dashboard.
- Health checks and a reproducible incident simulation with a written incident report.
- The Sessions 1–6 leadership showcase: slide deck, demo index, and scorecard.

See [`session-06-websockets-cicd-observability/README.md`](session-06-websockets-cicd-observability/README.md) for setup instructions.


## Forking a new session

Each session is a standalone copy of the previous one. When you fork `session-NN` into the next session directory:

- Add the new session to the list above.
- Update `CURRENT_SESSION` in [`.github/workflows/alembic-heads.yml`](.github/workflows/alembic-heads.yml) to the new directory name. The Alembic single-head check only runs against that one session; if it is not updated, the new session's migrations are not checked.
- Update `CURRENT_SESSION` in [`.github/workflows/session-quality.yml`](.github/workflows/session-quality.yml) the same way. The PR quality gate (lint, type check, migrations, tests) only runs against that session; with a stale value it keeps checking the old session, and PRs that touch only the new one skip every check and still pass green.
- Update `CURRENT_SESSION` in [`.github/workflows/release.yml`](.github/workflows/release.yml) and [`.github/workflows/release-deploy.yml`](.github/workflows/release-deploy.yml) the same way. The release workflow builds and deploys the image from that session's directory; with a stale value every merge keeps releasing the old session.

## Munna Reviewer

[`.github/workflows/munna-reviewer.yml`](.github/workflows/munna-reviewer.yml) leaves a one-line Roman Urdu comment on a PR when one of these workflows fails on it:

- **Session quality gate** ([`session-quality.yml`](.github/workflows/session-quality.yml)): lint, type check, migrations or tests.
- **PR title** ([`pr-title.yml`](.github/workflows/pr-title.yml)): the conventional-commit title check.
- **PR description** ([`pr-body.yml`](.github/workflows/pr-body.yml)): the description format below.

Each comment is a random line from the list in [`.github/scripts/munna-reviewer.js`](.github/scripts/munna-reviewer.js), never one already used on that PR until all have been, followed by 1 to 3 random laughing emojis. Each workflow gets one comment per PR, updated in place on later failures. It only comments: it is not a required check and never blocks a merge. It ignores PRs from forks and failures on commits the PR has already moved past, and as a `workflow_run` workflow it only runs from `main`. With the repo variable `MUNNA_CLIENT_ID` and secret `MUNNA_PRIVATE_KEY` (the Munna Reviewer GitHub App, installed on this repo with *Pull requests: Read and write*) it posts as that App; otherwise as `github-actions[bot]`. Run its tests with `node --test .github/scripts/`.

## Pull request description format

Every PR in this repository must use the following structure. This applies to every directory/project in this repo, not just the one it's introduced in.

```markdown
## Summary
- Bullet list of concrete changes made

## Why
1-2 sentences on the motivation/context, not just a restatement of the summary

## Assumptions Taken (if any)
- Any assumption made where requirements were ambiguous or unspecified

## Test plan
- [x] Actual command run and its real outcome (e.g. `uv run ruff check .` — passes)
- [x] Actual command run and its real outcome (e.g. `uv run pytest` — runs cleanly, 3 passed)
```

Test plan items must reflect commands that were actually run, with their real results — not unchecked TODO placeholders.
