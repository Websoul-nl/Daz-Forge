"""Author an approved Genesis 9 mouth follower and lower-jaw fit."""

from math import isfinite
from urllib.parse import quote

import numpy as np

from forge.character_conversion.preset_shape_plan import file_digest
from forge.character_conversion.product_morphs import _morph_asset
from forge.character_conversion.shape_controls import _controller, _dial_url
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.pbr_presets import read_dson


G9_MOUTH = G9_GEOMETRY.parent.parent / "Genesis 9 Mouth" / "Genesis9Mouth.dsf"
SCHEMA = "daz-forge-mouth-clearance/1"
JAW_ANGLES = (0, 10, 20, 30)
YAW_ANGLES = (0, -25, 25)


def _number(value, low, high):
    return type(value) in (int, float) and isfinite(value) and low <= value <= high


def verify_clearance(fit, presets):
    """Require the fixed native pose matrix, not a closed-pose visual judgment."""
    if fit["schema"] != SCHEMA or fit["subdivision"] != 1:
        raise ValueError("The mouth fit needs a SubD 1 clearance review.")
    if not _number(fit["shared_full_error_mm"], 0, .001) or not _number(fit["neutral_error_mm"], 0, .001):
        raise ValueError("The mouth fit changes neutral or depends on which preset was used.")
    measurements = fit["poses"]
    expected = {(preset, angle) for preset in (*presets, "shared_full") for angle in JAW_ANGLES}
    expected.update((("neutral", 0), ("neutral", 20)))
    for preset, angle in sorted(expected):
        views = measurements[preset][str(angle)]
        if set(views) != {str(yaw) for yaw in YAW_ANGLES}:
            raise ValueError(f"Missing clearance views for {preset} at {angle} degrees.")
        for view in views.values():
            # A quarter-millimeter sample at a grazing edge can straddle two facets.
            if (not _number(view["overlap_mm2"], 0, .25)
                    or not _number(view["teeth_in_opening_mm2"], 0, 1000)
                    or (angle and view["teeth_in_opening_mm2"] < .25)):
                raise ValueError(f"Mouth clearance failed for {preset} at {angle} degrees.")


def mouth_fit_documents(fit, g9_library, morphs, title, gender, presets):
    """Compile the reviewed fit into same-name body and mouth Auto Follow assets."""
    verify_clearance(fit, presets)
    setback = fit["setback_cm"]
    if not _number(setback, -.5, -.01):
        raise ValueError("The reviewed mouth setback is out of bounds.")
    target = g9_library / G9_MOUTH
    if fit["mouth_sha256"] != file_digest(target):
        raise ValueError("The Genesis 9 Mouth geometry changed since review.")
    geometry, = read_dson(target)["geometry_library"]
    foundation_id, foundation_path = morphs["foundation"]
    identifier = foundation_id + "_MouthClearance"
    body_path = (G9_GEOMETRY.parent / "Morphs" / "Daz Forge" / title / (identifier + ".dsf")).as_posix()
    mouth_path = (G9_MOUTH.parent / "Morphs" / "Daz Forge" / title / (identifier + ".dsf")).as_posix()
    label = title + " Mouth Clearance"
    driver = _controller(body_path, identifier, label, [], gender)
    control, = driver["modifier_library"]
    control.update(group="/Hidden/Daz Forge", formulas=[{
        "output": f"Genesis9:#{identifier}?value",
        "operations": [{"op": "push", "url": _dial_url(foundation_path, foundation_id)}],
    }])
    control["channel"].update(visible=False, auto_follow=True)

    joints = fit.get("lower_jaw", {})
    if not isinstance(joints, dict) or set(joints) - morphs.keys():
        raise ValueError("The jaw fit refers to an unknown shape control.")
    bone = f"lowerjaw:{quote('/' + G9_GEOMETRY.as_posix())}#lowerjaw"
    for key, deltas in joints.items():
        if key != "foundation" and not key.startswith("foundation.dial."):
            raise ValueError("The jaw fit must follow shared fitted dials.")
        if len(deltas) != 2 or any(len(row) != 3 for row in deltas):
            raise ValueError("The jaw fit needs a three-axis origin and endpoint.")
        dial, path = morphs[key]
        for field, row in zip(("center_point", "end_point"), deltas, strict=True):
            for axis, delta in zip("xyz", row, strict=True):
                if not _number(delta, -25, 25):
                    raise ValueError("The reviewed jaw displacement is out of bounds.")
                if delta:
                    control["formulas"].append({
                        "output": f"{bone}?{field}/{axis}",
                        "operations": [{"op": "push", "url": _dial_url(path, dial)},
                                       {"op": "push", "val": round(delta, 8)}, {"op": "mult"}],
                    })

    motion = np.zeros((geometry["vertices"]["count"], 3))
    motion[:, 2] = setback
    mouth = _morph_asset(mouth_path, quote("/" + G9_MOUTH.as_posix()) + "#" + geometry["id"],
                         identifier, title, "Actor", motion, gender=gender)
    follower, = mouth["modifier_library"]
    follower["group"] = "/Hidden/Daz Forge"
    follower["channel"].update(visible=False, label=label)
    return {body_path: driver, mouth_path: mouth}
