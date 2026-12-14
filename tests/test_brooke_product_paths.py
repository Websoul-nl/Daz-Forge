import numpy as np
import pytest

from forge.character_conversion.figure_profiles import figure_profile
from forge.character_conversion.morph_bank import _primary_role
from forge.character_conversion.product_morphs import (
    CALIBRATION_FILES, WHOLE_FIT_FILES, _morph_asset, calibration_for_source, local_shape_calibration,
)
from forge.character_conversion.wearable_transfer import _rewrite_hmat, supports_head_wearables
from forge.material_converter.character import MAKEUP_CHANNELS, PBR_VARIANT_CHANNELS, SkinSource, head_wearable_owners
from forge.material_converter.g9_presets import bind_g9_material_hierarchy
from forge.material_converter.package import _hierarchical_material_urls


def test_primary_role_requires_full_character_label_not_an_arbitrary_fhm():
    assert _primary_role("Example 8.1", {"id": "FHMExample", "label": "Example 8.1 Head"}) == "Head"
    assert _primary_role("Example 8.1", {"id": "FHMExample", "label": "Example 8.1 Head Detail"}) is None
    assert _primary_role("Example 8.1", {"id": "Other", "label": "Example 8.1 Head"}) is None


def test_calibration_is_optional_and_belongs_to_app_data(tmp_path):
    registry = tmp_path / "tokens.json"
    assert local_shape_calibration(registry) is None
    profile = tmp_path / "shape-calibration" / "g81f"
    profile.mkdir(parents=True)
    for file in ("source.json", "guide.json", "private_correspondence_anchored.npz"):
        (profile / file).touch()
    assert local_shape_calibration(registry) == profile.parent


@pytest.mark.parametrize(("generation", "uv", "key", "mesh", "count"), [
    ("G8", "Base Female", "g8f", "Genesis8Female", 16556),
    ("G8", "Base Male", "g8m", "Genesis8Male", 16384),
    ("G8.1", "Base 8.1 Female", "g81f", "Genesis8_1Female", 16556),
    ("G8.1", "Base 8.1 Male", "g81m", "Genesis8_1Male", 16384),
    ("G8.1", "Base Male", "g81m", "Genesis8_1Male", 16384),
])
def test_shape_and_wearable_routing_share_stock_figure(generation, uv, key, mesh, count, tmp_path):
    source = SkinSource(generation, uv, "PBRSkin", None, False)
    stock = figure_profile(source)
    assert (stock.key, stock.figure_name, stock.vertex_count) == (key, mesh, count)
    assert stock.actor.name == f"Genesis {generation[1:]} Basic {stock.gender}.duf"
    assert supports_head_wearables(source)

    opposite = tmp_path / ("g81m" if stock.gender == "Female" else "g81f")
    opposite.mkdir()
    for file in (*CALIBRATION_FILES.values(), *WHOLE_FIT_FILES):
        (opposite / file).touch()
    assert calibration_for_source(source, tmp_path) is None

    shared = tmp_path / stock.shared_calibration
    shared.mkdir()
    for file in (*CALIBRATION_FILES.values(), *WHOLE_FIT_FILES):
        (shared / file).touch()
    assert calibration_for_source(source, tmp_path) == shared
    if key != stock.shared_calibration:
        specific = tmp_path / key
        specific.mkdir()
        for file in (*CALIBRATION_FILES.values(), *WHOLE_FIT_FILES):
            (specific / file).touch()
        assert calibration_for_source(source, tmp_path) == specific


def test_incomplete_whole_fit_cannot_select_legacy_preview(tmp_path):
    profile = tmp_path / "g81f"
    profile.mkdir()
    for file in (*CALIBRATION_FILES.values(), "whole-fit.json"):
        (profile / file).touch()
    source = SkinSource("G8.1", "Base 8.1 Female", "PBRSkin", None, False)
    assert calibration_for_source(source, tmp_path) is None


def test_g9_dial_uses_sparse_vertex_deltas_and_keeps_rig_links_out():
    motion = np.array([[0, 0, 0], [1.25, 0.0, -0.5], [0, 0, 0]])
    doc = _morph_asset("data/Daz Forge/test.dsf", "/data/base.dsf#geometry", "TestDial", "Test 9", "Body", motion)
    [mod] = doc["modifier_library"]
    assert mod["morph"] == {"vertex_count": 3, "deltas": {"count": 1, "values": [[1, 1.25, 0, -0.5]]}}
    assert mod["channel"]["auto_follow"] and mod["channel"]["value"] == 0
    assert "formulas" not in mod
    assert doc["scene"]["modifiers"] == [{"id": "TestDial-1", "url": "#TestDial"}]


def test_two_surface_brow_can_be_found_and_both_colors_retargeted():
    owner = "Vendor 8.1 Eyebrow"
    wearable_doc = {"asset_info": {"type": "wearable"}, "scene": {
        "nodes": [{"name": owner, "parent": "name://@selection:", "conform_target": "name://@selection:",
                   "geometries": [{"id": "eyebrow"}]}],
        "materials": [{"geometry": "#eyebrow", "groups": ["Color01", "Color02"]}],
    }}
    assert head_wearable_owners("People/Vendor Eyebrows.duf", wearable_doc) == {owner: {"color01", "color02"}}
    preset = {"asset_info": {"type": "preset_material"}, "scene": {"animations": [
        {"url": f"name://@selection#materials/{name}:?diffuse/value", "keys": [[0, [0.2, 0.3, 0.4]]]}
        for name in ("Color01", "Color02")
    ]}}
    bound = bind_g9_material_hierarchy({owner: preset}, asset_id="/People/test.duf",
                                       fitted_owners=frozenset({owner}))
    assert len(_hierarchical_material_urls(bound["scene"])) == 2
    _rewrite_hmat(bound, owner, "NewBrows")
    assert bound["scene"]["nodes"][1]["url"] == "name://@selection/NewBrows:"
    assert [a["url"] for a in bound["scene"]["animations"]] == [
        "NewBrows#materials/Color01:?diffuse/value", "NewBrows#materials/Color02:?diffuse/value",
    ]


def test_native_makeup_channels_are_kept_as_variant_edits():
    assert MAKEUP_CHANNELS <= PBR_VARIANT_CHANNELS
    assert {"Makeup Enable", "Makeup Weight", "Makeup Base Color", "Makeup Roughness Mult"} <= MAKEUP_CHANNELS
