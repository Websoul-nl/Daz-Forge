"""Use the undistorted stock shape where transfer pinches fingers or toes."""

import numpy as np

from forge.character_conversion.shape_transfer import _edges, _triangles


def _ease(value):
    value = np.clip(value, 0, 1)
    return value * value * (3 - 2 * value)


def _similarity(source, target):
    weights = np.ones(len(source))
    for _ in range(6):
        a = np.average(source, axis=0, weights=weights)
        b = np.average(target, axis=0, weights=weights)
        s, t = source - a, target - b
        left, singular, right = np.linalg.svd(s.T @ (weights[:, None] * t))
        parity = np.sign(np.linalg.det(left @ right))
        rotation = left @ np.diag([1, 1, parity]) @ right
        scale = np.clip((singular[0] + singular[1] + parity * singular[2]) /
                        (weights * (s * s).sum(axis=1)).sum(), .85, 1.15)
        offset = b - scale * (a @ rotation)
        error = np.linalg.norm(scale * (source @ rotation) + offset - target, axis=1)
        weights = np.minimum(1, .35 / error.clip(1e-8))
    return rotation, scale, offset


def _distortion(stock_length, mesh, a, b):
    ratio = np.linalg.norm(mesh[a] - mesh[b], axis=1) / stock_length
    return {"edge_p05": float(np.percentile(ratio, 5)), "edge_p95": float(np.percentile(ratio, 95)),
            "pinched_or_stretched": int(np.count_nonzero((ratio < .65) | (ratio > 1.45)))}


def repair_extremities(stock, fitted, faces, *, contacts=None):
    """Keep wrist/forefoot placement; avoid inheriting collapsed local topology."""
    stock, fitted = np.asarray(stock), np.asarray(fitted)
    result, report = fitted.copy(), {}
    x, y, z = stock.T
    edge_a, edge_b = _edges(faces).T
    for side in (-1, 1):
        local_x = side * x
        profiles = (
            ("hand", local_x > 54, _ease((local_x - 46) / 8)),
            ("forefoot", (local_x > 0) & (y < 6) & (z > 7),
             (local_x > 0) * _ease((z - 3) / 5) * _ease((11 - y) / 5)),
        )
        for region, anchors, weight in profiles:
            if anchors.sum() < 30:
                raise ValueError(f"Too few Genesis 9 vertices for the {region} reference.")
            selected = anchors[edge_a] & anchors[edge_b]
            a, b = edge_a[selected], edge_b[selected]
            if not len(a):
                raise ValueError(f"No connected Genesis 9 edges in the {region} reference.")
            lengths = np.linalg.norm(stock[a] - stock[b], axis=1).clip(1e-8)
            before = _distortion(lengths, fitted, a, b)
            if before["pinched_or_stretched"] < max(8, .01 * len(a)):
                continue
            rotation, scale, offset = _similarity(stock[anchors], fitted[anchors])
            rigid = scale * (stock @ rotation) + offset
            candidate = result + weight[:, None] * (rigid - result)
            after = _distortion(lengths, candidate, a, b)
            improved = after["pinched_or_stretched"] < before["pinched_or_stretched"]
            if improved:
                result = candidate
            report[f"{region}_{'left' if side > 0 else 'right'}"] = {
                "before": before, "after": after, "accepted": improved,
                "max_shift_mm": float(10 * np.linalg.norm((candidate - fitted)[weight > 0], axis=1).max()),
            }
    if contacts is not None and np.any(result != fitted):
        triangles = _triangles(faces)
        newly_intersecting = contacts(result, triangles) - contacts(fitted, triangles) - contacts(stock, triangles)
        if newly_intersecting:
            return fitted, {"status": "uncorrected", "reason": "The extremity repair introduced non-stock contacts.",
                            "new_contacts": len(newly_intersecting), "regions": report}
    return result, {"status": "checked", "regions": report}
