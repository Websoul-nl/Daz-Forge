"""Fit round preview eyes against the evaluated target lids in several views."""

from dataclasses import dataclass
from math import cos, radians, sin

import numpy as np


@dataclass(frozen=True)
class LidView:
    """Orthographic front-depth maps in a shared, centered view (cm; -inf is empty)."""

    skin: np.ndarray
    globe: np.ndarray
    rim: np.ndarray
    centre: np.ndarray
    yaw: float = 0
    tilt: float = 0
    width: float = 5.6
    height: float = 4.7


@dataclass(frozen=True)
class RoundEyeFit:
    translation: np.ndarray
    scale: float
    before: np.ndarray
    after: np.ndarray

    def apply(self, points: np.ndarray, pivot: np.ndarray) -> np.ndarray:
        return pivot + (points - pivot) * self.scale + self.translation


@dataclass(frozen=True)
class _PreparedView:
    view: LidView
    axes: np.ndarray
    opening: np.ndarray
    exterior: np.ndarray

    def score(self, shift: np.ndarray, scale: float, pivot: np.ndarray) -> tuple[int, int, int]:
        v = self.view
        h, w = v.globe.shape
        x, y, z = self.axes @ (shift + (1 - scale) * (pivot - v.centre))
        dst_x = np.arange(w) + .5 - w / 2
        dst_y = np.arange(h) + .5 - h / 2
        src_x = np.rint(w / 2 + (dst_x - x*w/v.width) / scale - .5).astype(np.intp)
        src_y = np.rint(h / 2 + (dst_y - y*h/v.height) / scale - .5).astype(np.intp)
        actual = scale * v.globe[src_y.clip(0, h-1)[:, None], src_x.clip(0, w-1)] + z
        actual[(src_y < 0) | (src_y >= h)] = -np.inf
        actual[:, (src_x < 0) | (src_x >= w)] = -np.inf
        clip = np.count_nonzero(self.exterior & (actual > v.skin + .015))
        gap = np.count_nonzero(self.opening & (actual < v.rim - .21))
        return int(clip), int(gap), int(self.opening.sum())


def _prepare(view: LidView) -> _PreparedView:
    if (view.globe.ndim != 2 or view.globe.shape != view.skin.shape or view.globe.shape != view.rim.shape
            or min(view.globe.shape) < 8 or view.width <= 0 or view.height <= 0
            or any(np.any(np.isnan(m) | np.isposinf(m)) for m in (view.skin, view.globe, view.rim))):
        raise ValueError("Invalid lid depth maps")
    yaw, tilt = radians(view.yaw), radians(view.tilt)
    a, b = cos(yaw), sin(yaw)
    c, d = cos(tilt), sin(tilt)
    axes = np.array([[a, 0, -b], [-d*b, c, -d*a], [c*b, d, c*a]])
    rim = np.isfinite(view.rim)
    padding = np.zeros_like(rim)
    core = rim.copy()
    h, w = rim.shape
    bordered = np.pad(rim, 3)
    for y, x in ((-3, 0), (3, 0), (0, -3), (0, 3), (-2, -2), (2, 2), (-2, 2), (2, -2)):
        shifted = bordered[3-y:3-y+h, 3-x:3-x+w]
        padding |= shifted
        core &= shifted
    return _PreparedView(view, axes, core & (view.skin < view.rim - .020),
                         ~(rim | padding) & np.isfinite(view.skin))


def measure_lid_clearance(views: list[LidView]) -> np.ndarray:
    """Return outside-rim globe pixels, unfilled opening pixels, and opening size."""
    return np.asarray([_prepare(view).score(np.zeros(3), 1., np.zeros(3)) for view in views])


def fit_round_eye(views: list[LidView], pivot: np.ndarray, rim_centre: np.ndarray) -> RoundEyeFit:
    """Preserve lateral placement and rotation, allowing only uniform scale and Y/Z motion."""
    if not views:
        raise ValueError("At least one lid view is required")
    pivot, rim_centre = np.asarray(pivot, dtype=float), np.asarray(rim_centre, dtype=float)
    if any(p.shape != (3,) or not np.isfinite(p).all() for p in (pivot, rim_centre)):
        raise ValueError("Eye and rim centers must be finite XYZ vectors")
    prepared = [_prepare(view) for view in views]

    def score(delta, scale):
        return np.asarray([view.score(delta, scale, pivot) for view in prepared])

    target_y = rim_centre[1] - pivot[1]
    before = score(np.zeros(3), 1.)
    if not before[:, 2].any():
        raise ValueError("No visible lid opening to fit")
    choices_y = np.linspace(min(-.50, target_y - .30), max(.50, target_y + .30), 21)
    choices_z = np.linspace(-.75, .10, 19)
    best = None
    for scale in (1., .98, .96, .94, .92, .89, .86, .83):
        for dy in choices_y:
            for dz in choices_z:
                delta = np.array([0., dy, dz])
                pixels = score(delta, scale)
                total = pixels[:, 2].clip(min=1)
                clip, gap = pixels[:, 0] / total, pixels[:, 1] / total
                merit = (7.5*clip.max() + 2.3*clip.mean() + 2.2*gap.mean() + .8*gap.max()
                         + .065*abs(dy-target_y) + .065*abs(dz) + .38*(1-scale))
                if best is None or merit < best[0]:
                    best = merit, delta, scale, pixels
    _, delta, scale, after = best
    if before[:, 0].max() <= 4 and before[:, 1].mean() <= after[:, 1].mean() + 8:
        return RoundEyeFit(np.zeros(3), 1., before, before)
    return RoundEyeFit(delta, scale, before, after)
