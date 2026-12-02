import numpy as np
import pytest

from forge.material_converter.atlas import TransferGrid
from forge.material_converter.character import _blend_graft_layer
from forge.material_converter.graft_joins import match_internal_join, paired_stock_split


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
