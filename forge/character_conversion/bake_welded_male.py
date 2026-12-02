"""Stock male graft refinements, derived solely from locally installed meshes."""

from collections import defaultdict, deque

import bpy
import numpy as np

from forge.character_conversion.bake_anatomy import (
    _Sampler, _encode, _pad_male_graft, _rim_distances, _texels, _triangles, _weld_segments,
)
from forge.character_conversion.bake_welded_female import body_deformation, make_donor, welded


_FOLD_GROUPS = {"gen3", "gen4", "gen5", "gen6"}
_TARGET_RINGS = [5, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 21]
_SOURCE_RINGS = [5, 8, 9, 10, 11, 11.65, 12, 13, 14, 15, 15.55, 16, 18.5]


def _smooth(value):
    value = np.clip(value, 0, 1)
    return value**2 * (3 - 2 * value)


def _rim_chart(mesh, graft, boundary):
    by_uv_edge = defaultdict(list)
    seeds = set()
    layer = mesh.uv_layers.active.data
    for triangle in graft:
        for i, j in ((0, 1), (1, 2), (2, 0)):
            edge = tuple(sorted((triangle.vertices[i], triangle.vertices[j])))
            uv_edge = tuple(sorted(tuple(np.round(layer[triangle.loops[k]].uv[:], 6)) for k in (i, j)))
            by_uv_edge[(edge, uv_edge)].append(triangle.index)
            if edge in boundary:
                seeds.add(triangle.index)
    neighbors = defaultdict(set)
    for connected in by_uv_edge.values():
        for triangle in connected:
            neighbors[triangle].update(connected)
    reached = seeds.copy()
    pending = list(seeds)
    while pending:
        adjacent = neighbors[pending.pop()] - reached
        reached.update(adjacent)
        pending.extend(adjacent)
    return reached


def _interpolate_donors(y, x, bary, vertices, positions, hits, lookup, uv, ids):
    match = [hits[i] for i in vertices]
    coords = np.array([row[0] for row in match])
    if len({row[1] for row in match}) == 1 and np.max(np.ptp(coords, axis=0)) < .12:
        uv[y, x], ids[y, x] = _encode(bary @ coords), match[0][1]
    else:
        samples = [lookup(p) for p in bary @ positions[list(vertices)]]
        uv[y, x] = _encode([row[0] for row in samples])
        ids[y, x] = [row[1] for row in samples]


def _rim_maps(source_mesh, target_mesh, size):
    target_mesh.calc_loop_triangles()
    source_mesh.calc_loop_triangles()
    graft = [triangle for triangle in target_mesh.loop_triangles if triangle.material_index == 1]
    graft_edges = {e for p in target_mesh.polygons if p.material_index == 1 for e in p.edge_keys}
    body_edges = {e for p in target_mesh.polygons if p.material_index == 2 for e in p.edge_keys}
    boundary = graft_edges & body_edges
    if len(boundary) != 200:
        raise ValueError("Unexpected evaluated G9 male graft weld.")
    rim = sorted({v for edge in boundary for v in edge})
    chart = _rim_chart(target_mesh, graft, boundary)
    points = np.array([v.co[:] for v in target_mesh.vertices])
    graft_rows = [(tuple(triangle.vertices), None, 1) for triangle in graft]
    distance = _rim_distances(points, graft_rows, rim)
    layer = target_mesh.uv_layers.active.data
    boundary_vertices = set(rim)
    triangles = [
        (tuple(t.vertices), np.array([layer[i].uv[:] for i in t.loops]), 2)
        for t in target_mesh.loop_triangles
        if t.material_index == 2 and any(v in boundary_vertices for v in t.vertices)
    ]
    segments = _weld_segments(points, graft_rows, triangles, rim, rim)
    body = _Sampler(points, triangles)
    relevant = [t for t in graft if t.index in chart and min(distance[list(t.vertices)]) < 2]
    vertices = np.unique([v for t in relevant for v in t.vertices])
    lower, upper = points[vertices].min(axis=0), points[vertices].max(axis=0)
    donor = make_donor(source_mesh, lower - 2.5, upper + 2.5)
    hits = {v: donor(points[v]) for v in vertices}
    ids = np.zeros((size, size), np.uint8)
    protected, body_ids = np.zeros_like(ids), np.zeros_like(ids)
    uv = np.zeros((size, size, 2), np.uint16)
    body_uv = np.zeros_like(uv)
    mix = np.zeros((size, size), np.uint16)
    body_mix = np.zeros_like(mix)
    for triangle in graft:
        vs = list(triangle.vertices)
        if triangle.index in chart and min(distance[vs]) >= 2:
            continue
        result = _texels(np.array([layer[i].uv[:] for i in triangle.loops]), size)
        if result is None:
            continue
        y, x, bary = result
        if triangle.index not in chart:
            protected[y, x] = 1
            continue
        d = bary @ distance[vs]
        take = d < 2
        iy, ix = y[take], x[take]
        if not iy.size:
            continue
        _interpolate_donors(iy, ix, bary[take], vs, points, hits, donor, uv, ids)
        mix[iy, ix] = _encode(_smooth((2 - d[take]) / 1.2))
        weight = _encode(_smooth((.85 - d) / .73))
        take = weight != 0
        if not take.any():
            continue
        p = bary[take] @ points[vs]
        closest = np.full(len(p), np.inf)
        sample_points = np.zeros_like(p)
        for start, span, square_span, toward_body in segments:
            t = np.clip((p - start) @ span / square_span, 0, 1)
            onto = start + t[:, None] * span
            square = ((p - onto)**2).sum(axis=1)
            pick = square < closest
            closest[pick] = square[pick]
            sample_points[pick] = onto[pick] + d[take][pick, None] * toward_body
        iy, ix = y[take], x[take]
        body_uv[iy, ix] = _encode([body.sample(p)[0] for p in sample_points])
        body_mix[iy, ix], body_ids[iy, ix] = weight[take], 1
    _pad_male_graft(ids, (uv, mix))
    _pad_male_graft(body_ids, (body_uv, body_mix))
    for opacity in (mix, body_mix):
        opacity[protected != 0] = 0
    ids[mix == 0] = 0
    if not np.any(ids == 2) or not np.any(body_mix == 65535):
        raise ValueError("The evaluated male graft did not reach the body donor.")
    return {"rim_uv": uv, "rim_ids": ids, "rim_mix": mix, "body_uv": body_uv, "body_mix": body_mix}


