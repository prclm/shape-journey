# ShapeJourney

Turn an approved idea into a one-color SVG for a cutting plotter.
The MVP is a CLI pipeline, not a web UI: it sends a silhouette prompt to a
LiteLLM image model, traces candidates locally with Potrace, and writes an SVG,
preview and validation report. See [the roadmap](docs/roadmap.md) and
[proof-of-concept results](docs/poc-results/README.md).

## Run with Docker

Prerequisites: Docker with the Compose plugin and a LiteLLM proxy configured
with an **image-generation** model. A chat-only model cannot generate images.

```bash
cp .env.example .env
# Edit .env and enter your LiteLLM URL, token and image-model alias.
mkdir -p output
docker compose build
docker compose run --rm --user "$(id -u):$(id -g)" shapejourney \
  generate --prompt "cute sitting stegosaurus, side view" \
  --width 120 --height 100 --output /output/dinosaur.svg
```

`.env` is excluded from Git and the Docker build context. It is read by
Compose, not copied into the image:

| Variable | Meaning |
| --- | --- |
| `LITELLM_BASE_URL` | Proxy API base URL, normally ending in `/v1` |
| `LITELLM_API_KEY` | LiteLLM bearer token |
| `LITELLM_IMAGE_MODEL` | Image-generation model alias configured in LiteLLM |

The configured endpoint must support `POST /images/generations`, the requested
candidate count (`n`), and return images in `b64_json` or `url`. Use an address
reachable **from the container**; `localhost` inside a container refers to
that container. The example uses `host.docker.internal` for a proxy running on
the Docker host. Provider-specific availability and charges apply.

The given prompt is treated as the user's approved brief; interactive refinement
and semantic recognition scoring are future work. The default is three
candidates; use `--candidates 1` if your model does not support batches.
Selection is based on technical checks only. Inspect the saved candidates
yourself: technical simplicity does not establish visual quality.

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
sizes. Size checks operate on the raster and are not guarantees; the SVG is not
checked for all self-intersections or overlapping cuts. Visual recognition and
cutability require manual review, even when the CLI exits successfully. A
failed technical check exits with status 1; input or processing errors exit 2.
Images that touch the canvas edge may be clipped.

The container's Python dependencies are pinned in `requirements-docker.txt`;
the Python base image and Debian packages are resolved at build time.

## Development

Install Potrace and Cairo on the host, then run:

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
pytest -q
```
