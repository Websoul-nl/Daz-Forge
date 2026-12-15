# Calibrated character shape fitting

The background fitting worker converts a calibrated Genesis 8 or 8.1 shape
to a Genesis 9 morph preview. It preserves stock vertex order
and faces. It does not write to mapped DAZ libraries, install a morph, create skin
weights or corrective morphs, or change the current Full Build.

The worker reuses the established fitting sequence: weighted eyelid edges, a
gradual pelvis-anchor blend, a medial thigh fit, width-preserving thigh
centerlines, a local pelvis surface pass, and a knee pass tracked from the stock
source rig. Regional passes must pass their own quality checks. An evaluated G9
fit of the same shaped character is also required before emitting an OBJ. The
final pass uses that guide to limit only the areas with stretched edges, reversed
triangles, or new nonadjacent intersections, and refuses a preview if too much
of the result would have to be replaced.

## Local worker

Run Blender with factory startup and this script, passing a local request JSON:

```text
blender --background --factory-startup --disable-autoexec --python-exit-code 1 --python forge/character_conversion/shape_fit_worker.py -- request.json
```

The request uses `schema: "daz-forge-shape-fit/1"` and one of `g8f`, `g8m`,
`g81f` or `g81m` as its `profile`. The legacy G8.1 Female request still works.
Its paths can be relative to the request file:

- `source_asset`, `target_asset`: matching stock Genesis 8 or 8.1 and Genesis 9
  DSF geometry files. Named character assets are not valid calibration references.
- `source_reference`, `target_reference`: neutral mesh captures containing
  `base`, `faces`, and `materials`. Face rows are `[a,b,c,d,material_index]`;
  use `d=-1` for triangles. The source reference also includes `current` and
  `currentFaces` from the unchanged, unposed figure.
- `source_capture`: the evaluated character at base resolution in neutral stance
  and DAZ centimeters. Include `vertices` and `faces`; `source_node` selects a
  keyed capture when the file contains several figures. `guide_node` selects the
  matching evaluated G9 guide in this capture or in an optional `guide_capture`.
- `original_lookup`, `anchored_lookup`: private, locally calibrated NPZ files.
  Both use `target`, `donors`, `weights`, and `stable`. The latter also contains
  `anchor_region`, `eye_vertices`, `eye_donors`, and `eye_weights`. Reuse them
  only with the same neutral stock topology and calibration. They are not shipped.
- `output`: a new folder outside the DAZ libraries. An optional `morph_name`
  also produces the existing rig-fitting script for that exact dial.

A job produces a review JSON even when the shape is held back. A successful job
also writes a geometry-only OBJ and, when requested, the rig handoff script.
Import it into a disposable Genesis 9 scene and check bends before saving a
morph asset. Capture and calibration are not wired into the Forge UI yet.

## Product morph bank

The separate `morph_bank_worker.py` reads an installed product DSX and attempts
each declared delta on the stock Genesis 8.1 Female figure. It uses the same
stock reference assets, neutral references, and anchored lookup as above,
with schema `daz-forge-g81f-morph-bank/1`. Instead of an evaluated character
capture, provide the `product` DSX path and optional `libraries` array with
the mapped content roots, plus `output` as a new folder.

Each passing morph gets its own OBJ on the neutral Genesis 9 base. Finger and
toe nail deltas use the corresponding stock nail mesh; a nail-only morph does
not move unrelated skin. A morph whose owner is a separate graft or attachment
is excluded, irrespective of how it is named. The review report distinguishes
deformations that need work, controller-only channels, and base deltas that
also have HD or ERC data. The OBJ does not recreate HD detail, bone adjustments,
master controls, or JCM triggers. The worker does not install these previews.

## Primary dials in Product export

When Forge's app data contains `shape-calibration/g81f` with `source.json`,
`guide.json`, and `private_correspondence_anchored.npz`, Product export can
package the primary head and body of a Genesis 8.1 Female character. It selects
the product's owned FBM and FHM by label, verifies the locally installed stock
meshes against the calibration, and packages both dials in the same DIM ZIP as
the converted skin. The calibration stays private; it is not part of the app
runtime or the generated DIM ZIP.

