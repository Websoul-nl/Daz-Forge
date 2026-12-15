"""Compile reviewed Genesis 9 body-joint fits driven by shared shaping dials."""

from math import isfinite
import re
from urllib.parse import quote, unquote

from forge.character_conversion.shape_controls import _controller, _dial_url
from forge.library_setup import G9_GEOMETRY


SCHEMA = "daz-forge-reviewed-body-rig/1"
REQUIRED_BONES = frozenset({"hip", "head", "l_hand", "r_hand", "l_shin", "r_shin", "l_foot", "r_foot"})


def stock_body_bones(stock):
    """Include the head pivot but never overwrite face, eye, or jaw pivots."""
    nodes = {row["id"]: row for row in stock["node_library"]}
    result = {}
    for asset, node in nodes.items():
        name = node.get("name", "")
        if node["type"] != "bone" or not re.fullmatch(r"[a-zA-Z0-9_]+", name):
            continue
        parent = unquote(node.get("parent", "")).rpartition("#")[2]
        seen = {asset}
        while parent and parent not in seen and parent in nodes:
            if nodes[parent].get("name") == "head":
                break
            if nodes[parent].get("type") == "figure":
                result[name] = asset
                break
            seen.add(parent)
            parent = unquote(nodes[parent].get("parent", "")).rpartition("#")[2]
    if not REQUIRED_BONES <= result.keys():
        raise ValueError("The Genesis 9 body joint hierarchy is incomplete.")
    return result


def verify_body_rig(fit, presets):
    if fit["schema"] != SCHEMA:
        raise ValueError("The body rig needs a reviewed native fit.")
    for key in ("neutral_error_mm", "jaw_error_mm", "shared_full_error_mm", "rest_mesh_error_mm"):
        error = fit["metrics"][key]
        if type(error) not in (int, float) or not 0 <= error <= .01:
            raise ValueError(f"The body rig changed a protected state: {key}.")
    for preset in (*presets, "shared_full"):
        pose = fit["metrics"]["poses"][preset]
        for key in ("joint_error_mm", "posed_mesh_error_mm"):
            error = pose[key]
            if type(error) not in (int, float) or not 0 <= error <= .25:
                raise ValueError(f"Native body rig verification failed for {preset}: {key}.")


def body_rig_document(fit, stock, morphs, title, gender, presets):
    """Use additive center/end links and leave weight maps and orientation alone."""
    verify_body_rig(fit, presets)
    drivers = fit["drivers"]
    if not isinstance(drivers, dict) or not drivers or drivers.keys() - morphs.keys():
        raise ValueError("Body rig links must reference evaluated shared dials.")
    namespace = next(iter(morphs.values()))[0][:-20]
    links = [((morphs[key],), joints) for key, joints in sorted(drivers.items())]
    path, doc, touched = compile_body_rig(stock, namespace + "BodyRig", title, gender, links)
    if not REQUIRED_BONES <= touched:
        raise ValueError("The reviewed fit is missing major body joint adjustments.")
    return path, doc, len(touched)


def compile_body_rig(stock, identifier, title, gender, links):
    allowed = stock_body_bones(stock)
    path = (G9_GEOMETRY.parent / "Morphs" / "Daz Forge" / title / (identifier + ".dsf")).as_posix()
    doc = _controller(path, identifier, title + " Body Rig", [], gender)
    control, = doc["modifier_library"]
    control.update(group="/Hidden/Daz Forge")
    control["channel"].update(visible=False, auto_follow=False)
    gates = {}

    def driver_for(dials):
        if len(dials) == 1:
            dial, relative = dials[0]
            return _dial_url(relative, dial)
        if dials not in gates:
            # DAZ evaluates a staged multiplier as a live property dependency.
            left = driver_for(dials[:-1])
            right = driver_for(dials[-1:])
            gate = f"{identifier}Mix{len(gates)}"
            blend = _controller(path, gate, title + " Body Rig Blend", [], gender)
            node, = blend["modifier_library"]
            node.update(group="/Hidden/Daz Forge")
            node["channel"].update(visible=False, auto_follow=False)
            output = f"Genesis9:#{gate}?value"
            node["formulas"] = [
                {"output": output, "operations": [{"op": "push", "url": left}]},
                {"output": output, "stage": "mult", "operations": [{"op": "push", "url": right}]},
            ]
            doc["modifier_library"].append(node)
            doc["scene"]["modifiers"].extend(blend["scene"]["modifiers"])
            gates[dials] = _dial_url(path, gate)
        return gates[dials]

    touched = set()
    for dials, joints in links:
        if not isinstance(joints, dict) or joints.keys() - allowed.keys():
            raise ValueError("The body rig must not target facial or unknown joints.")
        if not dials:
            raise ValueError("A body rig adjustment needs at least one shaping dial.")
        for name, pair in sorted(joints.items()):
            if len(pair) != 2 or any(len(row) != 3 for row in pair):
                raise ValueError(f"{name} needs a three-axis center and endpoint.")
            for field, coords in zip(("center_point", "end_point"), pair, strict=True):
                for axis, delta in zip("xyz", coords, strict=True):
                    if type(delta) not in (int, float) or not isfinite(delta) or abs(delta) >= 25:
                        raise ValueError(f"Invalid joint displacement: {name}/{field}/{axis}.")
                    if abs(delta) <= .00001:
                        continue
                    asset = quote(allowed[name], safe="")
                    url = f"{name}:{quote('/' + G9_GEOMETRY.as_posix())}#{asset}?{field}/{axis}"
                    control["formulas"].append({
                        "output": url,
                        "operations": [{"op": "push", "url": driver_for(dials)},
                                       {"op": "push", "val": round(delta, 8)}, {"op": "mult"}],
                    })
                    touched.add(name)
    return path, doc, touched
