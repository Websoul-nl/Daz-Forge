"""DSON controllers for a character's independent head, body, and proportions."""

import math
import json
import re
from pathlib import PurePosixPath
from urllib.parse import quote

from forge.material_converter.pbr_presets import read_dson


_G9 = "/data/Daz 3D/Genesis 9/Base/Genesis9.dsf"
_STOCK = "/data/Daz 3D/Genesis 9/Base/Morphs/Daz 3D/Base Proportion"
STOCK_CONTROLS = {
    name: f"{_STOCK}/{name}.dsf"
    for name in ("body_bs_ProportionHeight", "body_bs_ProportionLegsLength")
}


def _dial_url(path, dial):
    if not re.fullmatch(r"[A-Za-z0-9_]+", dial):
        raise ValueError("Invalid modifier ID.")
    value = "/" + path.lstrip("/")
    if (not value.startswith("/data/") or ".." in PurePosixPath(value).parts
            or "\\" in value or "#" in value or "?" in value):
        raise ValueError("Expected a mapped DAZ modifier path.")
    return f"Genesis9:{quote(value)}#{dial}?value"


def _controller(path, dial, title, links, gender):
    formulas = []
    for output, amount in links:
        if not math.isfinite(amount):
            raise ValueError("Invalid shape-link strength.")
        if amount:
            formulas.append({"output": output, "operations": [
                {"op": "push", "url": f"Genesis9:#{dial}?value"},
                {"op": "push", "val": amount}, {"op": "mult"},
            ]})
    return {
        "file_version": "0.6.0.0",
        "asset_info": {"id": quote("/" + path.lstrip("/")), "type": "modifier"},
        "modifier_library": [{
            "id": dial, "name": dial, "parent": quote(_G9) + "#Genesis9",
            "channel": {"id": "value", "type": "float", "name": dial, "label": title,
                        "value": 0, "min": 0, "max": 1, "clamped": True,
                        "display_as_percent": True, "step_size": 0.01},
            "presentation": {"type": "Modifier/Shape"},
            "region": "Actor", "group": f"/People/{'Masculine' if gender == 'Male' else 'Feminine'}/Daz Forge",
            "formulas": formulas,
        }],
        "scene": {"modifiers": [{"id": dial + "-1", "url": "#" + dial}]},
    }


def shape_controls(title, head, body, proportions, *, hip_offset=0, include_proportions=True, gender="Female"):
    """Reference existing stock proportion dials rather than baking a scale into Body."""
    relative = PurePosixPath(head["file"]).parent
    head_id = head["target_id"]
    if not head_id.endswith("Head") or not proportions.keys() <= STOCK_CONTROLS.keys():
        raise ValueError("Expected verified G9 head and stock proportion dials.")
    token = head_id.removesuffix("Head")
    proportion_id = token + "Proportions"
    master_id = token + "Character"
    prop_path = (relative / (proportion_id + ".dsf")).as_posix()
    master_path = (relative / (master_id + ".dsf")).as_posix()
    links = [(_dial_url(STOCK_CONTROLS[key], key), amount) for key, amount in sorted(proportions.items())]
    if hip_offset:
        links.append((f"hip:{quote(_G9)}#hip?translation/y", hip_offset))
    children = [_dial_url(row["file"], row["target_id"]) for row in (head, body)]
    if include_proportions:
        children.append(_dial_url(prop_path, proportion_id))
    documents = {
        master_path: _controller(master_path, master_id, title, [(url, 1) for url in children], gender),
    }
    if include_proportions:
        documents[prop_path] = _controller(prop_path, proportion_id, title + " Proportions", links, gender)
    return master_id, documents


def read_proportions_profile(calibration, manifest_digest, libraries):
    """Resolve and verify the product's local profile against stock G9 controls."""
    relative = PurePosixPath("proportions", manifest_digest + ".json")
    profile = next((root / relative for root in (calibration, calibration.parent)
                    if (root / relative).is_file()), None)
    if profile is None:
        return None
    plan = read_dson(profile)
    if plan.get("verified_fidelity") is not True:
        return None
    values = plan["stock_controls"]
    if not isinstance(values, dict) or not values or values.keys() - STOCK_CONTROLS.keys():
        raise ValueError("The proportions profile contains unsupported stock controls.")
    for dial, amount in values.items():
        relative = STOCK_CONTROLS[dial].lstrip("/")
        dsf = next((root / relative for root in libraries if (root / relative).is_file()), None)
        if dsf is None:
            raise ValueError(f"Missing stock G9 proportion dial: {dial}")
        channel = next(row["channel"] for row in read_dson(dsf)["modifier_library"] if row["id"] == dial)
        if not channel["min"] <= amount <= channel["max"]:
            raise ValueError(f"Proportion strength is out of range: {dial}")
    return plan


def master_info(master, values):
    return {"target_id": master, "proportions_id": master.removesuffix("Character") + "Proportions",
            "stock_controls": list(values)}


def integrate_shape_controls(content, details, installed, libraries, calibration, title):
    """Add controls to the separate-morph route when a verified profile exists."""
    by_role = {row["region"]: row for row in details.get("primary_morphs", ())}
    if "master_morph" in details or by_role.keys() != {"Head", "Body"}:
        return
    try:
        plan = read_proportions_profile(calibration, installed.manifest_digest, libraries)
        if plan is None:
            return
        values = plan["stock_controls"]
        master, documents = shape_controls(title, by_role["Head"], by_role["Body"], values,
                                           hip_offset=plan.get("hip_offset", 0))
        for relative, document in documents.items():
            with (content / relative).open("x", encoding="utf-8") as file:
                json.dump(document, file, indent=2)
        details["master_morph"] = master_info(master, values)
    except (OSError, ValueError, TypeError, KeyError, StopIteration) as exc:
        details["review"].append({"route": "Shape", "target": "Character master",
                                  "reason": f"Not exported: {exc}"})
