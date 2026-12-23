# Product and Engineering Principles

## 1. Design quality and cutting quality are separate

Visual recognizability and geometric cutability are related but independent.

- Visual quality measures whether the subject is recognizable and appealing.
- Technical quality measures whether the geometry can be cut reliably.

The system should evaluate both dimensions and explain failures in either
dimension rather than mixing them into one opaque score.

## 2. The binary mask is the central V1 intermediate format

Every raster pixel in a binary mask has a simple meaning:

- black means that the cut shape contains the pixel;
- white means that the cut shape excludes the pixel.

This representation is easier to inspect and transform than unconstrained SVG
geometry. The mask can also become the seed for multiple layers in a future
release.

## 3. Do not ask a language model to draw SVG coordinates

Language models can assist with subject description and design decisions.
They should not be responsible for low-level Bézier coordinates.

High-level tools and local geometry engines own:

- raster cleanup;
- contour extraction;
- path simplification;
- dimensional scaling;
- overlap and topology checks;
- SVG export.

This keeps the system usable with small and remote language models.

## 4. Model and provider independence

Shape and image models should be replaceable. Generation providers expose a
small adapter interface, while generation settings and SVG processing remain
provider-independent.

The project should be able to compare providers without changing the local
toolchain.

## 5. Generate variants, then choose by evidence

One generated raster should not be treated as the final answer.

The pipeline should generate several candidates and compare:

- recognizability;
- connected components;
- small or isolated details;
- minimum feature width;
- hole count and size;
- contour complexity;
- available physical size;
- user preference.

Technical metrics guide candidate selection, but a technically simple but
unrecognizable shape is not a successful design.

## 6. Preserve anatomy and identity

Contour simplification must not erase the features that identify the subject.

For example, a stegosaurus needs recognizably formed plates, and a fox needs
its ears and muzzle. Geometric complexity is acceptable when it is necessary
for recognition or pose.

## 7. Conservative geometry

The plotter pipeline should prefer robust structures over delicate details:

- sturdy connections;
- minimum feature sizes;
- intentional negative space;
- controlled detail density;
- closed contours where cutting requires them;
- no accidental open paths or duplicate cutting lines.

Automatic changes must be conservative. The system should warn or offer an
alternative before removing a meaningful visual detail.

## 8. Human decisions stay explicit

The user decides the concept, and the system explains the remaining creative
choices. Refinement is not a hidden or arbitrary prompt rewrite.

The system should preserve the approved design brief, generated prompt, and
validation report so the user can understand and reproduce the result.

## 9. Keep the process observable

Each run should expose enough intermediate state for diagnosis:

- design brief;
- image-generation prompt;
- source raster;
- cleaned mask;
- vectorized SVG;
- preview;
- validation report;
- refinement history.

## 10. Start small and make components replaceable

V1 should be a small, isolated pipeline rather than a monolithic SVG generator.

Potrace, mask cleanup, provider adapters, preview rendering, and MCP exposure
can be replaced independently if interfaces remain stable.

