"""Local lookup for stock anatomical grafts and the native G9 body join."""

from collections import Counter
import heapq

import numpy as np


_JOIN_WIDTH_CM = .15


def _triangles(geometry, uv_set, slots, *, exclude=()):
    groups = geometry["polygon_material_groups"]["values"]
    uv = np.asarray(uv_set["uvs"]["values"])
    overrides = {(p, v): t for p, v, t in uv_set["polygon_vertex_indices"]}
    for index, row in enumerate(geometry["polylist"]["values"]):
        group = groups[row[1]]
        if group not in slots or index in exclude:
            continue
        indices = row[2:]
        corners = uv[[overrides.get((index, v), v) for v in indices]]
        corners = corners - np.floor(corners.mean(axis=0))
        for i in range(1, len(indices) - 1):
            offsets = [0, i, i + 1]
            yield tuple(indices[j] for j in offsets), corners[offsets], slots[group]


class _Sampler:
    def __init__(self, points, triangles):
        from mathutils import Vector
        from mathutils.bvhtree import BVHTree

        if not triangles:
            raise ValueError("The graft calibration found no donor triangles.")
        self.points = [Vector(p) for p in points]
        self.rows = triangles
        self.tree = BVHTree.FromPolygons(self.points, [v for v, _, _ in triangles], all_triangles=True)
        self.uv = [tuple(Vector((u, v, 0)) for u, v in corners) for _, corners, _ in triangles]

    def sample(self, point):
        from mathutils import Vector
        from mathutils.geometry import barycentric_transform

        hit, _, index, distance = self.tree.find_nearest(Vector(point))
        if index is None:
            raise ValueError("A graft lookup vertex could not be projected.")
        vertices, _, slot = self.rows[index]
        uv = barycentric_transform(hit, *(self.points[i] for i in vertices), *self.uv[index])
        return np.asarray(uv[:2]), slot, distance


def _rim_distances(points, triangles, rim):
    neighbors = [{} for _ in points]
    for (a, b, c), _, _ in triangles:
        for i, j in ((a, b), (b, c), (c, a)):
            neighbors[i][j] = neighbors[j][i] = np.linalg.norm(points[i] - points[j])
    distance = np.full(len(points), np.inf)
    distance[rim] = 0
    queue = [(0, int(i)) for i in rim]
    heapq.heapify(queue)
    while queue:
        value, i = heapq.heappop(queue)
        if value != distance[i]:
            continue
        for j, cost in neighbors[i].items():
            if value + cost < distance[j]:
                distance[j] = value + cost
                heapq.heappush(queue, (distance[j], j))
    return distance


def _edges(vertices):
    a, b, c = vertices
    return (tuple(sorted(pair)) for pair in ((a, b), (b, c), (c, a)))


def _weld_segments(rest, target, visible, rim, parent):
    parent_by_graft = dict(zip(rim, parent, strict=True))
    counts = Counter(edge for row, _, _ in target for edge in _edges(row))
    weld = {tuple(sorted((parent_by_graft[a], parent_by_graft[b])))
            for (a, b), count in counts.items() if count == 1 and a in parent_by_graft and b in parent_by_graft}
    segments = {}
    for vertices, _, _ in visible:
        for a, b in _edges(vertices):
            if (a, b) not in weld:
                continue
            other, = set(vertices) - {a, b}
            start, end, inside = rest[[a, b, other]]
            span = end - start
            span_squared = span @ span
            if span_squared <= 1e-12:
                continue
            tangent = inside - start
            outward = tangent - span * (tangent @ span / span_squared)
            length = np.linalg.norm(outward)
            if length > 1e-6:
                segments[a, b] = (start, span, span_squared, outward / length)
    if not weld or segments.keys() != weld:
        raise ValueError("The graft weld has no complete matching boundary on the visible body.")
    return tuple(segments.values())


def _body_blend(points, segments):
    nearest = np.full(len(points), np.inf)
    at_rim = np.zeros_like(points)
    outward = np.zeros_like(points)
    for start, span, span_squared, direction in segments:
        t = np.clip(np.einsum("ij,j->i", points - start, span) / span_squared, 0, 1)
        on_segment = start + t[:, None] * span
        delta = points - on_segment
        squared = np.einsum("ij,ij->i", delta, delta)
        take = squared < nearest
        nearest[take], at_rim[take], outward[take] = squared[take], on_segment[take], direction
    distance = np.sqrt(nearest)
    amount = 1 - np.clip(distance / _JOIN_WIDTH_CM, 0, 1)
    opacity = _encode(amount * amount * (3 - 2 * amount))
    active = opacity != 0
    # Mirror inward distance onto the visible side rather than repeating the edge texel.
    return opacity, at_rim[active] + distance[active, None] * outward[active]


def _texels(corners, size):
    triangle = corners * size - .5
    low = np.maximum(np.ceil(triangle.min(axis=0)).astype(int), 0)
    high = np.minimum(np.floor(triangle.max(axis=0)).astype(int), size - 1)
    if any(high < low):
        return None
    one, two = triangle[1:] - triangle[0]
    den = one[0] * two[1] - one[1] * two[0]
    if abs(den) < 1e-8:
        return None
    x, y = np.meshgrid(np.arange(low[0], high[0] + 1), np.arange(low[1], high[1] + 1))
    dx, dy = x - triangle[0, 0], y - triangle[0, 1]
    a = (dx * two[1] - dy * two[0]) / den
    b = (one[0] * dy - one[1] * dx) / den
    take = (a >= -1e-7) & (b >= -1e-7) & (a + b <= 1 + 1e-7)
    return y[take], x[take], np.column_stack((1 - a[take] - b[take], a[take], b[take]))


