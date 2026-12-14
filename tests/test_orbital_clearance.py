import numpy as np
import pytest

from forge.character_conversion.orbital_clearance import LidView, fit_round_eye, measure_lid_clearance


def _view():
    axis = np.linspace(-1.5, 1.5, 48)
    x, y = np.meshgrid(axis, axis)
    aperture = (x / .75)**2 + (y / .44)**2 <= 1
    skin = np.where(aperture, -np.inf, .18)
    rim = np.where(aperture, 0, -np.inf)
    r2 = x*x + (y + .40)**2
    globe = np.where(r2 < .83**2, np.sqrt(np.maximum(0, .83**2-r2))-.44, -np.inf)
    return LidView(skin, globe, rim, np.zeros(3), width=3., height=3.)


def test_round_eye_fit_reduces_lid_clipping_without_changing_lateral_center():
    view = _view()
    pivot = np.array([0., -.4, 0.])
    fit = fit_round_eye([view], pivot, np.zeros(3))
    assert np.array_equal(fit.before, measure_lid_clearance([view]))
    assert fit.after[0, 0] < fit.before[0, 0]
    assert fit.translation[0] == 0
    points = pivot + np.eye(3)
    moved = fit.apply(points, pivot)
    assert np.allclose(moved - (pivot + fit.translation), np.eye(3) * fit.scale)


def test_rejects_mismatched_depth_maps():
    view = LidView(np.zeros((8, 8)), np.zeros((8, 9)), np.zeros((8, 8)), np.zeros(3))
    with pytest.raises(ValueError, match="depth maps"):
        measure_lid_clearance([view])
