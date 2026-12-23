# Master Prompt Recipe V2

Master Prompt V2 is a fixed reference for generating clean, one-color
silhouette candidates. It should be frozen as a baseline while subject
refinement and prompt composition improve independently.

## Purpose

V2 optimizes for two outcomes:

1. immediate subject recognition;
2. a technically simple, high-contrast raster suitable for automatic tracing.

It prefers recognizable anatomy and intentional contours over aggressive
geometric simplification.

## Prompt structure

The complete prompt contains these blocks in order:

1. design objective;
2. subject and anatomy;
3. silhouette readability;
4. geometry and cutting;
5. visual style;
6. rendering and output;
7. design priorities.

The only motivation-specific variables for the baseline are:

```text
SUBJECT
DISTINCTIVE_FEATURES
POSE_DESCRIPTION
```

All rendering, cutting, and style requirements remain consistent across
subjects. Motive-specific extensions may be added for typography or a future
multi-layer mode.

## Design objective

Create visually balanced, distinctive silhouette artwork for precision vinyl
cutting. Preserve recognizable anatomy and characteristic features. Every
shape should contribute to subject identity, pose, or structure.

## Subject and anatomy

Describe:

- the exact subject;
- characteristic features;
- proportions;
- view and pose;
- connections between major body parts;
- details that must remain recognizable.

Avoid generic terms when a distinctive feature can be stated explicitly.
Terms such as "cute", "rounded", and "minimalist" are modifiers, not enough
to define a subject.

## Silhouette readability

The subject must be identifiable from its outer contour without internal
lines, color, texture, or facial details.

Maintain meaningful contour transitions and avoid generic blob-like shapes.

## Geometry and cutting

Create a continuous, physically cuttable silhouette where V1 is producing a
single shape. Preserve sturdy anatomical connections and avoid tiny isolated
elements or fragile protrusions.

Sharp or angular features are allowed when characteristic of the subject.
Do not remove them merely to reduce contour complexity.

## Visual style

Use clean, confident, intentional shapes and harmonious proportions. Avoid
geometric oversimplification and balloon-like proportions unless explicitly
requested.

## Rendering and output

The output must be:

- solid pure black subject;
- pure white background;
- flat and uniform;
- fully framed;
- free of gradients, shadows, textures, outlines, transparency, 3D effects,
  scenery, and text;
- suitable for automatic bitmap tracing.

## Design priorities

Apply the priorities in this order:

1. immediate visual recognition;
2. clear and coherent anatomy;
3. pleasing proportions and composition;
4. distinctive characteristic features;
5. one connected, cuttable silhouette;
6. clean and intentional contours;
7. removal of unnecessary details.

Recognition and anatomy must not be sacrificed solely to minimize contour
complexity.

## Baseline negative prompt

```text
photorealism, 3D rendering, gradients, shadows, textures, shading, sketch,
line art, internal drawing lines, multiple colors, gray tones, background
scenery, text, watermark, disconnected elements, floating objects,
tiny isolated details, fragile connections, distorted anatomy,
unrecognizable silhouette, generic rounded blobs, balloon-like shapes,
excessive simplification
```

## Evaluation notes

V2 test motifs should cover several geometry classes:

- organic anatomy: stegosaurus;
- characteristic points: fox;
- technical geometry and negative space: sailboat;
- typography and cutouts: MAMA.

Evaluate visual quality and technical quality separately. A recognizable
raster does not prove that the resulting vector is cuttable.

For typography, a reliable future workflow should use a local vector text
engine for exact letterforms and reserve image generation for decoration.

