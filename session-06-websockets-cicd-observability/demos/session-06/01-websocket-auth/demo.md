# Demo 01 — WebSocket Authentication and Access

## Loom Video

- **Status**: 
- **Loom Link**: `[Add the recorded Loom URL here]`


## Objective

Demonstrate first-frame token authentication, workspace/project authorization, Origin
handling, revalidation after membership revocation, heartbeat behavior, and rejected
message handling for the task-activity WebSocket.

## Scenario

A client connects to `/api/v1/ws/task-activity`, authenticates with an access token in the
first frame, and requests a project subscription. The server rejects missing or invalid
credentials and unauthorized workspace/project access. It rechecks active project access
on heartbeat and immediately before event delivery.

## Steps

```bash
uv run pytest tests/unit/websockets/test_task_activity.py -v
```

The tests use the real ASGI endpoint with mocked repositories and a WebSocket probe; no
PostgreSQL or MongoDB service is required.

## Expected

- Missing or expired credentials close with `4401`.
- A user outside the selected workspace closes with `4403`.
- A non-member project subscription returns `PROJECT_FORBIDDEN`; the connection stays open
  so the client can respond or choose another project.
- Invalid and oversized messages return error frames.
- Revoking project access is detected by heartbeat and closes with `4403`.
- A matching heartbeat pong keeps the connection alive; a missed pong closes with `4408`.
- Unexpected server errors close with `1011`.

## Findings

The tested outcomes match the expected policy. The project subscription rejection is an
error frame rather than a close: the protocol keeps the authenticated socket open, while
heartbeat and event-time rechecks close a revoked subscriber.

## Evidence

Observed by the ASGI endpoint tests:

| Attempt | Observed result |
| --- | --- |
| No authentication frame before timeout | Close `4401` |
| Expired token in the authentication frame | Close `4401` |
| User requests a workspace they do not belong to | Close `4403` |
| User subscribes to a project without a project role | `{"type":"error","code":"PROJECT_FORBIDDEN","message":"You are not authorized to subscribe to this project."}`; connection remains open |
| Invalid JSON message | `{"type":"error","code":"INVALID_MESSAGE","message":"Expected a valid JSON object."}` |
| Message larger than 4,096 bytes | `{"type":"error","code":"MESSAGE_TOO_LARGE","message":"Messages must not exceed 4096 bytes."}` |
| Project access revoked while idle | Close `4403` on the next heartbeat recheck |
| Matching pong nonce | Connection remains open until client disconnects |
| Missed pong deadline | Close `4408` |
| Unexpected server exception | Close `1011`, exception remains visible to the server |

Latest automated run:

```text
19 passed
```

The `/metrics` endpoint also returned HTTP `200` and included
`taskflow_websocket_connections` in the Prometheus exposition.

## What We Learned

- A first-frame token avoids putting bearer credentials in URLs or handshake metadata.
- A rejected project subscription is distinct from a revoked subscription: the former
  returns an error frame, while the latter closes the socket on revalidation.
- Each authorization check uses its own short-lived database session, so event fan-out
  cannot concurrently use the receive loop's session.
- Origin checks are an additional browser safeguard; first-frame token validation remains
  mandatory for every client.
