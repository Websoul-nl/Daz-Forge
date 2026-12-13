from urllib.parse import unquote

import pytest

from forge.character_conversion.prepare import (
    ATLAS_PROFILES,
    FEMALE_FIT_SCENE,
    read_dson,
)
from forge.material_converter.skin_detail import NATIVE_DETAIL_DEPENDENCIES


def _paths(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "url" and isinstance(child, str):
                decoded = unquote(child).split("#", 1)[0].lstrip("/")
                if decoded:
                    yield decoded.casefold()
            else:
                yield from _paths(child)
    elif isinstance(value, list):
        for child in value:
            yield from _paths(child)


@pytest.mark.parametrize("profile", ATLAS_PROFILES.values(), ids=lambda spec: spec.key)
def test_skin_calibration_scene_references_only_stock_figures_and_clone(profile):
    gender = profile.gender
    target = "data/Daz 3D/Genesis 9/Base"
    if profile.generation == "G8.1":
        source = f"data/Daz 3D/Genesis 8/{gender} 8_1"
        mesh, uv = f"Genesis8_1{gender}.dsf", f"Base 8.1 {gender}.dsf"
    else:
        source = f"data/Daz 3D/Genesis 8/{gender}"
        mesh, uv = f"Genesis8{gender}.dsf", f"Base {gender}.dsf"
    expected = {
        f"{source}/{mesh}",
        f"{source}/UV Sets/Daz 3D/Base/{uv}",
        f"{target}/Genesis9.dsf",
        f"{target}/UV Sets/Daz 3D/Base/Base Multi UDIM.dsf",
        f"{target}/Morphs/Daz 3D/Clones/CloneGenesis8{gender}.dsf",
    }
    assert set(_paths(read_dson(profile.scene)["scene"])) == {
        path.casefold() for path in expected
    }


def test_female_graft_fit_scene_references_only_genesis_9_and_its_stock_clone():
    assert set(_paths(read_dson(FEMALE_FIT_SCENE)["scene"])) == {
        "data/daz 3d/genesis 9/base/genesis9.dsf",
        "data/daz 3d/genesis 9/base/morphs/daz 3d/clones/clonegenesis8female.dsf",
    }


def test_native_skin_detail_dependencies_are_genesis_9_base_textures():
    root = "runtime/textures/daz/characters/genesis9/base/skin_details/"
    assert NATIVE_DETAIL_DEPENDENCIES
    assert all(path.casefold().startswith(root) for path in NATIVE_DETAIL_DEPENDENCIES)
