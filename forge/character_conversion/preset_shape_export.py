"""Compile reviewed shape fits into native Genesis 9 dials and presets."""

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import quote
from zipfile import BadZipFile

import numpy as np

from forge.character_conversion.figure_profiles import figure_profile
from forge.character_conversion.preset_shape_plan import discover_shape_plan, file_digest
from forge.character_conversion.product_morphs import _morph_asset
from forge.character_conversion.shape_controls import _controller, _dial_url
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.naming import g9_product_name
from forge.material_converter.pbr_presets import read_dson
from forge.material_converter.preset_icons import write_preset_icons


SCHEMA = "daz-forge-reviewed-preset-shapes/1"


def reviewed_recipe(root, profile, installed):
    if not root or not profile or not installed:
        return None
    key = installed.manifest_digest
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        return None
    keys = (profile.key, profile.shared_calibration)
    paths = (root,) if root.name in keys else (root / candidate for candidate in dict.fromkeys(keys))
    for path in paths:
        recipe = path / "reviewed-presets" / key / "fit.json"
        if recipe.is_file():
            return recipe
    return None


def _key(value):
    return sha256(value.casefold().encode()).hexdigest()[:20]


def preset_state_key(path):
    return "preset." + _key(path)


def _component(value):
    safe = re.sub(r'[<>:"/\\|?*#%\x00-\x1f]', " ", value).strip(" .")
    if not safe:
        raise ValueError("A shape preset has no usable display name.")
    if re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", safe, re.I):
        safe = "Shape " + safe
    return safe


def _verify_fit(recipe, plan, target):
    if recipe["schema"] != SCHEMA or recipe["inputs"] != plan.inputs:
        raise ValueError("The source figure, presets, or their linked dials changed since fit review.")
    if recipe["target_sha256"] != file_digest(target):
        raise ValueError("The mapped Genesis 9 base changed since fit review.")
    if not plan.dials or not plan.presets:
        raise ValueError("No supported shaping presets were found on this figure.")
    validations = recipe["validated_states"]
    states = {"reset", *(f"dial.{dial}" for dial in plan.dials),
              *(preset_state_key(path) for path, amounts in plan.presets.items() if amounts)}
    if not states <= validations.keys():
        raise ValueError("The fit is missing validation for one or more discovered shapes.")
    for state in states:
        review = validations[state]
        error = review["native_error_mm"]
        if (type(error) not in (int, float) or not 0 <= error <= .001
                or any(review[key] != 0 for key in ("new_contacts", "bad_edges", "bad_triangles"))):
            raise ValueError(f"Shape validation failed for {state}.")


def _shape_documents(installed, profile, title, geometry, plan, fits):
    count = geometry["vertices"]["count"]
    parent = quote("/" + G9_GEOMETRY.as_posix()) + "#" + quote(geometry["id"], safe="")
    ns = "DazForgeShape" + _key(f"{installed.metadata.product_token}/{title}")
    morph_root = G9_GEOMETRY.parent / "Morphs" / "Daz Forge" / title
    preset_root = PurePosixPath("People/Genesis 9/Characters/Daz Forge") / title / "Shapes"
    documents, rows, morphs, presets = {}, {}, {}, {}

    def array(key):
        motion = fits[key]
        if motion.shape != (count, 3) or motion.dtype.kind != "f" or not np.isfinite(motion).all():
            raise ValueError(f"Invalid Genesis 9 deltas for {key}.")
        return motion.astype(np.float64, copy=False)

    def node(key):
        identifier = ns + _key(key)
        return identifier, (morph_root / (identifier + ".dsf")).as_posix()

    def morph(key, label, motion, visible):
        if not np.any(np.abs(motion) >= 1e-6):
            return False
        identifier, path = node(key)
        asset = _morph_asset(path, parent, identifier, title, "Actor", motion, gender=profile.gender)
        modifier = asset["modifier_library"][0]
        modifier["channel"].update(visible=visible, label=label)
        if not visible:
            modifier["group"] = "/Hidden/Daz Forge"
        documents[path] = asset
        morphs[key] = (identifier, path)
        return True

    def add_preset(key, label, weights, target, original=None):
        path = (preset_root / (_component(label) + ".duf")).as_posix()
        if path.casefold() in rows:
            path = (preset_root / f"{_component(label)} ({_key(key)[:6]}).duf").as_posix()
        rows[path.casefold()] = {"file": path, "label": label, "source": original, "region": "Body",
                                 "kind": "apply" if weights else "reset", "weights": weights}
        presets[path] = target

    foundation = array("foundation")
    foundation_exists = morph("foundation", "Foundation", foundation, False)
    components = {dial: array("dial." + dial) for dial in plan.dials}
    for dial, motion in components.items():
        if not morph("dial." + dial, plan.dials[dial], motion, True):
            raise ValueError(f"The reviewed shape for {dial} has no usable deltas.")
    masters = []
    for origin, amounts in plan.presets.items():
        label = g9_product_name(PurePosixPath(origin).stem)
        if not amounts:
            add_preset(origin, label, {}, {}, origin)
            continue
        key = preset_state_key(origin)
        identifier, path = node(key)
        keys = {"dial." + dial: value for dial, value in amounts.items()}
        expected = foundation.copy()
        for dial, value in amounts.items():
            expected += components[dial] * value
        target = array(key)
        if not np.any(np.abs(target) >= 1e-6):
            raise ValueError(f"The reviewed combination for {label} has no usable deltas.")
        if foundation_exists:
            keys["foundation"] = 1
        if morph("balance." + key, label, target - expected, False):
            keys["balance." + key] = 1
        links = [(_dial_url(morphs[part][1], morphs[part][0]), value) for part, value in keys.items()]
        documents[path] = _controller(path, identifier, label, links, profile.gender)
        masters.append(identifier)
        add_preset(origin, label, amounts, {identifier: 1}, origin)

    if not any(row["kind"] == "reset" for row in rows.values()):
        add_preset("reset", "Reset Shapes", {}, {})
    reset_ids = [*masters, *(identifier for identifier, _ in morphs.values())]
    for path, weights in presets.items():
        documents[path] = {
            "file_version": "0.6.0.0",
            "asset_info": {"id": quote("/" + path), "type": "preset_shape"},
            "scene": {"animations": [
                {"url": f"name://@selection#{identifier}:?value/value", "keys": [[0, weights.get(identifier, 0)]]}
                for identifier in reset_ids
            ]},
        }
    return documents, {row["file"]: row for row in rows.values()}


