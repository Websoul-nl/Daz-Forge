import json

import numpy as np
import pytest

from forge.character_conversion.shape_fit_worker import (
    WORKER_SCHEMA,
    _reference,
    run_job,
)
from forge.character_conversion.shape_fitting import _guard_with_guide
from forge.character_conversion.shape_transfer import (
    BaseMesh,
    EdgeAnchors,
    measure_shape,
    transfer_shape,
)
from forge.library_setup import G81F_BASE, G9_GEOMETRY


def test_edge_anchor_uses_actual_rim_not_the_nearby_triangle():
    v = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], dtype=float)
    faces = [[0, 1, 2, 3]]
    base = BaseMesh(v, faces)
    sculpt = v.copy()
    sculpt[2, 2], sculpt[3, 2] = 0.2, 0.4
    evaluated = BaseMesh(sculpt, faces)
    donors = np.tile([0, 1, 2], (4, 1))
    weights = np.tile([1, 0, 0], (4, 1))
    edge = EdgeAnchors([3], [[2, 3]], [[0.25, 0.75]])
    result = transfer_shape(
        base,
        evaluated,
        base,
        base,
        donors,
        weights,
        np.ones(4, bool),
        edge_anchors=edge,
    )
    np.testing.assert_allclose(result.mesh.vertices[:, 2], [0, 0, 0, 0.35])
    with pytest.raises(ValueError, match="outside the source edges"):
        transfer_shape(
            base,
            evaluated,
            base,
            base,
            donors,
            weights,
            np.ones(4, bool),
            edge_anchors=EdgeAnchors([3], [[0, 2]], [[0.25, 0.75]]),
        )


def test_guide_guard_retains_unaffected_geometry_and_checks_new_collisions():
    block = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], dtype=float)
    v = np.concatenate([block + [i * 3, 0, 0] for i in range(10)])
    faces = np.arange(len(v)).reshape(-1, 4)
    guide = BaseMesh(v, faces)
    changed = v + [0, 0, 0.4]
    changed[1, 0] = 0
    trial = BaseMesh(changed, faces)

    def collisions(positions, _):
        baseline = {(0, 2)}
        return baseline | {(0, 10)} if positions[1, 0] < 0.6 else baseline

    result, report = _guard_with_guide(trial, guide, contacts=collisions)
    assert result is not None and report["status"] == "applied"
    assert report["new_self_intersections"] == 0
    assert report["existing_guide_intersections"] == 1
    assert report["guard_iterations"] > 0
    assert 0.75 <= report["retained_motion_fraction"] <= 1
    assert not measure_shape(guide, result).needs_review
    np.testing.assert_array_equal(result.vertices[8:12], trial.vertices[8:12])


def test_guide_guard_rejects_replacing_most_of_a_fit():
    v = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], dtype=float)
    faces = [[0, 1, 2, 3]]
    guide = BaseMesh(v, faces)
    displaced = v.copy()
    displaced[1, 0] = -9
    result, report = _guard_with_guide(
        BaseMesh(displaced, faces), guide, contacts=lambda *_: set()
    )
    assert result is None and report["status"] == "manual review"
    assert "too much" in report["reason"]


def test_fit_worker_refuses_to_write_into_the_stock_library(tmp_path):
    p = tmp_path / "request.json"
    p.write_text(
        json.dumps(
            {
                "schema": WORKER_SCHEMA,
                "profile": "g81f",
                "source_asset": (tmp_path / "library" / G81F_BASE.files[0]).as_posix(),
                "target_asset": (tmp_path / "other" / G9_GEOMETRY).as_posix(),
                "output": "library/People/Shape",
            }
        )
    )
    with pytest.raises(ValueError, match="outside the installed DAZ libraries"):
        run_job(p)
    assert not (tmp_path / "library").exists()


def test_fit_worker_refuses_named_character_as_stock_reference(tmp_path):
    p = tmp_path / "request.json"
    p.write_text(
        json.dumps(
            {
                "schema": WORKER_SCHEMA,
                "profile": "g81f",
                "source_asset": (tmp_path / "library" / G81F_BASE.files[0]).as_posix(),
                "target_asset": "other/data/Daz 3D/Genesis 9/Base/Morphs/Daz 3D/Victoria 9/Victoria9.dsf",
                "source_capture": "Victoria as an explicitly selected source.json",
                "output": "preview",
            }
        )
    )
    with pytest.raises(ValueError, match="stock figure asset.*Genesis9.dsf"):
        run_job(p)
    assert not (tmp_path / "preview").exists()


@pytest.mark.parametrize("with_materials", [True, False])
@pytest.mark.parametrize("torso", ["Body", "Torso"])
def test_neutral_capture_accepts_ordered_faces_with_or_without_current_material_tags(
    tmp_path, with_materials, torso
):
    a = tmp_path / "reference.json"
    b = tmp_path / "stock.dsf"
    vertices = [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]]
    faces = [[0, 1, 2, 3, 1]]
    a.write_text(
        json.dumps(
            {
                "vertices": vertices,
                "base": vertices,
                "current": vertices,
                "materials": [torso, "Legs"],
                "faces": faces,
                "currentFaces": faces if with_materials else [row[:4] for row in faces],
            }
        )
    )
    b.write_text(
        json.dumps(
            {
                "geometry_library": [
                    {
                        "vertices": {"values": vertices},
                        "polylist": {"values": [[0, 1, 0, 1, 2, 3]]},
                    }
                ]
            }
        )
    )
    base, legs, body, current = _reference(a, b, source=True)
    np.testing.assert_array_equal(base.vertices, current.vertices)
    np.testing.assert_array_equal(legs, body)
