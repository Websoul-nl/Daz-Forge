import json

import numpy as np
import pytest

from forge.character_conversion.actor_fidelity import check_addon_maps
from forge.character_conversion.proportion_deltas import anatomical_head_vertices, anatomical_split, unapply_proportions
from forge.character_conversion.product_actor import attach_stock_setup
from forge.character_conversion.shape_controls import STOCK_CONTROLS, read_proportions_profile


def test_split_keeps_low_mouth_vertices_out_of_body():
    base = np.array([[0, 155, 0], [1, 155, 0], [1, 153, 0], [2, 152, 0],
                     [1, 140, 0], [2, 140, 0], [0, 150, -1], [1, 150, -1], [1, 149, -1]])
    polygons = [[0, 0, 0, 1, 2], [0, 1, 2, 3, 5, 4], [0, 2, 6, 7, 8]]
    geometry = {"polygon_material_groups": {"values": ["Head", "Body", "Mouth Cavity"]},
                "polylist": {"values": polygons}}
    movement = np.arange(base.size, dtype=float).reshape(base.shape) / 7
    head = anatomical_head_vertices(geometry)
    faces = np.array([row[2:] + ([-1] if len(row) == 5 else []) for row in polygons])
    result = anatomical_split(base, faces, head, movement)
    np.testing.assert_array_equal(head, [0, 1, 2, 6, 7, 8])
    np.testing.assert_allclose(result["Head"] + result["Body"], movement)
    np.testing.assert_array_equal(result["Body"][head], 0)
    np.testing.assert_array_equal(result["Head"][[4, 5]], 0)
    assert 0 < result["Head"][3, 0] < movement[3, 0]


def test_invert_measured_proportions_without_baking_translation():
    posed = np.array([[2, 3, 0], [1, 5, 12]])
    affine = np.array([[[1, .2, 0], [1, 2, 0], [0, 0, 1]],
                       [[2, 0, 0], [0, 1, 0], [0, 0, .8]]])
    local = np.array([[0, 1, -.2], [-3, 0, 2]])
    targets = posed + np.einsum("nik,nk->ni", affine, local)
    probes = posed + affine.transpose(2, 0, 1) * 2
    np.testing.assert_allclose(unapply_proportions(targets, posed, probes, 2), local, atol=1e-12)
    with pytest.raises(ValueError, match="unstable"):
        unapply_proportions(targets, posed, np.broadcast_to(posed, (3, 2, 3)), 1)


def test_whole_fit_reads_verified_shared_profile_and_stock_controls(tmp_path):
    profile_dir = tmp_path / "shape-calibration/proportions"
    profile_dir.mkdir(parents=True)
    product = "a" * 64
    dial = "body_bs_ProportionHeight"
    calibration = profile_dir.parent / "g81f"
    library = tmp_path / "starter"
    stock = library / STOCK_CONTROLS[dial].lstrip("/")
    stock.parent.mkdir(parents=True)
    stock.write_text(json.dumps({"modifier_library": [{"id": dial, "channel": {"min": -1, "max": 1}}]}))
    plan = {"verified_fidelity": True, "stock_controls": {dial: .2}}
    assert read_proportions_profile(calibration, product, (library,)) is None
    (profile_dir / (product + ".json")).write_text(json.dumps(plan))
    assert read_proportions_profile(calibration, product, (library,)) == plan
    with pytest.raises(ValueError, match="Missing stock"):
        read_proportions_profile(calibration, product, (tmp_path,))


def test_actor_readback_differentiates_packaged_map_from_same_named_installed_map(tmp_path):
    content = tmp_path / "Content"
    expected = content / "Runtime/Textures/Forge/Eyes.png"
    expected.parent.mkdir(parents=True)
    expected.touch()
    old = tmp_path / "Eyes.png"
    old.touch()
    preset = "People/Actor/Accessories/Eyes - Default.duf"
    path = content / preset
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"image_library": [{"map": [{"url": "/Runtime/Textures/Forge/Eyes.png"}]}]}))
    result = check_addon_maps(content, {"presets": [preset]}, {
        "Eye Left": str(expected), "Eye Right": str(old),
    })
    assert result["Eye Left"]["matches_packaged_preset"]
    assert not result["Eye Right"]["matches_packaged_preset"]


def test_whole_actor_does_not_overlay_stock_navel_and_mouth_shape():
    stock = {"scene": {"extra": [{"type": "scene_post_load_script",
                                "script": "data/Daz 3D/Genesis 9/Base/Tools/Utilities/Character Addon Loader.dse",
                                "settings": {"PostLoadAddons": {"value": {}}}}]}}
    doc = {"asset_info": {"type": "character"}, "scene": {
        "nodes": [{"id": "Genesis9", "url": "Genesis9.dsf#Genesis9"}],
        "modifiers": [{"url": "Base.dsf#" + key}
                      for key in ("body_bs_Navel_HD3", "head_bs_MouthRealism_HD3", "ForgeCharacter")],
    }}
    actor = attach_stock_setup(doc, stock, {"presets": [], "whole_shape_fit": {"status": "preview"}})
    assert actor["scene"]["modifiers"] == [{"url": "Base.dsf#ForgeCharacter"}]
