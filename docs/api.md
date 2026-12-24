# Shape Journey HTTP API

## Status

The API is an early, versioned foundation for the Open Plotter integration.
The current implementation provides persistent sessions, immutable brief
revisions, approvals, optimistic concurrency, idempotent request replay, and
persistent provider-operation state with lookup and cancellation-request
endpoints. It also provides asynchronous image-batch generation, independent
local processing runs for received candidates, candidate reprocessing, and
downloadable run artifacts. Refinement uses the existing chat-model call and
may return an optional work title without an additional title-only request.
Session and artifact deletion, restart recovery for pending deletions, and
30-day retention cleanup are also available.
The API also supports persistent raster reference links and immutable
generation-reference snapshots. The bundled LiteLLM image-edit adapter is
disabled by default; an operator may explicitly enable it for testing.
Direct tests reported by the user support one reference on a specific
IONOS/LiteLLM route, but the complete Shape Journey route remains unverified.
Deletion requests operate on one session or artifact at a time and do not
accept a body.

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
The API container receives the LiteLLM URL, key, and image-model alias from
the Compose environment, as well as the refinement-model alias. Refinement
prompts and image-generation requests are sent to that configured LiteLLM
service; generated candidate images are stored in the persistent data volume.

The named `shapejourney-data` volume contains the SQLite database at
`/var/lib/shapejourney/api.sqlite3`. SQLite uses write-ahead logging and full
synchronous commits. The volume must be backed up and retained to preserve
sessions, deletion state, and idempotency evidence across container
recreation. Artifacts live in the same volume under `artifacts/`. Restore the
database and artifact directory from the same backup point; a database-only
restore can leave artifact references whose files are missing. On startup, the
service resumes persisted local deletions and runs retention cleanup before
accepting requests. While running, cleanup repeats every 24 hours.

For local development, set `SHAPEJOURNEY_DATA_DIR` to a writable directory.
Without it, the API stores its database under
`~/.local/share/shapejourney/api.sqlite3`.

## Conventions

- API paths are under `/api/v1`.
- JSON errors use `{"error":{"code":"...","message":"..."}}`.
- Write requests require an `Idempotency-Key`.
- Repeating the same method, target, key, and body replays the original status
  and response while its resource is retained. If that resource is deleted,
  sensitive response data is redacted and replay returns `410
  idempotency_resource_deleted`.
- Reusing a key for another target or body returns `409 idempotency_conflict`.
- Full idempotency responses are retained for 30 days. After expiration,
  lookup reports an unknown outcome and replay is rejected. A minimal key and
  fingerprint tombstone is retained indefinitely so a forgotten key can never
  silently start paid work again.
- Session and brief-snapshot ETags use `"session-N"`.
- HTTP request bodies are limited to 1 MiB, except reference uploads, which
  have a separately configurable limit defaulting to 1 MiB.
- Mutations require `If-Match`. A stale session or brief version returns
  `412 precondition_failed`.
- `session_version` increases atomically with each visible session change.
- Generation requests reserve a durable operation and idempotency record in
  one transaction before provider handoff. An uncertain provider request is
  never automatically retried.
- Operation snapshots use ETags formatted as `"operation-N"`. Cancellation
  requests require the current operation ETag and their own idempotency key.
- Generation, candidate, and processing-run snapshots include the current
  monotonic `session_version`; responses use `ETag: "session-N"`.
- Candidate count is limited to three per generation. Processing defaults are
  threshold 128, minimum detail 1 mm, minimum cutout 1 mm, and
  `close_small_cutouts: false`.
- Deletion writes require `If-Match` and `Idempotency-Key`. Session deletion
  uses the session ETag; artifact deletion uses the current ETag of its owning
  session. Deletion operation snapshots use `ETag: "deletion-N"`.
- Stable sessions and artifacts expire after 30 days. Active and uncertain
  provider operations are never removed by retention cleanup.

## Endpoints

### Reference images

The [reference-images draft](reference-images-proposal.md) documents the
implemented reference upload, list, preview, copy, unlink, and capability
routes, their configurable limits, and generation association schema. The
contract remains subject to Open Plotter agreement. Image bytes and pinned
snapshots are stored in SQLite and logically removed after their last link
and snapshot disappear. Physical erasure from database pages, WAL, backups,
or provider systems is not guaranteed.

Users must be told before generation that selected references and optional
instructions go to the configured provider, that references guide but do
not guarantee visual consistency, and that session cleanup starts after 30
days of inactivity subject to operation blockers. A user-reported live
provider test succeeded with one reference, but not with multiple references;
the complete Shape Journey integration has not been live-tested. Paid tests
require explicit approval. Retention, privacy and access control must be
revisited before public deployment.

