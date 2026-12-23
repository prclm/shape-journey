# Proof-of-concept results

These results were produced by running the Docker CLI on existing V2 reference
images. No image model was called. Each SVG uses a 120 × 100 mm canvas and
preserves the source image's aspect ratio. The V1 dinosaur reference was
intentionally excluded.

| Reference | Original SVG | Corrected SVG | Preview | Diagnostics | Validation |
| --- | --- | --- | --- | --- | --- |
| [Sailboat](../research/img/testpromt-v2-ref1.jpg) | [SVG](sailboat-doc.orig.svg) | [SVG](sailboat-doc.svg) | [PNG](sailboat-doc.preview.png) | [PNG](sailboat-doc.diagnostic.png) | [Report](sailboat-doc.report.json) |
| [Fox](../research/img/testpromt-v2-ref2.jpg) | [SVG](fox-doc.orig.svg) | [SVG](fox-doc.svg) | [PNG](fox-doc.preview.png) | [PNG](fox-doc.diagnostic.png) | [Report](fox-doc.report.json) |
| [Dinosaur](../research/img/testpromt-v2-ref3.jpg) | [SVG](dinosaur-v2-doc.orig.svg) | [SVG](dinosaur-v2-doc.svg) | [PNG](dinosaur-v2-doc.preview.png) | [PNG](dinosaur-v2-doc.diagnostic.png) | [Report](dinosaur-v2-doc.report.json) |
| [MAMA](../research/img/testpromt-v2-ref4.jpg) | [SVG](mama-doc.orig.svg) | [SVG](mama-doc.svg) | [PNG](mama-doc.preview.png) | [PNG](mama-doc.diagnostic.png) | [Report](mama-doc.report.json) |

The sailboat has two disconnected components, and MAMA has four; both still
fail the MVP's single-connected-shape check. The fox, dinosaur and MAMA
contained cutouts below 1 mm in their original masks. The requested correction
closed only those small cutouts; each original SVG is retained alongside the
corrected SVG. All four reports still flag potentially small details or thin
connections. These are inspection results, not guarantees of cutability:
visual quality, self-intersections and overlapping cuts require manual review.

### Optional acceptance-flow experiment

MAMA is a useful example of the limited repair: its original mask had four
connected components and one cutout measured at approximately 0.234 mm. The
explicit `--close-small-cutouts` request closed that cutout, while the
four-component issue remains in the corrected report. The original geometry
is available in `mama-doc.orig.svg`; the SVG correction does not claim that
the remaining design is ready to cut.

Diagnostic previews color-code disconnected components, small or disallowed
cutouts, thin pixels removed by the minimum-detail check, and border contact.
They are approximate pointers, not automatic repairs; global findings such as
visual recognition and self-intersections still need manual review.
The optional `--close-small-cutouts` flag closes only internal cutouts below
the configured minimum and records the repair; all other findings are left
unchanged for manual correction.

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
  --width 120 --height 100 --close-small-cutouts \
  --output /output/sailboat-doc.svg
```

The original is retained as `sailboat-doc.orig.svg`. The sailboat command
still exits with status 1 because the input does not meet the single-component
requirement; it saves both SVGs, the previews and the report.
