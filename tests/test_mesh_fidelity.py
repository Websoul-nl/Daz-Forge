import numpy as np
import pytest

from forge.character_conversion.mesh_fidelity import compare_meshes


def fixture(abdomen_front=7, knee_width=6, knee_center=10, split_head=False):
    vertices, faces = [], []

    def box(x0, x1, y0, y1, z0, z1):
        i = len(vertices)
        vertices.extend((x, y, z) for y in (y0, y1) for z in (z0, z1) for x in (x0, x1))
        faces.extend(tuple(i + j for j in face) for face in
                     ((0, 1, 3, 2), (4, 5, 7, 6), (0, 1, 5, 4), (2, 3, 7, 6),
                      (0, 2, 6, 4), (1, 3, 7, 5)))

    box(-10, 10, 0, 10, -5, 7)
    box(-14, 14, 85, 115, -8, abdomen_front)
    for center in (-10, knee_center):
        box(center - knee_width / 2, center + knee_width / 2, 40, 60, -4, 5)
    box(-6, 6, 161, 180, -6, 6)
    if split_head:
        a, b, c, d = faces.pop()
        tip = len(vertices)
        vertices.append(tuple(np.mean(np.asarray(vertices)[[a, b, c, d]], axis=0)))
        faces.extend((u, v, tip) for u, v in ((a, b), (b, c), (c, d), (d, a)))
    return np.asarray(vertices, float), faces


def test_unlike_topology_and_floor_origins_give_the_same_surface_score():
    source, source_faces = fixture()
    target, target_faces = fixture(split_head=True)
    target[:, 1] += 3
    result = compare_meshes(source, source_faces, target, target_faces)
    assert len(source) != len(target)
    assert result["height_delta_mm"] == 0
    assert all(channel["max_abs_mm"] == 0 for region in result["regions"].values()
               for channel in region["channels"].values())


def test_belly_depth_and_knee_stance_are_reported_separately():
    source, source_faces = fixture()
    target, target_faces = fixture(abdomen_front=8.5, knee_width=7, knee_center=12)
    result = compare_meshes(source, source_faces, target, target_faces)["regions"]
    assert result["abdomen"]["channels"]["front"]["mean_abs_mm"] == 15
    assert result["abdomen"]["channels"]["back"]["mean_abs_mm"] == 0
    assert result["left_knee"]["channels"]["width"]["mean_abs_mm"] == 10
    assert result["left_knee"]["channels"]["lateral_center"]["mean_abs_mm"] == 20
    assert result["right_knee"]["channels"]["lateral_center"]["mean_abs_mm"] == 0


def test_invalid_capture_is_not_reported_as_a_match():
    source, faces = fixture()
    target = source.copy()
    target[0, 2] = np.nan
    with pytest.raises(ValueError, match="finite"):
        compare_meshes(source, faces, target, faces)
    with pytest.raises(ValueError, match="Invalid face"):
        compare_meshes(source, [*faces, (0, 1, 2000)], source, faces)
