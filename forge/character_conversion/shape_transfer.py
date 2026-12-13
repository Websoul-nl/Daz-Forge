"""Transfer a static character shape with a prepared cross-figure correspondence."""

from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class BaseMesh:
    """Unposed local coordinates in DAZ centimeters and ordered triangle/quad faces."""

    vertices: np.ndarray
    faces: np.ndarray

    def __post_init__(self):
        vertices = np.array(self.vertices, dtype=np.float64, copy=True)
        faces = np.asarray(self.faces)
        if (
            vertices.ndim != 2
            or vertices.shape[1] != 3
            or not len(vertices)
            or not np.isfinite(vertices).all()
        ):
            raise ValueError("Expected finite base mesh positions in centimeters.")
        if (
            faces.ndim != 2
            or faces.shape[1] not in {3, 4}
            or not len(faces)
            or faces.dtype.kind not in "iu"
            or np.any(faces[:, :3] < 0)
            or np.any(faces < -1)
            or np.any(faces >= len(vertices))
        ):
            raise ValueError(
                "Expected ordered triangle or quad faces with valid vertex indices."
            )
        faces = faces.astype(np.int32, copy=True)
        if faces.shape[1] == 3:
            faces = np.pad(faces, ((0, 0), (0, 1)), constant_values=-1)
        if np.any(np.diff(np.sort(faces, axis=1), axis=1) == 0):
            raise ValueError("A base mesh face repeats a vertex.")
        vertices.setflags(write=False)
        faces.setflags(write=False)
        object.__setattr__(self, "vertices", vertices)
        object.__setattr__(self, "faces", faces)


@dataclass(frozen=True)
class ShapeTransfer:
    mesh: BaseMesh
    mapped_vertices: int
    extended_vertices: int
    edge_ratio: tuple[float, float]
    suspect_edges: int
    suspect_triangles: int

    @property
    def needs_review(self) -> bool:
        return bool(self.suspect_edges or self.suspect_triangles)


@dataclass(frozen=True)
class EdgeAnchors:
    """Direct parameters along source edges, e.g. the upper and lower lid rims."""

    vertices: np.ndarray
    donors: np.ndarray
    weights: np.ndarray


def _triangles(faces):
    return np.concatenate((faces[:, :3], faces[faces[:, 3] >= 0][:, [0, 2, 3]]))


def _edges(faces):
    first, second = faces[:, :3], faces[:, 1:]
    last = np.where(faces[:, 3] >= 0, faces[:, 3], faces[:, 2])
    directed = np.column_stack(
        (np.r_[first[second >= 0], last], np.r_[second[second >= 0], faces[:, 0]])
    )
    return np.unique(np.sort(directed, axis=1), axis=0)


def _require_same_order(neutral, evaluated, name):
    if len(neutral.vertices) != len(evaluated.vertices) or not np.array_equal(
        neutral.faces, evaluated.faces
    ):
        raise ValueError(
            f"{name} must keep the original base topology and vertex order."
        )


def _extend_motion(motion, mapped, reference, edges):
    # Diffuse from the reliable anchors along the target mesh, not across nearby limbs.
    if mapped.all() or not np.any(motion):
        return motion
    missing = ~mapped
    a, b = np.concatenate((edges, edges[:, ::-1])).T
    order = np.lexsort((b, a))
    a, b = a[order], b[order]
    w = 1 / np.maximum(np.linalg.norm(reference[a] - reference[b], axis=1), 0.04)
    nw = np.bincount(a, w, minlength=len(reference)).clip(1e-8)
    for _ in range(1600):
        mean = np.column_stack(
            [np.bincount(a, w * col[b], minlength=len(reference)) for col in motion.T]
        )
        updated = 0.24 * motion[missing] + 0.76 * mean[missing] / nw[missing, None]
        step = updated - motion[missing]
        motion[missing] = updated
        if np.max(np.linalg.norm(step, axis=1)) <= 0.00004:
            return motion
    if np.max(np.linalg.norm(step, axis=1)) > 0.001:
        raise ValueError(
            "Unmapped shape motion did not converge; check the calibration anchors."
        )
    return motion