def integrate_preset_shapes(content, details, installed, g9_library, root, source, name, progress):
    """Publish known reviewed fits; keep material exports intact when shapes need review."""
    profile = figure_profile(source)
    recipe_path = reviewed_recipe(root, profile, installed)
    if recipe_path is None:
        return False
    written = []
    try:
        progress("Checking reviewed Genesis 9 shaping presets")
        recipe = json.loads(recipe_path.read_bytes())
        ignored = recipe.get("ignored_controls", {})
        if not isinstance(ignored, dict) or any(not isinstance(why, str) or not why.strip() for why in ignored.values()):
            raise ValueError("Each excluded source control needs a review reason.")
        roots = tuple(dict.fromkeys((*installed.roots, g9_library)))
        plan = discover_shape_plan(installed, profile, roots, ignored_controls=ignored)
        details["review"].extend({"route": "Shape", "target": path, "reason": f"Not exported: {why}"}
                                 for path, why in plan.rejected.items())
        details["source_shape_exclusions"] = ignored
        target = g9_library / G9_GEOMETRY
        _verify_fit(recipe, plan, target)
        archive = recipe_path.with_name("fit.npz")
        if recipe["fit_sha256"] != file_digest(archive):
            raise ValueError("The shape deltas changed since fit review.")
        geometry, = read_dson(target)["geometry_library"]
        with np.load(archive, allow_pickle=False) as fits:
            documents, rows = _shape_documents(installed, profile, _component(g9_product_name(name)), geometry, plan, fits)
        for path, document in documents.items():
            destination = content / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("x", encoding="utf-8") as file:
                written.append(destination)
                json.dump(document, file, indent=2)
        originals = {row.path: row.file for row in installed.declarations}
        for path, row in rows.items():
            destination = content / path
            icons = destination.with_suffix(".png"), destination.with_suffix(".tip.png")
            try:
                written.extend(write_preset_icons(
                    destination, row["label"], "Shaping", accent="#a9d8d1",
                    source_preset=originals.get(row["source"]),
                    symbol="RESET" if row["kind"] == "reset" else row["region"].upper(),
                ))
            except (OSError, ValueError) as exc:
                for icon in icons:
                    icon.unlink(missing_ok=True)
                details["review"].append({"route": "Shape", "target": path,
                                          "reason": f"Thumbnail unavailable: {exc}"})
        details["shape_presets"] = rows
        details["shape_dials"] = plan.dials
        details["review"].append({"route": "Shape", "target": "Genesis 9 rigging",
                                  "reason": "Review joints, expression correctives, and followers in DAZ Studio."})
    except (OSError, ValueError, KeyError, TypeError, BadZipFile) as exc:
        for path in written:
            path.unlink(missing_ok=True)
        details["review"].append({"route": "Shape", "target": "Reviewed shaping presets",
                                  "reason": f"Not exported: {exc}"})
    return True