The resulting dials are independent, zero-default G9 shape modifiers. Rigging,
linked eye or jaw transforms, and corrective morph drivers remain a separate
DAZ handoff. If either dial fails, the export report records the reason and the
skin can still be packaged.

## Evaluated whole-character export

For Product Export to use the same whole-character route on each source, place
the neutral references, anchored lookup, original lookup
`private_correspondence.npz`, and `whole-fit.json` under
`shape-calibration/<profile>` in Forge's local app data. For example:

```json
{
  "scene": "D:/My DAZ Scenes/Female Fit Suit.duf",
  "suit": "G9 Base G8 Female Fit"
}
```

Use a trusted local calibration scene with the G9-topology suit fitted to
the corresponding stock figure. A G8 export can reuse the same-sex G8.1
calibration if the worker verifies the neutral positions and ordered faces
against the installed stock geometry. A female calibration is never used for
a male source, or vice versa. Material UV selection remains independent.
Forge loads the scene and the product's unambiguous
original actor in a separate DAZ process. It evaluates the full character,
reuses the regional pelvis, thigh and knee fitting, and bounds the result
against the original fitted suit. Shoulder smoothing operates on the
correction field without applying a global smoothing pass.

Whole-fit export requires a locally verified proportions profile for the
source product. Forge measures stock Genesis 9 Proportions in DAZ and solves
for the remaining local morph deltas so that height and stance are not applied
twice. The Head dial owns the entire Head and Mouth Cavity, with a transition
into the neck. The character master links Head, Body and Proportions, which
reconstruct the evaluated fit together. Without a verified profile, Forge
reports the shapes for review and can still package the materials. The native actor uses the
Genesis 9 post-load add-on loader. The export report compares the loaded
mesh to the donor and checks that the fitted eyes and lashes actually use
the packaged material maps. The prep scene and calibration data stay local.

Routing support does not certify the fit on a new profile. Review the
evaluated whole mesh and final actor before treating a profile as verified.
Without matching calibration, export is materials-only and the report says
why. Neither the old female morph-bank preview nor a successful material bake
is evidence of a complete conversion.
# Reviewed Shaping Presets

Some products ship a group of shaping presets rather than a character loader.
Forge can include their native G9 dials, apply presets, and reset presets in
the same DIM product as their converted materials. This route leaves the
existing primary head/body and whole-actor routes in place.

1. Inspect the installed product with `python -m forge.character_conversion.review_preset_shapes`.
   Pass the DSX, `--profile g81f` (or the matching stock variant), `--g9-library`,
   and `--library` for any additional mapped content roots. The output lists
   the original preset values to capture, the resolved independent dials and
   effective mix weights, and unsupported presets. Supplemental stock controls
   may only be ignored after review, using `--excluded-controls` with a JSON
   map from control ID to reason. Never use an exclusion to hide a bad fit.
   In the Windows build, use `Daz Forge.exe --review-preset-shapes` instead,
   with `--report` pointing to a new result file.
2. Use the same command with `--capture` (a new output directory),
   `--fit-scene` (your local prep scene), and `--suit-label` to capture a
   neutral donor, the separate dials, and each authored apply state. Forge
   uses a separate Studio instance and checks that the original ERC evaluates
   to the expected weights. `Capture plan.json` maps each state to the capture
   file to use as `source_capture` in the whole-fit worker (`source_node` is
   `source`, `guide_node` is `guide`). Fit each state against its own guide.
   Use these state fits as references to refine a single shared foundation and
   set of dials. Check topology, edge/triangle distortion, and new contacts for
   the composed states, then round-trip the exported states on a clean G9.
3. Register a validated local record with the same command and the additional
   `--reviewed-deltas`, `--validation`, and `--calibration-root` options. The
   calibration root is the `shape-calibration` directory beside Forge's token
   registry. The NPZ contains float XYZ arrays in G9 stock vertex order and
   centimeters: `foundation` is fitted Neutral minus stock; `dial.<source-id>`
   is the verified independent dial; optional `foundation.dial.<source-id>`
   arrays refine that same dial only on the common foundation. Each
   `preset.<id>` from `capture_states` is the verified sum of the shared
   foundation and the weighted dials (including their foundation refinements). Validation
   JSON records `inputs` (from `plan.inputs`), `target_sha256`, `fit_sha256`,
   and `states`. State keys include `reset`, each dial, and each apply preset;
   each records `native_error_mm`, `new_contacts`, `bad_edges`, and `bad_triangles`.

