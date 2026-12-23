# Design Refinement V1

The Docker CLI implements this flow with `plotter-svg refine` and a separate
LiteLLM chat model. See the [usage instructions](../README.md#run-with-docker).
The user must approve the displayed brief before it is saved, and `generate
--brief` verifies that approval. Questions, answers and the model alias are
retained in the brief.

The language model proposes questions and checks for semantic contradictions;
these judgments are not deterministic and require user review. The local
validator checks the brief's structure, approval, dimensions, cutting
constraints and explicit conflicting left/right facing directions. Visual
candidate ranking is not implemented; users can inspect and reprocess a
candidate with `generate --input`.

The Design Refinement Agent turns a short idea into an approved, structured
design brief before the image model is called.

## Roles

- **User:** art director and final decision maker.
- **Refinement agent:** design advisor and interview facilitator.
- **Silhouette prompt generator:** translates the approved brief into V2 prompt
  instructions.
- **Image model:** creates raster candidates.
- **Local toolchain:** extracts geometry, validates, and exports the SVG.

## Interaction flow

```text
User idea
  -> detect existing decisions
  -> identify missing decisions with high impact
  -> ask one adaptive question
  -> interpret the answer
  -> create a structured design brief
  -> obtain user approval
  -> generate the silhouette
```

## Decision format

Every necessary question offers exactly three meaningful choices and a fourth
free-text option:

```text
A. First design direction
B. Second design direction
C. Third design direction
D. My own description
```

The choices must be visually distinct and relevant to the subject. They must
not be random or equivalent.

Natural responses such as "decide for me", "surprise me", or "a mixture of A
and C" are valid inputs and do not need additional UI controls.

## Refinement rules

1. Ask at most one question at a time.
2. Detect decisions that are already stated.
3. Do not repeat an answered question.
4. Prioritize decisions that strongly affect subject recognition.
5. Ask technical questions only when they affect the output.
6. Stop after at most three refinement rounds.
7. Allow generation to start whenever the user considers the brief sufficient.
8. Give free-text answers priority over selected options.
9. Present a reviewable design brief before generation.
10. Never hide a material design decision in prompt rewriting.

## Interaction levels

### Clear request

Example: "A classic heart as a single-color silhouette."

No refinement questions are required.

### Partly clear request

Example: "A cute dinosaur."

Ask a targeted question about the species or most important visual direction.

### Complex request

Example: "A fantasy creature for a child's room."

Use at most two or three short refinement rounds. Generate previews or
suggestions for remaining creative choices.

## Structured result

The refinement agent produces a design brief before calling the image provider:

```json
{
  "subject": "baby stegosaurus",
  "characteristic_features": [
    "distinct rounded head",
    "short recognizable snout",
    "compact body",
    "four medium triangular dorsal plates",
    "short sturdy legs",
    "thick tapering tail"
  ],
  "pose_description": "sitting, side view, facing left",
  "style": "playful with distinctive contours",
  "constraints": {
    "single_color": true,
    "connected_silhouette": true,
    "internal_cutouts": false,
    "width_mm": 120
  },
  "refinement": {
    "completed": true,
    "user_approved": true
  }
}
```

The brief is validated before generation. The validator should check for
missing subject identity, conflicting view directions, undefined anatomy,
contradictory cutting constraints, and incompatible style terms.

## Generation loop

After approval:

1. Translate the brief into the V2 prompt variables.
2. Generate multiple candidates.
3. Clean and inspect the masks.
4. Rank plausible candidates using both technical and visual criteria.
5. Vectorize the selected candidate.
6. Validate and preview the SVG.
7. Allow targeted refinement or a new candidate batch.

