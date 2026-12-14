import json
from pathlib import Path
from urllib.parse import quote, unquote
from zipfile import ZipFile

import numpy as np
import pytest

from forge.material_converter import character
from forge.material_converter.atlas import read_pixels, write_pixels
from forge.material_converter.character import PBR, SHADER_FILE, UBER, convert_character
from forge.material_converter.g81_skin import _uv
from forge.material_converter.layered_color import as_native_lie_preset
from forge.material_converter.pbr_presets import SurfaceMaterial, build_g9_material_preset, read_dson
from forge.material_converter.product import CharacterProduct, SkinCandidate
from forge.material_converter.source_iray import IRAY_UBER, build_g9_iray_uber_preset


def _doc(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _texture(root, name, value):
    path = root / "Runtime/Textures" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    pixels = np.full((3, 3, 4), value, np.float32)
    pixels[..., 3] = 1
    write_pixels(path, pixels, True)


def _surface(name="Skin.png"):
    return SurfaceMaterial(channels={"diffuse": {"image_file": f"/Runtime/Textures/{name}",
                                                "type": "color", "value": [1, 1, 1]}},
                           slots={"diffuse": "diffuse"}, shader_type=IRAY_UBER)


@pytest.fixture
def conversion(tmp_path):
    root, target, bundle, output = (tmp_path / name for name in ("Source", "Target", "Bundle", "Export"))
    target.mkdir()
    bundle.mkdir()
    output.mkdir()
    _texture(root, "Skin.png", .25)
    _texture(root, "Paint.png", .75)
    zones = dict.fromkeys(("Face", "Torso", "Arms", "Legs"), _surface())
    doc = build_g9_iray_uber_preset(zones, asset_id="/People/Skin.duf")
    for row in doc["scene"]["materials"]:
        row["uv_set"] = _uv("Male", False)
    skin = _doc(root / "People/Skin.duf", doc)
    _doc(target / SHADER_FILE, build_g9_material_preset({"PBRSkin": _surface()}, {"PBRSkin": "PBRSkin"},
                                                      asset_id="/People/Schema.duf"))
    uv = np.zeros((3, 3, 2), np.uint16)
    np.savez(bundle / "tile.npz", uv=uv, source_id=np.ones((3, 3), np.uint8))
    np.savez(bundle / "eyes.npz", uv=uv, source_id=np.tile(np.arange(1, 4, dtype=np.uint8), (3, 1)))
    parts = {zone: {"file": "tile.npz", "slots": {"1": donor}} for zone, donor in (
        ("Head", "Face"), ("Body", "Torso"), ("Arms", "Arms"), ("Legs", "Legs"), ("Lashes", "Eyelashes"),
    )}
    parts["Eyes"] = {"file": "eyes.npz", "slots": {"1": "Pupils", "2": "Irises", "3": "Sclera"}}
    _doc(bundle / "G8 Base Male.json", {"schema": "daz-forge-uv-transfer/1", "generation": "G8",
                                       "source_uv": "Base Male", "target_uv": "Base Multi UDIM", "parts": parts})
    return skin, target, bundle, output


def _overlay(name="Paint.png"):
    material = SurfaceMaterial(channels={"diffuse": {"image": "#paint"}}, slots={"diffuse": "diffuse"},
                               images={"paint": {"map": [
                                   {"url": "/Runtime/Textures/Unused.png", "operation": "alpha_blend", "transparency": 1},
                                   {"url": f"/Runtime/Textures/{name}", "operation": "alpha_blend", "transparency": .6},
                               ]}})
    return as_native_lie_preset(build_g9_material_preset({"Face": material}, {"Face": "Face"},
                                                        asset_id="/People/Paint.duf", shader_url=None))


def _eyes(figure, *uvs):
    zones = dict.fromkeys(("Pupils", "Irises", "Sclera"), _surface("Paint.png"))
    doc = build_g9_material_preset(zones, {z: z for z in zones}, asset_id="/People/Eyes.duf")
    doc["asset_info"]["type"] = "preset_hierarchical_material"
    doc["scene"]["nodes"] = [{"id": figure, "geometries": [{"id": "EyesGeo"}]}]
    for row, uv in zip(doc["scene"]["materials"], uvs, strict=True):
        row.update(geometry="#EyesGeo")
        if uv is not None:
            row["uv_set"] = uv
    return doc


@pytest.mark.parametrize(("figure", "uvs", "reason"), [
    ("Genesis8Male", (_uv("Male", False), _uv("Male", False), _uv("Male", False)), None),
    ("Genesis8Male", (None, None, None), None),
    ("Genesis8_1Male", (None, None, None), "incompatible"),
    ("Genesis8Female", (_uv("Male", False), None, None), "incompatible"),
    ("Genesis9", (None, None, None), "already targets Genesis 9"),
    ("VendorEyeShell", (None, None, None), "Unsupported variant target"),
    ("Genesis8Male", (_uv("Female", False), None, None), "UV does not match"),
    ("Genesis8Male", (_uv("Male", False), _uv("Male", True), None), "UV does not match"),
    ("Genesis8Male", ("/data/Daz 3D/Genesis 8/Male/Custom.dsf#Base Male", None, None), "UV does not match"),
])
def test_eyes_validate_figure_and_authored_uv_before_projection(conversion, monkeypatch, figure, uvs, reason):
    folder = conversion[0].parent / "Variants"
    _doc(folder / "Eyes.duf", _eyes(figure, *(quote(uv, safe="/#") if uv else uv for uv in uvs)))
    calls = []
    original = character._Export.accessory

    def observe(self, part, *args, **kwargs):
        calls.append(part)
        return original(self, part, *args, **kwargs)

    monkeypatch.setattr(character._Export, "accessory", observe)
    result = convert_character(*conversion, character_name="Eyes", variants_folder=folder)
    report = read_dson(result.report)
    if reason is None:
        assert calls == ["Eyes"]
        assert len(result.presets) == 2
        assert "Genesis9Eyes" in (result.folder / "Content" / result.presets[-1]).read_text()
    else:
        assert not calls
        assert len(result.presets) == 1
        assert any(row["target"] == "Eyes.duf" and reason in row["reason"] for row in report["review"])


def test_native_lie_keeps_selection_only_but_checks_explicit_targets(conversion):
    folder = conversion[0].parent / "Variants"
    _doc(folder / "Native.duf", _overlay())
    incompatible = _overlay()
    for animation in incompatible["scene"]["animations"]:
        animation["url"] = animation["url"].replace("name://@selection", "Genesis8Female")
    _doc(folder / "Wrong.duf", incompatible)
    result = convert_character(*conversion, character_name="Paint", variants_folder=folder)
    assert [Path(path).name for path in result.presets] == [f"01 Skin - {UBER}.duf", "Native.duf"]
    assert read_dson(result.folder / "Content" / result.presets[-1])["asset_info"]["type"] == "preset_layered_image"
    assert any(r["target"] == "Wrong.duf" and "incompatible" in r["reason"] for r in read_dson(result.report)["review"])


@pytest.mark.parametrize(("animated", "reason"), [
    (False, "UV does not match"), (True, "Animated variant UV"),
])
def test_incompatible_or_animated_local_uv_is_rejected_before_projection(conversion, monkeypatch, animated, reason):
    folder = conversion[0].parent / "Variants"
    doc = _eyes("Genesis8Male", None, None, None)
    keys = [[0, _uv("Female", False)]]
    if animated:
        keys.append([1, _uv("Male", False)])
    doc["scene"]["animations"].append({"url": "#Irises:?uv_set/value", "keys": keys})
    _doc(folder / "Animated.duf", doc)

    def no_projection(*args):
        pytest.fail("A variant with an animated UV assignment must not be projected")

    monkeypatch.setattr(character._Export, "accessory", no_projection)
    result = convert_character(*conversion, character_name="Animated", variants_folder=folder)
    assert len(result.presets) == 1
    assert any(r["target"] == "Animated.duf" and reason in r["reason"]
               for r in read_dson(result.report)["review"])


def test_selection_preset_with_static_matching_uv_can_convert_eyes(conversion):
    folder = conversion[0].parent / "Variants"
    doc = _eyes("Genesis8Male", None, None, None)
    for name in ("Irises", "Pupils", "Sclera"):
        doc["scene"]["animations"].append(
            {"url": f"Genesis8Male#materials/{name}:?uv_set", "keys": [[0, _uv("Male", False)]]}
        )
    _doc(folder / "Static.duf", doc)
    result = convert_character(*conversion, character_name="Static", variants_folder=folder)
    assert len(result.presets) == 2
    assert "Genesis9Eyes" in (result.folder / "Content" / result.presets[-1]).read_text()


def test_stock_lashes_use_their_own_uv_not_the_figures(conversion):
    skin, target, *_ = conversion
    asset = "/data/Daz 3D/Genesis 8/Male/Eyelashes/Genesis8MaleEyelashes.dsf"
    uv = "/data/Daz 3D/Genesis 8/Male/Eyelashes/UV Sets/DAZ 3D/Base/Default.dsf#Default"
    _doc(target / asset.lstrip("/"), {"geometry_library": [{"default_uv_set": uv}]})
    lashes = SurfaceMaterial(channels={"Cutout Opacity": {"image_file": "/Runtime/Textures/Paint.png",
                                                          "type": "float", "value": 1}})
    doc = build_g9_material_preset({"Eyelashes": lashes}, {"Eyelashes": "Eyelashes"}, asset_id="/People/Lashes.duf")
    doc["asset_info"]["type"] = "preset_hierarchical_material"
    doc["scene"]["nodes"] = [{"id": "Genesis8Male"}, {"id": "Lashes", "url": asset + "#Genesis8MaleEyelashes",
                                                        "parent": "#Genesis8Male", "geometries": [{"id": "lash-geo"}]}]
    [row] = doc["scene"]["materials"]
    row.update(geometry="#lash-geo", uv_set=uv)
    folder = skin.parent / "Variants"
    _doc(folder / "Stock.duf", doc)
    row["uv_set"] = _uv("Male", False)
    _doc(folder / "Wrong.duf", doc)
    result = convert_character(*conversion, character_name="Lashes", variants_folder=folder)
    assert [Path(path).name for path in result.presets] == [f"01 Skin - {UBER}.duf", "Stock.duf"]
    assert any(r["target"] == "Wrong.duf" and "verified Lashes transfer" in r["reason"]
               for r in read_dson(result.report)["review"])


def test_optional_pbr_failure_after_writes_does_not_ship_or_poison_later_outputs(conversion, monkeypatch):
    folder = conversion[0].parent / "Variants"
    _doc(folder / "Paint.duf", _overlay())
    original = character._Export.skin_preset
    written = []

    def fail_late(self, route, progress):
        original(self, route, progress)
        if route == PBR:
            preset = self.product / f"01 Skin - {route}.duf"
            assert all(p.is_file() for p in (preset, preset.with_suffix(".png"), preset.with_suffix(".tip.png")))
            pixels = read_pixels(self.path("/Runtime/Textures/Paint.png"), True)
            url = self.put(PBR, "Head", "Uncommitted", pixels, True)
            written.append(url)
            assert (self.content / url.lstrip("/")).is_file()
            raise OSError("simulated late failure")

    monkeypatch.setattr(character._Export, "skin_preset", fail_late)
    result = convert_character(*conversion, character_name="Rollback", include_pbr=True, variants_folder=folder)
    assert written
    report = read_dson(result.report)
    assert report["requested_routes"] == [UBER, PBR]
    assert "skin_readiness" not in report and PBR not in report.get("gloss_joins", {})
    assert written[0] not in report["texture_sizes"]
    assert any(r["route"] == PBR and "simulated late failure" in r["reason"] for r in report["review"])
    assert [Path(path).name for path in result.presets] == [f"01 Skin - {UBER}.duf", "Paint.duf"]
    content = result.folder / "Content"
    installed = {f"Content/{p.relative_to(content).as_posix()}" for p in content.rglob("*") if p.is_file()}
    with ZipFile(result.archive) as archive:
        assert archive.testzip() is None
        assert installed == {name for name in archive.namelist() if name.startswith("Content/")}
    assert not any("PBRSkin" in p or "Uncommitted" in p for p in installed)


def test_preinspected_product_uses_canonical_labels_and_selected_library_first(conversion, tmp_path, monkeypatch):
    skin, target, bundle, output = conversion
    root, source_root, extra = tmp_path / "Product", skin.parent.parent, tmp_path / "Extra"
    _texture(root, "Skin.png", .75)
    _texture(target, "SharedPaint.png", .1)
    _texture(extra, "SharedPaint.png", .6)
    named = _doc(extra / "Presets/Named.duf", _overlay("SharedPaint.png"))
    fallback = _doc(extra / "Presets/Fallback.duf", _overlay("SharedPaint.png"))
    dsx = root / "Runtime/Support/Product.dsx"
    product = CharacterProduct(dsx, root, "Product", (SkinCandidate(skin, "People/Skin.duf", None),),
                               (named, fallback), (), (root, source_root, extra),
                               ((skin, "People/Skin.duf"), (named, "People/Canonical/Declared.duf")))

    def no_scan(*args, **kwargs):
        pytest.fail("A pre-inspected product must not scan the DSX again")

    monkeypatch.setattr("forge.material_converter.product.load_character_product", no_scan)
    result = convert_character(*conversion, character_name="Product", character_product=product)
    assert result.presets[1].endswith("Overlays/People/Canonical/Declared.duf")
    assert result.presets[2].endswith("Overlays/Presets/Fallback.duf")
    content = result.folder / "Content"
    for relative, expected in zip(result.presets, (.25, .6, .6), strict=True):
        images = read_dson(content / relative)["image_library"]
        url = unquote(images[0]["map"][-1]["url"])
        assert read_pixels(content / url.lstrip("/"), True)[0, 0, 0] == pytest.approx(expected, abs=.01)
    with pytest.raises(ValueError, match="outside the source and DAZ libraries"):
        convert_character(skin, target, bundle, extra, character_name="Blocked", character_product=product)
    with pytest.raises(ValueError, match="not both"):
        convert_character(skin, target, bundle, output, character_name="Blocked", character_product=product,
                          product_dsx=dsx)

@pytest.mark.parametrize("stock_uv", [True, False])
def test_female_graft_for_male_requires_its_own_stock_uv_and_atlas(conversion, stock_uv):
    skin, target, bundle, output = conversion
    src = character.SkinSource("G8.1", "Base 8.1 Male", UBER, "Genesis8_1Male", True)
    manifest = bundle / "G8 Base Male.json"
    data = read_dson(manifest)
    data.update(generation=src.generation, source_uv=src.uv)
    part = character.FEMALE_ON_MALE_PART
    data["parts"][part] = {"file": "cross.npz", "join_recipe": character.FEMALE_ON_MALE_RECIPE,
                           "slots": {"1": "Genitalia", "2": "Body"}}
    _doc(manifest, data)
    uv = np.zeros((3, 3, 2), np.uint16)
    ids = np.tile(np.array([1, 2, 1], np.uint8), (3, 1))
    np.savez(bundle / "cross.npz", uv=uv, source_id=ids, coverage=np.ones((3, 3), dtype=bool),
             weld_uv=uv, weld_ids=ids, weld_mix=np.full(ids.shape, 65535, np.uint16))
    exporter = character._Export(src, {"scene": {}}, skin, character.TransferBundle(manifest, src),
                                 target, output, "Cross G9", (skin.parents[1],))
    exporter.skin["Body"] = _surface()
    exporter.base = {"Body": _surface()}
    name = "Genesis8FemaleGenitalia"
    doc = build_g9_iray_uber_preset({"Genitalia": _surface("Paint.png")}, asset_id="/People/Graft.duf")
    doc["asset_info"]["type"] = "preset_hierarchical_material"
    doc["scene"]["nodes"] = [{"id": src.owner}, {"id": name, "parent": f"#{src.owner}",
                                                 "geometries": [{"id": "graft-geo"}]}]
    asset = character.G81_FEMALE_AE_FOR_MALE if stock_uv else character.ANATOMICAL_ASSETS[0]
    doc["scene"]["materials"][0].update(geometry="#graft-geo", uv_set=f"/{asset.files[1].as_posix()}#default")
    file = _doc(skin.parent / "Graft.duf", doc)
    if not stock_uv:
        with pytest.raises(ValueError, match="UV does not match"):
            exporter._material_variant(doc, file, file.name, 1)
        assert not exporter.report["presets"]
        return
    exporter._material_variant(doc, file, file.name, 1)
    preset = read_dson(output / exporter.report["presets"][0])
    assert [node["id"] for node in preset["scene"]["nodes"]] == ["Genesis9", character.G9_FEMALE_ANATOMY]
    assert any(url.endswith("_1012.jpg") for url in exporter.report["texture_sizes"])
