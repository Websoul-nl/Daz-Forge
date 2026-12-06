import numpy as np
import pytest

from forge.material_converter.female_folds import (
    FemaleFolds,
    _donor_uv,
    _protected_span,
    blend_female_folds,
    prepare_female_folds,
)
from forge.material_converter.graft_joins import fitted_weld_weights


def test_female_fold_landmarks_and_orientation():
    axis = np.arange(.39, .611, .001)
    levels = np.arange(.30, .67, .001)
    u, v = (a.ravel() for a in np.meshgrid(axis, levels))
    uv = _donor_uv(u, v).reshape(len(levels), len(axis), 2)
    assert np.min(np.diff(uv[..., 0], axis=1)) > .0001
    assert np.min(np.diff(uv[..., 1], axis=0)) > .0001
    np.testing.assert_allclose(uv[:, :, 0] + uv[:, ::-1, 0], 1, atol=1e-6)
    at = _donor_uv(np.array([.5, .528, .570]), np.full(3, .428))
    np.testing.assert_allclose(at, [[.5, .3978], [.516, .3978], [.542, .3978]], atol=1e-6)


@pytest.mark.parametrize("size", [128, 512])
def test_female_fold_mask_protects_external_weld_without_protecting_pinholes(size):
    y, x = np.ogrid[:size, :size]
    outline = (x > .12 * size + y * .2) & (x < .88 * size - y * .19) & (y > 5) & (y < size - 5)
    coverage = outline.copy()
    row, col = int(size * .43), int(size * .54)
    coverage[row, col] = False
    labels = outline.astype(np.uint8)
    labels[row + 3, col] = 0
    lower, upper = _protected_span(coverage)
    expected = outline & (fitted_weld_weights(outline, outline) == 0)
    np.testing.assert_array_equal((x >= lower[:, None]) & (x <= upper[:, None]), expected)
    field = prepare_female_folds(labels, coverage)
    active = np.zeros_like(coverage)
    active[field.y, field.x] = True
    assert active.any() and not np.any(active & ~expected)
    assert active[row, col]
    assert not active[row + 3, col]


@pytest.mark.parametrize("color", [False, True])
def test_female_fold_blend_keeps_unrelated_pixels_and_coverage(color):
    field = FemaleFolds(np.array([2, 2, 2]), np.array([3, 4, 5]),
                        np.array([[.25, .75], [.25, .75], [.75, .75]]), np.array([1, .5, 1]))
    pixels = np.full((8, 8, 4), .4, np.float32)
    pixels[2, 3, 3] = 1
    donor = np.full((2, 2, 4), .8)
    donor[:, 0, 3], donor[:, 1, 3] = 1, 0
    before = pixels.copy()
    blend_female_folds(pixels, field, donor, .5, color=color)
    np.testing.assert_allclose(pixels[2, 3, :3], .4)
    np.testing.assert_allclose(pixels[2, 4, :3], .28 if color else .4)
    before[2, 4, :3] = pixels[2, 4, :3]
    np.testing.assert_array_equal(pixels, before)
