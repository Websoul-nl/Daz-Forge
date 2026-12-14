"""Fit and package the primary dials using a local stock calibration."""

from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote

import numpy as np

from forge.character_conversion.daz_environment import launch_external
from forge.character_conversion.figure_profiles import WHOLE_FIT_SCHEMA, figure_profile
from forge.character_conversion.morph_bank import stock_mesh
from forge.character_conversion.morph_bank_worker import WORKER_SCHEMA as MORPH_BANK_SCHEMA
from forge.character_conversion.prepare import find_blender
from forge.character_conversion.proportion_capture import capture_proportions
from forge.character_conversion.proportion_deltas import anatomical_head_vertices, anatomical_split, unapply_proportions
from forge.character_conversion.shape_controls import master_info, read_proportions_profile, shape_controls
from forge.character_conversion.whole_fit_capture import capture_whole_fit
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.naming import g9_character_name
from forge.material_converter.pbr_presets import read_dson


CALIBRATION_FILES = {
    "source_reference": "source.json",
    "target_reference": "guide.json",
    "anchored_lookup": "private_correspondence_anchored.npz",
}
WHOLE_FIT_FILES = ("whole-fit.json", "private_correspondence.npz")


def local_shape_calibration(registry):
    if registry is not None:
        path = registry.parent / "shape-calibration"
        if path.is_dir():
            return path
    return None


def calibration_for_source(source, root):
    profile = figure_profile(source)
    if profile is None or root is None:
        return None
    # A same-sex fallback is allowed only after the worker verifies stock
    # vertex order and neutral positions against the calibration.
    keys = (profile.key, profile.shared_calibration)
    candidates = (root,) if root.name in keys else tuple(root / key for key in dict.fromkeys(keys))
    for path in candidates:
        if not all((path / name).is_file() for name in CALIBRATION_FILES.values()):
            continue
        if all((path / name).is_file() for name in WHOLE_FIT_FILES):
            return path
        if profile.key == "g81f" and not (path / "whole-fit.json").exists():
            return path
    return None


def supports_primary_dials(installed, source, calibration):
    return installed is not None and calibration_for_source(source, calibration) is not None


def _morph_asset(relative, parent, dial, title, region, motion, *, gender="Female"):
    active = np.flatnonzero(np.any(np.abs(motion) >= 1e-6, axis=1))
    if not len(active) or not np.isfinite(motion).all():
        raise ValueError(f"{region}: no usable target morph deltas.")
    rows = [[int(index), *(round(float(value), 8) for value in motion[index])] for index in active]
    return {
        "file_version": "0.6.0.0",
        "asset_info": {"id": quote("/" + relative), "type": "modifier"},
        "modifier_library": [{
            "id": dial, "name": dial, "parent": parent,
            "presentation": {"type": "Modifier/Shape"},
            "channel": {"id": "value", "type": "float", "name": "Value",
                        "label": f"{title} {region}", "auto_follow": True,
                        "value": 0, "min": 0, "max": 1, "clamped": True,
                        "display_as_percent": True, "step_size": 0.01},
            "region": region, "group": f"/People/{'Masculine' if gender == 'Male' else 'Feminine'}/Daz Forge",
            "morph": {"vertex_count": len(motion), "deltas": {"count": len(rows), "values": rows}},
        }],
        "scene": {"modifiers": [{"id": dial + "-1", "url": "#" + dial}]},
    }


def _read_preview(path, base):
    vertices, faces = [], []
    with path.open(encoding="ascii") as stream:
        for line in stream:
            if line.startswith("v "):
                vertices.append([float(value) for value in line.split()[1:]])
            elif line.startswith("f "):
                faces.append(tuple(int(index) - 1 for index in line.split()[1:]))
    if faces != [tuple(index for index in face if index >= 0) for face in base.faces]:
        raise ValueError("The OBJ preview does not match Genesis 9 polygon order.")
    if len(vertices) != len(base.vertices):
        raise ValueError("The OBJ preview does not match Genesis 9 vertex count.")
    return np.asarray(vertices) - base.vertices


def _write(path, document):
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def _factor_whole_fit(work, stock_geometry, base, movement, rows, parent, title, profile,
                      g9_library, *, studio=None, gender="Female"):
    values = profile["stock_controls"]
    master, controllers = shape_controls(title, rows["Head"], rows["Body"], values,
                                         hip_offset=profile.get("hip_offset", 0), gender=gender)
    control = master_info(master, values)
    prop_id = control["proportions_id"]
    probe_library = work / "Proportion Probes"
    morph_dir = PurePosixPath(rows["Head"]["file"]).parent
    destination = probe_library / morph_dir
    destination.mkdir(parents=True)
    prop_file = (morph_dir / (prop_id + ".dsf")).as_posix()
    _write(probe_library / prop_file, controllers[prop_file])
    probes = ["ForgeCalibration" + axis for axis in "XYZ"]
    # A one-centimeter local delta on each axis exposes DAZ's posed coordinate basis.
    for axis, probe in enumerate(probes):
        relative = (morph_dir / (probe + ".dsf")).as_posix()
        delta = np.zeros_like(base.vertices)
        delta[:, axis] = 1
        document = _morph_asset(relative, parent, probe, "Private Probe", "Head", delta)
        document["modifier_library"][0]["channel"]["auto_follow"] = False
        _write(probe_library / relative, document)
    posed, sampled = capture_proportions(work, probe_library, g9_library, prop_id, values, probes,
                                         len(base.vertices), studio=studio)
    motion = unapply_proportions(base.vertices + movement, posed, sampled, 1)
    head = anatomical_head_vertices(stock_geometry)
    components = anatomical_split(base.vertices, base.faces, head, motion)
    return components, control, controllers


