import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from forge.character_conversion import wearable_transfer


def _material():
    return {
        "asset_info": {"type": "preset_hierarchical_material"},
        "scene": {
            "nodes": [{"id": "Genesis9"}, {"id": "VendorBeard", "parent": "#Genesis9",
                                         "url": "name://@selection/VendorBeard:"}],
            "animations": [{"url": "VendorBeard#materials/Beard:?diffuse/image", "keys": [[0, "#VendorBeard-map-0"]]}],
        },
        "image_library": [{"id": "VendorBeard-map-0", "map": [{"url": "/Runtime/Textures/Beard.jpg"}]}],
    }


def test_hmat_target_is_rebound_without_changing_textures_or_figure():
    material = _material()
    wearable_transfer._rewrite_hmat(material, "VendorBeard", "NewBeard")
    root, child = material["scene"]["nodes"]
    assert root["id"] == "Genesis9"
    assert child == {"id": "NewBeard", "url": "name://@selection/NewBeard:", "parent": "#Genesis9"}
    [binding] = material["scene"]["animations"]
    assert binding["url"] == "NewBeard#materials/Beard:?diffuse/image"
    assert binding["keys"] == [[0, "#VendorBeard-map-0"]]
    with pytest.raises(ValueError, match="Cannot identify"):
        wearable_transfer._rewrite_hmat(material, "WrongBeard", "SomeOtherNode")


def test_failed_native_fit_keeps_original_material_and_reports_missing_wearable(tmp_path, monkeypatch):
    library = tmp_path / "Installed"
    source = library / "People/Beard.duf"
    source.parent.mkdir(parents=True)
    source.touch()
    for stock in ("People/Genesis 8 Male/Genesis 8.1 Basic Male.duf", "People/Genesis 9/Genesis 9.duf"):
        path = library / stock
        path.parent.mkdir(parents=True)
        path.touch()
    content = tmp_path / "Content"
    content.mkdir()
    hmat = content / "Beard Color.duf"
    hmat.write_text(json.dumps(_material()), encoding="utf-8")
    before = hmat.read_bytes()
    inspected = SimpleNamespace(variant_labels=[(source, "People/Beard.duf")], root=library, roots=())
    details = {"review": [], "fitted_materials": {"VendorBeard": {
        "source": str(source), "label": "People/Beard.duf", "role": "Beard", "presets": [hmat.name],
    }}}

    def fail(_work, config, studio, check_cancel):
        check_cancel()
        assert Path(config["output"]).resolve() not in (library.resolve(), content.resolve())
        assert studio == Path("DAZStudio.exe")
        raise ValueError("The projection failed")

    monkeypatch.setattr(wearable_transfer, "_stock_run", fail)
    wearable_transfer.integrate_head_wearables(
        content, details, inspected, SimpleNamespace(generation="G8.1", uv="Base 8.1 Male"), library,
        "Pablo 9", lambda _: None, studio=Path("DAZStudio.exe"),
    )
    assert hmat.read_bytes() == before and list(content.iterdir()) == [hmat]
    [review] = details["review"]
    assert review["target"] == "People/Beard.duf" and "Not exported: The projection failed" in review["reason"]
