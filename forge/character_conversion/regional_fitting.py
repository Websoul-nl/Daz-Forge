"""Previously validated local pelvis, thigh, and knee fitting kernels.

The surface queries run in Blender. Calibration and character meshes are
always supplied by the caller; this module has no DAZ or scratch paths.
"""

from collections import defaultdict

import numpy as np

from forge.character_conversion.shape_transfer import _edges as edges
from forge.character_conversion.shape_transfer import _triangles as triangles
from forge.material_converter.pbr_presets import read_dson


def graph_for(faces):
    graph = defaultdict(set)
    for a, b in edges(faces):
        graph[a].add(b)
        graph[b].add(a)
    return graph


def distances_mm(query, target, tri):
    from mathutils import Vector

    tree = _bvh(target, tri)
    return 10 * np.asarray([tree.find_nearest(Vector(p))[3] for p in query])


def lengths(v):
    return np.linalg.norm(v, axis=-1)


def unit(v):
    return v / lengths(v)[..., None].clip(1e-12)


def normals(v, tris):
    abc = v[tris]
    cross = np.cross(abc[:, 1] - abc[:, 0], abc[:, 2] - abc[:, 0])
    vertex = np.zeros_like(v)
    for axis in range(3):
        np.add.at(vertex, tris[:, axis], cross)
    return unit(cross), unit(vertex)


def vertex_rings(graph, seeds, count):
    ring = set(seeds)
    seen = set(ring)
    for _ in range(count):
        yield sorted(ring)
        ring = {j for i in ring for j in graph[i]} - seen
        seen.update(ring)


def slices(vertices, faces, heights):
    tris = vertices[triangles(faces)]
    a = tris.reshape(-1, 3)
    b = tris[:, [1, 2, 0]].reshape(-1, 3)
    out = []
    for y in heights:
        match = ((a[:, 1] <= y) & (b[:, 1] > y)) | ((b[:, 1] <= y) & (a[:, 1] > y))
        p, q = a[match], b[match]
        t = (y - p[:, 1]) / (q[:, 1] - p[:, 1])
        points = p + (q - p) * t[:, None]
        sides = []
        for side in (-1, 1):
            x = side * points[:, 0]
            take = (x > 0) & (x < 32)
            sides.append(
                np.array(
                    [
                        x[take].min(),
                        x[take].max(),
                        points[take, 2].min(),
                        points[take, 2].max(),
                    ]
                )
            )
        out.append(sides)
    return np.asarray(out)


