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
SVG + preview + report
```

AI models may run locally or through APIs. Image processing, geometry checks,
vectorization, previews, and export run locally.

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

### Export

V1 export consists of:

- SVG cut paths;
- PNG preview;
- JSON design brief and settings;
- JSON validation report.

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

