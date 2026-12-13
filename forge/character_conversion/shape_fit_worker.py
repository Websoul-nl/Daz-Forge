"""File-based background Blender job for Forge's calibrated whole shape fit."""

from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np

if __package__ in (None, ""):  # Blender runs this file directly.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from forge.character_conversion.extremity_fit import repair_extremities
from forge.character_conversion.figure_profiles import FIGURE_PROFILES, WHOLE_FIT_SCHEMA
from forge.character_conversion.regional_fitting import KneeGuide, _intersections
from forge.character_conversion.rigging import export_rigging_script
from forge.character_conversion.shape_fitting import ShapeLookup, fit_female_shape
from forge.character_conversion.shape_transfer import (
    BaseMesh,
    EdgeAnchors,
    write_morph_obj,
)
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.pbr_presets import read_dson


WORKER_SCHEMA = WHOLE_FIT_SCHEMA
_LEGACY_SCHEMA = "daz-forge-g81f-shape-fit/1"


def _stock_library(path: Path, expected: Path) -> Path:
    relative = expected.parts
    if tuple(part.casefold() for part in path.parts[-len(relative) :]) != tuple(
        part.casefold() for part in relative
    ):
        raise ValueError(
            f"Select the stock figure asset from a mapped DAZ library: {expected.as_posix()}"
        )
    return path.parents[len(relative) - 1]


def _reference(path, stock_path, *, source):
    captured = read_dson(path)
    tagged_faces = np.asarray(captured["faces"])
    if (
        tagged_faces.ndim != 2
        or tagged_faces.shape[1] != 5
        or tagged_faces.dtype.kind not in "iu"
    ):
        raise ValueError(
            "Reference faces must include an ordered vertex list and material index."
        )
    materials = captured["materials"]
    if np.any(tagged_faces[:, 4] < 0) or np.any(tagged_faces[:, 4] >= len(materials)):
        raise ValueError("Reference mesh has invalid material indices.")
    faces = tagged_faces[:, :4]
    (stock,) = read_dson(stock_path)["geometry_library"]
    stock_faces = [row[2:] for row in stock["polylist"]["values"]]
    stock_faces = np.array(
        [face + ([-1] if len(face) == 3 else []) for face in stock_faces]
    )
    if not np.array_equal(faces, stock_faces):
        raise ValueError("Reference faces do not match the installed stock figure.")
    base = BaseMesh(captured["base"], faces)
    if not np.allclose(
        base.vertices, stock["vertices"]["values"], atol=0.00005, rtol=0
    ):
        raise ValueError(
            "Reference positions do not match the installed neutral figure in DAZ centimeters."
        )
    if source:
        current_faces = np.asarray(captured["currentFaces"])
        if (
            current_faces.ndim != 2
            or current_faces.shape[1] not in {4, 5}
            or not np.array_equal(faces, current_faces[:, :4])
            or not np.allclose(captured["current"], base.vertices, atol=0.00005, rtol=0)
        ):
            raise ValueError(
                "The source calibration must be captured in its neutral base shape."
            )
    legs = faces[tagged_faces[:, 4] == materials.index("Legs")]
    torso = "Body" if "Body" in materials else "Torso"
    body = faces[np.isin(tagged_faces[:, 4], [materials.index(k) for k in (torso, "Legs")])]
    if not len(legs):
        raise ValueError("Could not identify the stock leg surface.")
    return base, legs, body, BaseMesh(captured["current"], faces) if source else base


def _lookup(data, base):
    return ShapeLookup(
        BaseMesh(data["target"], base.faces),
        data["donors"],
        data["weights"],
        data["stable"],
    )


def _metrics(result):
    return {
        key: getattr(result, key)
        for key in (
            "mapped_vertices",
            "extended_vertices",
            "edge_ratio",
            "suspect_edges",
            "suspect_triangles",
        )
    }


