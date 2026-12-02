"""Build the female graft lookup on the evaluated, fitted welded surface."""

import bpy
import numpy as np
from mathutils import Vector
from mathutils.bvhtree import BVHTree
from mathutils.geometry import barycentric_transform

from forge.character_conversion.bake_anatomy import _encode, _pad, _texels


def polygons(geometry, uv, allowed, hidden):
    values = np.array(uv['uvs']['values'])
    overrides = {(p, v): index for p, v, index in uv['polygon_vertex_indices']}
    groups = geometry['polygon_material_groups']['values']
    for index, (_, group, *corners) in enumerate(geometry['polylist']['values']):
        zone = groups[group]
        if zone not in allowed or index in hidden:
            continue
        inner = values[[overrides.get((index, v), v) for v in corners]]
        yield corners, inner - np.floor(inner.mean(axis=0)), allowed[zone]


def body_deformation(vertices, fit, geometry, graft):
    faces = [row[2:] for row in geometry['polylist']['values']]
    triangles = [(row[0], row[i], row[i+1]) for row in faces for i in range(1, len(row)-1)]
    points = list(map(Vector, vertices))
    delta = list(map(Vector, fit-vertices))
    tree = BVHTree.FromPolygons(points, triangles, all_triangles=True)
    result = []
    for pt in map(Vector, graft['vertices']['values']):
        hit, _, index, _ = tree.find_nearest(pt)
        ids = triangles[index]
        result.append(tuple(pt + barycentric_transform(hit, *(points[i] for i in ids), *(delta[i] for i in ids))))
    return np.asarray(result)


def welded(name, geo, uv, body, selected, graft, graft_uv, coords):
    vertices = list(map(tuple, body))
    pairs = dict(graft['graft']['vertex_pairs']['values'])
    binding = []
    for i, pt in enumerate(coords):
        if i not in pairs:
            binding.append(len(vertices))
            vertices.append(tuple(pt))
        else:
            binding.append(pairs[i])
    hidden = set(graft['graft']['hidden_polys']['values'])
    rows = list(polygons(geo, uv, selected, hidden))
    rows.extend(([binding[i] for i in vs], tex, group)
                for vs, tex, group in polygons(graft, graft_uv, {'Genitalia': 1}, set()))
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices, [], [vs for vs, _, _ in rows])
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    for material in ('Unused', 'Graft', 'Body'):
        mesh.materials.append(bpy.data.materials.new(f'{name}-{material}'))
    tex = mesh.uv_layers.new(name='Native')
    for polygon, (_, uv_values, group) in zip(mesh.polygons, rows, strict=True):
        polygon.material_index = group
        for index, value in zip(polygon.loop_indices, uv_values, strict=True):
            tex.data[index].uv = value
    mod = obj.modifiers.new('Welded surface', 'SUBSURF')
    mod.levels = mod.render_levels = 2
    return obj


def make_donor(mesh, low, high):
    points = [v.co.copy() for v in mesh.vertices]
    rows = [t for t in mesh.loop_triangles if t.material_index in (1, 2)
            and all(low[i] <= sum(points[v][i] for v in t.vertices)/3 <= high[i] for i in range(3))]
    faces = [tuple(t.vertices) for t in rows]
    uvs = [tuple(Vector((*mesh.uv_layers.active.data[i].uv, 0)) for i in t.loops) for t in rows]
    assert rows
    tree = BVHTree.FromPolygons(points, faces, all_triangles=True)

    def sample(value):
        hit, _, index, _ = tree.find_nearest(Vector(value))
        if index is None:
            raise ValueError('No donor for the fitted point')
        uv = barycentric_transform(hit, *(points[i] for i in faces[index]), *uvs[index])
        return uv[:2], rows[index].material_index

    return sample


def bake_welded_female(out, size, src, src_uv, dst, dst_uv, fit, anatomy, body_slot):
    src_graft, src_graft_uv, dst_graft, dst_graft_uv = anatomy
    body, rest = (np.asarray(g['vertices']['values']) for g in (src, dst))
    fit = np.asarray(fit, dtype=float)
    if fit.shape != rest.shape or not np.isfinite(fit).all() or np.max(np.abs(fit - rest)) < .01:
        raise ValueError("Female AE needs a fitted Genesis 9 mesh, not an unchanged base mesh.")
    coords = body_deformation(rest, fit, dst, dst_graft)
    src_zones = dict.fromkeys(src['polygon_material_groups']['values'], 0)
    src_zones[body_slot] = 2
    dst_zones = dict.fromkeys(dst['polygon_material_groups']['values'], 0)
    # Keep all skin geometry in the subdivision even where it is not a donor.
    src_obj = welded('Welded source', src, src_uv, body, src_zones, src_graft,
                     src_graft_uv, src_graft['vertices']['values'])
    dst_obj = welded('Welded fitted target', dst, dst_uv, fit, dst_zones, dst_graft,
                     dst_graft_uv, coords)
    bpy.context.view_layer.update()
    deps = bpy.context.evaluated_depsgraph_get()
    src_eval, dst_eval = (o.evaluated_get(deps) for o in (src_obj, dst_obj))
    sm, tm = src_eval.to_mesh(), dst_eval.to_mesh()
    for mesh in (sm, tm):
        mesh.calc_loop_triangles()
    target = [t for t in tm.loop_triangles if t.material_index == 1]
    points = np.array([v.co[:] for v in tm.vertices])
    target_points = points[np.unique([i for t in target for i in t.vertices])]
    lookup = make_donor(sm, target_points.min(axis=0)-2.5, target_points.max(axis=0)+2.5)
    vertex_hits = {i: lookup(points[i]) for i in {v for t in target for v in t.vertices}}
    coords = np.zeros((size,size,2),dtype=np.uint16)
    ids = np.zeros((size,size),dtype=np.uint8)
    for t in target:
        corners = np.array([tm.uv_layers.active.data[i].uv[:] for i in t.loops])
        result = _texels(corners,size)
        if result is None:
            continue
        y,x,bary = result
        if not len(x):
            continue
        hits = [vertex_hits[i] for i in t.vertices]
        donor_uv = np.array([p for p,_ in hits])
        if len({slot for _,slot in hits}) == 1 and np.max(np.linalg.norm(donor_uv-donor_uv[0],axis=1)) < .1:
            coords[y,x],ids[y,x] = _encode(bary@donor_uv),hits[0][1]
        else:
            for iy,ix,p in zip(y,x,bary@points[list(t.vertices)],strict=True):
                pos,slot = lookup(p)
                coords[iy,ix],ids[iy,ix] = _encode(pos),slot
    coverage = ids>0
    covered = np.count_nonzero(coverage)
    adjacent = np.count_nonzero(ids == 2)
    if covered < .2 * size * size or adjacent >= .5 * covered:
        raise ValueError("The fitted female graft did not pass donor coverage checks.")
    _pad(ids,(coords,),max(2, size * 24 // 4096))
    np.savez_compressed(out,uv=coords,source_id=ids,coverage=coverage)
    src_eval.to_mesh_clear()
    dst_eval.to_mesh_clear()
    return {"surface_texels": int(covered), "adjacent_body_texels": int(adjacent), "mapping": "fitted-welded"}
