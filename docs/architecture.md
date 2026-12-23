# Architecture

## System overview

```text
User
  |
  v
Design Refinement Agent
  |
  v
Structured Design Brief
  |
  v
V2 Silhouette Prompt Generator
  |
  v
Image-generation provider adapter
  |
  v
Raster and binary mask
  |
  v
Mask cleanup and topology optimization
  |
  v
Potrace vectorization
  |
  v
Plotter validation and optimization
  |
  v
Optional user review and finding acceptance
  |
  v
SVG + preview + report
```

AI models may run locally or through APIs. Image processing, geometry checks,
vectorization, previews, and export run locally.

## Private HTTP API foundation

An optional FastAPI service provides persistent sessions, immutable brief
revisions, approvals, optimistic concurrency, and request idempotency. SQLite
state is stored on a persistent volume and session snapshots carry a monotonic
version. Brief approval belongs to one exact revision; editing creates a new
unapproved revision without changing older revisions.

The service is intended for a trusted private Docker network. No host port,
service token, or per-user authorization is configured by default. Do not
publish it to an untrusted network. Provider operations and generation
orchestration are not part of this initial API foundation; future provider
requests must persist idempotency records before handoff and must not retry
uncertain paid operations automatically.

## Core components

### Design refinement

The refinement agent turns a vague idea into a structured, approved design
brief. It asks only for decisions that materially affect the result.

### Design brief

The design brief separates semantic intent from rendering instructions.
Typical fields include subject, characteristic features, pose, style, and
cutting constraints.

The exact JSON shape should evolve as stable requirements emerge, but V1
should retain at least:

```json
{
  "subject": "baby stegosaurus",
  "characteristic_features": [],
  "pose_description": "",
  "style": "",
  "constraints": {
    "single_color": true,
    "connected_silhouette": true,
    "internal_cutouts": false,
    "width_mm": 120
  }
}
```

### Prompt generator

The prompt generator combines the approved brief with the frozen V2 prompt
recipe. It produces the complete image-generation prompt and provider settings.

The generator is a separate component from the refinement agent so both can
be tested independently.

### Image provider

The image provider adapter has one generation responsibility. It can support
different hosted or local image models without affecting downstream geometry
processing.

### Raster processing

The raster stage converts the provider output into a clean binary mask:

```text
PNG
  -> grayscale
  -> threshold or segmentation
  -> morphology
  -> component analysis
  -> binary mask
```

For V1, image cleanup must avoid silently modifying meaningful visual
details. Ambiguous regions should trigger a warning or variant selection.

### Vectorization

Potrace converts the final mask into vector contours. Potrace parameters and
path simplification must remain configurable and measurable.

The SVG uses Bézier paths as the output representation. Polygonized geometry
may be retained separately for deterministic calculations.

### Plotter validation

Validation combines technical checks with generated previews:

**Deterministic checks**

- valid SVG structure;
- closed contours where required;
- connected components;
- duplicate or overlapping contours;
- self-intersections;
- minimum feature width;
- hole size;
- node count;
- target dimensions;
- scaling and view box.

**Optional visual review**

A vision model or the user can assess recognizability and aesthetics.
This assessment is separate from deterministic validation.

### Optional findings review

After validation, the user may optionally review the preview and its findings
before proceeding. The experimental CLI offers a single decision to accept all
eligible findings for the current result; a future UI may let the user accept
or address findings individually, generate a new candidate, or stop. This is
an explicit per-design decision; acceptance must never silently change the
geometry or suppress a finding.

Findings should have stable identifiers and a disposition that distinguishes
non-overridable artifact-integrity failures (for example, malformed SVG or
open paths) from acknowledgeable design constraints and manufacturing
warnings (for example, disconnected components or small cutouts). Acceptance
can allow the user to proceed with acknowledgeable findings, but must not
change the validation result to "passed". The report records the original
findings, which ones were accepted, and the user's decision. The CLI prototype
records the original finding messages; integrity failures remain blocking.
The UI must make clear that acceptance does not guarantee cutability or
override downstream equipment requirements.

This step is optional: CLI use without `--review-findings` and MCP use retain
their current validation behavior. Without an explicit user decision, findings
remain unaccepted.

### Optional post-generation correction

The first supported correction is limited to internal cutouts below the
configured minimum size. The user must explicitly request it with
`--close-small-cutouts`; only those cutouts are filled before vectorization,
their measured sizes are recorded in the report and settings, and the
uncorrected SVG is retained as `*.orig.svg`. The diagnostic preview and
validation report are generated from the corrected mask.

No other finding is automatically repaired. Thin details or connections,
disconnected components, and visual or vector-geometry concerns remain
visible for later manual correction or candidate regeneration. The repair
must not silently lower the configured minimum or alter other geometry.

### Export

V1 export consists of:

- SVG cut paths;
- PNG preview;
- annotated diagnostic preview with approximate locations for localizable findings;
- JSON design brief and settings;
- JSON validation report.

When findings are accepted, the report also records the acceptance separately
from validation, so downstream consumers can distinguish a technically
passing design from one the user chose to use with known findings.

#### MAMA POC walkthrough

The MAMA reference has four components and originally contained a 0.234 mm
cutout. Running with `--close-small-cutouts` closes only that cutout, retains
the original as [MAMA original SVG](poc-results/mama-doc.orig.svg), and leaves
the four-component failure and other manual-review warnings visible. The
default command behavior is unchanged.

## MCP tool boundary

The local MCP server should expose high-level tools rather than primitive SVG
operations.

V1 tools are:

- `generate_plotter_design`
- `inspect_design`
- `refine_design`

The MCP server does not replace the processing pipeline. It makes the pipeline
accessible to language models and other clients.

## Recommended V1 technology

| Responsibility | Candidate |
| --- | --- |
| MCP and orchestration | Python MCP SDK |
| Raster processing | OpenCV |
| Bitmap tracing | Potrace |
| Geometry operations | Shapely |
| SVG path analysis | svgpathtools |
| SVG optimization | SVGO |
| Preview rendering | Resvg |
| Image provider | Replaceable adapter |

## Data model direction

V1 stores one cutting layer. The design object should remain extensible:

```json
{
  "design_id": "example",
  "width_mm": 120,
  "height_mm": 100,
  "layers": [
    {
      "id": "silhouette",
      "color": "#000000",
      "operation": "cut",
      "mask": "silhouette.png"
    }
  ]
}
```

This structure allows future layers and masks without redesigning the
generation pipeline.