def smoothstep(t):
    t = np.clip(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


class PelvisBlend:
    def __init__(self, faces, rest, anchors):
        graph = graph_for(faces)
        a, b = np.asarray(
            [(i, j) for i, adj in sorted(graph.items()) for j in sorted(adj)]
        ).T
        self.a, self.b = a, b
        dist = np.full(len(rest), 99)
        for i, ring in enumerate(vertex_rings(graph, np.flatnonzero(anchors), 5)):
            dist[ring] = i
        ymax = smoothstep((101.0 - rest[:, 1]) / 7.0)
        ymin = smoothstep((rest[:, 1] - 49.0) / 5.0)
        self.falloff = (1.0 - smoothstep(dist / 5.0)) * ymax * ymin
        self.support = self.falloff > 0
        self.side = np.sign(rest[:, 0])
        axis = np.abs(rest[:, 0]) < 1e-5
        self.axis = axis
        weight = 1.0 / lengths(rest[a] - rest[b]).clip(0.08)
        # Do not let medial correction bleed across the body's centerline.
        weight[self.side[a] * self.side[b] < 0] = 0.0
        sum_weight = np.bincount(a, weight, minlength=len(rest)).clip(1e-8)
        self.w = weight / sum_weight[a]
        top = smoothstep((rest[:, 1] - 75.0) / 13.0)
        self.fidelity = np.where(
            anchors, 0.20 + 2.10 * (1.0 - top), 0.05 + 0.18 * (1.0 - top)
        )

    def apply(self, before, hard):
        delta = hard - before
        value = delta.copy()
        mask = self.support
        value[~mask] = 0.0
        for _ in range(72):
            neighbors = np.column_stack(
                [
                    np.bincount(self.a, self.w * comp[self.b], minlength=len(value))
                    for comp in value.T
                ]
            )
            value[mask] = (
                neighbors[mask] + self.fidelity[mask, None] * delta[mask]
            ) / (1.0 + self.fidelity[mask, None])
            value[self.axis, 0] = 0.0
        return before + value * self.falloff[:, None]


def center_contact(vertices, faces):
    a, b = edges(faces).T
    p, q = vertices[a], vertices[b]
    cross = (np.minimum(p[:, 0], q[:, 0]) <= 0) & (np.maximum(p[:, 0], q[:, 0]) >= 0)
    if not cross.any():
        raise ValueError("No body or leg surface crosses the center plane")
    p, q = p[cross], q[cross]
    dx = q[:, 0] - p[:, 0]
    t = np.divide(-p[:, 0], dx, out=np.zeros_like(dx), where=np.abs(dx) > 1e-10)
    found = p[:, 1] + (q[:, 1] - p[:, 1]) * t
    contact = float(found.min())
    floor = vertices[:, 1].min()
    relative = (contact - floor) / np.ptp(vertices[:, 1])
    if not 0.25 < relative < 0.72:
        raise ValueError("First center-plane crossing is not near the pelvis")
    return contact


def new_fit(source, target, sf, gf, all_faces):
    from mathutils import Vector
    from mathutils.bvhtree import BVHTree

    expected_contact = center_contact(source, sf)
    before_contact = center_contact(target, gf)
    # Adapt to the width of the pelvis instead of a character's height or scale dial.
    half_width = slices(source, sf, [expected_contact])[0, :, 1].mean()
    scale = float(half_width / 16.0)
    if not 0.25 < scale < 2.5 or abs(expected_contact - before_contact) > scale * 1.5:
        raise ValueError("Pelvis size or alignment is outside the local fit range")
    tri = triangles(all_faces)
    _, vn = normals(target, tri)
    x, y, z = target.T
    sign = np.sign(x)
    radial = np.abs(x)
    below = (y - before_contact) / scale
    focus = smoothstep((below + 6.27) / 3.3) * smoothstep((4.23 - below) / 3.3)
    rel_x = radial / scale
    medial = smoothstep((5.6 - rel_x) / 3.4) * smoothstep(rel_x / 0.52)
    weight = focus * medial
    confidence = np.zeros(len(target))
    dx = np.zeros(len(target))
    skin = np.unique(triangles(gf))
    valid = np.zeros(len(target), bool)
    valid[skin] = True
    candidates = valid & (weight > 0.02) & (rel_x > 0.03) & (vn[:, 0] * sign < -0.28)
    refs = triangles(sf)
    for side in (-1, 1):
        half = refs[(source[refs, 0] * side >= -1e-5).all(axis=1)]
        tree = BVHTree.FromPolygons(source.tolist(), half.tolist(), all_triangles=True)
        aim = Vector((float(side), 0.0, 0.0))
        for i in np.flatnonzero(candidates & (sign == side)):
            hit, n, _, _ = tree.ray_cast(
                Vector((0.0, float(y[i]), float(z[i]))), aim, 7.0 * scale
            )
            if hit is None or n.x * side >= -0.28 or np.dot(vn[i], n) < 0.4:
                continue
            gap = float(hit.x) - x[i]
            if abs(gap) > 0.95 * scale:
                continue
            dx[i] = np.clip(gap, -0.76 * scale, 0.76 * scale)
            confidence[i] = smoothstep((-side * float(n.x) - 0.27) / 0.33) * weight[i]
    seeds = confidence > 0
    if seeds.sum() < 30:
        raise ValueError("Too few reliable inner-thigh matches")
    graph = graph_for(all_faces)
    a, b = np.asarray(
        [(i, j) for i, adj in sorted(graph.items()) for j in sorted(adj)]
    ).T
    metric = 1.0 / lengths(target[a] - target[b]).clip(0.07 * scale)
    metric[sign[a] * sign[b] < 0] = 0
    metric /= np.bincount(a, metric, minlength=len(target)).clip(1e-8)[a]
    ringdist = np.full(len(target), 10.0)
    for i, ring in enumerate(vertex_rings(graph, np.flatnonzero(seeds), 5)):
        ringdist[ring] = i
    support = valid & (weight > 0) & (ringdist < 5.0)
    fidelity = 3.2 * confidence
    m = np.zeros(len(target))
    for _ in range(72):
        neighbor_mean = np.bincount(a, metric * m[b], minlength=len(target))
        m[support] = (neighbor_mean[support] + fidelity[support] * dx[support]) / (
            1.06 + fidelity[support]
        )
    effective = m * weight * (1.0 - smoothstep(ringdist / 5.0))
    contact_shift = np.clip(
        expected_contact - before_contact, -0.18 * scale, 0.18 * scale
    )
    ymove = (
        contact_shift
        * smoothstep((3.0 - rel_x) / 1.6)
        * smoothstep((3.5 - np.abs(below)) / 2.0)
    )
    ymove[~valid] = 0.0
    support |= ymove != 0
    result = target.copy()
    before_normal, _ = normals(target, tri)
    base_edge = lengths(target[a] - target[b])
    for _ in range(14):
        result[:, 0] = target[:, 0] + effective
        result[:, 1] = target[:, 1] + ymove
        changed = (effective != 0) | (ymove != 0)
        after_normal, _ = normals(result, tri)
        good = changed[tri].any(axis=1) & (lengths(before_normal) > 0.99)
        angle = (before_normal[good] * after_normal[good]).sum(axis=1)
        new_edge = lengths(result[a] - result[b])
        check = (changed[a] | changed[b]) & (base_edge > 0.02 * scale)
        ratio = new_edge[check] / base_edge[check]
        if angle.min() > 0.15 and ratio.min() > 0.64 and ratio.max() < 1.45:
            break
        # Reduce the whole patch together, to avoid a new sharp ring at a locally clipped vert.
        effective *= 0.88
        ymove *= 0.88
    else:
        raise ValueError("Unable to keep the local correction within the edge limits")
    assert np.array_equal(result[:, 2], target[:, 2])
    assert np.array_equal(result[~support], target[~support])
    return (
        result,
        changed,
        {
            "scale_from_pelvis_width": scale,
            "direct_matches": int(seeds.sum()),
            "changed_vertices": int(changed.sum()),
            "max_adjustment_mm": float(lengths(result - target).max() * 10.0),
            "center_contact_height_cm": {
                "source": expected_contact,
                "blended": before_contact,
                "local fit": center_contact(result, gf),
            },
            "edge_length_ratio_min_max": [float(ratio.min()), float(ratio.max())],
        },
    )


def fit_inner_thighs(ref, before, sf, gf, all_faces):
    try:
        new, changed, report = new_fit(ref, before, sf, gf, all_faces)
    except ValueError as exc:
        return before, {"status": "manual review", "reason": str(exc)}
    scale = report["scale_from_pelvis_width"]
    contact = report["center_contact_height_cm"]
    stop = min(contact.values())
    sample = np.linspace(stop - 4.5 * scale, stop - 0.1 * scale, 45)
    expected, base, fitted = (
        slices(v, f, sample) for v, f in ((ref, sf), (before, gf), (new, gf))
    )
    widths = np.linspace(stop - 16.0 * scale, max(contact.values()) + 5.0 * scale, 93)
    a, b = (slices(v, gf, widths) for v in (before, new))
    measures = {}
    for name, p in (("blended", base), ("local fit", fitted)):
        err = np.abs(p[:, :, 0] - expected[:, :, 0]) * 10
        surface = distances_mm(
            (before if name == "blended" else new)[changed], ref, triangles(sf)
        )
        measures[name] = {
            "inner_contour_error_mm_50_95_max": np.percentile(err, [50, 95, 100])
            .round(3)
            .tolist(),
            "changed_patch_surface_error_mm_50_95_max": np.percentile(
                surface, [50, 95, 100]
            )
            .round(3)
            .tolist(),
        }
    report["contour"] = measures
    report["sample_height_cm"] = [float(sample[0]), float(sample[-1])]
    report["outer_contour_identical_at_test_samples"] = bool(
        np.array_equal(a[:, :, 1], b[:, :, 1])
    )
    before_stats, after_stats = measures["blended"], measures["local fit"]
    checks = [
        (report["outer_contour_identical_at_test_samples"], "outer contour moved"),
        (
            after_stats["inner_contour_error_mm_50_95_max"][1] + 0.10
            < before_stats["inner_contour_error_mm_50_95_max"][1],
            "inner contour did not improve enough",
        ),
        (
            after_stats["inner_contour_error_mm_50_95_max"][2]
            <= before_stats["inner_contour_error_mm_50_95_max"][2] + 0.20,
            "peak inner-contour error increased",
        ),
        (
            after_stats["changed_patch_surface_error_mm_50_95_max"][1]
            <= before_stats["changed_patch_surface_error_mm_50_95_max"][1] + 0.10,
            "local surface fit regressed",
        ),
        (
            abs(contact["local fit"] - contact["source"])
            <= abs(contact["blended"] - contact["source"]) + 0.002,
            "junction height regressed",
        ),
    ]
    failed = [reason for passed, reason in checks if not passed]
    if failed:
        return before, {
            **report,
            "status": "manual review",
            "reason": "; ".join(failed),
        }
    return new, {**report, "status": "applied"}


def _centers(sections):
    return sections[:, :, :2].mean(axis=2)


def _widths(sections):
    return sections[:, :, 1] - sections[:, :, 0]


def _metrics(expected, measured):
    return (
        (10.0 * np.percentile(np.abs(measured - expected), [50, 95, 100]))
        .round(3)
        .tolist()
    )


def _triangle_check(before, after, faces, changed):
    tri = triangles(faces)
    old, _ = normals(before, tri)
    new, _ = normals(after, tri)
    check = changed[tri].any(axis=1) & (lengths(old) > 0.95)
    return not check.any() or float((old[check] * new[check]).sum(axis=1).min()) > 0.5


def fit_thigh_centerlines(reference, before, sf, tf, all_faces, *, strength=1.0):
    try:
        rs, ts = center_contact(reference, sf), center_contact(before, tf)
        floor = max(reference[:, 1].min(), before[:, 1].min())
        junction = min(rs, ts)
        span = junction - floor
        if span <= 0 or abs(rs - ts) > 0.025 * span:
            raise ValueError("Source and target pelvis junctions are not aligned")
        # Leave several upper rings to the inner-thigh fit; work lower on each separate leg.
        upper = 0.028
        sample = junction - np.linspace(upper, 0.355, 57)[::-1] * span
        rslices, bslices = slices(reference, sf, sample), slices(before, tf, sample)
    except ValueError as exc:
        return before, {"status": "manual review", "reason": str(exc)}
    if np.min(bslices[:, :, 0]) < 0.02 or np.min(rslices[:, :, 0]) < 0.02:
        return before, {
            "status": "manual review",
            "reason": "Could not isolate two thigh contours",
        }
    proposals = _centers(rslices) - _centers(bslices)
    # Smooth corrections across adjacent sections; never use different deltas for
    # the inner and outer walls of a given thigh at the same height.
    kernel = [0.10, 0.20, 0.40, 0.20, 0.10]
    proposals = np.column_stack(
        [
            np.convolve(np.pad(side, 2, mode="edge"), kernel, mode="valid")
            for side in proposals.T
        ]
    )
    y, x = before[:, 1], before[:, 0]
    pos = (junction - y) / span
    falloff = smoothstep((0.355 - pos) / 0.095) * smoothstep((pos - upper) / 0.05)
    offset = np.zeros(len(before))
    allowed = np.zeros(len(before), bool)
    allowed[np.unique(triangles(tf))] = True
    for column, side in enumerate((-1, 1)):
        mask = allowed & (side * x > 0) & (falloff > 0)
        dx = np.interp(y[mask], sample, proposals[:, column])
        offset[mask] = strength * side * falloff[mask] * np.clip(dx, -0.006 * span, 0.006 * span)
    result = before.copy()
    result[:, 0] += offset
    changed = offset != 0.0
    assert np.array_equal(result[:, 1:], before[:, 1:])
    assert np.array_equal(result[~changed], before[~changed])
    if not changed.any():
        return before, {
            "status": "unchanged",
            "reason": "No thigh centerline correction was needed",
        }
    # Measure the actual mesh sections after the edit, including the two blends.
    rtest = np.linspace(upper + 0.002, 0.352, 87)
    hs = junction - rtest * span
    expected, prior, actual = (
        slices(v, f, hs) for v, f in ((reference, sf), (before, tf), (result, tf))
    )
    measure = (rtest >= upper + 0.04) & (rtest <= 0.26)
    s0 = _metrics(_centers(expected)[measure], _centers(prior)[measure])
    s1 = _metrics(_centers(expected)[measure], _centers(actual)[measure])
    width_change = 10 * np.abs(_widths(actual) - _widths(prior))
    dw = float(width_change.max())
    # A shift must not make the blend near the knees and pelvis less accurate.
    err_prior = np.abs(_centers(prior) - _centers(expected))
    err_after = np.abs(_centers(actual) - _centers(expected))
    worst_regression = float(10.0 * np.maximum(err_after - err_prior, 0.0).max())
    a, b = edges(all_faces).T
    old = lengths(before[a] - before[b])
    active = (changed[a] | changed[b]) & (old > 0.02)
    new = lengths(result[a] - result[b])
    ratio = new[active] / old[active]
    report = {
        "applied_strength": strength,
        "vertices_changed": int(changed.sum()),
        "centerline_error_before_mm_50_95_max": s0,
        "centerline_error_after_mm_50_95_max": s1,
        "max_sampled_width_change_mm": dw,
        "width_peak_relative_to_junction": float(
            rtest[np.argmax(width_change.max(axis=1))]
        ),
        "maximum_centerline_regression_mm": worst_regression,
        "max_vertex_motion_mm": float(np.abs(offset).max() * 10.0),
        "affected_height_cm": [float(y[changed].min()), float(y[changed].max())],
        "edge_length_ratio_min_max": [float(ratio.min()), float(ratio.max())]
        if len(ratio)
        else [],
    }
    tests = [
        (s1[1] + 0.10 < s0[1] and s1[2] < s0[2], "centerline did not improve enough"),
        (dw < 0.15, "thigh width changed"),
        (worst_regression < 0.45, "centerline regressed in a transition section"),
        (
            _triangle_check(before, result, all_faces, changed),
            "unexpected local surface deformation",
        ),
        (
            not len(ratio) or (ratio.min() > 0.78 and ratio.max() < 1.25),
            "edge-length limits exceeded",
        ),
    ]
    failed = [reason for ok, reason in tests if not ok]
    if failed:
        return before, {
            **report,
            "status": "manual review",
            "reason": "; ".join(failed),
        }
    return result, {**report, "status": "applied"}


def _bvh(verts, tri):
    from mathutils.bvhtree import BVHTree

    return BVHTree.FromPolygons(verts.tolist(), tri.tolist(), all_triangles=True)


def _sample(tri, verts):
    p = verts[tri]
    weights = 0.5 * lengths(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]))
    return p.mean(axis=1), weights


