"""Stabilize a full G9 fit, then check it against the original evaluated suit."""

import numpy as np

from forge.character_conversion import regional_fitting as region
from forge.character_conversion.shape_transfer import BaseMesh, _distortion, _edges, _triangles


ease = region.smoothstep


def _rigid(source, target):
    weight = np.ones(len(source))
    for _ in range(6):
        a = np.average(source, weights=weight, axis=0)
        b = np.average(target, weights=weight, axis=0)
        u, _, vh = np.linalg.svd((source - a).T @ (weight[:, None] * (target - b)))
        proper = np.diag((1, 1, np.linalg.det(u @ vh)))
        rotation = u @ proper @ vh
        offset = b - a @ rotation
        error = np.linalg.norm(source @ rotation + offset - target, axis=1)
        weight = np.minimum(1, .6 / error.clip(1e-8))
    return rotation, offset


def _foot_guide(guide, wanted, coords, unit):
    x, y, _ = coords.T
    result = guide.copy()
    for side in (-1, 1):
        below = (side * x > 0) & (y < 16)
        if below.sum() < 12:
            raise ValueError("Too few vertices in the foot guide.")
        r, t = _rigid(guide[below] / unit, wanted[below] / unit)
        weight = (side * x > 0) * ease((32 - y) / 16)
        result += weight[:, None] * (guide @ r + t * unit - guide)
    return result


def _torso_guide(guide, wanted, coords, unit, strength):
    x, y, _ = coords.T
    weight = ease((y - 52) / 17) * ease((155 - y) / 14) * ease((28 - np.abs(x)) / 9)
    levels = np.arange(53., 156., 2.5)
    result = guide.copy()
    for axis in (0, 1, 2):
        samples = []
        v = guide[:, axis]
        move = wanted[:, axis] - v
        for level in levels:
            local = np.exp(-.5 * ((y - level) / 4.5)**2) * weight
            center = np.average(v, weights=local)
            mean = np.average(move, weights=local)
            variance = max(np.average((v - center)**2, weights=local), 1e-8 * unit**2)
            scale = np.average((v - center) * (move - mean), weights=local) / variance
            scale = np.clip(scale, -.35, .35) if axis != 1 else 0
            samples.append((mean - scale * center, scale))
        bias, gain = np.asarray(samples).T
        result[:, axis] += strength * weight * (np.interp(y, levels, bias) + v * np.interp(y, levels, gain))
    return result


def _regions(source, sf, result, tf):
    a, b = region.center_contact(source, sf), region.center_contact(result, tf)
    span = a - max(source[:, 1].min(), result[:, 1].min())
    heights = a - np.linspace(.075, .26, 34) * span
    rs, ts = region.slices(source, sf, heights), region.slices(result, tf, heights)
    center = 10 * np.abs(region._centers(rs) - region._centers(ts))
    width = 10 * np.abs(region._widths(rs) - region._widths(ts))
    st, tt = _triangles(sf), _triangles(tf)

    def sample(points, triangles):
        y = (points[:, 1] - a) / span
        w = ease((y + .365) / .085) * ease((.155 - y) / .075)
        return region._sample(triangles[w[triangles].mean(axis=1) > .25], points)

    return {
        "thigh_center_p95_mm": float(np.percentile(center, 95)),
        "thigh_width_p95_mm": float(np.percentile(width, 95)),
        "pelvis_g9_to_source_p95_mm": region._distance_stats(region._bvh(source, st), *sample(result, tt))[1],
        "pelvis_source_to_g9_p95_mm": region._distance_stats(region._bvh(result, tt), *sample(source, st))[1],
        "pelvis_junction_mm": float(10 * abs(b - a)),
    }


