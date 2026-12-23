# Shape Journey HTTP API

## Status

The API is an early, versioned foundation for the Open Plotter integration.
The current implementation provides persistent sessions, immutable brief
revisions, approvals, optimistic concurrency, idempotent request replay, and
persistent provider-operation state with lookup and cancellation-request
endpoints.
The persistent data model can pin a generation to the exact approved brief
revision; the generation HTTP endpoint is not implemented yet.
Refinement, image generation, candidate processing, artifact delivery, and
deletion are not exposed over HTTP yet. The provider-operation runner is an
internal foundation and is not connected to a public generation endpoint.

The existing CLI remains available and is not replaced by this API.

## Deployment and trust boundary

Run the optional API service with:

```bash
docker compose up --build shapejourney-api
```

The service listens on port 8000 inside Docker Compose's default private
network. The Compose configuration does not publish a host port. Other
containers on that network can use `http://shapejourney-api:8000`. A separate
Compose project must be explicitly attached to a shared private network before
it can connect.

The API currently has no service token or user authentication. Its deployment
assumes a trusted Docker host and trusted network participants. Any process
that can reach the service can create and modify sessions. Do not publish the
API port to an untrusted network. Open Plotter currently has no individual
user accounts; this API does not claim per-user ownership or authorization.
The current API container does not receive LiteLLM credentials because it does
not yet make provider requests.

The named `shapejourney-data` volume contains the SQLite database at
`/var/lib/shapejourney/api.sqlite3`. SQLite uses write-ahead logging and full
synchronous commits. The volume must be backed up and retained to preserve
sessions and idempotency records across container recreation. The current
implementation does not yet define artifact storage or deletion.

For local development, set `SHAPEJOURNEY_DATA_DIR` to a writable directory.
Without it, the API stores its database under
`~/.local/share/shapejourney/api.sqlite3`.

## Conventions

- API paths are under `/api/v1`.
- JSON errors use `{"error":{"code":"...","message":"..."}}`.
- Write requests require an `Idempotency-Key`.
- Repeating the same method, target, key, and body replays the original status
  and response.
- Reusing a key for another target or body returns `409 idempotency_conflict`.
- Idempotency records are retained for 30 days. After expiration, lookup
  reports an unknown outcome and a repeated request is rejected. Records are
  not currently purged automatically.
- Session and brief-snapshot ETags use `"session-N"`.
- HTTP request bodies are limited to 1 MiB.
- Mutations require `If-Match`. A stale session or brief version returns
  `412 precondition_failed`.
- `session_version` increases atomically with each visible session change.
- No paid provider endpoint is available in this API foundation. Future
  provider endpoints must reserve a durable operation and idempotency record in
  one transaction before provider handoff and must not automatically retry an
  uncertain request.
- Operation snapshots use ETags formatted as `"operation-N"`. Cancellation
  requests require the current operation ETag and their own idempotency key.

## Endpoints

### Health

```http
GET /api/v1/health
```

Returns `{"status":"ok"}`. This is a process-health check, not a readiness
guarantee for future providers.

### Create a session

```http
POST /api/v1/sessions
Idempotency-Key: 5f8c...
Content-Type: application/json
```

```json
{
  "idea": "A sitting fox",
  "width_mm": 120,
  "height_mm": 100
}
```

`width_mm` and `height_mm` default to 120 and 100. They must be finite,
positive values no larger than 1000. The idea is required and limited to 4000
characters.

The response is `201 Created` with `ETag: "session-1"`. It includes session
identity, version, current brief revision, approval state, brief, and work
title status. A new session starts with revision 1 and `not_approved`.

### Read a session

```http
GET /api/v1/sessions/{session_id}
```

Returns the latest session snapshot and `ETag: "session-N"`. The response is
not cacheable.

### Read a brief revision

```http
GET /api/v1/sessions/{session_id}/brief-revisions/{revision}
```

Returns that immutable brief revision, its approval state, and its work-title
status. The ETag is the current session version. Older revisions remain
readable and retain their own approval state.

### Change a brief

```http
PATCH /api/v1/sessions/{session_id}/brief
If-Match: "session-1"
Idempotency-Key: 9c03...
Content-Type: application/json
```

```json
{
  "changes": {
    "subject": "A red sitting fox",
    "constraints": {
      "width_mm": 140,
      "internal_cutouts": false
    }
  }
}
```

