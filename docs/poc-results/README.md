# Proof-of-concept results

These results were produced by running the Docker CLI on existing V2 reference
images. No image model was called. Each SVG uses a 120 × 100 mm canvas and
preserves the source image's aspect ratio. The V1 dinosaur reference was
intentionally excluded.

| Reference | Output | Preview | Validation |
| --- | --- | --- | --- |
| [Sailboat](../research/img/testpromt-v2-ref1.jpg) | [SVG](sailboat-doc.svg) | [PNG](sailboat-doc.preview.png) | [Report](sailboat-doc.report.json) |
| [Fox](../research/img/testpromt-v2-ref2.jpg) | [SVG](fox-doc.svg) | [PNG](fox-doc.preview.png) | [Report](fox-doc.report.json) |
| [Dinosaur](../research/img/testpromt-v2-ref3.jpg) | [SVG](dinosaur-v2-doc.svg) | [PNG](dinosaur-v2-doc.preview.png) | [Report](dinosaur-v2-doc.report.json) |
| [MAMA](../research/img/testpromt-v2-ref4.jpg) | [SVG](mama-doc.svg) | [PNG](mama-doc.preview.png) | [Report](mama-doc.report.json) |

The sailboat has two disconnected components, and MAMA has four; both fail the
MVP's single-connected-shape check. The fox and dinosaur pass that check but
have warnings about tiny cutouts (approximately 0.24 mm and 0.23 mm,
respectively). All four reports flag potentially small details or thin
connections. These are inspection results, not guarantees of cutability:
visual quality, self-intersections and overlapping cuts require manual review.

Each result also includes the source candidate PNG, binary mask, design brief,
generated prompt and processing settings alongside its SVG and report. The
prompt is retained for observability; it was not sent to a provider for these
file-input runs. The settings record the threshold and Potrace parameters.

## Reproduce

From the repository root, build the image as described in the
[main README](../../README.md), then run for example:

```bash
mkdir -p output
docker compose run --rm --user "$(id -u):$(id -g)" \
  --volume "$(pwd)/docs/research/img:/input:ro" shapejourney \
  generate --prompt "sailboat silhouette" \
  --input /input/testpromt-v2-ref1.jpg \
  --width 120 --height 100 --output /output/sailboat-doc.svg
```

The sailboat command exits with status 1 because the input does not meet the
single-component requirement; it still saves the SVG, preview and report.
