"""Local color and lighting continuity at the stock G9 male graft UV split."""

from collections import defaultdict

import numpy as np

from .regions import rasterize_regions
from .uv_seams import boundary_lookup


INTERNAL_CHANNELS = frozenset({
    "diffuse", "Translucency Color", "Ambient Occlusion Weight", "Specular Lobe 1 Roughness",
})


def smooth(value):
    value = np.clip(value, 0, 1)
    return value**2 * (3 - 2 * value)


def split_edges(geometry, tex):
    points, rows = np.asarray(tex["uvs"]["values"]), defaultdict(list)
    overrides = {(f, v): i for f, v, i in tex["polygon_vertex_indices"]}
    for i, (_, _, *vertices) in enumerate(geometry["polylist"]["values"]):
        uv = points[[overrides.get((i, v), v) for v in vertices]]
        uv = uv - np.floor(uv.mean(axis=0))
        for j, v in enumerate(vertices):
            k = (j + 1) % len(vertices)
            w = vertices[k]
            rows[tuple(sorted((v, w)))].append((uv[[j, k] if v < w else [k, j]], uv.mean(axis=0), i))
    return rows


def paired_stock_split(geometry, tex):
    if (len(geometry["vertices"]["values"]), len(geometry["polylist"]["values"])) != (1516, 1490):
        raise ValueError("The graft topology does not match the calibrated stock G9 male graft.")
    left, right, neighbors = [], [], defaultdict(set)
    for rows in split_edges(geometry, tex).values():
        if len(rows) != 2:
            continue
        a, b = rows
        if np.allclose(a[0], b[0], atol=1e-6, rtol=0):
            neighbors[a[2]].add(b[2])
            neighbors[b[2]].add(a[2])
            continue
        a, b = sorted(rows, key=lambda row: row[0].mean(axis=0)[0], reverse=True)
        for selected, target, donor, mirrored in ((right, a, b, False), (left, b, a, True)):
            u, v = target[0].mean(axis=0)
            donor_u = donor[0].mean(axis=0)[0]
            if mirrored:
                u, donor_u = 1 - u, 1 - donor_u
            if .82 < u < .991 and .49 < v < .652 and .53 < donor_u < .70:
                selected.append((target, donor))
    if len(left) != len(right) or not 8 <= len(left) <= 11:
        raise ValueError("The stock graft UV split does not match the calibrated charts.")
    pairs = left + right
    faces = {target[2] for target, _ in pairs}
    pending = list(faces)
    while pending:
        adjacent = neighbors[pending.pop()] - faces
        faces.update(adjacent)
        pending.extend(adjacent)
    if any(donor[2] in faces for _, donor in pairs):
        raise ValueError("The stock graft UV split does not separate the two charts.")
    return pairs, faces


def internal_layout(geometry, tex, size):
    pairs, faces = paired_stock_split(geometry, tex)
    footprint = rasterize_regions(geometry, tex, {"Genitalia": 1}, size) != 0
    chart = dict(geometry, polygon_material_groups={"values": ["Other", "Selected"]},
                 polylist={"values": [[r[0], int(i in faces), *r[2:]]
                                      for i, r in enumerate(geometry["polylist"]["values"])]})
    selected = rasterize_regions(chart, tex, {"Selected": 1}, size) != 0
    edges = np.array([[np.vstack((edge, center)) for edge, center, _ in p] for p in pairs], dtype=np.float32)
    return {"internal_pairs": edges, "internal_mask": footprint.astype(np.uint8) + selected}


def prepare_internal_join(edges, mask, size):
    if size != len(mask):
        axis = np.minimum(((np.arange(size) + .5) * len(mask) / size).astype(int), len(mask) - 1)
        mask = mask[axis[:, None], axis]
    footprint, selected = mask != 0, mask == 2
    pairs = [((a[:2], a[2]), (b[:2], b[2])) for a, b in edges]
    ratio = size / 2048
    limits = {"width": max(4, round(132 * ratio)), "padding": max(2, round(16 * ratio))}
    (y, x), donor_uv, donor_in, _ = boundary_lookup([(b, a) for a, b in pairs], selected, **limits)
    _, here_uv, here_in, _ = boundary_lookup([(a, a) for a, _ in pairs], selected, **limits)
    distance = np.linalg.norm((np.column_stack((x, y)) + .5) - here_uv * size, axis=1) / ratio
    vertical = here_uv[:, 1]
    weight = smooth((132 - distance) / 88) * smooth((vertical - .478) / .024) * smooth((.655 - vertical) / .03)
    valid = (weight > 0) & ~(footprint[y, x] & ~selected[y, x])
    return ((y[valid], x[valid]), (donor_uv[valid], donor_in[valid]),
            (here_uv[valid], here_in[valid]), weight[valid], distance[valid])


def match_internal_join(pixels, field, *, color, protected=None):
    """Change low-frequency levels on one chart, leaving its texture detail in place."""
    from .atlas import _srgb, sample

    (y, x), donor, here, weight, distance = field
    take = pixels[y, x, 3] >= .995
    if protected is not None:
        take &= ~protected
    if not take.any():
        return
    size = len(pixels)
    ratio = size / 2048
    shrink = min(max(1, round(8 * ratio)), size)
    if size % shrink:
        shrink = 1
    small = size // shrink
    low = np.empty((small, small, 4), dtype=np.float32)
    for j in range(small):
        block = pixels[j*shrink:(j+1)*shrink]
        rgb = _srgb(block) if color else block[..., :3]
        low[j, :, :3] = rgb.reshape(shrink, small, shrink, 3).mean(axis=(0, 2))
        low[j, :, 3] = block[..., 3].reshape(shrink, small, shrink).mean(axis=(0, 2))
    y, x = y[take], x[take]
    distance = distance[take]
    reference = np.clip(distance * .52 + 3, 7, 49)
    results = []
    for (uv, direction), offset in ((donor, reference), (here, distance)):
        uv, direction = uv[take], direction[take]
        results.append(np.mean([sample(low, uv + np.clip(offset + j, 6, 112)[:, None] * direction / 2048)
                                for j in (-2, 1, 4)], axis=0))
    source, original = results
    valid = (source[:, 3] >= .995) & (original[:, 3] >= .995)
    y, x = y[valid], x[valid]
    active = pixels[y, x]
    base = _srgb(active) if color else active[:, :3]
    delta = (source[valid, :3] - original[valid, :3]) * weight[take][valid, None]
    rgb = np.clip(base + delta, 0, 1)
    if color:
        rgb = np.where(rgb <= .04045, rgb / 12.92, ((rgb + .055) / 1.055) ** 2.4) * active[:, 3:4]
    pixels[y, x, :3] = rgb
