import numpy as np
import pytest

from forge.character_conversion.bake_anatomy import _JOIN_WIDTH_CM, _body_blend, _pad_male_graft, _weld_segments


def test_male_graft_padding_covers_subd_sliver_without_changing_existing_donors():
    ids = np.zeros((256, 32), dtype=np.uint8)
    uv = np.zeros((*ids.shape, 2), dtype=np.uint16)
    body_uv = np.zeros_like(uv)
    mix = np.zeros_like(ids, dtype=np.uint16)
    ids[12, 9:11] = 1
    uv[12, 9:11] = [(300, 400), (350, 450)]
    body_uv[12, 9] = (850, 900)
    mix[12, 9] = 1200

    assert _pad_male_graft(ids, (uv, body_uv, mix)) == 2
    assert ids[12, 7:13].tolist() == [1, 1, 1, 1, 1, 1]
    assert ids[12, 6] == ids[12, 13] == 0
    assert uv[12, 7:13].tolist() == [[300, 400]] * 3 + [[350, 450]] * 3
    assert body_uv[12, 7].tolist() == [850, 900]
    assert mix[12, 7:13].tolist() == [1200, 1200, 1200, 0, 0, 0]


def test_blend_uses_the_weld_edge_and_reflects_onto_adjacent_skin():
    rest = np.array([[0., 0., 0.], [2., 0., 0.], [0., 1., 0.]])
    target = [((3, 4, 5), None, 1)]
    visible = [((1, 0, 2), None, 1)]
    weld = _weld_segments(rest, target, visible, [3, 4], [0, 1])
    distance = _JOIN_WIDTH_CM
    points = np.array([[1, 0, 0], [1, -distance / 2, 0], [1, -distance, 0], [1, -distance * 2, 0]])
    opacity, body_points = _body_blend(points, weld)
    assert opacity.tolist() == [65535, 32768, 0, 0]
    np.testing.assert_allclose(body_points, [[1, 0, 0], [1, distance / 2, 0]])


def test_shared_graft_diagonal_is_not_a_weld_even_if_both_vertices_are_paired():
    rest = np.array([[0., 0., 0.], [2., 0., 0.], [0., 1., 0.]])
    target = [((3, 4, 5), None, 1), ((4, 3, 6), None, 1)]
    visible = [((0, 1, 2), None, 1)]
    with pytest.raises(ValueError, match="matching boundary"):
        _weld_segments(rest, target, visible, [3, 4], [0, 1])
