import numpy as np
import pytest

from forge.character_conversion.shape_transfer import BaseMesh, transfer_shape, write_morph_obj


@pytest.fixture
def meshes():
    v = np.array([[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]], dtype=float)
    faces = [[0, 1, 2, 3]]
    neutral = BaseMesh(v, faces)
    fitted = BaseMesh(v + [0, 0, .2], faces)
    donors = np.array([[0, 1, 2]] * 3 + [[0, 2, 3]])
    coeff = np.array([[1, 0, 0], [0, 1, 0], [0, 0, 1], [0, 0, 1]], dtype=float)
    return neutral, fitted, donors, coeff


def test_shape_delta_uses_fitted_target_but_preserves_stock_order(tmp_path, meshes):
    base, fitted, donors, coeff = meshes
    motion = np.array([[0, 0, 0], [0, 0, .1], [0, 0, .2], [0, 0, .1]])
    sculpt = BaseMesh(base.vertices + motion, base.faces)
    actual = transfer_shape(base, sculpt, base, fitted, donors, coeff, np.ones(4, bool))
    np.testing.assert_allclose(actual.mesh.vertices, fitted.vertices + motion)
    np.testing.assert_array_equal(actual.mesh.faces, base.faces)
    assert actual.mapped_vertices == 4 and actual.extended_vertices == 0
    assert not actual.needs_review
    path = write_morph_obj(tmp_path / "Shape.obj", actual)
    assert path.read_text().splitlines()[-1] == "f 1 2 3 4"
    with pytest.raises(FileExistsError):
        write_morph_obj(path, actual)


def test_unmapped_motion_stays_on_connected_target_surface(meshes):
    base, fitted, donors, coeff = meshes
    shape = BaseMesh(base.vertices + [0, 0, .2], base.faces)
    actual = transfer_shape(base, shape, base, fitted, donors, coeff, [True, False, False, False])
    assert not actual.needs_review
    assert actual.mapped_vertices == 1 and actual.extended_vertices == 3
    np.testing.assert_allclose(actual.mesh.vertices, fitted.vertices + [0, 0, .2], atol=.0002)


def test_unmodified_source_returns_exact_fitted_reference(meshes):
    base, fitted, donors, coeff = meshes
    result = transfer_shape(base, base, base, fitted, donors, coeff, [True, False, True, False])
    np.testing.assert_array_equal(result.mesh.vertices, fitted.vertices)
    assert result.extended_vertices == 0 and not result.needs_review


def test_order_and_correspondence_mismatches_are_rejected(meshes):
    base, fitted, donors, coeff = meshes
    reordered = BaseMesh(fitted.vertices, [[1, 0, 2, 3]])
    with pytest.raises(ValueError, match="Source shape.*vertex order"):
        transfer_shape(base, reordered, base, fitted, donors, coeff, np.ones(4, bool))
    with pytest.raises(ValueError, match="Fitted target.*vertex order"):
        transfer_shape(base, base, base, reordered, donors, coeff, np.ones(4, bool))
    donors[0] = [1, 2, 3]
    with pytest.raises(ValueError, match="outside the source triangles"):
        transfer_shape(base, base, base, fitted, donors, coeff, np.ones(4, bool))
    coeff[0] *= .5
    with pytest.raises(ValueError, match="barycentric weights"):
        transfer_shape(base, base, base, fitted, donors, coeff, np.ones(4, bool))


def test_unsafe_shape_is_reported_and_not_written(tmp_path, meshes):
    base, fitted, donors, coeff = meshes
    v = base.vertices.copy()
    v[1] = v[0]
    sculpt = BaseMesh(v, base.faces)
    result = transfer_shape(base, sculpt, base, fitted, donors, coeff, np.ones(4, bool))
    assert result.suspect_edges and result.suspect_triangles
    p = tmp_path / "Rejected.obj"
    with pytest.raises(ValueError, match="Shape needs review"):
        write_morph_obj(p, result)
    assert not p.exists()
