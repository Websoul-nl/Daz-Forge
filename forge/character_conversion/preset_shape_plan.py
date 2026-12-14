"""Discover static shaping presets by ownership and dial links, not by naming."""

from dataclasses import dataclass
from hashlib import file_digest as _digest
import math
import re
from urllib.parse import unquote

import numpy as np

from forge.character_conversion.figure_profiles import FIGURE_PROFILES
from forge.character_conversion.morph_bank import _delta_rows, _owner_matches, stock_mesh
from forge.material_converter.pbr_presets import read_dson


_SELECTION = re.compile(r"name://@selection#([^#:?/]+):\?value/value")
_ERC_VALUE = re.compile(r"([^:#?]+):(/data/[^#?]+)?#([^#:?/]+)\?value", re.I)


@dataclass(frozen=True)
class ShapePlan:
    dials: dict
    presets: dict
    source_values: dict
    rejected: dict
    inputs: dict
    source_ids: dict
    figure_names: tuple[str, ...]


def file_digest(path):
    with path.open("rb") as stream:
        return _digest(stream, "sha256").hexdigest()


def _stock_owners(profile, roots):
    def mapped(candidate):
        path = next((root / candidate.geometry for root in roots if (root / candidate.geometry).is_file()), None)
        return stock_mesh(path, candidate.geometry) if path else None

    source = mapped(profile)
    if source is None or len(source.mesh.vertices) != profile.vertex_count:
        raise ValueError(f"Stock {profile.generation} {profile.gender} geometry is not mapped.")
    compatible = [source]
    for candidate in FIGURE_PROFILES.values():
        if candidate.key != profile.key and candidate.gender == profile.gender:
            other = mapped(candidate)
            if (other is not None and np.array_equal(other.mesh.vertices, source.mesh.vertices)
                    and np.array_equal(other.mesh.faces, source.mesh.faces)):
                compatible.append(other)
    return compatible


def _weights(animations):
    values = {}
    for item in animations:
        match = _SELECTION.fullmatch(unquote(item["url"]))
        keys = item["keys"]
        if (not match or len(keys) != 1 or len(keys[0]) != 2 or keys[0][0] != 0
                or type(keys[0][1]) not in (int, float) or not math.isfinite(keys[0][1])):
            raise ValueError("Not a static selected-figure shaping preset.")
        identifier = match[1].casefold()
        if identifier in values:
            raise ValueError("The preset assigns the same control more than once.")
        values[identifier] = keys[0][1]
    return values


def _formula_link(formula, key, path, figures):
    url = unquote(formula["output"])
    if not url.casefold().endswith("?value"):
        return None  # Rig transforms do not belong on the new skeleton.
    out = _ERC_VALUE.fullmatch(url)
    ops = formula["operations"]
    if formula.get("stage", "sum") != "sum" or len(ops) not in (1, 3) or not out:
        raise ValueError("Unsupported ERC in a driven shape control.")
    if out[1].casefold() not in figures or out[3].casefold() == key:
        raise ValueError("A driven corrective or a different figure owns this control.")
    factors = [1] if len(ops) == 1 else []
    pushes = ops if len(ops) == 1 else ops[:2]
    if len(ops) == 3 and ops[2].get("op") != "mult":
        raise ValueError("Unsupported non-linear shape control.")
    links = 0
    for operation in pushes:
        if operation["op"] != "push":
            raise ValueError("Unsupported operation in a shape control.")
        if "url" in operation:
            src = _ERC_VALUE.fullmatch(unquote(operation["url"]))
            if (not src or src[1].casefold() not in figures or src[3].casefold() != key
                    or (src[2] and src[2].lstrip("/").casefold() != path.casefold())):
                raise ValueError("A shape control depends on another driver.")
            links += 1
        else:
            factors.append(operation["val"])
    if links != 1 or len(factors) != 1 or type(factors[0]) not in (int, float) or not math.isfinite(factors[0]):
        raise ValueError("Invalid ERC multiplier.")
    return out[3].casefold(), out[2], factors[0]


