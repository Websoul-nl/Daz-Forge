"""Measure visible mouth clipping on evaluated Genesis 9 geometry."""

import json
from math import radians, sin
from pathlib import Path
from subprocess import TimeoutExpired
from uuid import uuid4

import numpy as np

from forge.character_conversion.oral_fit import JAW_ANGLES, YAW_ANGLES
from forge.character_conversion.daz_environment import find_daz_studio, launch_external


_STEP_CM = .025
_SIZE = (350, 310)
_GROUPS = {"Head": 1, "Mouth Cavity": 2, "Mouth": 3, "Teeth": 4}


def capture_oral_poses(stage, stock, states, correction_id, output, *, studio=None):
    """Capture prescribed jaw poses from staged presets in a disposable DAZ instance."""
    stage, stock, output = (Path(p).resolve() for p in (stage, stock, output))
    if any(output.is_relative_to(root) for root in (stage, stock)):
        raise ValueError("Keep the mouth pose capture outside the DAZ libraries.")
    figure = stock / "People/Genesis 9/Genesis 9.duf"
    if not stage.is_dir() or not figure.is_file():
        raise ValueError("The staged product library and stock Genesis 9 are required.")
    poses, used = [], set()
    for state in states:
        name, angle = state["name"], state["angle"]
        if not name or name in used or type(angle) is not int or angle not in JAW_ANGLES:
            raise ValueError("Use unique pose names and the fixed jaw angles.")
        used.add(name)
        row = dict(state)
        if row.get("preset"):
            preset = (stage / row["preset"]).resolve(strict=True)
            if not preset.is_relative_to(stage) or preset.suffix.casefold() != ".duf":
                raise ValueError("The pose preset must be a staged DUF.")
            row["preset"] = preset.as_posix()
        poses.append(row)
    if not poses:
        raise ValueError("Supply the required neutral and shaped poses.")
    output.mkdir(exist_ok=False)
    plan, reply = output / "Oral pose plan.json", output / "Oral poses.json"
    plan.write_text(json.dumps({"stage": stage.as_posix(), "stock": stock.as_posix(),
                                "figure": figure.as_posix(), "states": poses, "correction": correction_id}),
                    encoding="utf-8")
    script = Path(__file__).with_name("capture_oral_poses.dsa")
    command = [str(studio or find_daz_studio()), "-instanceName", f"ForgeHeadWear_{uuid4().hex}",
               "-headless", "-noPrompt", "-noDefaultScene", "-cleanOnExit", "1",
               "-scriptArg", plan.as_posix(), "-scriptArg", reply.as_posix(), str(script)]
    with (output / "DAZ capture.log").open("xb") as stream, launch_external(command, stream) as process:
        try:
            process.wait(timeout=240)
        except TimeoutExpired as exc:
            process.kill()
            process.wait()
            raise ValueError("DAZ Studio timed out capturing oral poses.") from exc
    response = json.loads(reply.read_bytes()) if reply.is_file() else {}
    if process.returncode or response.get("error") or response.get("states", {}).keys() != used:
        raise ValueError(response.get("error", "DAZ Studio did not produce the oral pose captures."))
    return response


def _mesh(snapshot):
    vertices = np.asarray(snapshot["vertices"], dtype=np.float64)
    faces = np.asarray(snapshot["facets"], dtype=np.int64)
    if (vertices.ndim != 2 or vertices.shape[1] != 3 or not np.isfinite(vertices).all()
            or faces.ndim != 2 or faces.shape[1] != 5):
        raise ValueError("Invalid oral geometry snapshot.")
    groups = np.array([_GROUPS.get(name, 0) for name in snapshot["materials"]])
    if (np.any(faces[:, 0] < 0) or np.any(faces[:, 0] >= len(groups))
            or np.any(faces[:, 1:4] < 0) or np.any(faces[:, 4] < -1)
            or np.any(faces[:, 1:] >= len(vertices))):
        raise ValueError("Invalid oral geometry face or material indices.")
    quads = faces[faces[:, -1] >= 0]
    triangles = np.concatenate((faces[:, 1:4], quads[:, [1, 3, 4]]))
    return vertices, triangles, groups[np.concatenate((faces[:, 0], quads[:, 0]))]


