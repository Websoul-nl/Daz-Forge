"""Replay the calibrated G8.1 Female shape workflow and prepare reviewed G9 output."""

from dataclasses import dataclass

import numpy as np

from forge.character_conversion.regional_fitting import (
    KneeGuide,
    PelvisBlend,
    _intersections,
    center_contact,
    fit_inner_thighs,
    fit_knees,
    fit_patch,
    fit_thigh_centerlines,
)
from forge.character_conversion.shape_transfer import (
    BaseMesh,
    EdgeAnchors,
    ShapeTransfer,
    _distortion,
    _edges,
    _require_same_order,
    _triangles,
    measure_shape,
    transfer_shape,
)


@dataclass(frozen=True)
class ShapeLookup:
    fitted: BaseMesh
    donors: np.ndarray
    weights: np.ndarray
    mapped: np.ndarray


@dataclass(frozen=True)
class FemaleShapeFit:
    initial: ShapeTransfer
    trial: ShapeTransfer
    export: ShapeTransfer | None
    stages: dict


def _guard_with_guide(
    trial,
    guide,
    *,
    contacts=_intersections,
    retention_floor=0.75,
    quality_reference=None,
    spread=(0.88,),
    max_iterations=60,
):
    """Keep the original fit where it is sound and back off only around unsafe faces."""
    _require_same_order(guide, trial, "Evaluated G9 guide")
    start = guide.vertices
    motion = trial.vertices - start
    wanted = np.linalg.norm(motion, axis=1)
    retention = np.ones(len(start))
    edges = _edges(guide.faces)
    tris = _triangles(guide.faces)
    a, b = np.concatenate((edges, edges[:, ::-1])).T
    if quality_reference is not None:
        _require_same_order(guide, quality_reference, "Fitting quality reference")
    reference = start if quality_reference is None else quality_reference.vertices
    baseline = contacts(reference, tris) if contacts is not None else set()
    bad_edges = bad_tris = added = 0
    for iteration in range(max_iterations):
        trial_positions = start + motion * retention[:, None]
        _, unsafe_edges, unsafe_triangles = _distortion(
            reference, trial_positions, edges, tris
        )
        bad_edges, bad_tris = int(unsafe_edges.sum()), int(unsafe_triangles.sum())
        constrain = np.r_[edges[unsafe_edges].ravel(), tris[unsafe_triangles].ravel()]
        if not len(constrain):
            collisions = (
                contacts(trial_positions, tris) - baseline
                if contacts is not None
                else set()
            )
            added = len(collisions)
            if not added:
                break
            constrain = tris[np.asarray(sorted(collisions)).ravel()].ravel()
        focus = np.zeros(len(start), bool)
        focus[constrain] = True
        scale = np.where(focus, 0.52, 1.0)
        for reduction in spread:
            ring = np.zeros_like(focus)
            np.logical_or.at(ring, a, focus[b])
            scale[ring] = np.minimum(scale[ring], reduction)
            focus |= ring
        retention *= scale
    else:
        return None, {
            "status": "manual review",
            "reason": "Could not bound the fitted mesh against the evaluated guide.",
            "suspect_edges": bad_edges,
            "suspect_triangles": bad_tris,
            "new_self_intersections": added,
        }

    limited = (retention < 1) & (wanted > 1e-8)
    retained = (
        float(np.clip(np.dot(retention, wanted) / wanted.sum(), 0, 1))
        if wanted.any()
        else 1.0
    )
    report = {
        "status": "applied" if limited.any() else "unchanged",
        "guard_iterations": iteration,
        "vertices_limited": int(limited.sum()),
        "retained_motion_fraction": retained,
        "existing_guide_intersections": len(baseline) if contacts is not None else None,
        "new_self_intersections": 0 if contacts is not None else None,
    }
    if retained < retention_floor:
        return None, {
            **report,
            "status": "manual review",
            "reason": "The guide would replace too much of the fitted shape.",
        }
    return BaseMesh(trial_positions, guide.faces), report


def _guide_matches(source, guide, source_body, target_body):
    height = np.ptp(source.vertices[:, 1])
    margins = np.abs(
        np.stack((source.vertices.min(axis=0), source.vertices.max(axis=0)))
        - np.stack((guide.vertices.min(axis=0), guide.vertices.max(axis=0)))
    )
    if height <= 0 or np.max(margins) > 0.035 * height:
        raise ValueError(
            "The evaluated G9 guide is not aligned to the character's scale and stance."
        )
    if (
        abs(
            center_contact(source.vertices, source_body)
            - center_contact(guide.vertices, target_body)
        )
        > 0.025 * height
    ):
        raise ValueError("The evaluated G9 guide does not align at the pelvis.")


