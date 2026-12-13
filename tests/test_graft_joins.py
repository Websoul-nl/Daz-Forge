import numpy as np
import pytest

from forge.material_converter.atlas import TransferGrid
from forge.material_converter.character import _blend_graft_layer
from forge.material_converter.graft_joins import (
    blend_fitted_join, fitted_weld_weights, match_internal_edge, match_internal_join, paired_stock_split,
    prepare_fitted_join,
)


def test_registered_weld_preserves_padding_then_fades_into_corrected_fit():
    coverage = np.zeros((512, 512), dtype=bool)
    coverage[40:-40, 40:-40] = True
    padded = coverage.copy()
    padded[39:-39, 39:-39] = True
    mix = fitted_weld_weights(coverage, padded)
    assert np.all(mix[~padded] == 0)
    assert np.all(mix[padded & ~coverage] == 65535)
    assert np.all(mix[40:44, 256] == 65535)
    assert np.all(np.diff(mix[43:52, 256].astype(int)) < 0)
    assert mix[52, 256] == mix[256, 256] == 0


def test_paired_internal_edge_matches_nearby_chart_but_not_protected_weld():
    pixels = np.ones((64, 64, 4), np.float32)
    pixels[:, :32, :3] = .2
    pixels[:, 32:, :3] = .8
    original = pixels.copy()
    targets = np.array([14, 15, 16]), np.full(3, 10)
    donor = np.full((3, 2), .75), np.tile([1, 0], (3, 1))
    field = targets, donor, None, np.ones(3), np.array([2, 2, 40])
    match_internal_edge(pixels, field, protected=np.array([False, True, False]))
    assert np.allclose(pixels[14, 10], [.8, .8, .8, 1])
    original[14, 10] = pixels[14, 10]
    np.testing.assert_array_equal(pixels, original)


@pytest.mark.parametrize("size", (512, 1024))
def test_fitted_donor_join_reduces_the_step_without_touching_the_weld(size):
    mid, edge = size // 2, size // 8
    coverage = np.zeros((size, size), dtype=bool)
    coverage[edge:-edge, edge:-edge] = True
    ids = np.ones(coverage.shape, np.uint8)
    ids[:, mid:] = 2
    pixels = np.ones((*ids.shape, 4), np.float32)
    pixels[:, :mid, :3] = .2
    pixels[:, mid:, :3] = .8
    original = pixels.copy()
    field = prepare_fitted_join(ids, coverage, body_slot=2)
    blend_fitted_join(pixels, field)
    assert abs(pixels[mid, mid, 0] - pixels[mid, mid - 1, 0]) < .06
    assert .35 < pixels[mid, mid, 0] < .65
    np.testing.assert_array_equal(pixels[~coverage], original[~coverage])
    np.testing.assert_array_equal(pixels[edge:edge + size // 128], original[edge:edge + size // 128])
    np.testing.assert_array_equal(pixels[:, :mid - size // 20], original[:, :mid - size // 20])
    np.testing.assert_array_equal(pixels[..., 3], original[..., 3])


@pytest.mark.parametrize("color", (False, True))
def test_local_join_keeps_texture_detail_and_respects_protected_texels(color):
    pixels = np.ones((64, 64, 4), np.float32)
    pixels[:, :32, :3] = .18
    pixels[:, 32:, :3] = .30
    pixels[31, 15, :3] = .23
    original = pixels.copy()
    y, x = np.array([31, 32, 33]), np.array([15, 15, 15])
    donor = np.tile([(50.5 / 64), .5], (3, 1))
    local = np.tile([(15.5 / 64), (32.5 / 64)], (3, 1))
    direction = np.tile([0, 1], (3, 1))
    field = ((y, x), (donor, direction), (local, direction), np.ones(3), np.zeros(3))
    match_internal_join(pixels, field, color=color, protected=np.array([False, False, True]))
    assert pixels[32, 15, 0] == pytest.approx(.30, abs=.01)
    assert pixels[31, 15, 0] > pixels[32, 15, 0]
    original[y[:2], x[:2]] = pixels[y[:2], x[:2]]
    np.testing.assert_array_equal(original, pixels)


def test_refinement_layer_cannot_add_coverage_and_leaves_other_texels_untouched(tmp_path):
    from forge.material_converter.atlas import write_pixels

    tex = tmp_path / "source.png"
    donor = np.ones((4, 4, 4), np.float32)
    donor[..., :3] = .75
    write_pixels(tex, donor, False)
    pixels = np.zeros((4, 4, 4), np.float32)
    pixels[1:3, 1:3, 3] = 1
    ids = pixels[..., 3].astype(np.uint8)
    labels = np.ones_like(ids, dtype=np.uint8)
    mix = np.zeros_like(ids, dtype=np.uint16)
    mix[:2, :2] = 65535
    grid = TransferGrid(np.zeros((4, 4, 2), np.float32), labels)
    original = pixels.copy()
    _blend_graft_layer(pixels, ids, grid, mix, {1: (tex, 1)}, color=False)
    assert pixels[1, 1, 0] == pytest.approx(.75, abs=1e-5)
    original[1, 1] = pixels[1, 1]
    np.testing.assert_array_equal(original, pixels)


def test_non_stock_graft_is_not_calibrated_by_stock_chart_coordinates():
    geometry = {"vertices": {"values": [(0, 0, 0)]}, "polylist": {"values": []}}
    with pytest.raises(ValueError, match="does not match"):
        paired_stock_split(geometry, {})
