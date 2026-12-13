"""Compare evaluated base-resolution surfaces without pairing vertex indices."""

import numpy as np


REGIONS = {
    "abdomen": (0.50, 0.62, 0),
    "left_knee": (0.235, 0.32, 1),
    "right_knee": (0.235, 0.32, -1),
}
MEASUREMENTS = ("width", "depth", "lateral_center", "back", "front")


def mesh_edges(faces, count):
    pairs = set()
    for row in faces:
        face = [int(i) for i in row[:4] if i >= 0]
        if len(face) not in (3, 4) or max(face) >= count:
            raise ValueError("Invalid face for the captured mesh.")
        pairs.update(tuple(sorted((a, b))) for a, b in zip(face, face[1:] + face[:1]) if a != b)
    if not pairs:
        raise ValueError("No edges for the captured mesh.")
    return np.array(sorted(pairs), dtype=int)


def _vertices(points):
    vertices = np.asarray(points, dtype=float)
    if (vertices.ndim != 2 or vertices.shape[1] != 3 or len(vertices) < 4
            or not np.isfinite(vertices).all() or np.ptp(vertices[:, 1]) <= 0):
        raise ValueError("Expected finite 3D vertices with Y as the vertical axis.")
    return vertices


def section_bounds(points, edges, heights, side, height):
    """Intersect mesh edges with horizontal planes and sample the two axis bounds."""
    a, b = points[edges[:, 0]], points[edges[:, 1]]
    low, high = np.minimum(a[:, 1], b[:, 1]), np.maximum(a[:, 1], b[:, 1])
    out = []
    for y in heights:
        crossing = (low <= y) & (y < high)
        p, q = a[crossing], b[crossing]
        hit = p + (q - p) * ((y - p[:, 1]) / (q[:, 1] - p[:, 1]))[:, None]
        selected = hit[hit[:, 0] * side > 0] if side else hit[np.abs(hit[:, 0]) < height * 0.15]
        if len(selected) < 4:
            raise ValueError(f"Insufficient surface samples at Y={y:.2f} cm.")
        xz = np.percentile(selected[:, (0, 2)], (1, 99), axis=0)
        out.append([xz[0, 0], xz[1, 0], xz[0, 1], xz[1, 1]])
    return np.array(out)


def region_sections(source, source_faces, target, target_faces):
    source, target = _vertices(source), _vertices(target)
    edges = mesh_edges(source_faces, len(source)), mesh_edges(target_faces, len(target))
    height = np.ptp(source[:, 1])
    floor_s, floor_t = source[:, 1].min(), target[:, 1].min()
    for name, (start, stop, side) in REGIONS.items():
        levels = np.linspace(start, stop, 13) * height
        yield name, levels, section_bounds(source, edges[0], floor_s + levels, side, height), +            section_bounds(target, edges[1], floor_t + levels, side, height)


def _measure(bounds):
    x0, x1, z0, z1 = bounds.T
    return np.stack((x1 - x0, z1 - z0, (x0 + x1) / 2, z0, z1), axis=1)


def compare_meshes(source, source_faces, target, target_faces):
    """Report regional residuals in millimeters, retaining stance and depth separately."""
    regions = {}
    for name, levels, a, b in region_sections(source, source_faces, target, target_faces):
        delta = 10 * (_measure(b) - _measure(a))
        regions[name] = {
            "heights_mm": np.round(10 * levels, 2).tolist(),
            "channels": {
                channel: {
                    "signed_error_mm": np.round(errors, 3).tolist(),
                    "mean_abs_mm": round(float(np.abs(errors).mean()), 3),
                    "p95_abs_mm": round(float(np.percentile(np.abs(errors), 95)), 3),
                    "max_abs_mm": round(float(np.abs(errors).max()), 3),
                }
                for channel, errors in zip(MEASUREMENTS, delta.T, strict=True)
            },
        }
    return {"schema": "daz-forge-mesh-fidelity/1", "height_delta_mm": round(
        10 * float(np.ptp(_vertices(target)[:, 1]) - np.ptp(_vertices(source)[:, 1])), 3
    ), "regions": regions}