def run_job(request: Path) -> Path:
    job = read_dson(request)
    profile = FIGURE_PROFILES.get(job.get("profile"))
    legacy = job.get("schema") == _LEGACY_SCHEMA and job.get("profile") == "g81f"
    if profile is None or (job.get("schema") != WORKER_SCHEMA and not legacy):
        raise ValueError("Expected a calibrated Genesis 8 or 8.1 shape fitting job.")

    def path(key):
        return (request.parent / job[key]).resolve()

    source_asset, target_asset = path("source_asset"), path("target_asset")
    output = path("output")
    for stock, expected in (
        (source_asset, profile.geometry),
        (target_asset, G9_GEOMETRY),
    ):
        if output.is_relative_to(_stock_library(stock, expected)):
            raise ValueError(
                "Choose a new output folder outside the installed DAZ libraries."
            )
    if output.exists():
        raise FileExistsError(output)
    if not output.parent.is_dir():
        raise ValueError(
            "Choose an existing parent folder for the shape fitting output."
        )

    source_base, legs, source_body, rest = _reference(
        path("source_reference"), source_asset, source=True
    )
    target_base, _, target_body, _ = _reference(
        path("target_reference"), target_asset, source=False
    )
    knee = KneeGuide(source_asset, source_base.vertices, legs, source_body)
    capture = read_dson(path("source_capture"))
    picked = capture[job["source_node"]] if "source_node" in job else capture
    evaluated_source = BaseMesh(picked["vertices"], picked["faces"])
    evaluated_guide = None
    if "guide_node" in job:
        guide = read_dson(path("guide_capture")) if "guide_capture" in job else capture
        guide = guide[job["guide_node"]]
        evaluated_guide = BaseMesh(guide["vertices"], guide["faces"])
    with (
        np.load(path("original_lookup"), allow_pickle=False) as a,
        np.load(path("anchored_lookup"), allow_pickle=False) as b,
    ):
        original, anchored = _lookup(a, target_base), _lookup(b, target_base)
        regions = b["anchor_region"] >= 0
        eyes = EdgeAnchors(b["eye_vertices"], b["eye_donors"], b["eye_weights"])
    fit = fit_female_shape(
        rest,
        evaluated_source,
        target_base,
        original,
        anchored,
        regions,
        source_body,
        target_body,
        knee,
        eyelids=eyes,
        shaped_guide=evaluated_guide,
        stabilize=job.get("stabilize") is True,
    )
    emit = fit.export is not None and not fit.export.needs_review
    report = {
        "schema": "daz-forge-g81f-shape-review/1" if legacy else "daz-forge-shape-review/1",
        "profile": profile.key,
        "status": "preview" if emit else "manual review",
        "stages": fit.stages,
        "initial_vs_neutral_fit": _metrics(fit.initial),
        "regional_fit_vs_neutral_fit": _metrics(fit.trial),
        "unverified": [
            "DAZ morph import",
            "posed quality",
            "character-specific corrective morphs",
        ],
    }
    with TemporaryDirectory(prefix=".forge-shape-", dir=output.parent) as temp:
        stage = Path(temp) / "preview"
        stage.mkdir()
        if emit:
            report["export_vs_evaluated_guide"] = _metrics(fit.export)
            export = fit.export
            if job.get("stabilize") is True:
                # The fit suit can itself have pinched digits, so use stock for this local check.
                points, report["extremities_vs_stock"] = repair_extremities(
                    target_base.vertices, export.mesh.vertices, export.mesh.faces, contacts=_intersections,
                )
                export = replace(export, mesh=BaseMesh(points, export.mesh.faces))
            write_morph_obj(stage / "G9 Shape.obj", export)
            if "morph_name" in job:
                export_rigging_script(stage / "Fit G9 Rig.dsa", job["morph_name"])
        (stage / "Fit Review.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
        stage.rename(output)
    return output / "Fit Review.json"


if __name__ == "__main__":
    args = sys.argv[sys.argv.index("--") + 1 :] if "--" in sys.argv else sys.argv[1:]
    if len(args) != 1:
        raise SystemExit("Pass one Forge shape fitting request JSON after --.")
    print(run_job(Path(args[0]).resolve()), flush=True)
