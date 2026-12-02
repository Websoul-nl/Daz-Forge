from pathlib import PurePosixPath

import pytest

from forge.material_converter.pbr_presets import SurfaceMaterial
from forge.material_converter.skin_detail import NATIVE_DETAIL_DEPENDENCIES, native_graft_detail
from forge.material_converter.skin_joins import match_skin_lighting


@pytest.mark.parametrize("surface", ["Head", "Arms", "Legs", "Genitalia"])
def test_body_drives_shared_lighting_without_replacing_region_maps(surface):
    body = SurfaceMaterial(channels={
        "Dual Lobe Specular Enable": {"value": True},
        "Dual Lobe Specular Ratio": {"value": .15},
        "Specular Lobe 1 Roughness": {"value": .8},
        "Translucency Weight": {"value": .6},
    })
    regional = SurfaceMaterial(channels={
        "Dual Lobe Specular Enable": {"value": False},
        "Dual Lobe Specular Ratio": {"value": .5},
        "Specular Lobe 1 Roughness": {"value": 1, "image_file": f"/Runtime/Textures/{surface}.png"},
        "Translucency Weight": {"value": .7},
    })
    match_skin_lighting(body, regional)
    assert regional.channels["Dual Lobe Specular Enable"]["value"] is True
    assert regional.channels["Dual Lobe Specular Ratio"]["value"] == .15
    assert regional.channels["Specular Lobe 1 Roughness"] == {
        "value": 1, "image_file": f"/Runtime/Textures/{surface}.png"}
    assert regional.channels["Translucency Weight"]["value"] == .7


def test_different_iray_base_models_are_not_forced_to_share_gloss():
    channels = {"Base Mixing": {"value": 0}, "Glossy Roughness": {"value": .5}}
    region = {"Base Mixing": {"value": 1}, "Glossy Roughness": {"value": .1}}
    match_skin_lighting(SurfaceMaterial(channels=channels), SurfaceMaterial(channels=region))
    assert region["Glossy Roughness"]["value"] == .1


def test_native_graft_detail_references_the_matching_installed_atlas():
    assert native_graft_detail(female=False, uncircumcised=None) == {}
    for female, shape, expected in ((True, None, "F"), (False, False, "M01"), (False, True, "M02")):
        detail = native_graft_detail(female=female, uncircumcised=shape)
        path = detail["Detail Normal Map"]["image_file"]
        assert PurePosixPath(path).name == f"Genesis9_Gens{expected}_NM_1001.jpg"
        assert path.lstrip("/") in NATIVE_DETAIL_DEPENDENCIES