def _encode(values):
    return np.rint(np.clip(values, 0, 1) * 65535).astype(np.uint16)


def _pad(ids, fields, count):
    for _ in range(count):
        previous = ids.copy()
        for dest, src in (
            ((slice(1, None), slice(None)), (slice(None, -1), slice(None))),
            ((slice(None, -1), slice(None)), (slice(1, None), slice(None))),
            ((slice(None), slice(1, None)), (slice(None), slice(None, -1))),
            ((slice(None), slice(None, -1)), (slice(None), slice(1, None))),
        ):
            take = (ids[dest] == 0) & (previous[src] != 0)
            ids[dest][take] = previous[src][take]
            for field in fields:
                field[dest][take] = field[src][take]


def _pad_male_graft(ids, fields):
    # DAZ's subdivided UVs can extend past the base raster near the island edges.
    # Leave enough valid samples there for subdivision and texture filtering.
    pixels = max(2, ids.shape[0] // 128)
    _pad(ids, fields, pixels)
    return pixels


def bake_anatomy(path, size, src_coords, dst_geo, dst_uv, rest, fitted, anatomy, *, refinements=None):
    src, src_atlas, dst, dst_atlas = anatomy
    graft, native = (np.asarray(geo["vertices"]["values"], dtype=float) for geo in (src, dst))
    src_pairs, dst_pairs = (np.asarray(geo["graft"]["vertex_pairs"]["values"], dtype=int) for geo in (src, dst))
    graft[src_pairs[:, 0]] = src_coords[src_pairs[:, 1]]
    # Match the graft interior by bounds, then pin and blend toward the actual fitted rim.
    broad = (native - native.min(0)) * (np.ptp(graft, axis=0) / np.ptp(native, axis=0)) + graft.min(0)
    rim, parent = dst_pairs.T
    dist = np.linalg.norm(native[:, None] - native[rim], axis=2)
    weights = 1 / np.maximum(dist, .01) ** 3
    delta = fitted[parent] - broad[rim]
    broad += (weights @ delta / weights.sum(1, keepdims=True)) * np.maximum(1 - dist.min(1) / 5, 0)[:, None] ** 2
    broad[rim] = fitted[parent]
    native[rim] = rest[parent]
    # Interior samples must never substitute a nearby torso or leg for the graft.
    source = _Sampler(graft, list(_triangles(src, src_atlas, {"Genitalia": 1})))
    target = list(_triangles(dst, dst_atlas, {"Genitalia": 1}))
    hidden = set(dst["graft"]["hidden_polys"]["values"])
    rim_parents = set(parent)
    visible = [row for row in _triangles(dst_geo, dst_uv, {"Body": 1}, exclude=hidden)
               if rim_parents.intersection(row[0])]
    body = _Sampler(rest, visible)
    segments = _weld_segments(rest, target, visible, rim, parent)
    mapped = [source.sample(point) for point in broad]
    distance = _rim_distances(native, target, rim)

    ids = np.zeros((size, size), dtype=np.uint8)
    uv = np.zeros((size, size, 2), dtype=np.uint16)
    body_uv = np.zeros_like(uv)
    mix = np.zeros_like(ids, dtype=np.uint16)
    for vertices, corners, _ in target:
        result = _texels(corners, size)
        if result is None:
            continue
        y, x, bary = result
        if not y.size:
            continue
        rows = [mapped[v] for v in vertices]
        coords = np.asarray([row[0] for row in rows])
        slots = [row[1] for row in rows]
        if len(set(slots)) == 1 and np.max(np.ptp(coords, axis=0)) < .12:
            uv[y, x], ids[y, x] = _encode(bary @ coords), slots[0]
        else:
            for iy, ix, point in zip(y, x, bary @ broad[list(vertices)], strict=True):
                coords_at_point, slot, _ = source.sample(point)
                uv[iy, ix], ids[iy, ix] = _encode(coords_at_point), slot
        if min(distance[list(vertices)]) <= _JOIN_WIDTH_CM:
            opacity, points = _body_blend(bary @ native[list(vertices)], segments)
            mix[y, x] = opacity
            active = opacity != 0
            if active.any():
                body_uv[y[active], x[active]] = _encode([body.sample(point)[0] for point in points])
    covered = np.count_nonzero(ids)
    fraction = np.count_nonzero(ids == 1) / max(covered, 1)
    p95 = float(np.percentile([row[2] for row in mapped], 95))
    if fraction < .25 or p95 > 2 or not np.count_nonzero(mix):
        raise ValueError(f"Graft alignment did not pass QA ({fraction:.1%} graft donors, {p95:.2f} cm p95).")
    padding = _pad_male_graft(ids, (uv, body_uv, mix))
    payload = {"uv": uv, "source_id": ids, "body_uv": body_uv, "body_mix": mix}
    qa = {"surface_texels": int(covered), "graft_donor_fraction": fraction,
          "distance_p95_cm": p95, "padding_px": padding}
    if refinements is not None:
        payload.update(refinements)
        for stage in ("rim", "fold", "body"):
            qa[f"{stage}_texels"] = int(np.count_nonzero(payload[f"{stage}_mix"]))
    np.savez_compressed(path, **payload)
    return qa