def _ring_parameter(geometry, uv, *, target):
    face_groups = geometry["polygon_groups"]["values"]
    groups = [face_groups[r[0]] for r in geometry["polylist"]["values"]]
    edges, neighbors = defaultdict(set), defaultdict(set)
    for name, row in zip(groups, geometry["polylist"]["values"], strict=True):
        vertices = row[2:]
        for a, b in zip(vertices, vertices[1:] + vertices[:1]):
            edges[tuple(sorted((a, b)))].add(name)
            if name in _FOLD_GROUPS:
                neighbors[a].add(b)
                neighbors[b].add(a)
    seed = {v for edge, names in edges.items() if names == {"gen2", "gen3"} for v in edge}
    coords = np.asarray(geometry["vertices"]["values"])
    hops = np.full(len(coords), -1, dtype=int)
    hops[list(seed)] = 0
    pending = deque(sorted(seed))
    while pending:
        a = pending.popleft()
        for b in neighbors[a]:
            if hops[b] < 0:
                hops[b] = hops[a] + 1
                pending.append(b)
    if (len(seed), int(hops.max())) != ((26, 28) if target else (24, 25)):
        raise ValueError("Unsupported stock graft fold topology.")
    reference = coords[(hops >= 7) & (hops <= 16), 1]
    angle = np.arctan2(coords[:, 1] - (reference.min() + reference.max()) / 2, coords[:, 0])
    axial = np.interp(hops, _TARGET_RINGS, _SOURCE_RINGS) if target else hops
    points = np.column_stack((3 * np.cos(angle), 3 * np.sin(angle), axial * .35))
    rows = list(_triangles(geometry, uv, {"Genitalia": 1},
                           exclude={i for i, name in enumerate(groups) if name not in _FOLD_GROUPS}))
    return points, hops, rows


def _fold_maps(size, anatomy, rim_opacity):
    source, sh, triangles = _ring_parameter(*anatomy[:2], target=False)
    target, th, destination = _ring_parameter(*anatomy[2:], target=True)
    sampler = _Sampler(source, [r for r in triangles if sh[list(r[0])].max() >= 5 and sh[list(r[0])].min() <= 19])
    lookup = sampler.sample
    hits = {v: lookup(target[v]) for v in np.flatnonzero((th >= 5) & (th <= 21))}
    uv = np.zeros((size, size, 2), np.uint16)
    ids = np.zeros((size, size), np.uint8)
    mix = np.zeros((size, size), np.uint16)
    for vertices, corners, _ in destination:
        hops = th[list(vertices)]
        if hops.min() < 5 or hops.max() > 21:
            continue
        result = _texels(corners, size)
        if result is None:
            continue
        y, x, bary = result
        phase = bary @ hops
        opacity = _encode(_smooth(np.minimum((phase - 6) / 3, (20 - phase) / 4)))
        take = opacity > 0
        if not take.any():
            continue
        iy, ix = y[take], x[take]
        _interpolate_donors(iy, ix, bary[take], vertices, target, hits, lookup, uv, ids)
        mix[iy, ix] = opacity[take]
    _pad_male_graft(ids, (uv, mix))
    mix[rim_opacity != 0] = 0
    ids[mix == 0] = 0
    return {"fold_uv": uv, "fold_ids": ids, "fold_mix": mix}


def bake_male_maps(size, src, src_uv, dst, dst_uv, rest, fitted, anatomy, body_slot):
    src_graft, src_graft_uv, dst_graft, dst_graft_uv = anatomy
    source_zones = dict.fromkeys(src["polygon_material_groups"]["values"], 0)
    target_zones = dict.fromkeys(dst["polygon_material_groups"]["values"], 0)
    source_zones[body_slot] = target_zones["Body"] = 2
    start = welded("Source graft calibration", src, src_uv, src["vertices"]["values"], source_zones,
                   src_graft, src_graft_uv, src_graft["vertices"]["values"])
    coords = body_deformation(rest, fitted, dst, dst_graft)
    end = welded("Target graft calibration", dst, dst_uv, fitted, target_zones, dst_graft, dst_graft_uv, coords)
    try:
        bpy.context.view_layer.update()
        deps = bpy.context.evaluated_depsgraph_get()
        sm, tm = (o.evaluated_get(deps) for o in (start, end))
        try:
            result = _rim_maps(sm.to_mesh(), tm.to_mesh(), size)
        finally:
            sm.to_mesh_clear()
            tm.to_mesh_clear()
    finally:
        for obj in (start, end):
            mesh = obj.data
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(mesh)
    return result | _fold_maps(size, anatomy, result["rim_mix"])
