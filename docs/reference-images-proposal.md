# Reference Images API: Discussion Draft

**Status: partially agreed and partially implemented.** Reference storage,
API routes, configurable limits, and a provider interface are implemented.
The LiteLLM image-edit adapter is disabled by default and has only been
tested against a local synthetic server. User-reported direct live tests
confirmed one reference on a specific route; the complete Shape Journey
integration remains unverified. An operator can explicitly enable the
adapter to test a real route; doing so does not verify that route. Exact
defaults, schemas, and integration details still require agreement with Open
Plotter.

The existing [HTTP API](api.md) uses `/api/v1`, persistent sessions (called
designs in the product), session ETags, idempotency keys, durable operations,
and 30-day retention. Its standard request limit is 1 MiB, and the service
has no user authentication. The proposal below describes the implementation
and remaining decisions.

## Proposed model and limits

An immutable **image** is a validated, normalized raster. A **reference** is
a session-scoped link to an image. A **generation snapshot** is the ordered
list of reference IDs and immutable images selected when a generation is
accepted. Links can be removed without removing images needed by snapshots or
other sessions. Identifiers are opaque and are not authorization tokens.

The following environment variables and defaults are proposed. All byte
values are bytes, not MiB; every numeric limit is a positive integer.
Provider limits remain binding even if an administrator configures larger
service limits.

| Environment variable | Limit | Proposed default |
| --- | --- | --- |
| `SHAPEJOURNEY_REFERENCE_UPLOAD_MAX_BYTES` | Upload body, including chunked requests | 1,048,576 |
| `SHAPEJOURNEY_REFERENCE_MAX_SIDE_PIXELS` | Decoded pixels per side | 4,096 |
| `SHAPEJOURNEY_REFERENCE_MAX_PIXELS` | Total decoded pixels per image | 16,000,000 |
| `SHAPEJOURNEY_REFERENCE_NORMALIZED_MAX_BYTES` | Normalized image bytes | 4,194,304 |
| `SHAPEJOURNEY_SESSION_REFERENCE_MAX_COUNT` | Active references per session | 8 |
| `SHAPEJOURNEY_GENERATION_REFERENCE_MAX_COUNT` | Distinct references per generation | 4 |
| `SHAPEJOURNEY_SESSION_REFERENCE_MAX_BYTES` | Distinct normalized image bytes per session, including retained generation snapshots | 33,554,432 |
| `SHAPEJOURNEY_INSTANCE_REFERENCE_MAX_BYTES` | Distinct normalized image bytes across sessions | 1,073,741,824 |
| `SHAPEJOURNEY_PROVIDER_REQUEST_MAX_BYTES` | Complete encoded outbound provider request body | 20,971,520 |

Accepted input is single-frame PNG or JPEG. The existing generation
candidate limit of 1–3 remains, further restricted by the provider. To keep
list responses bounded, this draft proposes a maximum configurable active
reference count of 256 per session; list responses include at most that many
objects and never inline image bytes. The exact safety ceiling and defaults
remain open for agreement.

Reject invalid, non-positive, or unsupported configuration explicitly at
startup; do not silently clamp or fall back. The pixel limit cannot exceed
Pillow's safe decoding threshold. The configured per-generation
count cannot exceed the session reference count. Expose configured service
limits and the effective provider-constrained generation limits separately
through capabilities. The configurable upload limit requires a
route-specific bounded streaming limit; all other existing API request bodies
remain subject to the current 1 MiB limit. A proxy or deployment ingress must
allow the configured upload size while enforcing its own explicit bounds.

Quota accounting and reservation must be atomic, including concurrent
uploads, copies, generation snapshots, and deletion. Deduplication must not
let a session bypass its quota: the same image counts once per session and
once per instance. If a quota is reached, reject the mutation; do not evict
historical images. If a quota is lowered below existing usage, retain existing
images but reject operations that would increase the affected usage until it
falls within the new quota; do not block deletion or existing image reads.
Configuration changes must not invalidate historical generation snapshots.

Before any reference-based provider handoff, construct or size the exact
outbound request body, including prompt, instruction, JSON escaping, base64
or data-URL encoding, multipart boundaries, and all other body overhead.
Enforce both the configured outbound-body limit and any lower verified
provider limit against that complete encoded body; do not compare only raw
image sizes. If the serialized request cannot fit, fail explicitly without a
provider call. Do not count HTTP headers as body bytes; enforce any separate
provider or transport header limit where applicable. Text-only generation
keeps its existing behavior.