def _distance_stats(tree, points, weights):
    from mathutils import Vector

    errors = np.asarray([tree.find_nearest(Vector(p))[3] for p in points]) * 10.0
    order = np.argsort(errors, kind="stable")
    cdf = np.cumsum(weights[order])
    ids = np.searchsorted(cdf, cdf[-1] * np.array([0.50, 0.95, 0.99]))
    return errors[order[ids]].round(3).tolist()


def _intersections(verts, tri):
    tree = _bvh(verts, tri)
    return {
        (i, j)
        for i, j in tree.overlap(tree)
        if i < j and not np.isin(tri[i], tri[j]).any()
    }


def _solve(rhs, normal, weights, tether, diag, a, b, edge, rest, axis):
    # Screened point-to-plane fit with a strictly positive movement penalty.
    # On a fixed boundary neighbor, only the diagonal graph term is retained.
    def apply(x):
        diff = np.column_stack(
            [np.bincount(a, edge * column[b], minlength=len(x)) for column in x.T]
        )
        res = (diag + tether)[:, None] * x - diff
        res += weights[:, None] * normal * np.einsum("ni,ni->n", x, normal)[:, None]
        res[axis, 0] = x[axis, 0]
        return res

    scale = (diag[:, None] + tether[:, None] + weights[:, None] * normal**2).clip(1e-8)
    scale[axis, 0] = 1.0
    guess = rest.copy()
    guess[axis, 0] = 0.0
    rhs[axis, 0] = 0.0
    r = rhs - apply(guess)
    z = r / scale
    p = z.copy()
    rz = float(np.vdot(r, z))
    for _ in range(90):
        if rz < 1.0e-13:
            break
        ap = apply(p)
        denom = float(np.vdot(p, ap))
        if denom <= 0:
            break
        t = rz / denom
        guess += t * p
        r -= t * ap
        z = r / scale
        nxt = float(np.vdot(r, z))
        p = z + p * (nxt / rz)
        rz = nxt
    return guess