def _shoulder_polish(candidate, wanted, coords, edges, valid):
    x, y, _ = coords.T
    x = abs(x)
    weight = ease((x - 9) / 5) * ease((43 - x) / 5) * ease((y - 107) / 5) * ease((157 - y) / 5)
    a, b = np.concatenate((edges, edges[:, ::-1])).T
    w = 1 / np.maximum(np.linalg.norm(wanted[a] - wanted[b], axis=1), .05)
    degree = np.bincount(a, weights=w, minlength=len(wanted)).clip(1e-8)
    correction = candidate - wanted
    smoothed = correction.copy()
    best = candidate
    for iteration in range(1, 11):
        mean = np.stack([np.bincount(a, weights=w * v[b], minlength=len(wanted)) / degree
                         for v in smoothed.T], axis=1)
        smoothed += weight[:, None] * (.65 * (mean - smoothed) - .08 * smoothed)
        if iteration in (5, 10):
            trial = candidate + weight[:, None] * (smoothed - correction)
            if valid(trial):
                best = trial
    return best


def stabilize_whole_fit(trial, shaped_guide, source, sf, tf, guard):
    wanted, ref, faces = trial.vertices, shaped_guide.vertices, trial.faces
    edges, triangles = _edges(faces), _triangles(faces)
    baseline = region._intersections(ref, triangles)
    denominator = np.linalg.norm(wanted - ref, axis=1).sum()
    if denominator <= 0:
        return shaped_guide, {"status": "unchanged", "retained_motion_fraction": 1.0}
    # Normalize support bands to evaluated donor height; all geometry stays in DAZ cm.
    unit = np.ptp(source[:, 1]) / 173.8072452545166
    origin = np.array([0, source[:, 1].min() - .65703392 * unit, 0])
    coords = (wanted - origin) / unit
    x, y, _ = coords.T
    before = _regions(source, sf, wanted, tf)
    original_reference = BaseMesh(ref, faces)

    def valid(p):
        _, bad_edges, bad_tris = _distortion(ref, p, edges, triangles)
        return not (bad_edges.any() or bad_tris.any() or region._intersections(p, triangles) - baseline)

    def bound(target, start):
        mesh, _ = guard(BaseMesh(target, faces), BaseMesh(start, faces), quality_reference=original_reference,
                        spread=(.82, .96), max_iterations=180, retention_floor=0)
        if mesh is None:
            raise ValueError("The local guide could not provide a valid starting surface.")
        return mesh.vertices

    guide = _foot_guide(ref, wanted, coords, unit)
    if not valid(guide):
        guide = bound(guide, ref)
    guide = bound(_torso_guide(guide, wanted, coords, unit, 1.25), guide)
    result = bound(wanted, guide)
    weight = ease((y - 48) / 8) * ease((110 - y) / 9) * ease((26 - np.abs(x)) / 6)
    result = bound(result + weight[:, None] * (wanted - result), result)
    center = region.center_contact(result, tf)
    delta = region.center_contact(source, sf) - center
    weight = ease((8 - np.abs(result[:, 0]) / unit) / 5.36) * ease(
        (10 - np.abs(result[:, 1] - center) / unit) / 6.7)
    restored = result.copy()
    restored[:, 1] += weight * delta
    result = bound(restored, result)
    adjusted, _, report = region.fit_patch(source, result, sf, tf, faces, local_contact_limit=True)
    if report["status"] == "applied":
        result = bound(adjusted, result)
    weight = ease((80 - y) / 3) * ease((y - 47) / 8)
    result = bound(result + weight[:, None] * (wanted - result), result)
    result = _shoulder_polish(result, wanted, coords, edges, valid)
    after = _regions(source, sf, result, tf)
    retained = float(1 - np.linalg.norm(result - wanted, axis=1).sum() / denominator)
    allowance = (.06, .10, .15, .15, 1.2)
    if (retained < .75 or not valid(result)
            or any(after[k] > before[k] + limit for k, limit in zip(before, allowance, strict=True))):
        raise ValueError("The stabilized shape did not keep the whole-mesh and local likeness limits.")
    return BaseMesh(result, faces), {
        "status": "applied", "strategy": "localized guide alignment and shoulder polish",
        "retained_motion_fraction": retained, "new_self_intersections": 0,
        "regions_before_mm": before, "regions_after_mm": after,
    }