Validate the declared media type against the decoded format; reject malformed,
truncated, animated, decompression-bomb, zero-sized, or over-limit images.
Apply EXIF orientation, convert to sRGB RGB/RGBA, strip
metadata (including EXIF, GPS, comments, and embedded profiles), and encode
a single PNG. Reject if the normalized result exceeds its limit. The stored
bytes, dimensions, size and SHA-256 digest describe that PNG, not the
original upload. No URLs, SVG markup, image masks, or arbitrary file paths are
accepted. Open Plotter must render saved SVGs to raster locally before upload,
subject to its existing import checks.

## Proposed endpoints

All JSON uses the [existing error envelope](api.md#error-responses). Existing
write, session ETag, idempotency and lookup rules apply unless noted below.
All response examples are illustrative; fields omitted with `...` are
existing response fields, not literal JSON.

### Discover capability and effective limits

```http
GET /api/v1/capabilities
```

Example response:

```json
{
  "reference_images": {
    "contract": "reference-images-v1",
    "storage": "available",
    "generation": {
      "state": "unknown",
      "reason": "provider_route_not_verified",
      "verification": "unverified",
      "max_references": null,
      "max_candidates": null,
      "formats": null,
      "max_image_bytes": null,
      "max_side_pixels": null,
      "max_pixels": null,
      "max_request_bytes": null
    },
    "refinement_vision": {
      "state": "supported",
      "reason": "configured_limits_available",
      "max_references": 4,
      "max_image_bytes": 4194304,
      "formats": ["image/png", "image/jpeg"],
      "max_width_mm": 200,
      "max_height_mm": 200
    },
    "limits": {
      "upload_bytes": 1048576,
      "formats": ["image/png", "image/jpeg"],
      "max_side_pixels": 4096,
      "max_pixels": 16000000,
      "normalized_bytes": 4194304,
      "session_references": 8,
      "session_image_bytes": 33554432,
      "instance_image_bytes": 1073741824,
      "generation_references": 4,
      "provider_request_bytes": 20971520
    }
  }
}
```

`generation.state` is `supported`, `unsupported`, or `unknown`. A supported
route must report positive effective `max_references`, `max_candidates`,
`max_image_bytes`, `max_side_pixels`, `max_pixels`, and `max_request_bytes`,
each the minimum of the applicable configured service limit and verified
provider limit. Generation `formats` lists supported normalized formats,
not the upload formats. Where a provider imposes additional non-numeric
restrictions, expose them explicitly and validate them before handoff.
Unknown and unsupported routes report null generation limits and an explicit
reason. An explicit LiteLLM test override reports `state: "supported"` and
`reason: "operator_enabled_unverified"`, together with
`verification: "unverified"`: this is operator authorization to attempt
the route, not proof that the upstream supports it. The `limits` object shows
the current configured service limits even
if the provider state is unknown; its formats show the accepted service input
formats, not proof of provider support. `storage` is `available` or
`unavailable`; reason and limits remain visible when unavailable. The
current implementation reports configured storage as `available`; this is
not a storage health or free-space check. The
capability applies to the *configured route and model*, not just a provider
brand. Cache it only for the current configuration; recheck it before
reference-based generation. The server validates again at acceptance and
immediately before handoff. Pin the route configuration identity at acceptance;
if it changes before handoff, fail without calling a provider. An unsupported
or unknown route likewise fails without a call, never by dropping references.

`refinement_vision` has the same structure as `generation` but for refinement
instead of generation. It uses the same underlying reference image infrastructure
and respects the same configured limits. Refinement vision capability is
independent from generation capability and may have different provider support.

### Upload and list references

```http
POST /api/v1/sessions/{session_id}/references
If-Match: "session-7"
Idempotency-Key: upload-...
Content-Type: image/png

<raw image bytes>
```

`Content-Type` is `image/png` or `image/jpeg`; the body contains exactly one
image, with no multipart wrapper. On success return `201 Created`,
`Location: /api/v1/references/{reference_id}`, the incremented session ETag,
and:

```json
{
  "id": "ref_...",
  "session_id": "ses_...",
  "image": {
    "media_type": "image/png",
    "width": 512,
    "height": 512,
    "size_bytes": 12345,
    "sha256": "sha256:..."
  },
  "session_version": 8
}
```

```http
GET /api/v1/sessions/{session_id}/references
```

Return `{"references":[...]}` using the same reference objects in creation
order, plus the current session ETag. The proposed hard count cap makes
pagination unnecessary.
The list is a set of available links, not an implicit generation selection.

```http
GET /api/v1/references/{reference_id}
GET /api/v1/references/{reference_id}/image
```

The first returns the reference object and its session ETag; the second
returns the normalized PNG with `Content-Type: image/png`, a bounded
`Content-Length`, `Cache-Control: no-store`, and
`X-Content-Type-Options: nosniff`. Both are available only while the link
exists. Image retrieval checks stored size and digest; missing or corrupt
data returns an explicit integrity error, never a placeholder.

For uploads, the idempotency fingerprint includes method, target, `If-Match`,
media type, and the digest and length of the exact request bytes. The
validated image, reference, session version, and replay record become visible
together in SQLite. Replaying a matching key returns the recorded response, including
after a lost response; a changed body, type, target, or precondition conflicts.
Existing key-retention, redaction, and tombstone rules apply.

### Reuse in another session

```http
POST /api/v1/sessions/{target_session_id}/references/copies
If-Match: "session-4"
Idempotency-Key: copy-...
Content-Type: application/json

{"source_reference_id":"ref_source"}
```

Return `201`, a new target-scoped reference object, its `Location`, and the
new target ETag. The source must still be a live reference when the copy is
committed; validate it and reserve target quota in the same transaction. The
source session is not modified and its ETag is not required. The server may
share immutable bytes, but deleting either link must not affect the other.
Copying does not transmit an image to a generation provider. For the current
trusted-network deployment, any network participant can access both sessions;
future authorization must check access to both source and target.

### Remove a reference link

```http
DELETE /api/v1/references/{reference_id}
If-Match: "session-8"
Idempotency-Key: remove-...
```

Return `204 No Content` and the incremented owning session ETag. Removal
prevents future selection and link preview, but does not delete a generation
snapshot or another session's link. A removal racing generation or copying
must serialize: either the generation/copy pins the image first, or it fails
without provider handoff. Storage reclamation may run asynchronously and
must survive restart; a successful link removal does not claim that provider
copies or backups were erased.

### Select and inspect generation references

Extend the existing generation request with an optional ordered array and
optional reference instruction:

```http
POST /api/v1/sessions/{session_id}/generations
If-Match: "session-9"
Idempotency-Key: batch-...
Content-Type: application/json

{
  "candidate_count": 2,
  "reference_ids": ["ref_a", "ref_b"],
  "reference_instruction": "Use the style, but vary the subject."
}
```

Omission or `[]` means text-only, preserving existing clients. A nonempty
array must contain distinct, live links belonging to this session. The
instruction is an optional nonempty, non-whitespace string of at most 2,000
Unicode code points; preserve its exact value. Omission or `null` means no
instruction. An instruction without references is invalid rather than
silently ignored. Open Plotter will provide an input for this instruction.

At acceptance, validate the capability and quotas and atomically pin the
ordered normalized images, their digests, the instruction, the generation,
operation, and idempotency record. A `202` means the association is durable,
not that the provider has received it. The entire ordered array and exact
instruction participate in the request fingerprint; changing either,
including reference order, conflicts under the same key. An omitted or null
instruction is normalized to the same absent value for fingerprinting.

Extend both the `202` response and `GET /api/v1/generations/{generation_id}`
with:

```json
{
  "reference_instruction": "Use the style, but vary the subject.",
  "references": [
    {
      "reference_id": "ref_a",
      "media_type": "image/png",
      "width": 512,
      "height": 512,
      "size_bytes": 12345,
      "sha256": "sha256:...",
      "image_url": "/api/v1/generations/gen_.../references/0/image"
    }
  ]
}
```

Array index is the ordering; the example shows one entry for brevity.
`GET /api/v1/generations/{generation_id}/references/{index}/image` returns
the exact normalized bytes pinned for that index, with the same response and
integrity rules as reference image retrieval, even after link removal. The
array is empty for legacy/text-only generations. A generation records the
submitted images and instruction even if it is cancelled, fails, or has an
unknown outcome; the operation state indicates whether provider execution is
known. `reference_instruction` is `null` for generations without one,
including legacy generations. The provider adapter must send the pinned
image bytes in this order and the exact instruction as part of the provider
request, or explicitly reject the request before handoff; it must never
silently omit or substitute either. The digest identifies the bytes Shape
Journey supplied to the adapter; it does not prove how a remote provider
processed them. References guide generation but do not guarantee visual
consistency or a particular result.

## Lifecycle, privacy, and recovery

While a session or its generation survives, preserve every image pinned by
that generation. An image is eligible for local reclamation only after its
last active reference and generation snapshot in *all* sessions is removed.
Existing inactivity-based session cleanup remains 30 days: a session deletion
or expiry removes its links, generations, snapshots and associated records
after existing operation blockers resolve. Other sessions and their snapshots
remain intact. Images pinned by generations are exempt from independent
artifact-age cleanup and cannot be removed through generic artifact deletion;
removing a reference link alone does not reset or extend session retention.
Uploads, copies, and generations update session activity; unlinking changes
the session version without resetting the inactivity clock.

Image bytes are stored in SQLite. Deletion removes their database records
when no links or snapshots remain; physical erasure from database pages,
write-ahead logs, filesystem snapshots, or backups is not guaranteed.
Use the existing session deletion operation, unknown-outcome blockers,
restart recovery, resource tombstones and idempotency redaction rules. Restore
the database and image files from the same backup point; backups can restore
deleted data and require their own retention/deletion policy. Do not promise
erasure from LiteLLM, the upstream provider, or backups. Inform users before
generation that selected images are persisted locally and sent to the
configured provider, that sessions and their references become eligible for
cleanup after 30 days of inactivity and deletion may be delayed by operation
blockers, and that references guide rather than guarantee visual consistency.
Explain deletion and backup limitations. Do not log image bytes, encoded
payloads, image metadata, or reference instructions; protect temporary files
and use private storage.

The current service has **no per-user authentication or authorization**:
deploy only on its trusted private network, never publicly. Reference IDs,
digests, or knowledge of a session ID do not grant meaningful isolation in
that deployment. Any future shared or untrusted deployment requires
authentication and authorization for list, preview, upload, copy, generation,
lookup and deletion, including both sides of copy and generation snapshots.
TLS and provider credentials must be managed at the deployment boundary.
Neither reference operations nor generation may operate a plotter.
Revisit retention, privacy, and access control before any public deployment;
the current 30-day policy and private-network trust model are not approval
for public exposure.

## Errors and uncertain outcomes

In addition to existing errors, propose:

| HTTP | Code | Meaning |
| --- | --- | --- |
| 404/410 | `reference_not_found` / `reference_deleted` | Unknown / retained deletion tombstone |
| 409 | `reference_in_use` | Only if an incompatible deletion is in progress; ordinary unlink is allowed with snapshots |
| 409 | `reference_capability_unsupported` | Configured route is known not to support selected references |
| 409 | `reference_capability_unknown` | Route has not been verified; no provider call |
| 409 | `reference_quota_exceeded` | Session or instance storage/count quota |
| 413 | `request_too_large` / `reference_too_large` | Body or normalized image exceeds its limit |
| 413 | `provider_request_too_large` | Complete encoded outbound body exceeds an effective limit; no provider call |
| 415 | `unsupported_reference_media_type` | Unsupported or mismatched media type |
| 422 | `invalid_reference_image` / `invalid_reference_selection` | Invalid image, dimensions, ordering, duplicates, foreign reference, or instruction |
| 422 | `provider_reference_limit_exceeded` | Selection or candidate count exceeds effective provider limit |
| 503 | `reference_storage_unavailable` | Reference storage cannot safely accept or retrieve data |

Stale `If-Match` is `412`, missing `If-Match` is `428`, and idempotency
conflict/expiry follows existing rules. A known reference failure before
handoff is terminal and does not call the provider. Lost upload responses
are recovered with the same key or `/api/v1/requests/lookup`; lookup is
read-only. A missing lookup record is not by itself proof that an in-flight
request cannot still commit. For generation, reserve the operation before
handoff, look it up after a lost response, and never automatically repeat a
potentially billable call. After possible handoff, connection loss or restart
is `outcome_unknown`; reconcile using the existing operator resolution flow.
Cancellation after handoff does not establish that the call stopped or was
free of charge.

## Provider interoperability and verification

The bundled adapter calls LiteLLM `/images/generations` for text-only
generation and, when explicitly enabled, `/images/edits` for references.
It sends ordered multipart `image` parts and appends the reference instruction
to the prompt. Local synthetic tests verify the request to a fake LiteLLM
server, not LiteLLM forwarding or IONOS behavior. The public [IONOS Images API](https://api.ionos.com/docs/inference-openai/v1/#tag/Images/operation/v1ImagesEditsPost),
consulted for this draft, documents an edits endpoint with multipart `image`
or a JSON `images` array of URLs or inline data URLs. It documents general
`n` of 1–10 and model-specific size and output limits; multipart input is
PNG/JPEG/WebP up to 10 MiB. Those are endpoint-level descriptions, not
proof that the deployed model, JSON form, multiple inputs, or `n > 1` work
through this LiteLLM configuration. The IONOS image-generation example uses
the specified model, while the model's descriptive page has been reported as
listing text input only; neither establishes edit support. Remote URLs
accepted by IONOS are **not** accepted by this proposed client-facing API.

### User-reported direct route tests

The user reports direct live `/v1/images/edits` tests with synthetic images
and `n=1` on one configured LiteLLM/model route:

| Multipart `image` parts | PNG | JPEG |
| --- | --- | --- |
| 1 | HTTP 200; output visibly reflected the reference | HTTP 200; output visibly reflected the reference |
| 2 | HTTP 400 | HTTP 400 |
| 3 | HTTP 400 | HTTP 400 |

The reported errors mentioned multiple images; the rejecting component is
unknown. JSON data URLs to `/images/edits` returned HTTP 400 or 422; a
JSON data URL sent to `/images/generations` returned HTTP 200 but no
recognizable reference use. Other multi-image encodings and routes remain
unverified. The user also reports unresolved credential and model
placeholders in the ShapeBuddy container; correct these before end-to-end
testing. These results do not establish which LiteLLM or IONOS limits apply
to other deployments.

Shape Journey's end-to-end route has **not** been live-tested. No customer
images or paid calls were made from this repository's implementation
session. Before relying on the route in production:

1. Record the deployed LiteLLM version, provider configuration, exact model
   alias and upstream model, endpoint and region; check current LiteLLM and
   IONOS model-specific documentation or obtain written provider confirmation.
2. Verify whether LiteLLM forwards the intended edits request and inline
   image bytes without dropping, reordering or transforming inputs. Establish
   exact supported formats, input counts and bytes/pixels, aggregate encoded
   request size, instruction handling, output sizes, candidate count and batch
   semantics for this route.
3. Use a local fake provider and synthetic images to test request shape,
   ordering, response parsing, failure and unknown-outcome paths, with no
   external calls. A mock proves adapter behavior, not upstream support.
4. Only with explicit approval for cost and provider transfer, run a
   bounded live test with synthetic images: single and multiple inputs,
   one and multiple requested outputs, and agreed boundary/error cases.
   Record sanitized request/response evidence, versions, date and observed
   limits separately. Do not retry an uncertain paid request automatically.
5. Before relying on the route in production, verify the specific route and
   conservative effective limits. The explicit test override remains marked
   `unverified`; repeat verification when relevant configuration or versions
   change.

## Compatibility, migration, and acceptance plan

This is an additive `/api/v1` proposal with explicit
`reference-images-v1` discovery. Existing generation requests and stored
generations are text-only; migration must expose their reference array as
empty and instruction as `null` without changing old operation or
idempotency records. New clients
must treat missing capability fields from older servers as `unknown`, not as
support. Unknown response fields must not break existing clients. Schema
migration, quota initialization, rollback, restore, and in-progress operations
need explicit migration tests before deployment.

Current tests use synthetic images and fake providers to exercise capability
states and changed routes, configurable limits, encoded provider size,
metadata stripping, invalid images, restart, stale versions, concurrent
uploads, idempotent recovery, deletion, retention, shared images, snapshot
bytes and order, instructions, and uncertain outcomes. Existing text-only
API tests also remain applicable. Further boundary and integration tests
are needed as the contract and real provider adapter are agreed.

Coordinate with Open Plotter on this draft before coding its integration:
agree schemas, limits, ETags, error handling, user consent, reference
instruction input, local SVG rasterization and deletion UX; then run shared
contract fixtures and an end-to-end synthetic test against a fake provider.
Real-route verification is a separate, explicitly approved step.

## Decisions needed

1. Agree the proposed environment-variable names, defaults, safety ceilings,
   PNG/JPEG formats and handling of provider-specific lower limits.
2. Accept link-copy reuse and generation-pinned retention, including
   backup/provider deletion limitations; 30-day inactivity retention is the
   agreed current policy.
3. Agree capability evidence, route-change behavior, error codes, upload
   idempotency and release/migration strategy with Open Plotter.
4. Decide whether trusted-network-only access is sufficient for the initial
   release; if not, agree authentication and authorization before release.
5. Approve a synthetic live-provider test only after its scope and cost are
   known; until then the deployed route remains unverified.
