from pathlib import Path

import numpy as np

from forge.material_converter import toe_maps
from forge.material_converter.toe_maps import ToeProjection, repair_skin_gaps, repair_toe_coverage


def test_coverage_fills_a_hole_but_keeps_black_authored_pixels_and_protected_islands():
    ids = np.zeros((10, 10), dtype=np.uint8)
    toe = np.zeros_like(ids, dtype=bool)
    toe[2:5, 2:5] = True
    owned = toe.copy()
    owned[5:7, 2:5] = True
    ids[toe] = 4
    ids[3, 3] = 0
    ids[8, 8] = 7
    pixels = np.zeros((*ids.shape, 4), dtype=np.float32)
    pixels[toe] = [.4, .1, .6, 1]
    pixels[3, 3] = 0
    pixels[4, 4] = [0, 0, 0, 1]
    pixels[8, 8] = [.2, .3, .4, .5]
    before = pixels.copy()
    modified, report = repair_toe_coverage(pixels, ids, [((slice(None), slice(None)), toe, owned)])
    assert report["filled"] == 1 and report["padding"] > 0 and report["remaining"] == 0
    assert ids[3, 3] == 0 and modified[3, 3] == 4
    np.testing.assert_array_equal(pixels[3, 3], pixels[3, 2])
    np.testing.assert_array_equal(pixels[4, 4], before[4, 4])
    np.testing.assert_array_equal(pixels[8, 8], before[8, 8])
    assert not modified[5:7, 2:5].any()


def test_digit_projection_resizes_without_mixing_a_hole_with_black(monkeypatch):
    source = np.full((2, 2, 4), [.8, .4, .2, 1], dtype=np.float32)
    monkeypatch.setattr(toe_maps, "read_pixels", lambda path, color: source)
    overlay = ToeProjection(2, np.array([0]), np.array([0]), np.array([[0, 0]], dtype=np.uint16),
                            np.array([128], dtype=np.uint8))
    ids = np.ones((4, 4), dtype=np.uint8)
    ids[0, 0] = 0
    before = np.full((4, 4, 4), [.2, .2, .2, 1], dtype=np.float32)
    pixels = before.copy()
    pixels[0, 0] = 0
    corrected = overlay.apply(pixels, ids, 4, Path("donor.jpg"), .5)
    np.testing.assert_allclose(pixels[0, 0], [.4, .2, .1, 1])
    np.testing.assert_allclose(pixels[1, 1], [.2 + .2*128/255, .2, .2 - .1*128/255, 1])
    np.testing.assert_allclose(pixels[3, 3], before[3, 3])
    assert corrected[0, 0] == 4 and ids[0, 0] == 0


def test_skin_gap_fill_leaves_authored_and_outside_texels_untouched():
    ids = np.zeros((5, 5), dtype=np.uint8)
    ids[2, 1] = 2
    ids[2, 2] = 3
    pixels = np.zeros((5, 5, 4))
    pixels[2, 1] = (1, .2, .2, 1)
    pixels[2, 2] = (.1, .2, .3, 1)
    target = np.zeros_like(ids, dtype=bool)
    target[2, 2:5] = True
    owned = target.copy()
    owned[2, 1] = True
    repaired, report = repair_skin_gaps(pixels, ids, [((slice(None), slice(None)), target, owned)])
    assert report == {"filled": 2, "remaining": 0}
    assert repaired[2].tolist() == [0, 2, 3, 3, 3]
    assert ids[2].tolist() == [0, 2, 3, 0, 0]
    assert pixels[2, 3].tolist() == pixels[2, 4].tolist() == [.1, .2, .3, 1]
    assert not pixels[1].any()
