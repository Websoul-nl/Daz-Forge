"""Local color and lighting continuity at internal graft texture joins."""

from collections import defaultdict
from dataclasses import dataclass

import numpy as np

from .regions import rasterize_regions
from .uv_seams import boundary_lookup


INTERNAL_CHANNELS = frozenset({
    "diffuse", "Translucency Color", "Ambient Occlusion Weight", "Specular Lobe 1 Roughness",
})


@dataclass(frozen=True)
class FittedJoin:
    coverage: np.ndarray
    blocks: np.ndarray
    radius: int
    texels: tuple[np.ndarray, np.ndarray]
    uv: np.ndarray
    weight: np.ndarray


def fitted_weld_weights(coverage, mapped):
    """Keep the original seam and padding, then fade into the registered fit."""
    size = len(coverage)
    margin, fade = max(1, size // 128), max(1, size // 64)
    mix = np.zeros(coverage.shape, np.uint16)
    mix[mapped & ~coverage] = 65535
    remaining = coverage.copy()
    for depth in range(margin + fade):
        inner = np.zeros_like(remaining)
        inner[1:-1, 1:-1] = (remaining[1:-1, 1:-1] & remaining[:-2, 1:-1] & remaining[2:, 1:-1]
                              & remaining[1:-1, :-2] & remaining[1:-1, 2:])
        if depth < margin:
            alpha = 1
        else:
            t = (margin + fade - depth) / (fade + 1)
            alpha = t*t*(3 - 2*t)
        mix[remaining & ~inner] = round(alpha * 65535)
        remaining = inner
        if not remaining.any():
            break
    return mix


def _block_sum(values, blocks):
    rows = np.add.reduceat(values, blocks, axis=0, dtype=np.float32)
    return np.add.reduceat(rows, blocks, axis=1, dtype=np.float32)


def _box_sum(values, radius):
    padding = ((radius + 1, radius),) * 2 + ((0, 0),) * (values.ndim - 2)
    integral = np.pad(values, padding).cumsum(axis=0, dtype=np.float64).cumsum(axis=1)
    width = 2 * radius + 1
    return integral[width:, width:] - integral[:-width, width:] - integral[width:, :-width] + integral[:-width, :-width]


def prepare_fitted_join(ids, coverage, *, body_slot):
    """Find a narrow mixed-donor band, excluding the actual UV island rim."""
    from .atlas import sample

    coverage = coverage & (ids != 0)
    size = len(ids)
    stride = max(1, round(size / 512))
    blocks = np.arange(0, size, stride)
    radius = max(1, round(size / (80 * stride)))
    count = _block_sum(coverage, blocks)
    counts = _box_sum(count, radius)
    body = _box_sum(_block_sum(coverage & (ids == body_slot), blocks), radius)
    fraction = np.divide(body, counts, out=np.zeros_like(body), where=counts > 0)
    weight = smooth(np.minimum(fraction, 1 - fraction) / .4)

    # Reserve several full blocks for the weld and its texture filtering.
    widths = np.diff(np.append(blocks, size))
    full = count == widths[:, None] * widths
    guard = max(2, round(size / (100 * stride))) + 2
    safe = _box_sum(full, guard) == (2 * guard + 1)**2
    weight *= _box_sum(safe, 1) / 9

    axis = np.arange(size) // stride
    nearby = _box_sum(weight > 0, 1) > 0
    y, x = np.nonzero(coverage & nearby[axis[:, None], axis])
    uv = (np.column_stack((x, y)).astype(np.float32) + .5) / (stride * len(blocks))
    opacity = sample(weight.astype(np.float32)[..., None], uv).astype(np.float32)
    keep = opacity[:, 0] > 0
    return FittedJoin(coverage, blocks, radius, (y[keep], x[keep]), uv[keep], opacity[keep])


def blend_fitted_join(pixels, field):
    """Feather the baked RGB across the donor transition, preserving coverage."""
    from .atlas import sample

    y, x = field.texels
    if not len(x):
        return
    blocks = field.blocks
    coarse = np.empty((len(blocks), len(blocks), 4), dtype=np.float32)
    for i, (start, end) in enumerate(zip(blocks, np.append(blocks[1:], len(pixels)), strict=True)):
        summed = np.where(field.coverage[start:end, :, None], pixels[start:end], 0).sum(axis=0)
        coarse[i] = np.add.reduceat(summed, blocks, axis=0)
    low = sample(_box_sum(coarse, field.radius).astype(np.float32), field.uv)
    rgb = np.divide(low[:, :3], low[:, 3:4], out=np.zeros_like(low[:, :3]), where=low[:, 3:4] > 0)
    alpha = pixels[y, x, 3:4]
    pixels[y, x, :3] = pixels[y, x, :3] * (1 - field.weight) + rgb * field.weight * alpha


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


def match_internal_edge(pixels, field, *, protected=None):
    """Make the two UV charts agree at the edge, with a narrow interior fade."""
    from .atlas import sample

    (y, x), (partner, inward), _, weight, distance = field
    amount = weight * smooth((38 - distance) / 34)
    take = (amount > 0) & (pixels[y, x, 3] >= .995)
    if protected is not None:
        take &= ~protected
    if not take.any():
        return
    offset = np.clip(distance[take], 1.5, 12) / 2048
    paired = sample(pixels, partner[take] + offset[:, None] * inward[take])
    valid = paired[:, 3] >= .995
    y, x = y[take][valid], x[take][valid]
    opacity = amount[take][valid, None].astype(np.float32)
    # Keep the opposite chart and the body-weld layer unchanged.
    rgb = paired[valid, :3] * (pixels[y, x, 3:4] / paired[valid, 3:4])
    pixels[y, x, :3] = pixels[y, x, :3] * (1 - opacity) + rgb * opacity