def _bound_patch_contacts(before, candidate, collision_faces, pre_contacts, ia, ib):
    a, b = np.r_[ia, ib], np.r_[ib, ia]
    wanted = candidate - before
    keep = np.ones(len(before))
    for iteration in range(32):
        trial = before + wanted * keep[:, None]
        contacts = _intersections(trial, collision_faces) - pre_contacts
        if not contacts:
            return trial, iteration
        hit = np.unique(collision_faces[np.asarray(sorted(contacts)).ravel()])
        focus = np.zeros(len(before), dtype=bool)
        focus[hit] = True
        ring = np.zeros(len(before), dtype=bool)
        np.logical_or.at(ring, a, focus[b])
        outer = np.zeros(len(before), dtype=bool)
        np.logical_or.at(outer, a, (focus | ring)[b])
        keep *= np.where(focus, .40, np.where(ring, .72, np.where(outer, .91, 1.0)))
        keep[keep < 0.001] = 0
    return None, 32


def fit_patch(reference, before, sf, tf, full, knee_band=None, *, local_contact_limit=False):
    from mathutils import Vector

    source_junction = center_contact(reference, sf)
    target_junction = center_contact(before, tf)
    junction = min(source_junction, target_junction)
    span = junction - max(reference[:, 1].min(), before[:, 1].min())
    if span <= 0 or abs(source_junction - target_junction) > 0.015 * span:
        raise ValueError("Pelvis landmarks are not aligned")
    if knee_band is None:

        def coordinates(p):
            return (p[:, 1] - junction) / span

        low, high, fade_lo, fade_hi = -0.365, 0.155, 0.085, 0.075
    else:
        # Normalize between the G8.1 knee landmark and the limits of each fade.
        center, below, above = knee_band

        def coordinates(p):
            y = p[:, 1] - center
            return y / np.where(y < 0, below, above)

        low, high, fade_lo, fade_hi = -1.0, 1.0, 0.51, 0.60
    gy = coordinates(before)
    sy = coordinates(reference)
    region = smoothstep((gy - low) / fade_lo) * smoothstep((high - gy) / fade_hi)
    if local_contact_limit and knee_band is None:
        # Pin the edges that define the already aligned center-plane junction.
        p, q = edges(tf).T
        x0, x1 = before[p, 0], before[q, 0]
        crossing = (np.minimum(x0, x1) <= 0) & (np.maximum(x0, x1) >= 0)
        p, q, x0, x1 = p[crossing], q[crossing], x0[crossing], x1[crossing]
        alpha = np.divide(-x0, x1 - x0, out=np.zeros_like(x0), where=np.abs(x1 - x0) > 1e-10)
        heights = before[p, 1] + alpha * (before[q, 1] - before[p, 1])
        low_crossings = heights <= target_junction + 0.008 * span
        pins = np.unique(np.r_[p[low_crossings], q[low_crossings]])
        for weight, ring in zip((0, .35, .75), vertex_rings(graph_for(tf), pins, 3)):
            region[ring] *= weight
    gtri = triangles(tf)
    stri = triangles(sf)
    active = np.zeros(len(before), bool)
    active[np.unique(gtri)] = True
    active &= region > 0
    idx = np.flatnonzero(active)
    remap = np.full(len(before), -1)
    remap[idx] = np.arange(len(idx))
    ia, ib = edges(full).T
    a, b = np.r_[ia, ib], np.r_[ib, ia]
    outgoing = active[a]
    a, b = a[outgoing], b[outgoing]
    edge_length = lengths(before[a] - before[b])
    scale = np.median(edge_length[edge_length > 0])
    weight = (scale / edge_length.clip(scale * 0.25)).clip(0.45, 4.0) ** 2
    both = active[b]
    graph_diag = np.bincount(remap[a], weight, minlength=len(idx))
    a, b, weight = remap[a[both]], remap[b[both]], weight[both]
    # A query on one thigh is never allowed to jump to the opposite thigh.
    # Pelvis centerline vertices query both half-surfaces but cannot move across center.
    padding = 0.035 if knee_band is None else 0.30
    src_wider = stri[
        np.any((sy[stri] > low - padding) & (sy[stri] < high + padding), axis=1)
    ]
    source_tree = {
        side: _bvh(
            reference,
            src_wider[np.all(side * reference[src_wider, 0] >= -1.0e-5, axis=1)],
        )
        for side in (-1, 1)
    }
    centered = np.abs(before[idx, 0]) < 0.00065 * span
    source_tree[0] = _bvh(reference, src_wider)
    flags = np.sign(before[idx, 0]).astype(int)
    flags[centered] = 0
    fulltri = triangles(full)
    baseline_normal, _ = normals(before, fulltri)
    baseline_edge = lengths(before[ia] - before[ib])
    touched = active[ia] | active[ib]
    edgemask = touched & (baseline_edge > 0.02)
    faces = active[fulltri].any(axis=1) & (lengths(baseline_normal) > 0.95)
    displacement = np.zeros_like(before[idx])
    accepted_steps = []
    match_fraction = []
    for stiffness in (2.1, 1.35, 0.85, 0.58, 0.40, 0.32):
        current = before.copy()
        current[idx] += displacement
        _, vn = normals(current, fulltri)
        prox = np.zeros_like(displacement)
        unit = np.zeros_like(displacement)
        coeff = np.zeros(len(idx))
        cutoff = 0.022 * span
        robust = 0.004 * span
        for j, i in enumerate(idx):
            p = Vector(current[i])
            q, n, _, gap = source_tree[flags[j]].find_nearest(p, cutoff)
            if q is None or np.dot(vn[i], n) < 0.57:
                # The nearest hit may be on the wrong wall near the inner fold.
                pool = [
                    (q, n, k, d)
                    for q, n, k, d in source_tree[flags[j]].find_nearest_range(
                        p, min(cutoff, 0.013 * span)
                    )
                    if np.dot(vn[i], n) >= 0.65
                ]
                if not pool:
                    continue
                q, n, _, gap = min(pool, key=lambda entry: (entry[3], entry[2]))
            prox[j], unit[j] = q, n
            plane = abs(float(np.dot(np.asarray(q) - current[i], n)))
            coeff[j] = region[i] * min(1.0, robust / max(plane, 1.0e-8))
        match_fraction.append(float((coeff > 0).mean()))
        if match_fraction[-1] < 0.84:
            raise ValueError("Too many ambiguous matches on the pelvis patch")
        rhs = (
            coeff[:, None]
            * unit
            * np.einsum("ni,ni->n", prox - before[idx], unit)[:, None]
        )
        tether = 0.018 + 1.4 * (1 - region[idx]) ** 2
        proposal = _solve(
            rhs,
            unit,
            coeff,
            tether,
            stiffness * graph_diag,
            a,
            b,
            stiffness * weight,
            displacement,
            centered,
        )
        proposal *= np.minimum(1.0, 0.011 * span / lengths(proposal).clip(1.0e-8))[
            :, None
        ]
        step = 1.0
        for _ in range(10):
            trial = displacement + (proposal - displacement) * step
            current[idx] = before[idx] + trial
            new_n, _ = normals(current, fulltri)
            ratio = (
                lengths(current[ia] - current[ib])[edgemask] / baseline_edge[edgemask]
            )
            angle = (new_n[faces] * baseline_normal[faces]).sum(axis=1)
            no_cross = np.min(current[idx, 0][~centered] * flags[~centered]) > 0.0
            if (
                angle.min() > 0.15
                and ratio.min() > 0.66
                and ratio.max() < 1.45
                and no_cross
            ):
                displacement = trial
                break
            step *= 0.5
        else:
            step = 0.0
        accepted_steps.append(step)
    candidate = before.copy()
    candidate[idx] += displacement
    assert np.array_equal(candidate[~active], before[~active])
    # Compare patch intersections against the existing mesh rather than rejecting
    # contact that was already present before this fit.
    collision_faces = fulltri[
        np.any((gy[fulltri] > low - padding) & (gy[fulltri] < high + padding), axis=1)
    ]
    pre_contacts = _intersections(before, collision_faces)
    count_new = len(_intersections(candidate, collision_faces) - pre_contacts)
    contact_iterations = 0
    if count_new:
        limited = None
        if local_contact_limit:
            limited, contact_iterations = _bound_patch_contacts(
                before, candidate, collision_faces, pre_contacts, ia, ib
            )
        if limited is not None:
            candidate = limited
        else:
            for t in (0.85, 0.70, 0.50, 0.25):
                v = before.copy()
                v[idx] += t * displacement
                if not (_intersections(v, collision_faces) - pre_contacts):
                    candidate = v
                    break
            else:
                candidate = before.copy()
    ttri = gtri[region[gtri].mean(axis=1) > 0.25]
    ref_weights = smoothstep((sy - low) / fade_lo) * smoothstep((high - sy) / fade_hi)
    rtri = stri[ref_weights[stri].mean(axis=1) > 0.25]
    points_src, area_src = _sample(rtri, reference)
    ref_tree = _bvh(reference, stri)
    quality = {}
    for name, p in (("current workflow", before), ("surface fit", candidate)):
        points, area = _sample(ttri, p)
        tree = _bvh(p, gtri)
        quality[name] = {
            "g9_to_source_mm_50_95_99": _distance_stats(ref_tree, points, area),
            "source_to_g9_mm_50_95_99": _distance_stats(tree, points_src, area_src),
        }
    active_tri = region[fulltri].mean(axis=1) > 0.25
    n, _ = normals(candidate, fulltri)
    flips = int(
        (np.einsum("ni,ni->n", n[active_tri], baseline_normal[active_tri]) < 0).sum()
    )
    ed = lengths(candidate[ia] - candidate[ib])[edgemask] / baseline_edge[edgemask]
    jac = dict(
        median_max_shift_mm=[
            float(np.median(lengths((candidate - before)[idx])) * 10.0),
            float(lengths(candidate - before).max() * 10.0),
        ],
        edge_ratio_min_max=[float(ed.min()), float(ed.max())],
        active_vertices=int(active.sum()),
        triangle_reversals=flips,
        new_self_intersections=len(
            _intersections(candidate, collision_faces) - pre_contacts
        ),
        match_fraction=match_fraction,
        accepted_steps=accepted_steps,
        new_contacts_before_limiting=count_new,
        local_contact_iterations=contact_iterations,
        pelvis_junction_y_cm={
            "source": source_junction,
            "before": target_junction,
            "after": center_contact(candidate, tf),
        },
    )
    q0, q1 = quality["current workflow"], quality["surface fit"]
    ends = ("g9_to_source_mm_50_95_99", "source_to_g9_mm_50_95_99")
    if not (
        all(q1[k][1] + 0.05 < q0[k][1] for k in ends)
        and all(q1[k][2] <= q0[k][2] + 0.15 for k in ends)
        and not flips
        and not jac["new_self_intersections"]
        and (not local_contact_limit or (
            ed.min() > 0.66 and ed.max() < 1.45
            and (n[faces] * baseline_normal[faces]).sum(axis=1).min() > 0.15
            and np.min(candidate[idx, 0][~centered] * flags[~centered]) > 0
        ))
        and abs(jac["pelvis_junction_y_cm"]["after"] - source_junction)
        <= abs(target_junction - source_junction) + 0.12
    ):
        return before, active, {"status": "manual review", "distances": quality, **jac}
    return candidate, active, {"status": "applied", "distances": quality, **jac}