A successful patch creates a new immutable revision, increments
`session_version`, and sets the new revision to `not_approved`. It does not
modify approval or generation associations on older revisions. Only the
listed brief fields and constraints can be changed. The response contains the
new session snapshot and ETag.

### Approve or reject the current revision

```http
POST /api/v1/sessions/{session_id}/brief-revisions/{revision}/approval
If-Match: "session-3"
Idempotency-Key: 1f60...
Content-Type: application/json
```

```json
{"decision":"approve"}
```

`decision` is `approve` or `reject`. Only the current revision can be changed;
trying to approve an older revision returns `409 stale_brief_revision`.
Approval is stored separately from immutable brief content. A successful
decision increments `session_version`; a concurrent decision using the prior
session ETag receives `412 precondition_failed`. The first decision is final
for that revision; changing the brief requires a new revision and a new
approval. A different decision for an already decided revision returns
`409 approval_already_decided`.

### Look up an idempotency key

```http
POST /api/v1/requests/lookup
Content-Type: application/json
```

```json
{"idempotency_key":"5f8c..."}
```

Lookup is read-only and never starts work. It returns `found` with the
original target, fingerprint, status, and response; `not_found` when no
record exists; or `unknown` with `uncertain: true` after the retention period.
When a request created an operation, lookup also returns its current operation
snapshot. An expired record is not removed automatically, and replaying its key
is rejected rather than starting the request again.

### Read an operation

```http
GET /api/v1/operations/{operation_id}
```

Returns the durable operation snapshot and its current
`ETag: "operation-N"`. States are `queued`, `running`, `succeeded`, `failed`,
`cancelled`, and `outcome_unknown`. A provider rejection is `failed`; a
connection loss or service restart after possible handoff is
`outcome_unknown`. That state requires reconciliation and is never retried
automatically.

### Request operation cancellation

```http
POST /api/v1/operations/{operation_id}/cancellation
If-Match: "operation-1"
Idempotency-Key: cancel-...
Content-Type: application/json
```

The body must be `{}`. Cancellation before provider handoff transitions a
queued operation to `cancelled`, so it cannot be handed off. After handoff,
the API records `cancellation_requested: true` but does not claim that the
provider stopped or that charges were avoided. This foundation does not yet
provide provider-specific cancellation. A stale ETag returns
`412 precondition_failed`; repeating the same cancellation key replays the
original response.

### Provider operation durability

The internal operation runner commits the idempotency record and `queued`
operation atomically before handoff. It then commits the transition to
`running` before invoking the provider client. Repeated submissions with the
same key and fingerprint replay the recorded response without invoking the
provider again; a different fingerprint returns
`409 idempotency_conflict`.

On service startup, queued operations that have not reached handoff become
`cancelled`. Operations marked `running` become `outcome_unknown`, because the
provider may have accepted them before the restart. Neither state is retried
automatically. Expired idempotency records remain stored and lookup returns
`unknown`; the current implementation has no record-purge or operation-delete
path.

## Snapshot example

```json
{
  "id": "ses_...",
  "idea": "A sitting fox",
  "state": "refining",
  "current_brief_revision": 1,
  "session_version": 1,
  "brief_revision": {
    "revision": 1,
    "approval": {
      "state": "not_approved"
    },
    "brief": {
      "subject": "A sitting fox",
      "characteristic_features": [],
      "pose_description": "",
      "style": "",
      "constraints": {
        "width_mm": 120.0,
        "height_mm": 100.0,
        "single_color": true,
        "connected_silhouette": true,
        "internal_cutouts": true
      },
      "refinement": {
        "completed": false,
        "user_approved": false,
        "original_idea": "A sitting fox",
        "history": []
      }
    },
    "work_title": {
      "state": "unavailable",
      "reason": "not_generated"
    }
  }
}
```

## Error responses

| HTTP | Example codes |
| --- | --- |
| `400` | `idempotency_key_required`, `invalid_precondition` |
| `404` | `session_not_found`, `brief_revision_not_found`, `operation_not_found` |
| `409` | `approval_already_decided`, `idempotency_conflict`, `idempotency_expired`, `operation_not_cancellable`, `stale_brief_revision` |
| `412` | `precondition_failed` |
| `413` | `request_too_large` |
| `422` | `invalid_request`, `invalid_brief`, `invalid_dimensions` |
| `428` | `precondition_required` |

This API foundation does not yet expose provider, generation, candidate,
processing-run, or artifact operations. Do not use it as a substitute for the
manual SVG workflow until those lifecycle endpoints are implemented.