To opt in to an experimental LiteLLM test, set
`SHAPEJOURNEY_LITELLM_REFERENCE_EDITS=true` in the Compose environment.
Set `LITELLM_BASE_URL`, `LITELLM_API_KEY`, and `LITELLM_IMAGE_MODEL` to real
values reachable from the API container; the example placeholder key and
model and unresolved `${...}` values are rejected before handoff.
`SHAPEJOURNEY_LITELLM_REFERENCE_MAX_COUNT` and
`SHAPEJOURNEY_LITELLM_REFERENCE_MAX_CANDIDATES` default to `1`; increase them
only when deliberately testing the route's actual limits. For the reported
route, keep both at `1`: repeated multipart images failed. The client must
set `candidate_count` within the advertised limit. Capability discovery
reports `state: "supported"`, `reason: "operator_enabled_unverified"`, and
`verification: "unverified"` when this override is enabled. This means the
adapter can attempt the request, **not** that the deployed model or proxy
was verified. Without the override, the state is `unknown` and generation
with references is rejected. Text-only generation is unchanged.

When enabled, the adapter sends normalized references as ordered multipart
``image` fields to LiteLLM `/images/edits`, with the pinned instruction in
the prompt. Limits apply to the entire encoded request. The API accepts PNG
and JPEG uploads but normalizes both to PNG before provider handoff. Test with
synthetic images; a provider may reject the request or support fewer inputs
than configured. Never automatically repeat a potentially billable call.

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

### Refine a brief

```http
POST /api/v1/sessions/{session_id}/refinement
If-Match: "session-1"
Idempotency-Key: refine-...
Content-Type: application/json
```

Start refinement with an empty body. For a follow-up, send either a textual
choice/free-text answer or request early completion:

```json
{"answer":"A. Sitting"}
```

```json
{"finish_early":true}
```

To include reference images in the refinement step, send the `reference_ids` field:

```json
{"answer":"A. Sitting","reference_ids":["ref_123","ref_456"]}
```

`reference_ids` is an optional array of strings. It must be distinct and contain only
reference IDs currently linked to this session. The API validates that IDs are
non-empty strings and unique. Include up to `max_references` as reported by
`GET /api/v1/sessions/{session_id}/refinement/capability`.

The response is `202 Accepted` with a `Location` for the durable refinement
operation. Each successful step creates a new immutable, unapproved brief
revision. The operation's `result_resource_id` identifies the new revision;
read it to get the updated brief, any pending question and choices, and the
work-title status. Up to three answers are accepted; after the third answer,
the service asks the same refinement call to finalize the brief. `finish_early`
also asks it to finalize. A stale session result is rejected rather than
overwriting a concurrent brief change.

Each substantive refinement step makes one chat-provider call. The model may
include a concise title in that same response. Shape Journey does not make a
separate call only to name the design. Titles over 120 characters, titles
containing a path or file extension, and missing titles are exposed as
`unavailable` with a reason; none of these blocks refinement or generation.
Only Open Plotter chooses and saves the final file name.

An available suggestion is returned as:

```json
{"work_title":{"state":"available","value":"Sitting Fox"}}
```

If the response omits a title:

```json
{"work_title":{"state":"unavailable","reason":"not_provided"}}
```

The request reserves its operation and idempotency record before contacting
the provider. Replays do not repeat the call. If the provider result is
uncertain, the operation remains `outcome_unknown` and is not retried
automatically.

### Get refinement vision capability

```http
GET /api/v1/sessions/{session_id}/refinement/capability
```

Returns the refinement vision capability for this session:

```json
{
  "refinement_vision": {
    "state": "supported",
    "reason": "configured_limits_available",
    "max_references": 4,
    "max_image_bytes": 4194304,
    "formats": ["image/png", "image/jpeg"],
    "max_width_mm": 200,
    "max_height_mm": 200
  }
}
```

`state` is `supported`, `unsupported`, or `unknown`. `reason` explains the state.
`max_references` is the maximum number of reference images allowed. `max_image_bytes`
is the maximum size per image. `formats` lists supported upload formats.
`max_width_mm` and `max_height_mm` are the maximum image dimensions in millimeters.
These limits reflect the configured service and provider constraints.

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
listed brief fields and constraints can be changed. The new revision resets
refinement completion and clears any pending question; its work title starts
as unavailable. The response contains the new session snapshot and ETag.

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
original target, fingerprint, status, and response; `deleted` when the resource
was removed and the response body was redacted; `not_found` when no record
exists; or `unknown` with `uncertain: true` after the retention period.
When a request created an operation, lookup also returns its current operation
snapshot. An expired record's response body is redacted, and replaying its key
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

### Resolve an uncertain provider outcome

```http
POST /api/v1/operations/{operation_id}/resolution
If-Match: "operation-3"
Idempotency-Key: resolve-...
Content-Type: application/json
```

This endpoint is for a trusted operator who has independently reconciled the
request with the configured provider. It accepts exactly one of:

```json
{"outcome":"completed"}
```

```json
{"outcome":"not_executed"}
```

`completed` means provider execution is known, but if the result was not
persisted Shape Journey marks the operation failed with
`provider_result_unavailable`; it does not invent or re-fetch the result.
`not_executed` marks it cancelled. This explicit resolution unblocks any
session deletion waiting on that operation. It does not make another provider
call. This endpoint has no separate authorization mechanism: only expose the
API to trusted participants on the private Docker network.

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
`unknown`. Their response bodies are redacted after 30 days, but the minimal
key/fingerprint tombstones remain so an expired key cannot be reused.

### Start a generation

```http
POST /api/v1/sessions/{session_id}/generations
If-Match: "session-2"
Idempotency-Key: batch-...
Content-Type: application/json
```

```json
{
  "candidate_count": 3,
  "close_small_cutouts": false
}
```

Only the current approved brief revision can be generated. The candidate count
defaults to three and must be from one to three. Repair is disabled by default.
The `202 Accepted` response includes the immutable brief revision, operation
ID, generation ID, and candidate slots in `pending` state. It does not include
image data until the provider actually returns it. The current LiteLLM provider
returns a complete batch rather than streaming individual images, so no
intermediate candidate is published. Once the batch arrives, all raw images
are persisted and made available before local processing starts.

Shape Journey automatically creates and processes one independent run for
each arrived candidate. A local processing failure is recorded on that
candidate and does not stop processing the others. Generation state becomes
`completed` when the provider batch and all candidate runs finish; inspect each
candidate and run for its independent state and technical report. A
provider-side uncertainty remains `outcome_unknown` and is not retried.

### Read a generation

```http
GET /api/v1/generations/{generation_id}
```

Returns the generation, its pinned brief revision, and candidate snapshots.
Candidates expose a `raw_image` artifact reference only after the image has
arrived and been persisted. Each candidate includes its processing-run
snapshots and the current `session_version`.

### Reprocess a candidate

```http
POST /api/v1/candidates/{candidate_id}/processing-runs
If-Match: "session-8"
Idempotency-Key: reprocess-...
Content-Type: application/json
```

```json
{"close_small_cutouts": false}
```

This creates a new run from the candidate's saved raw image and the exact brief
revision pinned to its generation. It never calls the image provider. The new
run and its artifacts are retained alongside earlier runs. The request may
also specify `threshold` (0-255), `min_detail_mm` and `min_cutout_mm` (finite,
positive values up to 1000 mm). Small-cutout repair remains disabled unless
`close_small_cutouts` is explicitly true; when enabled, the report records the
repair and the original SVG is retained.

### Read a processing run

```http
GET /api/v1/processing-runs/{run_id}
```

Returns the run state, settings, artifact references, `findings.issues`,
`findings.warnings`, and a `check_status` of `passed`, `review_required`,
`failed`, `check_error`, or `pending`. A validation failure is still a
completed processing run. A processing error before checks complete is
`check_error` and includes a textual finding.

The run's `diagnostic` is `pending` while processing, `available` with its
artifact reference when generated, or explicitly `not_generated`/`failed`
with a reason when unavailable. A diagnostic is retained even when the report
contains issues. Measurements and colored markings are approximate, not a
quality, cuttability, or physical-execution guarantee.

### Download an artifact

```http
GET /api/v1/artifacts/{artifact_id}
```

Artifacts are written to a temporary file and atomically renamed before their
database reference is committed and announced. The stored file is read back
and checked for size and SHA-256 before publication. Each artifact reference
contains its availability `state`, session,
generation, candidate and brief-revision IDs, optional processing-run ID, size,
and SHA-256 digest. The download endpoint checks size and digest before
returning the bytes. A missing or corrupt file is marked in snapshots and
returns `410` with integrity details. Candidate raw images have no processing-run association;
masks, SVGs, previews, diagnostics, and reports are associated with the exact
candidate and run that created them. Artifact files are limited to 20 MiB.
SVG responses are attachments with `X-Content-Type-Options: nosniff`; they are
untrusted data and must still pass Open Plotter's existing SVG import checks.

### Delete a session

```http
DELETE /api/v1/sessions/{session_id}
If-Match: "session-8"
Idempotency-Key: delete-session-...
```

The request returns `202 Accepted`, a deletion-operation snapshot, and a
`Location: /api/v1/deletion-operations/{deletion_id}`. It immediately marks
the session as deleting, so new refinements, brief changes, approvals,
generations, and processing runs are rejected. Queued provider requests that
have not been handed off are cancelled. Running provider requests receive a
cancellation request but are not assumed stoppable; deletion waits for a
terminal outcome. `outcome_unknown` blocks deletion and is listed in the
operation's `blockers` until an operator resolves it through the endpoint
above. Queued local runs are cancelled; active local work cooperatively
stops publishing artifacts and deletion waits for it to return.

After all blockers are gone, the service removes the session, brief revisions,
generations, candidates, processing runs, and their artifact references.
Artifact files shared with another live reference are not unlinked. Session
and artifact resource IDs return `410` while their 30-day deletion tombstone
is retained, then `404`. A local filesystem error leaves the operation in
`failed`; retry with a new idempotency key. Operations interrupted while
`running` resume after restart. Replaying the session-deletion key returns its
original response. Keys for requests whose
session data was deleted return `410 idempotency_resource_deleted`; their
minimal key/fingerprint tombstones remain to prevent accidental recreation.

### Delete one artifact

```http
DELETE /api/v1/artifacts/{artifact_id}
If-Match: "session-8"
Idempotency-Key: delete-artifact-...
```

This has the same `202`/`Location` response shape. Deletion waits for any
active local run using that candidate's source image. It removes the file only
when no other artifact row references the same stored path, removes the
artifact metadata, and clears a candidate's raw-image reference when
applicable. Downloading a deletion-pending artifact returns `409
artifact_deleting`; after deletion it returns `410 artifact_deleted`.

### Read a deletion operation

```http
GET /api/v1/deletion-operations/{deletion_id}
```

States are `queued`, `running`, `waiting`, `blocked`, `succeeded`, and
`failed`. `waiting` includes active work that must finish; `blocked` lists
provider operations whose outcome is unknown. Deletion work is durable and
resumed after restart. The API never retries an uncertain provider call as
part of deletion or recovery.

## Retention and restore

Every 24 hours and at service startup, Shape Journey starts deletion
operations for sessions inactive for 30 days and artifacts older than 30 days
whose session has no queued, running, or `outcome_unknown` provider operation
or active local run. A session's `updated_at` defines inactivity; an artifact's
`created_at` defines its age. Session deletion also removes all of its
generations, reports, and runs. Terminal provider/deletion operation details
and tombstones are pruned after 30 days. Expired idempotency response bodies
are redacted after 30 days, while minimal key/fingerprint tombstones remain
indefinitely. Active, running, and `outcome_unknown` provider operations are
never automatically purged.

SQLite commits and filesystem deletion cannot be one atomic transaction. A
deletion operation is committed before file removal; if the process stops
midway, startup resumes it. Missing files are treated as already removed.
For disaster recovery, restore the SQLite database and artifact volume from
the same backup point. A restore can reintroduce data that had been deleted
after the backup; restore does not replay provider calls. Keep backups outside
the service volume and apply the installation's privacy and deletion policy
to those backups separately.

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
| `404` | `session_not_found`, `brief_revision_not_found`, `operation_not_found`, `generation_not_found`, `processing_run_not_found`, `artifact_not_found`, `deletion_operation_not_found` |
| `409` | `approval_already_decided`, `candidate_not_ready`, `deletion_conflict`, `generation_state_conflict`, `idempotency_conflict`, `idempotency_expired`, `operation_not_cancellable`, `operation_outcome_not_unknown`, `processing_run_active`, `refinement_state_conflict`, `session_deleting`, `artifact_deleting`, `stale_brief_revision` |
| `410` | `session_deleted`, `generation_deleted`, `candidate_deleted`, `processing_run_deleted`, `artifact_deleted`, `artifact_missing`, `artifact_corrupt`, `idempotency_resource_deleted` (artifact integrity errors include expected/actual details) |
| `412` | `precondition_failed` |
| `413` | `request_too_large` |
| `422` | `invalid_request`, `invalid_brief`, `invalid_candidate_count`, `invalid_dimensions`, `invalid_outcome_resolution`, `invalid_processing_settings`, `invalid_refinement_answer`, `invalid_refinement_request` |
| `503` | `image_provider_unavailable`, `refinement_provider_unavailable` |
| `428` | `precondition_required` |

Keep the manual SVG workflow available when the optional service is disabled
or unavailable.
