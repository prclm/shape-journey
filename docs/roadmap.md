# Roadmap

## Phase 0: Isolated processing pipeline

Before exposing the system through MCP, build and test a command-line pipeline:

```text
plotter-svg generate \
  --prompt "cute sitting dinosaur" \
  --width 120 \
  --height 100 \
  --output dinosaur.svg
```

The CLI should generate the raster, extract and clean the mask, vectorize it,
validate the result, and create a preview.

Exit criteria:

- a reproducible build;
- working provider adapter;
- documented Potrace settings;
- deterministic technical report;
- representative test fixture set.

## Phase 1: V1 MVP

V1 produces one-color, one-layer silhouettes.

Included:

- text-to-raster silhouette generation;
- single connected shape, with optional internal cutouts;
- configurable dimensions;
- mask cleanup;
- automatic vectorization;
- connected-component detection;
- minimum-detail and cutout checks;
- SVG export;
- PNG preview;
- validation report.

Reference motifs:

- stegosaurus;
- fox;
- sailboat;
- MAMA typographic composition.

Primary CLI behavior:

```text
idea -> approved brief -> candidates -> mask -> SVG -> preview -> report
```

## Phase 2: Design Refinement Agent

Add human-in-the-loop refinement:

- detect already known design decisions;
- ask only high-impact questions;
- offer three choices plus free text;
- support natural "decide for me" responses;
- generate a reviewable structured design brief;
- require approval before image generation.

The refinement agent and silhouette prompt generator remain independent
components.

## Phase 3: MCP integration

Expose the stable pipeline through high-level MCP tools:

- `generate_plotter_design`
- `inspect_design`
- `refine_design`

MCP is an interface, not the core implementation. The CLI and local processing
modules remain usable independently.

## Phase 4: Quality automation

Build a repeatable benchmark suite with:

- representative subjects;
- several visual styles;
- multiple target dimensions;
- provider comparison;
- Potrace parameter comparison;
- technical failure classification;
- optional vision-model aesthetic review;

Compare candidate batches rather than relying on one subjective example.

## Phase 5: Extended output

Only after V1 is reliable, add:

- multi-color and multi-layer SVG;
- separate masks per vinyl color;
- local vector typography;
- decorative and exact-text workflows;
- visual concept previews;
- editable design objects;
- direct DIFVG or specialist vector generation experiments.

## Non-goals

The following are explicitly outside the first scope:

- free-form SVG drawing by a language model;
- general-purpose illustration editing;
- photorealistic image conversion;
- print materials requiring gradients or textures;
- guaranteed exact text from raster image generation;
- perfect vector generation without local validation.