def fit_female_shape(
    source_base: BaseMesh,
    source_shape: BaseMesh,
    target_base: BaseMesh,
    original: ShapeLookup,
    anchored: ShapeLookup,
    region_anchors: np.ndarray,
    source_body: np.ndarray,
    target_body: np.ndarray,
    knee_guide: KneeGuide,
    *,
    eyelids: EdgeAnchors | None = None,
    shaped_guide: BaseMesh | None = None,
    stabilize: bool = False,
) -> FemaleShapeFit:
    """Run the proven regional sequence using locally prepared references, not character-specific patches."""
    if (
        region_anchors.shape != (len(target_base.vertices),)
        or region_anchors.dtype != np.bool_
    ):
        raise ValueError("Invalid regional anchor mask.")
    initial = transfer_shape(
        source_base,
        source_shape,
        target_base,
        original.fitted,
        original.donors,
        original.weights,
        original.mapped,
        edge_anchors=eyelids,
    )
    hard = transfer_shape(
        source_base,
        source_shape,
        target_base,
        anchored.fitted,
        anchored.donors,
        anchored.weights,
        anchored.mapped,
        edge_anchors=eyelids,
    )
    source, faces = source_shape.vertices, target_base.faces
    blend = PelvisBlend(faces, anchored.fitted.vertices, region_anchors)
    vertices = blend.apply(initial.mesh.vertices, hard.mesh.vertices)
    stages = {
        "anchor_blend": {
            "status": "applied",
            "vertices_in_blend": int(blend.support.sum()),
        }
    }

    vertices, stages["inner_thighs"] = fit_inner_thighs(
        source, vertices, source_body, target_body, faces
    )
    if stabilize:
        for strength in (1, .80, .68, .58, .48):
            proposal, details = fit_thigh_centerlines(source, vertices, source_body, target_body, faces,
                                                       strength=strength)
            if details.get("reason") != "thigh width changed":
                break
        vertices, stages["thigh_centerlines"] = proposal, details
    else:
        vertices, stages["thigh_centerlines"] = fit_thigh_centerlines(
            source, vertices, source_body, target_body, faces
        )
    try:
        vertices, _, stages["pelvis_surface"] = fit_patch(
            source, vertices, source_body, target_body, faces, local_contact_limit=True
        ) if stabilize else fit_patch(source, vertices, source_body, target_body, faces)
    except ValueError as exc:
        stages["pelvis_surface"] = {"status": "manual review", "reason": str(exc)}
    vertices, _, stages["knees"] = fit_knees(
        source, vertices, source_body, target_body, faces, knee_guide, fit_patch
    )
    trial = measure_shape(
        original.fitted,
        BaseMesh(vertices, faces),
        hard.mapped_vertices,
        hard.extended_vertices,
    )
    guard = {
        "status": "manual review",
        "reason": "No evaluated G9 guide for this source character.",
    }
    checked = None
    if any(row["status"] == "manual review" for row in stages.values()):
        guard = {
            "status": "manual review",
            "reason": "A regional fitting check needs review first.",
        }
    elif shaped_guide is not None:
        _require_same_order(target_base, shaped_guide, "Evaluated G9 guide")
        try:
            _guide_matches(source_shape, shaped_guide, source_body, target_body)
        except ValueError as exc:
            guard = {"status": "manual review", "reason": str(exc)}
        else:
            if stabilize:
                from forge.character_conversion.whole_fit_quality import stabilize_whole_fit

                try:
                    bounded, guard = stabilize_whole_fit(trial.mesh, shaped_guide, source, source_body,
                                                         target_body, _guard_with_guide)
                except ValueError as exc:
                    bounded, guard = None, {"status": "manual review", "reason": str(exc)}
            else:
                bounded, guard = _guard_with_guide(trial.mesh, shaped_guide)
            if bounded is not None:
                checked = measure_shape(
                    shaped_guide,
                    bounded,
                    trial.mapped_vertices,
                    trial.extended_vertices,
                )
    stages["whole_mesh"] = guard
    return FemaleShapeFit(initial, trial, checked, stages)