def _depth_buffer(mesh, yaw, center):
    vertices, triangles, materials = mesh
    width, height = _SIZE
    c, s = np.cos(np.radians(yaw)), np.sin(np.radians(yaw))
    p = (vertices - center) @ [[c, 0, s], [0, 1, 0], [-s, 0, c]]
    p[:, :2] = p[:, :2] / _STEP_CM + [width / 2, height / 2]
    depth = np.full((height, width), -np.inf)
    groups = np.zeros((height, width), dtype=np.uint8)
    for (a, b, d), group in zip(p[triangles], materials, strict=True):
        if not group:
            continue
        v, u = b - a, d - a
        det = v[0] * u[1] - v[1] * u[0]
        if det <= 1e-10:
            continue  # Back-facing skin cannot cover the mouth opening.
        lo = np.maximum(0, np.ceil(np.minimum(np.minimum(a, b), d)[:2])).astype(int)
        hi = np.minimum([width - 1, height - 1], np.floor(np.maximum(np.maximum(a, b), d)[:2])).astype(int)
        if np.any(lo > hi):
            continue
        x = np.arange(lo[0], hi[0] + 1)[None, :] - a[0]
        y = np.arange(lo[1], hi[1] + 1)[:, None] - a[1]
        l, r = (x * u[1] - y * u[0]) / det, (v[0] * y - v[1] * x) / det
        z = a[2] + l * v[2] + r * u[2]
        region = np.s_[lo[1]:hi[1] + 1, lo[0]:hi[0] + 1]
        mask = (l >= -1e-9) & (r >= -1e-9) & (l + r <= 1 + 1e-9) & (z > depth[region])
        depth[region][mask] = z[mask]
        groups[region][mask] = group
    return depth, groups


def measure_clearance(body, mouth):
    """Distinguish teeth inside the opening from teeth or gums in front of skin."""
    skin, oral = _mesh(body), _mesh(mouth)
    if not {1, 2} <= set(skin[2]) or not {3, 4} <= set(oral[2]):
        raise ValueError("The capture needs head, mouth cavity, gums, and teeth surfaces.")
    vertices = oral[0]
    center = (0, (vertices[:, 1].min() + vertices[:, 1].max()) / 2, np.median(vertices[:, 2]))
    mm2_per_sample = (_STEP_CM * 10) ** 2
    results = {}
    for yaw in YAW_ANGLES:
        skin_z, skin_groups = _depth_buffer(skin, yaw, center)
        oral_z, oral_groups = _depth_buffer(oral, yaw, center)
        overlap = (skin_groups == 1) & (oral_z > skin_z + .01)
        teeth = (skin_groups != 1) & (oral_groups == 4) & (oral_z > skin_z)
        results[str(yaw)] = {
            "overlap_mm2": mm2_per_sample * int(np.count_nonzero(overlap)),
            "teeth_in_opening_mm2": mm2_per_sample * int(np.count_nonzero(teeth)),
        }
    return results


def _mesh_error(left, right):
    error = 0.0
    for surface in ("body", "mouth"):
        a = np.asarray(left[surface]["vertices"])
        b = np.asarray(right[surface]["vertices"])
        if a.shape != b.shape or left[surface]["facets"] != right[surface]["facets"]:
            raise ValueError(f"{surface.title()} topology changed during oral fit check.")
        distance = np.linalg.norm(a - b, axis=1).max() * 10
        if not np.isfinite(distance):
            raise ValueError("Invalid oral pose positions.")
        error = max(error, float(distance))
    return error


def review_pose_matrix(baseline, candidate, full_preset, correction_id):
    """Score subdivided native snapshots keyed by preset ID and jaw angle."""
    measurements = {}
    for key, poses in candidate.items():
        required = (0, 20) if key == "neutral" else JAW_ANGLES
        measurements[key] = {}
        for angle in required:
            row = poses[str(angle)]
            factor = row["followerMorphs"].get(correction_id, (0,))[0]
            if (row["body"]["evaluatedCount"] != 100676 or row["mouth"]["evaluatedCount"] != 20158
                    or not row["info"][-1] or abs(row["angle"][0] - angle) > .001
                    or abs(abs(row["info"][4]) - sin(radians(angle) / 2)) > .0001
                    or abs(factor - (0 if key == "neutral" else 1)) > .0001):
                raise ValueError(f"DAZ did not evaluate {key} with the expected mouth follower and jaw pose.")
            measurements[key][str(angle)] = measure_clearance(row["body"], row["mouth"])
    return {
        "subdivision": 1, "poses": measurements,
        "neutral_error_mm": max(_mesh_error(candidate["neutral"][angle], baseline["neutral"][angle])
                                for angle in ("0", "20")),
        "shared_full_error_mm": max(_mesh_error(candidate["shared_full"][str(angle)], candidate[full_preset][str(angle)])
                                    for angle in JAW_ANGLES),
    }