def _weighted_median(values, weight):
    indices = np.argsort(values, kind="stable")
    cdf = np.cumsum(weight[indices])
    return float(values[indices[np.searchsorted(cdf, 0.5 * cdf[-1])]])


def _section_weights(vertices, tri, height, side):
    t = tri[(vertices[tri, 0] * side >= 0).all(axis=1)]
    y = vertices[t, 1]
    cross = y <= height
    crosses = cross.any(axis=1) & (~cross).any(axis=1)
    if not crosses.any():
        raise ValueError("No neutral leg surface around the joint")
    t, cross = t[crosses], cross[crosses]
    shifted = np.roll(t, -1, axis=1)
    mask = cross != np.roll(cross, -1, axis=1)
    a, b = t[mask].reshape(-1, 2), shifted[mask].reshape(-1, 2)
    y0, y1 = vertices[a, 1], vertices[b, 1]
    w = (height - y0) / (y1 - y0)
    p = vertices[a] * (1.0 - w[..., None]) + vertices[b] * w[..., None]
    metric = lengths(p[:, 1] - p[:, 0])
    valid = metric > 1e-8
    if valid.sum() < 6:
        raise ValueError("Too few neutral section samples")
    return a[valid], b[valid], w[valid], metric[valid]


class KneeGuide:
    def __init__(self, source_asset, source, source_legs, source_body):
        doc = read_dson(source_asset)
        neutral = np.asarray(doc["geometry_library"][0]["vertices"]["values"])
        if neutral.shape != source.shape or not np.allclose(
            neutral, source, atol=0.00005, rtol=0.0
        ):
            raise ValueError("Neutral geometry does not match the G8.1 rig asset")
        bones = {n["id"]: n for n in doc["node_library"]}
        self.tri = triangles(source_legs)
        self.body = source_body
        self.neutral = neutral
        self.guides = {}
        for prefix, side in (("l", 1), ("r", -1)):
            for joint in ("Shin", "Foot"):
                name = prefix + joint
                y = next(
                    p["value"] for p in bones[name]["center_point"] if p["id"] == "y"
                )
                self.guides[name] = _section_weights(neutral, self.tri, y, side)

    def band(self, source):
        if source.shape != self.neutral.shape:
            raise ValueError(
                "Source vertex order or size is not compatible with the knee guide"
            )
        y = source[:, 1]
        landmarks = {}
        for name, (a, b, w, metric) in self.guides.items():
            height = (y[a] * (1.0 - w) + y[b] * w).mean(axis=1)
            landmarks[name] = _weighted_median(height, metric)
        pelvis = center_contact(source, self.body)
        knee = 0.5 * (landmarks["lShin"] + landmarks["rShin"])
        ankle = 0.5 * (landmarks["lFoot"] + landmarks["rFoot"])
        lower = knee - ankle
        upper = pelvis - knee
        if (
            not (lower > 0 and upper > 0)
            or abs(landmarks["lShin"] - landmarks["rShin"]) > 0.04 * lower
        ):
            raise ValueError("Knees are not aligned in a supported neutral stance")
        return (knee, 0.36 * lower, 0.31 * upper), landmarks


def fit_knees(reference, before, sf, tf, full, guide, solve_patch):
    try:
        band, landmarks = guide.band(reference)
        fitted, patch, report = solve_patch(
            reference, before, sf, tf, full, knee_band=band
        )
    except ValueError as exc:
        return (
            before,
            np.zeros(len(before), bool),
            {"status": "manual review", "reason": str(exc)},
        )
    y = before[:, 1]
    untouched = (y <= band[0] - band[1]) | (y >= band[0] + band[2])
    assert np.array_equal(fitted[untouched], before[untouched])
    report["tracked_source_landmarks_cm"] = landmarks
    report["fit_band_cm"] = [band[0] - band[1], band[0], band[0] + band[2]]
    report["pelvis_and_feet_preserved"] = True
    return fitted, patch, report
