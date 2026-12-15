"""Capture the fitted G9 joints and add their deltas to the product master."""

import json
from math import dist, isfinite
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from forge.library_setup import G9_GEOMETRY
from forge.character_conversion.reviewed_body_rig import stock_body_bones
from forge.material_converter.pbr_presets import read_dson


CAPTURE_RIG = """
    function vector(v) { return [v.x, v.y, v.z]; }
    function joints(fig) {
        var result = {};
        fig.getAllBones().forEach(function (b) {
            var row = {asset: String(b.assetUri.id), world: vector(b.getWSPos())};
            ["Origin", "End"].forEach(function (field) {
                row[field] = ["X", "Y", "Z"].map(function (axis) {
                    return b["get" + field + axis + "Control"]().getValue();
                });
            });
            result[b.getName()] = row;
        });
        return result;
    }
    function captureRig(fig, mgr, source) {
        var obj = fig.getObject(), lod = obj.getCurrentShape().findProperty("lodlevel");
        check(lod, "No base resolution control");
        lod.setValue(0);
        Scene.update();
        obj.forceCacheUpdate(fig);
        check(obj.getCachedGeom().getNumVertices() === 25182, "Not a stock-topology Genesis 9 figure");
        var res = {before: joints(fig)}, adj = new DzShapeRiggingAdjuster();
        adj.setFigure(fig);
        adj.setAdjustCenterPoints(true);
        adj.setAdjustEndPoints(true);
        adj.setAdjustOrientation(false);
        adj.setAdjustFollowTarget(false);
        check(adj.doAdjustments(), "DAZ Studio could not fit the joint centers and endpoints");
        Scene.update();
        res.fitted = joints(fig);
        if (source) {
            Scene.selectAllNodes(false);
            if (mgr.openFile(source, true)) {
                var donor = Scene.getPrimarySelection();
                if (donor && donor !== fig && donor.inherits("DzFigure") && !donor.getFollowTarget()
                    && donor.findBone("lEye") && donor.findBone("rEye") && donor.findBone("lowerJaw")) {
                    Scene.update();
                    res.source = joints(donor);
                }
            }
        }
        return res;
    }
"""

_FACE = {"l_eye": "lEye", "r_eye": "rEye", "lowerjaw": "lowerJaw"}


def joint_formulas(measurement, master, available, *, exclude=()):
    """Use fitted minus evaluated, not fitted minus stock (proportions already contribute)."""
    before, fitted = measurement["before"], measurement["fitted"]
    donor = measurement.get("source", {})
    formulas, regions, face = [], set(), {}
    for bone, baseline in before.items():
        adjusted = fitted[bone]
        asset = adjusted["asset"]
        if asset not in available or baseline["asset"] != asset or not re.fullmatch(r"\w+", bone, re.ASCII):
            continue
        if bone in exclude:
            continue
        shift = [0.0, 0.0, 0.0]
        other = donor.get(_FACE.get(bone))
        if other:
            candidate = [a-b for a, b in zip(other["world"], adjusted["world"], strict=True)]
            # A translated/posed donor or unusually different proportions need manual review.
            if all(isfinite(x) for x in candidate) and dist(candidate, shift) <= 2.5:
                shift = candidate
                face[bone] = "source-matched"
            else:
                face[bone] = "native-fit-only: source alignment exceeds 25 mm"
        elif bone in _FACE:
            face[bone] = "native-fit-only: original actor unavailable"
        for field, url_part in (("Origin", "center_point"), ("End", "end_point")):
            for axis, old, new, correction in zip("xyz", baseline[field], adjusted[field], shift, strict=True):
                delta = new - old + correction
                if not isfinite(delta) or abs(delta) >= 25:
                    raise ValueError(f"Invalid joint displacement: {bone}/{field}/{axis}.")
                if abs(delta) <= .00001:
                    continue
                url = f"{bone}:{quote('/' + G9_GEOMETRY.as_posix())}#{asset}?{url_part}/{axis}"
                formulas.append({"output": url, "operations": [
                    {"op": "push", "url": f"Genesis9:#{master}?value"},
                    {"op": "push", "val": round(delta, 8)}, {"op": "mult"},
                ]})
                regions.add(bone)
    if not {"l_shin", "r_shin", "l_foot", "r_foot", *_FACE} <= (before.keys() & fitted.keys() & available):
        raise ValueError("The rig capture is missing required G9 body or face joints.")
    return formulas, regions, face


def install_joint_formulas(content, details, base_library, measurement):
    master = details["master_morph"]["target_id"]
    if not re.fullmatch(r"\w+", master, re.ASCII):
        raise ValueError("Invalid master control identifier.")
    morph = PurePosixPath(details["primary_morphs"][0]["file"])
    if morph.is_absolute() or ".." in morph.parts or "\\" in str(morph) or ":" in str(morph):
        raise ValueError("Invalid packaged morph location.")
    destination = content / morph.with_name(master + ".dsf")
    doc = read_dson(destination)
    control, = [row for row in doc["modifier_library"] if row["id"] == master]
    stock = read_dson(base_library / G9_GEOMETRY)
    # The verified body fit is already driven by the independent dials.
    exclude = stock_body_bones(stock) if "body_rig" in details else ()
    formulas, bones, face = joint_formulas(measurement, master, {n["id"] for n in stock["node_library"]},
                                          exclude=exclude)
    existing = {row["output"] for row in control["formulas"]}
    if any(row["output"] in existing for row in formulas):
        raise ValueError("This master already drives the fitted joint channels.")
    if formulas:
        control["formulas"].extend(formulas)
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as out:
                temporary = Path(out.name)
                json.dump(doc, out, indent=2)
            temporary.replace(destination)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return {"status": "linked" if formulas else "no adjustment needed", "joint_channels": len(formulas),
            "bones": len(bones), "face": face, "orientations_changed": False,
            "character_jcms_transferred": False}