def discover_shape_plan(installed, profile, libraries, *, ignored_controls=()):
    """Only permit matching stock owners and static, linear product-owned controls."""
    owners = _stock_owners(profile, libraries)
    figures = {mesh.asset.stem.casefold() for mesh in owners}
    buckets = {mesh.asset.parent.as_posix().casefold() + "/morphs/" for mesh in owners}
    controls, presets, source_values, rejected, preset_inputs, dials = {}, {}, {}, {}, {}, {}
    for entry in installed.declarations:
        if not entry.file:
            continue
        path = entry.path
        lower = path.casefold()
        if not lower.endswith(".dsf") or not any(lower.startswith(bucket) for bucket in buckets):
            continue
        for modifier in read_dson(entry.file).get("modifier_library", ()):
            if not any(_owner_matches(modifier.get("parent"), owner) for owner in owners):
                continue
            identifier = modifier["id"].casefold()
            controls.setdefault(identifier, []).append((entry, modifier))

    def expand(key, stack, expected_path=None):
        if key in stack:
            raise ValueError("Circular shape control links.")
        matches = controls.get(key, ())
        if len(matches) != 1:
            raise ValueError(f"Control {key} is missing, external, or ambiguous.")
        entry, modifier = matches[0]
        if expected_path and expected_path.lstrip("/").casefold() != entry.path.casefold():
            raise ValueError(f"Control {key} is linked on another asset.")
        channel = modifier.get("channel", {})
        if channel.get("value", 0) != 0:
            raise ValueError(f"Control {key} does not have a neutral default.")
        used = {entry.path: entry.file}
        labels, amounts = {}, {}
        if "morph" in modifier and _delta_rows(modifier["morph"], profile.vertex_count) is not None:
            amounts[key] = 1
            labels[key] = channel.get("label") or modifier.get("name") or modifier["id"]
        for formula in modifier.get("formulas", ()):
            link = _formula_link(formula, key, entry.path, figures)
            if link is None:
                continue
            target, path, scale = link
            if scale:
                weights, names, dependencies = expand(target, (*stack, key), path)
                labels.update(names)
                used.update(dependencies)
                for dial, amount in weights.items():
                    amounts[dial] = amounts.get(dial, 0) + amount * scale
        if not amounts:
            raise ValueError(f"Control {key} has no supported vertex deltas.")
        return amounts, labels, used

    ignored = {key.casefold() for key in ignored_controls} - controls.keys()
    for entry in installed.declarations:
        if not entry.file or not entry.path.casefold().endswith(".duf"):
            continue
        try:
            doc = read_dson(entry.file)
        except (OSError, ValueError):
            continue  # An unreadable DUF cannot be identified as a shaping preset.
        kind = doc.get("asset_info", {}).get("type")
        hint = entry.hint.content_type.casefold() if entry.hint else ""
        if kind not in {"preset_shape", "preset_shaping"} and not (
            kind == "preset_properties" and hint == "preset/morph"
        ):
            continue
        try:
            values = _weights(doc["scene"]["animations"])
            if not values.keys() & controls.keys():
                raise ValueError("No controls belong to the stock figure in this product.")
            used = {entry.path: entry.file}
            amounts, labels = {}, {}
            for key, value in values.items():
                if key in ignored or not value:
                    continue
                weights, names, dependencies = expand(key, ())
                labels.update(names)
                used.update(dependencies)
                for dial, amount in weights.items():
                    amounts[dial] = amounts.get(dial, 0) + amount * value
            if any(not 0 <= amount <= 1 for amount in amounts.values()):
                raise ValueError("A driven dial goes outside the supported 0-100% range.")
            if not any(amounts.values()) and any(values.values()):
                raise ValueError("The preset has no active figure-base shape after exclusions.")
            presets[entry.path] = {dial: amount for dial, amount in sorted(amounts.items()) if amount}
            source_values[entry.path] = values
            dials.update({dial: labels[dial] for dial in presets[entry.path]})
            preset_inputs[entry.path] = used
        except (ValueError, KeyError, TypeError, IndexError, RecursionError) as exc:
            rejected[entry.path] = str(exc)
    active_controls = set(dials) | {
        key for path, amounts in presets.items() if amounts
        for key, value in source_values[path].items() if value and key in controls
    }
    for path in tuple(presets):
        if not presets[path] and not active_controls <= source_values[path].keys():
            rejected[path] = "A partial reset cannot safely clear reviewed combinations. Use Reset Shapes."
            del presets[path], source_values[path], preset_inputs[path]
    inputs = {path: file for used in preset_inputs.values() for path, file in used.items()}
    inputs = {path: file_digest(file) for path, file in sorted(inputs.items())}
    for owner in owners:
        inputs[owner.asset.as_posix()] = file_digest(next(root / owner.asset for root in libraries
                                                          if (root / owner.asset).is_file()))
    used_ids = set(dials) | {key for values in source_values.values() for key in values}
    source_ids = {key: controls[key][0][1]["id"] for key in sorted(used_ids) if len(controls.get(key, ())) == 1}
    return ShapePlan(dials, presets, source_values, rejected, inputs, source_ids,
                     tuple(owner.asset.stem for owner in owners))
