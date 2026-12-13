import numpy as np

from forge.character_conversion.primary_morph import (
    _body_guide,
    _head_guide,
    _smooth_motion,
)
from forge.character_conversion.shape_fitting import _guard_with_guide
from forge.character_conversion.shape_transfer import BaseMesh


def test_body_guide_recovers_broad_scale_and_translation():
    vertices = np.array(
        [(x, y, z) for y in range(0, 180, 5) for x in (-5, 5) for z in (-3, 3)],
        dtype=float,
    )
    motion = vertices * [0.2, 0, -0.1] + [1, 2, 3]
    np.testing.assert_allclose(_body_guide(vertices, motion), vertices + motion)


def test_head_guide_preserves_broad_motion_and_tapers_below_neck():
    base = np.array(
        [
            (x, y, z)
            for y in (0, 100, 147, 148, 150, 152)
            for x in (-3, 0, 3)
            for z in (-2, 2)
        ],
        dtype=float,
    )
    active = base[:, 1] >= 150
    expected = base + np.array([1.0, 0.0, -0.5])
    guide = _head_guide(base, expected - base, active)
    np.testing.assert_allclose(guide[active], expected[active])
    below_taper = base[:, 1] <= 147
    np.testing.assert_allclose(guide[below_taper], base[below_taper])
    taper = base[:, 1] == 148
    assert np.all(
        (guide[taper, 0] > base[taper, 0]) & (guide[taper, 0] < expected[taper, 0])
    )


def test_smoothing_preserves_uniform_translation():
    mesh = BaseMesh(
        np.array([[0.0, 0, 0], [1.0, 0, 0], [0.0, 1, 0]]), np.array([[0, 1, 2, -1]])
    )
    motion = np.tile([0.3, -0.1, 2.0], (3, 1))
    np.testing.assert_allclose(_smooth_motion(mesh, motion), motion)


def test_guard_compares_contacts_to_neutral_not_the_blend_guide():
    faces = np.array([[0, 1, 2, -1]])
    base = BaseMesh(np.array([[0.0, 0, 0], [1, 0, 0], [0, 1, 0]]), faces)
    guide = BaseMesh(base.vertices + [0.5, 0, 0], faces)
    desired = BaseMesh(base.vertices + [1, 0, 0], faces)
    seen = []

    def contacts(vertices, triangles):
        seen.append(vertices)
        return set()

    result, report = _guard_with_guide(
        desired, guide, quality_reference=base, contacts=contacts
    )
    np.testing.assert_array_equal(seen[0], base.vertices)
    np.testing.assert_array_equal(result.vertices, desired.vertices)
    assert report["new_self_intersections"] == 0
