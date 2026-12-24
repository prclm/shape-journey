# ShapeJourney

Turn an approved idea into a one-color SVG for a cutting plotter.
The MVP is a CLI pipeline, not a web UI: it sends a silhouette prompt to a
LiteLLM image model, traces candidates locally with Potrace, and writes an SVG,
preview and validation report. An optional private HTTP API supports persistent
sessions, refinement, batch generation, local processing and artifact retrieval.
See [the roadmap](docs/roadmap.md) and [proof-of-concept results](docs/poc-results/README.md).

## Run with Docker

Prerequisites: Docker with the Compose plugin and a LiteLLM proxy configured
with a chat model for refinement and an **image-generation** model for image
generation. A chat-only model cannot generate images.

```bash
cp .env.example .env
# Edit .env and enter your LiteLLM URL, token and model aliases.
mkdir -p output
docker compose build
docker compose run --rm --user "$(id -u):$(id -g)" shapejourney \
  refine --prompt "cute sitting stegosaurus" \
  --width 120 --height 100 --output /output/dinosaur-brief.json
docker compose run --rm --user "$(id -u):$(id -g)" shapejourney \
  generate --brief /output/dinosaur-brief.json --output /output/dinosaur.svg
```

`.env` is excluded from Git and the Docker build context. It is read by
Compose, not copied into the image:

| Variable | Meaning |
| --- | --- |
| `LITELLM_BASE_URL` | Proxy API base URL, normally ending in `/v1` |
| `LITELLM_API_KEY` | LiteLLM bearer token |
| `LITELLM_IMAGE_MODEL` | Image-generation model alias configured in LiteLLM |
| `LITELLM_REFINEMENT_MODEL` | Chat model alias configured in LiteLLM |

The proxy must support `POST /chat/completions` for refinement and
`POST /images/generations` for generation. The image model must support the
requested candidate count (`n`) and return images in `b64_json` or `url`.
The chat model must return the requested JSON structure. Use an address
reachable **from the container**; `localhost` inside a container refers to
that container. The example uses `host.docker.internal` for a proxy running on
the Docker host. Provider-specific availability and charges apply.

Refinement asks up to three questions, each with three options and free text.
Respond with A, B, C, D or a natural-language answer, such as “decide for me”.
Enter `done` (or `fertig`) to stop answering questions early. Review the
proposed brief and explicitly approve it before it is saved; rejecting or
cancelling does not write a brief. The saved JSON includes the original idea,
answers and text model, and the generation command rejects unapproved briefs.
Dimensions and cutting constraints cannot be overridden during generation:
refine a new brief if they need to change. Check the proposed brief carefully;
the model's interpretation and contradiction detection are not guaranteed.

To skip refinement for an already-approved description, use
`generate --prompt "..." --width 120 --height 100 --output /output/design.svg`.
`--no-cutouts` prohibits internal cutouts for this direct-prompt workflow.
This option, like dimensions, is instead taken from an approved JSON brief
when using `--brief`.

The default is three candidates; use `--candidates 1` if your model does not support batches.
Selection is based on technical checks only. Inspect the saved candidates
yourself: technical simplicity does not establish visual quality. To process a
different saved candidate, run `generate` again with `--input` pointing to its
PNG and the same approved `--brief`. Semantic recognition scoring is not
implemented.

To process an existing image without LiteLLM, place it in `output/`:

```bash
docker compose run --rm --user "$(id -u):$(id -g)" shapejourney \
  generate --prompt "existing design" --input /output/input.png \
  --output /output/design.svg
```

The SVG is fitted proportionally into the requested width and height in mm,
without stretching; those dimensions describe the canvas, not the silhouette's
exact bounding box. Additional options include `--threshold` (0–255),
`--min-detail-mm`, and `--min-cutout-mm`. Run `docker compose run --rm
shapejourney generate --help` for all options.

For `dinosaur.svg`, the output directory contains:

- `dinosaur.candidate-N.png`: every original raster candidate.
- `dinosaur.mask.png`: selected thresholded binary mask, black on white.
- `dinosaur.svg` and `dinosaur.preview.png`: traced SVG and its rendered preview.
- `dinosaur.brief.json`, `dinosaur.prompt.txt`, and `dinosaur.settings.json`.
- `dinosaur.report.json`: candidate results, selected candidate, checks and warnings.

Potrace uses `--turdsize 0 --alphamax 1 --opttolerance 0.2`. The mask preserves
disconnected components rather than silently deleting details. The report
checks connectedness, closed SVG paths and approximate cutout/fragile-feature
sizes. A cutout prohibited by the brief fails validation rather than being
silently removed. Size checks operate on the raster and are not guarantees; the SVG is not
checked for all self-intersections or overlapping cuts. Visual recognition and
cutability require manual review, even when the CLI exits successfully. A
failed technical check exits with status 1; input or processing errors exit 2.
Images that touch the canvas edge may be clipped.

The container's Python dependencies are pinned in `requirements-docker.txt`;
the Python base image and Debian packages are resolved at build time.

## Private HTTP API foundation

To run the optional API service on the private Docker Compose network:

```bash
docker compose up --build shapejourney-api
```

The service is reachable as `http://shapejourney-api:8000` by containers
attached to the same Compose network. No host port is published. Sessions,
brief revisions and idempotency records are stored in the persistent
`shapejourney-data` volume. The API covers session creation and reading,
immutable brief revisions, explicit approvals, conditional updates,
idempotency lookup, asynchronous refinement and image generation, automatic
per-candidate processing, candidate reprocessing and artifact retrieval.
Explicit session/artifact deletion is asynchronous and recoverable. Stable
sessions and artifacts are retained for 30 days by default; active or
uncertain provider operations are not automatically deleted. Expired
idempotency response bodies are redacted while minimal replay-prevention
tombstones remain. The existing CLI remains available.
The API service needs `LITELLM_BASE_URL`, `LITELLM_API_KEY`,
`LITELLM_REFINEMENT_MODEL`, and `LITELLM_IMAGE_MODEL` from the Compose
environment. Refinement can suggest an optional work title in the same chat
response; an unavailable title does not block refinement or generation.
Prompts and model requests are sent to the configured LiteLLM service;
candidate images returned by it are persisted in the volume. The API also
stores raster references and can retain generation associations. The
LiteLLM image-edit adapter is disabled by default; it can be enabled for an
explicit test. A user-reported direct test of one IONOS/LiteLLM route
succeeded with one reference; multiple multipart images failed. The complete
Shape Journey integration remains unverified. References guide a result and
do not guarantee visual consistency.

The service has no API token or per-user authorization. It must remain on a
trusted private Docker network. Sessions become eligible for deletion after
30 days of inactivity; operation blockers can delay cleanup. Provider copies
and backups follow their own retention policies. Revisit retention, privacy,
and access control before any public deployment. See the
[HTTP API contract](docs/api.md) for current routes and data behavior.

## Development

Install Potrace and Cairo on the host, then run:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
pytest -q
```
