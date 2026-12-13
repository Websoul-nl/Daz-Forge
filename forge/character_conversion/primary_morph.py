"""Transfer broad head/body fields without rotating their absolute displacement."""

import numpy as np

from forge.character_conversion.regional_fitting import _intersections
from forge.character_conversion.shape_fitting import _guard_with_guide
from forge.character_conversion.shape_transfer import (
    BaseMesh,
    _edges,
    _triangles,
    measure_shape,
)


def _smooth_motion(base, motion):
    edges = _edges(base.faces)
    i, j = np.concatenate((edges, edges[:, ::-1])).T
    length = np.linalg.norm(base.vertices[i] - base.vertices[j], axis=1)
    weight = 1 / np.maximum(length, 0.04) ** 2
    total = np.bincount(i, weight, minlength=len(motion))
    smoothed = motion.copy()
    for _ in range(8):
        mean = np.column_stack(
            [
                np.bincount(i, weight * axis[j], minlength=len(motion))
                for axis in smoothed.T
            ]
        )
        mean = np.divide(
            mean, total[:, None], out=smoothed.copy(), where=total[:, None] > 0
        )
        smoothed = 0.45 * smoothed + 0.55 * mean
    return smoothed


def _body_guide(base, motion):
    """Approximate broad body shape with smooth changes to horizontal sections."""
    heights = base[:, 1]
    span = np.ptp(heights)
    centers = np.linspace(heights.min(), heights.max(), 24)
    weight = np.exp(-0.5 * ((heights[:, None] - centers) / (0.045 * span)) ** 2)

    def average(values):
        return (weight.T @ values) / weight.sum(axis=0)

    shift = np.empty_like(base)
    for axis in (0, 2):
        original = base[:, axis]
        move = motion[:, axis]
        center = average(original)
        amount = average(move)
        variance = average(original**2) - center**2
        scale = np.clip(
            (average(original * move) - center * amount) / variance.clip(1e-8),
            -0.4,
            0.4,
        )
        shift[:, axis] = original * np.interp(heights, centers, scale)
        shift[:, axis] += np.interp(heights, centers, amount - center * scale)
    shift[:, 1] = np.interp(heights, centers, average(motion[:, 1]))
    return base + shift


def _head_guide(base, motion, active):
    height = np.ptp(base[:, 1])
    start = base[active, 1].min()
    if start <= base[:, 1].min() + 0.75 * height or active.sum() < 12:
        raise ValueError(
            "The head movement is not confined to the supported head region."
        )
    factor = np.clip((base[:, 1] - start + 3) / 5, 0, 1)
    factor = (factor * factor * (3 - 2 * factor))[:, None]
    design = np.column_stack(
        ((base - base[active].mean(axis=0)) / height, np.ones(len(base)))
    )
    params, _, rank, _ = np.linalg.lstsq(
        design[active] * factor[active], motion[active], rcond=None
    )
    if rank != 4:
        raise ValueError("No stable head guide could be fitted.")
    return base + (design @ params) * factor


def fit_primary_morph(base: BaseMesh, motion: np.ndarray, kind: str):
    """Keep broad motion coherent, and reject meaningful loss or new contacts."""
    # Explicit import keeps the small-morph path runnable without Blender.
    try:
        from mathutils.bvhtree import BVHTree  # noqa: F401
    except ImportError as exc:
        raise ValueError(
            "Run the broad-morph fit in background Blender for the contact checks."
        ) from exc
    x = base.vertices
    magnitude = np.linalg.norm(motion, axis=1)
    if np.ptp(x[:, 1]) <= 0 or magnitude.max() <= 0:
        raise ValueError("No usable broad morph motion.")
    smooth = _smooth_motion(base, motion)
    if kind == "head":
        guide = BaseMesh(
            _head_guide(x, smooth, magnitude > 0.02 * magnitude.max()), base.faces
        )
        spread, floor, loss_limit = (0.88,), 0.85, 0.27
    elif kind == "body":
        guide = BaseMesh(_body_guide(x, motion), base.faces)
        spread, floor, loss_limit = (0.70, 0.84, 0.95), 0.65, 0.15
    else:
        raise ValueError("Unknown broad morph type.")
    triangles = _triangles(base.faces)
    neutral_contacts = _intersections(x, triangles)
    if (
        measure_shape(base, guide).needs_review
        or _intersections(guide.vertices, triangles) - neutral_contacts
    ):
        raise ValueError(
            "The broad guide would introduce deformations on the neutral target."
        )
    fitted, report = _guard_with_guide(
        BaseMesh(x + smooth, base.faces),
        guide,
        retention_floor=floor,
        quality_reference=base if kind == "body" else None,
        spread=spread,
        max_iterations=120 if kind == "body" else 60,
    )
    if fitted is None:
        raise ValueError(report["reason"])
    result = measure_shape(base, fitted)
    new_contacts = _intersections(fitted.vertices, triangles) - neutral_contacts
    loss = np.linalg.norm(fitted.vertices - x - motion, axis=1)
    loss_fraction = float(loss.sum() / magnitude.sum())
    if result.needs_review or new_contacts:
        raise ValueError("The broad fit failed the neutral target mesh checks.")
    if loss_fraction > loss_limit:
        raise ValueError("The guard would change too much of the authored broad morph.")
    return result, {
        **report,
        "strategy": f"shared-axis {kind} fit",
        "new_self_intersections": len(new_contacts),
        "relative_difference_from_sampled_motion": loss_fraction,
        "changed_motion_mm_p50_p95_p99_max": (
            10 * np.percentile(loss[magnitude > 0.001], [50, 95, 99, 100])
        ).tolist()
        if np.any(magnitude > 0.001)
        else [],
    }