The registered files are keyed by figure profile and installed manifest hash.
Forge checks the exact source morphs/presets, stock meshes, NPZ, and validation
record before publishing. Combinations keep the artist's weights with no
preset-specific deltas. A nonzero common foundation is shown as a Fit Base
slider. At zero, standalone dials operate on stock G9 without the shared fit.
Earlier records that used hidden corrections need a
new shared-fit review before export. These are
static shapes, not automatic conversions of expressions, JCMs, bone rigging,
or grafts. Apply presets replace the previously applied Forge shape on that
product; arbitrary stacks and partial resets are not guaranteed. No fit records,
vendor mesh assets, or personal prep scenes should be bundled with the installer.

## Mouth Clearance Review

Use the optional oral review on a staged product, before adding a correction
to its local `fit.json`. `capture_oral_poses` in
`forge.character_conversion.oral_clearance` loads stock G9 and the staged
presets in a disposable Studio instance. Supply sequential states with a
unique `name`, an `angle` from 0, 10, 20, and 30 degrees, an optional staged
`preset` path to start each variant, and optional `raise` dial IDs for the
shared-slider path. Capture stock at 0 and 20 degrees before applying presets.
Use the same states, Studio version, and libraries for baseline and candidate.

Group the snapshots by preset state ID and angle for `review_pose_matrix`,
with `neutral` and `shared_full` cases. The review requires evaluated SubD 1
meshes and actual follower rotation. At front and 25 degrees left and right,
it measures teeth or gums in front of skin separately from teeth visible in the
opening. Neutral and Half-raised versus Full must match within 0.001 mm.
The exporter rejects incomplete reviews, appreciable clipping, or missing
teeth in an open pose. It also checks the Genesis 9 Mouth geometry hash.

Store the review under `mouth_fit` with schema `daz-forge-mouth-clearance/1`,
the `mouth_sha256`, reviewed `setback_cm`, and optional `lower_jaw` origin and
endpoint deltas in centimeters by shared foundation or refinement dial.
Forge emits a hidden paired Auto Follow morph and optional jaw links. Existing
presets and visible dials are unchanged. This check is for reviewed poses,
not a blanket guarantee for expression morphs or arbitrary stacked shapes.

## Shared Body Rig Review

The optional `body_rig` record uses schema `daz-forge-reviewed-body-rig/1`.
Measure DAZ Studio's **Adjust Rigging to Shape** centers and endpoints on
neutral, the Fit Base, each component alone and on the Fit Base, and each
authored combination. Store the additive XYZ deltas in centimeters under
`drivers`, keyed by the existing shared foundation, dial, or refinement.
The links move joint centers and endpoints only. They never alter skin
weights, orientations, or descendants of the head, so a separate mouth fit
is preserved.

Load the generated support asset on a clean G9. Compare each preset's joint
positions and posed vertices with the directly evaluated DAZ rig fit.
Record `joint_error_mm` and `posed_mesh_error_mm` under `metrics.poses` for
each apply state and `shared_full`. Also record `neutral_error_mm`,
`rest_mesh_error_mm`, `jaw_error_mm`, and `shared_full_error_mm`. Forge
omits invalid rig data without dropping otherwise reviewed shapes or an
approved mouth correction. Original JCMs and expression fits remain separate.

On character export, Forge also measures the body fit automatically once
it has exported valid Genesis 9 shapes. It checks independent Head, Body,
and Proportions controls and their combined character pose, or checks the
packaged shaping presets when there is no reviewed rig. If the measured
fit cannot be reproduced, Forge leaves the new rig out, retains the shape
and materials, and records the reason in `Review.json`. This step does not
create missing morphs or convert JCMs.
