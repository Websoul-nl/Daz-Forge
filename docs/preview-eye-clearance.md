# Preview eye and catalog checks

The character conversion exporter keeps stable internal attachment IDs while
using readable wearable filenames. It drops a generated graft fallback only
when a successfully exported standalone preset targets the same graft and
uses the same diffuse and translucency maps. An unmatched fallback is named
`Full Mat` (or `Male Full Mat` for the alternate male graft).

With a connected DAZ Studio profile, Forge checks the configured DAZ Connect
folder for artwork matching the source DAZ product token. If the catalog cover
isn't cached, the installed product's support artwork is used. A product image
chosen in the editor still takes precedence.

## Eye preview fitting

The private preview packs use character-specific fitting in DAZ. Globe size
from the donor is a starting point, not a guarantee of clearance in the
converted sockets. The `orbital_clearance` helper fits an already evaluated
round globe to target lid depth views without changing its lateral placement
or orientation. It does not automatically alter newly exported characters.

1. Capture the target head, eyes, and tear follower at base resolution in an
   isolated DAZ session. Keep the donor and generated meshes local.
2. Locate the upper and lower lid rim on the converted face. Project the face,
   both eye surfaces, and the rim into a common orthographic view; use several
   yaw and tilt angles in neutral, plus the poses that expose any defect.
3. Use `fit_round_eye` to choose a uniform scale and vertical/depth offset.
   Keep the eye pivot aligned with the adjusted globe and refit the tear
   follower against both the lid edge and globe. Do not reshape the neutral
   eyelids or move the teeth to hide an eye clearance problem.
4. Reload the packaged character in DAZ; check neutral from the front and at
   an angle, downward gaze at intermediate and full values, and half and full
   blinks. Verify the look in Iray as well as by geometry readback.

The Pablo and Robyn private rebuilds were checked through this open-eye
workflow after a closed-blink-only check missed the neutral intersections.
The source assets, captures, installers, and proprietary textures are not
part of this repository.
