"""Inner-fold UV correspondence for the stock G8 and G9 female grafts."""

from dataclasses import dataclass

import numpy as np

from .atlas import sample
from .graft_joins import smooth

# The regular and female-for-male G8 grafts share this source UV chart.
# G9 V, G8 V, G9 inner/outer half widths, G8 inner/outer half widths.
_ROWS = np.array([
    [.2800, .2920, .020, .071, .016, .055],
    [.3180, .3320, .019, .064, .013, .043],
    [.3435, .3565, .017, .053, .010, .034],
    [.3700, .3700, .023, .059, .014, .039],
    [.4100, .3880, .027, .067, .016, .042],
    [.4280, .3978, .028, .070, .016, .042],
    [.4520, .4460, .029, .074, .019, .047],
    [.4877, .5013, .025, .073, .021, .049],
    [.5140, .5290, .022, .068, .020, .048],
    [.5373, .5504, .020, .063, .017, .044],
    [.5650, .5770, .022, .069, .019, .047],
    [.6070, .6180, .026, .078, .024, .053],
    [.6600, .6610, .030, .082, .029, .060],
    [.7100, .7090, .035, .082, .035, .075],
])


@dataclass(frozen=True)
class FemaleFolds:
    y: np.ndarray
    x: np.ndarray
    uv: np.ndarray
    weight: np.ndarray


def _monotone(knots, values, query):
    """Interpolate aligned landmarks without flipping or collapsing a strip."""
    width = np.diff(knots, axis=0)
    slopes = np.diff(values, axis=0) / width
    tangents = np.concatenate((slopes[:1], 2 / (1 / slopes[1:] + 1 / slopes[:-1]), slopes[-1:]))
    result = np.empty_like(query)
    for i, step in enumerate(width):
        select = (query >= knots[i] if i else np.ones(query.shape, bool)) & (
            query < knots[i+1] if i+1 < len(width) else True)
        t = np.clip((query - knots[i]) / step, 0, 1)
        blend = smooth(t)
        result[select] = ((1 - blend) * values[i] + blend * values[i+1]
                          + t * (1 - t) * step * ((1 - t) * tangents[i] - t * tangents[i+1]))[select]
    return result


def _donor_uv(u, v):
    vv, src_v, dst_i, dst_o, src_i, src_o = _ROWS.T
    dst_i, dst_o, src_i, src_o = (np.interp(v, vv, a) for a in (dst_i, dst_o, src_i, src_o))
    zero, far = np.zeros_like(u), np.full_like(u, .155)
    radius = _monotone(np.stack((zero, dst_i, dst_o, far)), np.stack((zero, src_i, src_o, far)), abs(u - .5))
    return np.column_stack((.5 + np.sign(u - .5) * radius, _monotone(vv, src_v, v))).astype(np.float32)


def _protected_span(coverage):
    """Erode the outer silhouette, not the tiny raster holes inside the chart."""
    size = len(coverage)
    guard = max(1, size // 128) + max(1, size // 64)
    occupied = coverage.any(axis=1)
    left = np.where(occupied, coverage.argmax(axis=1), size)
    right = np.where(occupied, size - 1 - coverage[:, ::-1].argmax(axis=1), -1)
    lower, upper = left + guard, right - guard
    # Intersect the horizontal spans of a Manhattan-distance neighborhood.
    for dy in range(1, guard + 1):
        dx = guard - dy
        lower[dy:] = np.maximum(lower[dy:], left[:-dy] + dx)
        upper[dy:] = np.minimum(upper[dy:], right[:-dy] - dx)
        lower[:-dy] = np.maximum(lower[:-dy], left[dy:] + dx)
        upper[:-dy] = np.minimum(upper[:-dy], right[dy:] - dx)
    lower[:guard] = lower[-guard:] = size
    return lower, upper


def prepare_female_folds(ids, coverage):
    """Build the shared local lookup at the output texture resolution."""
    size = len(ids)
    if ids.shape != (size, size) or coverage.shape != ids.shape or coverage.dtype != np.bool_:
        raise ValueError("Invalid female graft footprint")
    lower, upper = _protected_span(coverage)
    axis = (np.arange(size) + .5) / size
    wx = smooth((.117 - abs(axis - .5)) / .041)
    wy = smooth((axis - .292) / .045) * smooth((.674 - axis) / .125)
    rows = np.flatnonzero(wy)
    cols = np.flatnonzero(wx)
    iy, ix = np.nonzero((cols >= lower[rows, None]) & (cols <= upper[rows, None])
                        & (ids[rows[:, None], cols] != 0))
    y, x = rows[iy].astype(np.int32), cols[ix].astype(np.int32)
    uv = np.empty((len(x), 2), np.float32)
    for start in range(0, len(x), 1 << 16):
        sl = slice(start, start + (1 << 16))
        uv[sl] = _donor_uv(axis[x[sl]], axis[y[sl]])
    return FemaleFolds(y, x, uv, (wy[y] * wx[x]).astype(np.float32))


def blend_female_folds(pixels, field, donor, scale, *, color):
    """Resample the authored map locally without changing coverage or shader strength."""
    for start in range(0, len(field.x), 1 << 16):
        sl = slice(start, start + (1 << 16))
        y, x = field.y[sl], field.x[sl]
        sampled = sample(donor, field.uv[sl])
        alpha = sampled[:, 3:4]
        current = pixels[y, x, :3]
        if color:
            target = np.divide(sampled[:, :3], alpha, out=np.zeros_like(sampled[:, :3]), where=alpha > 0)
            target *= pixels[y, x, 3:4]
        else:
            target = sampled[:, :3]
        pixels[y, x, :3] = current + (target * scale - current) * (field.weight[sl, None] * alpha)