def transfer_shape(
    source_base: BaseMesh,
    source_shape: BaseMesh,
    target_base: BaseMesh,
    target_fit: BaseMesh,
    donors: np.ndarray,
    weights: np.ndarray,
    mapped: np.ndarray,
    *,
    edge_anchors: EdgeAnchors | None = None,
) -> ShapeTransfer:
    """Apply authored source deltas to an already fitted target at its original topology."""
    _require_same_order(source_base, source_shape, "Source shape")
    _require_same_order(target_base, target_fit, "Fitted target")
    size = len(target_fit.vertices)
    donors, weights, mapped = (
        np.asarray(donors),
        np.asarray(weights, dtype=float),
        np.asarray(mapped),
    )
    if (
        donors.shape != (size, 3)
        or donors.dtype.kind not in "iu"
        or weights.shape != donors.shape
        or mapped.shape != (size,)
        or mapped.dtype != np.bool_
        or not mapped.any()
    ):
        raise ValueError("Invalid shape correspondence dimensions or anchor mask.")
    idx, coeff = donors[mapped], weights[mapped]
    if (
        np.any(idx < 0)
        or np.any(idx >= len(source_base.vertices))
        or not np.isfinite(coeff).all()
        or np.any(coeff < 0)
        or not np.allclose(coeff.sum(axis=1), 1, atol=1e-7, rtol=0)
    ):
        raise ValueError("Invalid donor indices or barycentric weights.")
    source_triangles = {
        tuple(t) for t in np.sort(_triangles(source_base.faces), axis=1)
    }
    if any(tuple(t) not in source_triangles for t in np.sort(idx, axis=1)):
        raise ValueError(
            "Shape correspondence includes donors outside the source triangles."
        )
    motion = np.zeros_like(target_fit.vertices)
    delta = source_shape.vertices - source_base.vertices
    motion[mapped] = np.einsum("nk,nki->ni", coeff, delta[idx])
    if edge_anchors is not None:
        anchors = np.asarray(edge_anchors.vertices)
        edge_donors = np.asarray(edge_anchors.donors)
        edge_weights = np.asarray(edge_anchors.weights, dtype=float)
        if (
            anchors.ndim != 1
            or anchors.dtype.kind not in "iu"
            or len(np.unique(anchors)) != len(anchors)
            or np.any(anchors < 0)
            or np.any(anchors >= size)
            or edge_donors.shape != (len(anchors), 2)
            or edge_donors.dtype.kind not in "iu"
            or np.any(edge_donors < 0)
            or np.any(edge_donors >= len(delta))
            or edge_weights.shape != edge_donors.shape
            or not np.isfinite(edge_weights).all()
            or np.any(edge_weights < 0)
            or not np.allclose(edge_weights.sum(axis=1), 1, atol=1e-7, rtol=0)
        ):
            raise ValueError("Invalid source edge anchors or interpolation weights.")
        source_edges = {tuple(e) for e in _edges(source_base.faces)}
        if any(tuple(e) not in source_edges for e in np.sort(edge_donors, axis=1)):
            raise ValueError(
                "Shape correspondence includes donors outside the source edges."
            )
        motion[anchors] = np.einsum("nk,nki->ni", edge_weights, delta[edge_donors])
        mapped = mapped.copy()
        mapped[anchors] = True
    edges = _edges(target_fit.faces)
    _extend_motion(motion, mapped, target_fit.vertices, edges)
    positions = target_fit.vertices + motion
    if not np.isfinite(positions).all():
        raise ValueError("The transferred shape contains invalid positions.")
    return measure_shape(
        target_fit,
        BaseMesh(positions, target_base.faces),
        int(mapped.sum()),
        int((~mapped & np.any(motion != 0, axis=1)).sum()),
    )


def _distortion(reference, positions, edges, tris):
    a, b = edges.T
    before = np.linalg.norm(reference[a] - reference[b], axis=1)
    after = np.linalg.norm(positions[a] - positions[b], axis=1)
    ratio = np.divide(after, before, where=before > 1e-8, out=np.ones_like(before))
    suspect_edges = (
        (ratio < 0.55) | (ratio > 1.65) | ((before <= 1e-8) & (after > 1e-8))
    )
    old = reference[tris]
    new = positions[tris]
    n0 = np.cross(old[:, 1] - old[:, 0], old[:, 2] - old[:, 0])
    n1 = np.cross(new[:, 1] - new[:, 0], new[:, 2] - new[:, 0])
    mag0 = np.linalg.norm(n0, axis=1)
    mag1 = np.linalg.norm(n1, axis=1)
    suspect_triangles = (mag0 > 1e-12) & ((n0 * n1).sum(axis=1) <= 0.2 * mag0 * mag1)
    return ratio, suspect_edges, suspect_triangles


def measure_shape(
    reference: BaseMesh, mesh: BaseMesh, mapped_vertices=0, extended_vertices=0
) -> ShapeTransfer:
    """Compare local geometry on two meshes with identical topology and order."""
    _require_same_order(reference, mesh, "Shape reference")
    ratio, bad_edges, bad_tris = _distortion(
        reference.vertices, mesh.vertices, _edges(mesh.faces), _triangles(mesh.faces)
    )
    return ShapeTransfer(
        mesh,
        mapped_vertices,
        extended_vertices,
        (float(ratio.min()), float(ratio.max())),
        int(bad_edges.sum()),
        int(bad_tris.sum()),
    )


def write_morph_obj(path: Path, transfer: ShapeTransfer) -> Path:
    """Write a new geometry-only morph target, preserving every face and vertex index."""
    if path.suffix.casefold() != ".obj":
        raise ValueError("Choose an .obj path for the shape.")
    if transfer.needs_review:
        raise ValueError(
            "Shape needs review before OBJ export: "
            f"{transfer.suspect_edges} distorted edges, {transfer.suspect_triangles} suspect triangles."
        )
    with path.open("x", encoding="ascii", newline="\n") as out:
        out.write("# Daz Forge shape target; DAZ coordinates in centimeters\n")
        for x, y, z in transfer.mesh.vertices:
            out.write(f"v {x:.8f} {y:.8f} {z:.8f}\n")
        for face in transfer.mesh.faces:
            out.write("f " + " ".join(str(i + 1) for i in face if i >= 0) + "\n")
    return path
