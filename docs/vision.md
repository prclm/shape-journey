# Vision

ShapeJourney turns a short creative idea into a clean, cut-ready SVG for
cutting plotters.

The intended journey is:

```text
idea -> refined design brief -> silhouette -> plotter-checked SVG
```

## Product purpose

People should be able to describe a design in natural language without
understanding SVG syntax, vector paths, masks, or plotter constraints.

The system owns that translation. It combines visual generation, local
geometry processing, deterministic validation, and user feedback into one
predictable workflow.

## Target outcome

The first useful result is a one-color silhouette that:

- represents the requested subject clearly;
- has intentional and aesthetically balanced contours;
- forms one connected, physically cuttable shape;
- uses closed or open paths appropriate to the selected cutting design;
- fits the requested physical dimensions;
- is exported as a reusable SVG;
- includes a preview and explicit quality report.

## V1 focus

V1 is a **single-color silhouette generator**. It does not attempt to become
a general illustration editor.

V1 supports a single cutting layer and may include internal cutouts such as
the eye of an animal. The first implementation should prove that the pipeline
can consistently produce recognizable, technically reliable motifs.

More complex, multi-color, and multi-layer compositions are intentionally
deferred until the core pipeline is reliable.

## Future direction

After V1 proves the baseline, ShapeJourney can evolve toward:

- separate masks and layers for multiple vinyl colors;
- repeated or independent plotter elements;
- typographic compositions assembled with local vector text;
- more controlled vector-first generation;
- visual alternatives and side-by-side comparison;
- repeatable, automated quality benchmarks.

## Success definition

Success is not "the model produced an SVG." Success means that a user can
complete the creative journey and receive an artifact that can be reviewed,
cut, and reused with confidence.