def _whole_fit_inputs(work, output, installed, g9_library, calibration, profile, progress, studio):
    progress("Evaluating the original character on the local Genesis 9 fit suit")
    libraries = tuple(dict.fromkeys((*installed.roots, g9_library)))
    capture = capture_whole_fit(work, installed, calibration, libraries, profile, studio=studio)
    return {
        "schema": WHOLE_FIT_SCHEMA, "profile": profile.key, "stabilize": True,
        "source_capture": str(capture), "source_node": "source", "guide_node": "guide",
        "original_lookup": str(calibration / "private_correspondence.npz"), "output": str(output),
    }


def integrate_primary_dials(content, details, installed, g9_library, calibration, source, name, progress, *, studio=None):
    """Keep the converted skin publishable if a dial can't pass inspection."""
    try:
        figure = figure_profile(source)
        libraries = tuple(dict.fromkeys((*installed.roots, g9_library)))
        source_asset = next((root / figure.geometry for root in libraries
                             if (root / figure.geometry).is_file()), None)
        if source_asset is None:
            raise ValueError(f"{figure.generation} {figure.gender} stock geometry is not mapped.")
        target = g9_library / G9_GEOMETRY
        title = g9_character_name(name)
        whole = (calibration / "whole-fit.json").is_file()
        if whole:
            profile = read_proportions_profile(calibration, installed.manifest_digest, libraries)
            if profile is None:
                raise ValueError("The whole fit requires a verified stock proportions profile for this product.")
        worker = Path(__file__).with_name("shape_fit_worker.py" if whole else "morph_bank_worker.py")
        with TemporaryDirectory(prefix="ForgePrimary-") as directory:
            work = Path(directory)
            job = work / "job.json"
            output = work / "preview"
            inputs = _whole_fit_inputs(work, output, installed, g9_library, calibration, figure, progress, studio) if whole else {
                "schema": MORPH_BANK_SCHEMA, "profile": figure.key, "primary_only": True,
                "product": str(installed.manifest), "libraries": list(map(str, installed.roots)),
                "output": str(output),
            }
            _write(job, {
                **inputs, "source_asset": str(source_asset), "target_asset": str(target),
                **{key: str(calibration / file) for key, file in CALIBRATION_FILES.items()},
            })
            progress("Fitting primary Genesis 9 shape dials")
            command = [str(find_blender()), "--background", "--factory-startup", "--disable-autoexec",
                       "--python-exit-code", "1", "--python", str(worker), "--", str(job)]
            log = work / "fit.log"
            with log.open("wb") as stream, launch_external(command, stream) as process:
                try:
                    process.wait(timeout=240)
                except subprocess.TimeoutExpired as exc:
                    process.kill()
                    process.wait()
                    raise ValueError("Blender timed out fitting the primary dials.") from exc
            if process.returncode:
                lines = [line for line in log.read_text(encoding="utf-8", errors="replace").splitlines()
                         if line.startswith(("ValueError:", "OSError:", "FileNotFoundError:"))]
                raise ValueError(lines[-1] if lines else "Blender could not fit the primary dials.")
            base = stock_mesh(target, G9_GEOMETRY).mesh
            if whole:
                whole_review = read_dson(output / "Fit Review.json")
                details["whole_shape_fit"] = whole_review
                if whole_review["status"] != "preview":
                    raise ValueError(whole_review["stages"]["whole_mesh"]["reason"])
                report = {"morphs": [{"region": region, "status": "preview", "strategy": "whole fit with stock proportions"}
                                     for region in ("Head", "Body")]}
            else:
                report = read_dson(output / "Morph Review.json")
            stock_geometry, = read_dson(target)["geometry_library"]
            parent = quote("/" + G9_GEOMETRY.as_posix()) + "#" + quote(stock_geometry["id"], safe="")
            namespace = sha256(f"{installed.metadata.product_token}/{title}".encode()).hexdigest()[:14]
            rows, previews = {}, {}
            for region in ("Head", "Body"):
                candidates = [m for m in report["morphs"] if m["region"] == region]
                if len(candidates) != 1 or candidates[0]["status"] != "preview":
                    reason = candidates[0].get("reason") if len(candidates) == 1 else "Expected one primary dial."
                    raise ValueError(f"{region}: {reason}")
                row = candidates[0]
                if not whole:
                    previews[region] = row["file"]
                dial = f"DazForge{namespace}{region}"
                relative = (G9_GEOMETRY.parent / "Morphs" / "Daz Forge" / title / f"{dial}.dsf").as_posix()
                rows[region] = {**row, "file": relative, "status": "packaged", "target_id": dial}
            documents = {}
            if whole:
                progress("Separating the whole fit into head, body, and native Genesis 9 proportions")
                components, master, documents = _factor_whole_fit(
                    work, stock_geometry, base, _read_preview(output / "G9 Shape.obj", base), rows,
                    parent, title, profile, g9_library, studio=studio, gender=figure.gender,
                )
            for region, row in rows.items():
                motion = components[region] if whole else _read_preview(output / previews[region], base)
                documents[row["file"]] = _morph_asset(row["file"], parent, row["target_id"], title, region, motion,
                                                       gender=figure.gender)
            for relative, document in documents.items():
                path = content / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                _write(path, document)
            details["primary_morphs"] = list(rows.values())
            if whole:
                details["master_morph"] = master
    except (OSError, ValueError, KeyError, TypeError, StopIteration, np.linalg.LinAlgError) as exc:
        details["review"].append({"route": "Shape", "target": "Primary head and body",
                                  "reason": f"Not exported: {exc}"})
