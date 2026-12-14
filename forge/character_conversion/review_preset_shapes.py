"""Developer CLI for inspecting source controls and preparing a local fit record."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
from shutil import copyfile

import numpy as np

from forge.analyzer.installed import load_installed_product
from forge.character_conversion.capture_preset_shapes import capture_preset_shapes
from forge.character_conversion.figure_profiles import FIGURE_PROFILES
from forge.character_conversion.preset_shape_export import SCHEMA, _shape_documents, _verify_fit, preset_state_key
from forge.character_conversion.preset_shape_plan import discover_shape_plan, file_digest
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.pbr_presets import read_dson


def describe_preset_shapes(installed, profile, g9_library, *, ignored_controls=None):
    target = g9_library / G9_GEOMETRY
    ignored = ignored_controls or {}
    roots = tuple(dict.fromkeys((*installed.roots, g9_library)))
    plan = discover_shape_plan(installed, profile, roots, ignored_controls=ignored)
    captures = {"foundation": {}, **{f"dial.{dial}": {dial: 1} for dial in plan.dials}}
    captures.update({preset_state_key(path): plan.source_values[path] for path, amounts in plan.presets.items() if amounts})
    return plan, {
        "profile": profile.key, "manifest_digest": installed.manifest_digest,
        "target_sha256": file_digest(target), "ignored_controls": ignored,
        "plan": asdict(plan), "capture_states": captures,
    }


def review_preset_shapes(manifest, profile, libraries, g9_library, *, ignored_controls=None):
    installed = load_installed_product(manifest, (*libraries, g9_library))
    plan, review = describe_preset_shapes(installed, profile, g9_library, ignored_controls=ignored_controls)
    return installed, plan, review


def save_reviewed_fit(root, installed, profile, plan, review, archive, validation, g9_library):
    target = g9_library / G9_GEOMETRY
    recipe = {"schema": SCHEMA, "inputs": plan.inputs, "target_sha256": review["target_sha256"],
              "ignored_controls": review["ignored_controls"], "fit_sha256": file_digest(archive),
              "validated_states": validation}
    _verify_fit(recipe, plan, target)
    geometry, = read_dson(target)["geometry_library"]
    with np.load(archive, allow_pickle=False) as fits:
        _shape_documents(installed, profile, "Review", geometry, plan, fits)
    folder = root / profile.key / "reviewed-presets" / installed.manifest_digest
    folder.mkdir(parents=True, exist_ok=False)
    copyfile(archive, folder / "fit.npz")
    path = folder / "fit.json"
    path.write_text(json.dumps(recipe, indent=2) + "\n", encoding="utf-8")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--profile", choices=FIGURE_PROFILES, required=True)
    parser.add_argument("--library", type=Path, action="append", default=[])
    parser.add_argument("--g9-library", type=Path, required=True)
    parser.add_argument("--excluded-controls", type=Path, help="JSON mapping source control IDs to review reasons")
    parser.add_argument("--reviewed-deltas", type=Path)
    parser.add_argument("--validation", type=Path)
    parser.add_argument("--calibration-root", type=Path)
    parser.add_argument("--capture", type=Path, help="New directory for DAZ shape and guide captures")
    parser.add_argument("--fit-scene", type=Path)
    parser.add_argument("--suit-label")
    parser.add_argument("--studio", type=Path)
    parser.add_argument("--report", type=Path, help="Write the result to a new file, including from the Windows build")
    args = parser.parse_args(argv)
    rel = (args.reviewed_deltas, args.validation, args.calibration_root)
    if any(rel) and not all(rel):
        parser.error("Register a fit with --reviewed-deltas, --validation, and --calibration-root together.")
    capture = (args.capture, args.fit_scene, args.suit_label)
    if any(capture) and (not all(capture) or any(rel)):
        parser.error("Capture requires --capture, --fit-scene, and --suit-label, without registration options.")
    ignored = json.loads(args.excluded_controls.read_bytes()) if args.excluded_controls else {}
    if not isinstance(ignored, dict) or any(not isinstance(why, str) or not why.strip() for why in ignored.values()):
        parser.error("Each excluded control requires a written review reason.")
    profile = FIGURE_PROFILES[args.profile]
    product, plan, review = review_preset_shapes(args.manifest, profile, args.library, args.g9_library,
                                                 ignored_controls=ignored)
    if all(rel):
        validation = json.loads(args.validation.read_bytes())
        if (validation["inputs"] != plan.inputs or validation["target_sha256"] != review["target_sha256"]
                or validation["fit_sha256"] != file_digest(args.reviewed_deltas)):
            parser.error("Validation refers to a different source, target, or fit archive.")
        result = str(save_reviewed_fit(args.calibration_root, product, profile, plan, review, args.reviewed_deltas,
                                       validation["states"], args.g9_library))
    elif all(capture):
        reply = capture_preset_shapes(product, profile, plan, args.g9_library, args.fit_scene, args.suit_label,
                                      args.capture, studio=args.studio)
        result = str(reply)
    else:
        result = json.dumps(review, indent=2)
    if args.report:
        with args.report.open("x", encoding="utf-8") as file:
            file.write(result + "\n")
    else:
        print(result)


if __name__ == "__main__":
    main()
