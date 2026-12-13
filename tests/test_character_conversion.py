import json
import os
from pathlib import Path
from urllib.parse import unquote
from zipfile import ZipFile

import numpy as np
import pytest
from PySide6.QtCore import QEventLoop, QMimeData, QPointF, QTimer, Qt, QUrl
from PySide6.QtGui import QDropEvent, QFontDatabase
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog

from forge.material_converter.atlas import read_pixels, write_pixels
from forge.character_conversion.prepare import ANATOMY_JOIN_RECIPE
from forge.library_setup import ANATOMICAL_ASSETS, G9_GEOMETRY, G9_UV
from forge.material_converter.character import (
    PBR, UBER, SHADER_FILE, SkinSource, TransferBundle, convert_character, has_bundled_transfers, inspect_skin,
)
from forge.material_converter.layered_color import as_native_lie_preset
from forge.material_converter.g9_presets import G9_MALE_ANATOMY, G9_UNCIRCUMCISED_CONTROL
from forge.material_converter.pbr_presets import SurfaceMaterial, build_g9_material_preset, extract_surfaces, read_dson
from forge.material_converter.product import load_character_product
from forge.material_converter.source_iray import IRAY_UBER, build_g9_iray_uber_preset
from forge.analyzer.support import parse_support_metadata
from forge.product_workflow import ProductRequest, export_product, inspect_product
from forge.ui.main_window import MainWindow
from forge.ui.pages.character_conversion_page import CharacterConversionPage


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    if not QFontDatabase.families() and "WINDIR" in os.environ:
        QFontDatabase.addApplicationFont(str(Path(os.environ["WINDIR"]) / "Fonts/segoeuib.ttf"))
    return app


def test_export_rigging_from_character_tab_without_a_material_source(qapp, tmp_path, monkeypatch):
    page = CharacterConversionPage(output=str(tmp_path))
    monkeypatch.setattr(QInputDialog, "getText", lambda *args: ("My Character", True))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args, **kwargs: (str(tmp_path / "Fit"), ""))
    assert not page.convert_button.isEnabled()
    assert page.rigging_button.isEnabled()
    page.rigging_button.click()
    script = tmp_path / "Fit.dsa"
    assert script.is_file()
    assert 'var morphName = "My Character";' in script.read_text(encoding="utf-8")
    assert page.status.text().startswith("Rigging script exported:")


def test_mixed_product_exports_two_distinct_install_identities_with_source_artists(
    trial, monkeypatch, tmp_path,
):
    presets, base_library, transfer, out = trial
    install = tmp_path / "Installed"
    manifest = install / "Runtime/Support/Darius.dsx"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("""<ContentDBInstall><Products><Product VALUE="Darius 8">
      <StoreID VALUE="DAZ 3D"/><ProductToken VALUE="333333"/>
      <Vendor VALUE="Vendor Name"/><Artists><Artist VALUE="Original Artist"/></Artists>
      <Assets><Asset VALUE="/People/Iray.duf"><ContentType VALUE="Preset/Materials"/>
        <Categories><Category VALUE="/Default/Materials/Darius"/></Categories>
        <Userwords><Userword VALUE="Darius"/></Userwords>
      </Asset><Asset VALUE="/People/Genesis 8 Male/Poses/Darius/Standing.duf"/></Assets>
      </Product></Products></ContentDBInstall>""", encoding="utf-8")
    pose = install / "People/Genesis 8 Male/Poses/Darius/Standing.duf"
    pose.parent.mkdir(parents=True)
    pose.write_text(json.dumps({"asset_info": {"type": "preset_pose"}, "scene": {"animations": [
        {"url": "name://@selection:?rotation/x/value", "keys": [[0, 25]]}
    ]}}), encoding="utf-8")
    for relative in (G9_GEOMETRY, G9_UV):
        asset = base_library / relative
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("forge.product_workflow.BUNDLED_TRANSFERS", transfer)
    monkeypatch.setattr("forge.material_converter.character.BUNDLED_TRANSFERS", transfer)
    inspection = inspect_product(manifest, libraries=(base_library,))
    assert inspection.skin_choices[0].path == presets / "Iray.duf"
    from dataclasses import replace
    request = ProductRequest("convert", replace(inspection.metadata, name="Darius 9"), ("skin", "poses"))
    result = export_product(inspection, request, output_dir=out, g9_library=base_library)
    assert [o.status for o in result.outcomes] == ["Converted", "Converted"]
    emitted = []
    for outcome in result.outcomes:
        with ZipFile(outcome.files[0]) as archive:
            assert archive.testzip() is None
            [support] = (name for name in archive.namelist()
                         if name.startswith("Content/Runtime/Support/") and name.endswith(".dsx"))
            emitted.append(parse_support_metadata(archive.read(support)))
    assert {m.product_name for m in emitted} == {"Darius 9 - Materials", "Darius 9 - Poses"}
    assert len({m.product_token for m in emitted} | {"333333"}) == 3
    assert all(m.store_id == "DAZ 3D" and m.vendor == "Vendor Name" and m.artists == ("Original Artist",)
               for m in emitted)
    material = next(m for m in emitted if m.product_name.endswith("Materials"))
    [base_skin] = [h for h in material.assets if Path(h.path).name.startswith("01 Skin - ")]
    assert base_skin.categories == ("/Default/Materials/Iray/Masculine/Darius 9/Skin",)
    assert base_skin.userwords == ("Darius",)
    assert list((result.folder / "skin").iterdir()) == [result.outcomes[0].files[0]]
    skin_only = export_product(inspection, replace(request, tasks=("skin",)), output_dir=out,
                               g9_library=base_library)
    assert {p.name for p in skin_only.folder.iterdir()} == {"Review.json", skin_only.outcomes[0].files[0].name}
    assert json.loads(skin_only.report.read_text())["task_details"]["skin"]["presets"]

    def failed_material(*_args, **_kwargs):
        raise ValueError("Material fixture failed after preflight")

    monkeypatch.setattr("forge.product_workflow.convert_character", failed_material)
    partial = export_product(inspection, request, output_dir=out, g9_library=base_library)
    assert [o.status for o in partial.outcomes] == ["Needs review", "Converted"]
    assert not (partial.folder / "skin").exists()


@pytest.fixture
def trial(tmp_path, qapp):
    library = tmp_path / "Library"
    texture = library / "Runtime/Textures/Skin.png"
    texture.parent.mkdir(parents=True)
    pixels = np.full((4, 4, 4), .5, np.float32)
    pixels[..., 3] = 1
    write_pixels(texture, pixels, True)
    skin = SurfaceMaterial(shader_type=IRAY_UBER, channels={
        "diffuse": {"value": [1, 1, 1], "image_file": "/Runtime/Textures/Skin.png", "type": "color", "mappable": True},
        "Translucency Weight": {"value": 0},
        "Top Coat Weight": {"value": 0},
    }, slots={"diffuse":"diffuse"})
    zones = dict.fromkeys(("Face", "Torso", "Arms", "Legs"), skin)
    presets = library / "People"
    presets.mkdir()
    uber = build_g9_iray_uber_preset(zones, asset_id="/People/Iray.duf")
    pbr = build_g9_material_preset(zones, {z:z for z in zones}, asset_id="/People/PBR.duf")
    for data in (uber, pbr):
        for material in data["scene"]["materials"]:
            material["uv_set"] = "/data/Daz 3D/Genesis 8/Male/UV Sets/DAZ 3D/Base/Base Male.dsf#Base Male"
    (presets / "Iray.duf").write_text(json.dumps(uber))
    (presets / "PBR.duf").write_text(json.dumps(pbr))
    schema_file = library / SHADER_FILE
    schema_file.parent.mkdir(parents=True)
    schema = build_g9_material_preset({"PBRSkin": skin}, {"PBRSkin":"PBRSkin"}, asset_id="/People/Schema.duf")
    schema_file.write_text(json.dumps(schema))
    transfer = tmp_path / "Bundles"
    transfer.mkdir()
    np.savez(transfer / "tile.npz", uv=np.zeros((4, 4, 2), np.uint16), source_id=np.ones((4, 4), np.uint8))
    profile = {"schema": "daz-forge-uv-transfer/1", "generation": "G8", "source_uv": "Base Male",
               "target_uv": "Base Multi UDIM",
               "parts": {z: {"file":"tile.npz", "slots":{"1": donor}} for z, donor in (
                   ("Head", "Face"), ("Body", "Torso"), ("Arms", "Arms"), ("Legs", "Legs"),
               )}}
    (transfer / "G8 Base Male.json").write_text(json.dumps(profile))
    out = tmp_path / "Exports"
    out.mkdir()
    return presets, library, transfer, out


@pytest.mark.parametrize("lookup", ["current", "stale", "missing"])
def test_product_packs_only_matched_anatomical_materials(trial, monkeypatch, lookup):
    presets, library, transfer, out = trial
    texture = library / "Runtime/Textures/Graft.png"
    pixels = np.full((4, 4, 4), .2, dtype=np.float32)
    pixels[..., 3] = 1
    write_pixels(texture, pixels, True)
    ao, weight = "Ambient Occlusion Weight", "Dual Lobe Specular Weight"
    graft_ao = "/Runtime/Textures/GraftAO.png"
    body_lighting = "/Runtime/Textures/BodyLighting.png"
    write_pixels(library / graft_ao.lstrip("/"), pixels, False)
    body_pixels = pixels.copy()
    body_pixels[..., :3] = .6
    write_pixels(library / body_lighting.lstrip("/"), body_pixels, False)
    body_path = presets / "Iray.duf"
    body_doc = read_dson(body_path)
    skin = extract_surfaces(body_doc)
    for surface in skin.values():
        for channel in (ao, weight):
            surface.channels[channel] = {"type": "float", "value": 1, "image_file": body_lighting}
    body_doc = build_g9_iray_uber_preset(skin, asset_id="/People/Iray.duf")
    for entry in body_doc["scene"]["materials"]:
        entry["uv_set"] = "/data/Daz 3D/Genesis 8/Male/UV Sets/DAZ 3D/Base/Base Male.dsf#Base Male"
    body_path.write_text(json.dumps(body_doc))
    material = SurfaceMaterial(shader_type=IRAY_UBER, channels={
        "diffuse": {"type": "color", "value": [1, 1, 1], "image_file": "/Runtime/Textures/Graft.png"},
        ao: {"type": "float", "value": 1, "image_file": graft_ao},
        weight: {"type": "float", "value": 1},
    }, slots={"diffuse": "diffuse"})
    for label, asset in (("Matching AE", ANATOMICAL_ASSETS[1]), ("Wrong AE", ANATOMICAL_ASSETS[0])):
        preset = build_g9_iray_uber_preset({"Genitalia": material}, asset_id=f"/People/{label}.duf")
        preset["scene"]["animations"].extend((
            {"url": "name://@selection#materials/Genitalia:?uv_set",
             "keys": [[0, "/" + asset.files[1].as_posix() + "#default"]]},
            {"url": "name://@selection#CTRLUncircumcisedHD:?value/value", "keys": [[0, True]]},
        ))
        (presets / f"{label}.duf").write_text(json.dumps(preset))
    for relative in (G9_GEOMETRY, G9_UV):
        target = library / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("{}")
    dsx = library / "Runtime/Support/Example.dsx"
    dsx.parent.mkdir()
    dsx.write_text("""<ContentDBInstall><Products><Product VALUE="Example 8">
        <Assets><Asset VALUE="/People/Iray.duf"/><Asset VALUE="/People/Matching AE.duf"/>
        <Asset VALUE="/People/Wrong AE.duf"/></Assets></Product></Products></ContentDBInstall>""")
    if lookup != "missing":
        uv = np.zeros((4, 4, 2), np.uint16)
        mix = np.zeros((4, 4), np.uint16)
        mix[:, -1] = 65535
        np.savez(transfer / "anatomy.npz", uv=uv, source_id=np.ones((4, 4), np.uint8), body_uv=uv, body_mix=mix)
        manifest = transfer / "G8 Base Male.json"
        data = json.loads(manifest.read_text())
        data["parts"]["Anatomy"] = {"file": "anatomy.npz", "slots": {"1": "Genitalia"}}
        if lookup == "current":
            data["parts"]["Anatomy"]["join_recipe"] = ANATOMY_JOIN_RECIPE
        manifest.write_text(json.dumps(data))
    monkeypatch.setattr("forge.product_workflow.BUNDLED_TRANSFERS", transfer)
    monkeypatch.setattr("forge.material_converter.character.BUNDLED_TRANSFERS", transfer)
    inspection = inspect_product(dsx)
    result = export_product(inspection, ProductRequest("convert", inspection.metadata, ("skin",)),
                            output_dir=out, g9_library=library)
    entry, = result.outcomes
    assert entry.status == "Converted"
    details = json.loads(result.report.read_text())["task_details"]["skin"]
    assert any(row["target"].endswith("Wrong AE.duf") and "UV does not match" in row["reason"]
               for row in details["review"])
    with ZipFile(entry.files[0]) as archive:
        assert not any(name.startswith("Content/data/") for name in archive.namelist())
        grafts = [name for name in archive.namelist() if name.endswith("/Matching AE.duf")]
        if lookup != "current":
            assert not grafts
            reason = "graft lookup is out of date" if lookup == "stale" else "No matching graft lookup"
            assert any(reason in row["reason"] for row in details["review"])
            assert any(name.endswith("/01 Skin - Iray Uber.duf") for name in archive.namelist())
            return
        (graft,) = grafts
        doc = json.loads(archive.read(graft))
        surface = extract_surfaces(doc, owner=G9_MALE_ANATOMY)["Genitalia"]
        assert surface.shader_type == IRAY_UBER
        assert any(G9_UNCIRCUMCISED_CONTROL in a["url"] and a["keys"] == [[0, True]]
                   for a in doc["scene"]["animations"])
        image = surface.images[surface.channels["diffuse"]["image"][1:]]["map"][0]["url"]
        assert image.endswith("_1011.jpg")
        exported = out / "test-graft.jpg"
        exported.write_bytes(archive.read("Content/" + unquote(image).lstrip("/")))
        field = read_pixels(exported, True)
        assert field[0, :, 0] == pytest.approx([.2, .2, .2, .5], abs=.02)
        for key, original in ((ao, .2), (weight, 1.0)):
            channel = surface.channels[key]
            url = surface.images[channel["image"][1:]]["map"][0]["url"]
            stored = out / f"{key}.png"
            stored.write_bytes(archive.read("Content/" + unquote(url).lstrip("/")))
            assert read_pixels(stored, False)[0, :, 0] == pytest.approx([original] * 3 + [.6], abs=.001)


def test_uber_primary_is_real_uber_and_pbr_requires_opt_in(trial):
    presets, *args = trial
    result = convert_character(presets/"Iray.duf", *args, character_name="Primary")
    assert len(result.presets) == 1
    surfaces = extract_surfaces(read_dson(result.folder / "Content" / result.presets[0]))
    assert all(s.shader_type == IRAY_UBER for s in surfaces.values())
    with ZipFile(result.archive) as z:
        assert z.testzip() is None
        assert all("Content/" + name in z.namelist() for name in result.presets)
    assert json.loads(result.report.read_text())["review"]
    with pytest.raises(FileExistsError):
        convert_character(presets/"Iray.duf", *args, character_name="Primary")
    optional = convert_character(presets/"Iray.duf", *args, character_name="With PBR", include_pbr=True)
    assert [Path(path).name for path in optional.presets] == ["01 Skin - Iray Uber.duf", "01 Skin - PBRSkin.duf"]


def test_pbr_does_not_export_uber_even_if_option_supplied(trial):
    presets, *args = trial
    result = convert_character(presets/"PBR.duf", *args, character_name="PBR source", include_pbr=True)
    assert [Path(path).name for path in result.presets] == ["01 Skin - PBRSkin.duf"]


def test_texture_sizes_follow_the_maps_for_each_channel_and_keep_tangent_calibration(trial):
    presets, library, transfer, out = trial
    skin = extract_surfaces(read_dson(presets / "Iray.duf"))
    color = np.full((2, 2, 4), .5, np.float32)
    color[..., 3] = 1
    normal = np.empty((8, 8, 4), np.float32)
    normal[...] = [.7, .5, .96, 1]
    write_pixels(library / "Runtime/Textures/Small.png", color, True)
    write_pixels(library / "Runtime/Textures/LargeNormal.png", normal, False)
    for surface in skin.values():
        surface.channels["diffuse"]["image_file"] = "/Runtime/Textures/Small.png"
        surface.channels["Normal Map"] = {
            "image_file": "/Runtime/Textures/LargeNormal.png", "value": 1, "type": "float",
        }
    doc = build_g9_iray_uber_preset(skin, asset_id="/People/Iray.duf")
    for material in doc["scene"]["materials"]:
        material["uv_set"] = "/data/Daz 3D/Genesis 8/Male/Base.dsf#Base Male"
    (presets / "Iray.duf").write_text(json.dumps(doc))
    manifest = transfer / "G8 Base Male.json"
    profile = json.loads(manifest.read_text())
    frame = np.ones((4, 4, 2), np.float16)
    frame[..., 0] = 0
    np.savez(transfer / "frame.npz", cos_sin=frame, handedness=np.ones((4, 4), np.int8),
             valid=np.ones((4, 4), bool))
    for part in profile["parts"].values():
        part["normal_transform"] = "frame.npz"
    manifest.write_text(json.dumps(profile))

    result = convert_character(presets/"Iray.duf", library, transfer, out, character_name="Mixed Resolution")
    sizes = json.loads(result.report.read_text())["texture_sizes"]
    diffuse = [size for url, size in sizes.items() if "_diffuse_" in url]
    normals = [size for url, size in sizes.items() if "_Normal_Map_" in url]
    assert diffuse == [[2, 2]] * 4
    assert normals == [[8, 8]] * 4
    assert all(url.endswith(".jpg") for url in sizes if "_diffuse_" in url)
    assert all(url.endswith(".png") for url in sizes if "_Normal_Map_" in url)
    head = next(url for url in sizes if "Head_Normal_Map_" in url)
    projected = read_pixels(result.folder/"Content"/head.lstrip("/"), False)
    assert projected[4, 4, 0] == pytest.approx(.5, abs=.001)
    assert projected[4, 4, 1] == pytest.approx(.7, abs=.001)


@pytest.mark.parametrize(("alpha", "suffix"), [(1, ".jpg"), (0, ".png"), (.5, ".png")])
def test_base_color_jpeg_only_discards_transfer_coverage(trial, alpha, suffix):
    presets, library, transfer, out = trial
    pixels = np.full((4, 4, 4), .2 * alpha, dtype=np.float32)
    pixels[..., 3] = alpha
    write_pixels(library / "Runtime/Textures/Skin.png", pixels, True)
    ids = np.ones((4, 4), dtype=np.uint8)
    ids[:, 0] = 0
    np.savez(transfer / "tile.npz", uv=np.zeros((4, 4, 2), dtype=np.uint16), source_id=ids)
    result = convert_character(presets / "Iray.duf", library, transfer, out, character_name="Color Alpha")
    report = json.loads(result.report.read_text())
    assert len(report["texture_sizes"]) == 4
    for url in report["texture_sizes"]:
        assert url.endswith(suffix)
        output = read_pixels(result.folder / "Content" / url.lstrip("/"), True)
        if suffix == ".png":
            assert output[1, 1, 3] == pytest.approx(alpha, abs=.0001)
            assert output[1, 0, 3] == 0


def test_optional_route_failure_keeps_the_uber_export_and_records_review(trial):
    presets, library, transfer, out = trial
    (library / SHADER_FILE).unlink()
    result = convert_character(presets/"Iray.duf", library, transfer, out,
                               character_name="No shader", include_pbr=True)
    assert [Path(path).name for path in result.presets] == ["01 Skin - Iray Uber.duf"]
    report = json.loads(result.report.read_text())
    assert any(r["route"] == PBR and r["target"] == "Optional skin" for r in report["review"])


def _make_overlay(presets, texture="Skin.png"):
    source = SurfaceMaterial(
        channels={"diffuse": {"image": "#paint"}},
        slots={"diffuse":"diffuse"},
        images={"paint": {"map": [
            {"url": "/Runtime/Textures/SourcePlaceholder.jpg", "operation": "alpha_blend", "transparency": 1},
            {"url": f"/Runtime/Textures/{texture}", "operation": "alpha_blend", "transparency": .6},
        ]}},
    )
    variant = presets / "Variant"
    variant.mkdir()
    fixed = build_g9_material_preset({"Face":source}, {"Face":"Face"}, asset_id="/People/T04.duf", shader_url=None)
    (variant / "T04.duf").write_text(json.dumps(as_native_lie_preset(fixed)))
    return variant / "T04.duf"


def test_native_overlay_is_exported_by_type_and_uses_converted_skin(trial):
    presets, library, transfer, out = trial
    write_pixels(library / "Runtime/Textures/LargeLayer.png", np.ones((8, 8, 4), np.float32), True)
    paint = _make_overlay(presets, texture="LargeLayer.png")
    result = convert_character(presets/"Iray.duf", library, transfer, out, character_name="Paint",
                               variants_folder=paint.parent)
    [base, overlay] = (read_dson(result.folder / "Content" / path) for path in result.presets)
    assert overlay["asset_info"]["type"] == "preset_layered_image"
    assert extract_surfaces(overlay)["Head"].channels.keys() == {"diffuse"}
    [definition] = overlay["image_library"]
    [underlay, ink] = definition["map"]
    assert underlay["url"] in {m["url"] for image in base["image_library"] for m in image["map"]}
    assert underlay["url"].endswith(".jpg") and ink["url"].endswith(".png")
    assert ink["transparency"] == .6
    assert definition["map_size"] == [8, 8]
    assert read_pixels(result.folder/"Content"/unquote(ink["url"]).lstrip("/"), True).shape == (8, 8, 4)


@pytest.mark.parametrize("mode", ["alpha", "red"])
def test_diffuse_overlay_projects_weight_or_disables_the_pair(trial, mode):
    presets, library, transfer, out = trial
    brow = library / "Runtime/Textures/Brow.png"
    pixels = np.ones((4, 4, 4), np.float32)
    pixels[:, :2, 3] = .25
    write_pixels(brow, pixels, False)
    base = read_dson(presets / "Iray.duf")
    skins = extract_surfaces(base)
    skins["Face"].channels["Diffuse Overlay Color"] = {
        "type": "color", "value": [1, 1, 1], "image_file": "/Runtime/Textures/Brow.png",
    }
    skins["Face"].channels["Diffuse Overlay Weight"] = {
        "type": "float", "value": 1, "image_file": "/Runtime/Textures/Brow.png",
        "image_modification": {"grayscale_mode": mode},
    }
    doc = build_g9_iray_uber_preset(skins, asset_id="/People/Iray.duf")
    for row in doc["scene"]["materials"]:
        row["uv_set"] = base["scene"]["materials"][0]["uv_set"]
    (presets / "Iray.duf").write_text(json.dumps(doc))

    ids = np.tile([0, 1, 1, 2], (4, 1)).astype(np.uint8)
    uv = np.zeros((4, 4, 2), np.uint16)
    uv[..., 0] = np.array([.125, .125, .875, .875]) * 65535
    np.savez(transfer / "head.npz", uv=uv, source_id=ids)
    manifest = transfer / "G8 Base Male.json"
    data = json.loads(manifest.read_text())
    data["parts"]["Head"] = {"file": "head.npz", "slots": {"1": "Face", "2": "Torso"}}
    manifest.write_text(json.dumps(data))
    result = convert_character(presets / "Iray.duf", library, transfer, out, character_name="Brow")
    content = result.folder / "Content"
    head = extract_surfaces(read_dson(content / result.presets[0]))["Head"]
    weight = head.channels["Diffuse Overlay Weight"]
    if mode == "alpha":
        assert weight["value"] == 1
        binding = head.images[weight["image"][1:]]
        assert binding["map_gamma"] == 1
        actual = read_pixels(content / unquote(binding["map"][0]["url"]).lstrip("/"), False)
        assert actual[0, :, 0] == pytest.approx([0, .25, 1, 0], abs=.001)
        assert (actual[..., 3] == 1).all()
    else:
        assert weight["value"] == 0 and weight.get("image_file") is None
        assert head.channels["Diffuse Overlay Color"].get("image_file") is None
        assert "Disabled diffuse overlay" in result.report.read_text()


def test_skin_variant_edits_are_exported_and_matching_3delight_is_skipped(trial):
    presets, library, transfer, out = trial
    variants = presets / "Variants"
    for folder in ("Iray", "3Delight"):
        (variants / folder).mkdir(parents=True)
    off = SurfaceMaterial(channels={"Diffuse Overlay Weight": {"value": 0, "image_file": None}})
    name = "Face No Brows.duf"
    doc = build_g9_material_preset({"Face": off}, {"Face": "Face"}, asset_id="/People/Test.duf", shader_url=None)
    for relative in (f"Iray/{name}", f"3Delight/{name}", "3Delight/Legacy Only.duf"):
        (variants / relative).write_text(json.dumps(doc))
    result = convert_character(presets / "Iray.duf", library, transfer, out, character_name="Variants",
                               variants_folder=variants, build_archive=False)
    assert result.archive is None and not list(result.folder.glob("*.zip"))
    assert len(result.presets) == 2
    assert result.presets[-1].endswith("/Skin Variants/" + name)
    variant = extract_surfaces(read_dson(result.folder / "Content" / result.presets[-1]))
    assert set(variant) == {"Head"}
    weight = variant["Head"].channels["Diffuse Overlay Weight"]
    assert weight["value"] == 0 and weight.get("image_file") is None
    report = json.loads(result.report.read_text())
    assert report["skipped_3delight_with_iray"] == [f"3Delight/{name}"]
    assert any("Legacy Only.duf" in row["target"] for row in report["review"])


def _make_product(presets, library):
    overlay = _make_overlay(presets)
    (overlay.parent / "Unlisted.duf").write_bytes(overlay.read_bytes())
    actor = read_dson(presets / "Iray.duf")
    actor["asset_info"]["type"] = "character"
    (presets / "Actor.duf").write_text(json.dumps(actor))
    dsx = library / "Runtime/Support/Example.dsx"
    dsx.parent.mkdir()
    dsx.write_text("""<ContentDBInstall><Products><Product VALUE="Example">
      <Assets><Asset VALUE="/People/Iray.duf"/><Asset VALUE="People/PBR.duf"/>
        <Asset VALUE="People/Actor.duf"/><Asset VALUE="People/Variant/T04.duf"/><Asset VALUE="People/Missing.duf"/>
        <Asset VALUE="People/%2e%2e/Outside.duf"/></Assets>
      </Product></Products></ContentDBInstall>""")
    return dsx


def test_dsx_uses_bundled_transfer_and_only_exports_declared_variants(trial, monkeypatch):
    presets, library, transfer, out = trial
    dsx = _make_product(presets, library)
    product = load_character_product(dsx)
    assert [row.path.name for row in product.skins] == ["Iray.duf", "PBR.duf"]
    assert [path.name for path in product.variants] == ["T04.duf"]
    assert product.missing == ("People/Missing.duf",)
    nested = transfer / "g8-base-male-to-g9"
    nested.mkdir()
    (transfer / "tile.npz").rename(nested / "tile.npz")
    (transfer / "G8 Base Male.json").rename(nested / "manifest.json")
    monkeypatch.setattr("forge.material_converter.character.BUNDLED_TRANSFERS", transfer)
    result = convert_character(presets/"Iray.duf", library, None, out, character_name="Product", product_dsx=dsx)
    assert [Path(path).name for path in result.presets] == ["01 Skin - Iray Uber.duf", "T04.duf"]
    report = json.loads(result.report.read_text())
    assert report["product_dsx"] == str(dsx)
    assert any("Missing.duf" in row["target"] for row in report["review"])
    assert any("PBR.duf" in row["target"] for row in report["review"])


@pytest.mark.parametrize("matches_base", [True, False])
def test_dsx_exports_authored_normal_reset_as_skin_only(trial, matches_base):
    presets, library, transfer, out = trial
    base = read_dson(presets / "PBR.duf")
    surfaces = extract_surfaces(base)
    detail = {
        "Bump Strength": {"value": 2, "image_file": None},
        "Normal Map": {"value": 1, "image_file": "/Runtime/Textures/SourceNormal.jpg"},
        "Detail Enable": {"type": "bool", "value": True},
        "Detail Normal Map": {"value": 1, "image_file": "/Runtime/Textures/SourceMicroNormal.jpg"},
    }
    for surface in surfaces.values():
        surface.channels.update(detail)
    full = build_g9_material_preset(surfaces, {zone: zone for zone in surfaces}, asset_id="/People/PBR.duf")
    for row in full["scene"]["materials"]:
        row["uv_set"] = base["scene"]["materials"][0]["uv_set"]
    (presets / "PBR.duf").write_text(json.dumps(full))

    edits = dict(detail)
    if not matches_base:
        edits["Detail Normal Map"] = {"value": 1, "image_file": "/Runtime/Textures/DifferentMicroNormal.jpg"}
    reset_surfaces = dict.fromkeys(surfaces, SurfaceMaterial(channels=edits))
    reset = build_g9_material_preset(reset_surfaces, {zone: zone for zone in surfaces},
                                     asset_id="/People/Iray/Normal Maps Default.duf")
    reset_path = presets / "Iray/Normal Maps Default.duf"
    reset_path.parent.mkdir()
    reset_path.write_text(json.dumps(reset))
    manifest = library / "Runtime/Support/Normals.dsx"
    manifest.parent.mkdir()
    manifest.write_text("""<ContentDBInstall><Products><Product VALUE="Normals">
        <Assets><Asset VALUE="People/PBR.duf"/><Asset VALUE="People/Iray/Normal Maps Default.duf"/></Assets>
        </Product></Products></ContentDBInstall>""")
    product = load_character_product(manifest)
    assert [row.path.name for row in product.skins] == ["PBR.duf"]
    assert product.variants == (reset_path,)

    result = convert_character(presets / "PBR.duf", library, transfer, out, character_name="Normals",
                               character_product=product, build_archive=matches_base)
    report = read_dson(result.report)
    if not matches_base:
        assert len(result.presets) == 1
        assert any("differs from the base skin" in entry["reason"] for entry in report["review"])
        return
    base_preset, reset_preset = result.presets
    assert reset_preset.endswith("/Skin Variants/Normal Maps Default.duf")
    with ZipFile(result.archive) as archive:
        assert "Content/" + reset_preset in archive.namelist()
    new = read_dson(result.folder / "Content" / reset_preset)
    assert not new["scene"].get("materials")
    base_skin = extract_surfaces(read_dson(result.folder / "Content" / base_preset))
    converted = extract_surfaces(new)
    assert converted.keys() == {"Head", "Body", "Arms", "Legs"}
    for zone, material in converted.items():
        assert material.channels.keys() == detail.keys()
        assert material.channels["Normal Map"]["image_file"] is None
        assert material.channels["Bump Strength"]["value"] == 0
        assert material.channels["Detail Enable"]["value"] is True
        normal = material.images[material.channels["Detail Normal Map"]["image"][1:]]["map"][0]["url"]
        assert normal == base_skin[zone].channels["Detail Normal Map"]["image_file"]
        assert "/Genesis9/Base/Skin_Details/" in normal
    assert report["preset_metadata"][reset_preset]["category"] == "Skin Variant"
    assert report["preset_metadata"][reset_preset]["source"] == str(reset_path)


def test_transfer_discovery_accepts_old_and_new_paths_and_prefers_new(trial):
    _, _, transfer, _ = trial
    source = SkinSource("G8", "Base Male", UBER, None, False)
    legacy = transfer / "G8 Base Male.json"
    assert TransferBundle(transfer, source).manifest == legacy
    nested = transfer / "g8-base-male-to-g9"
    nested.mkdir()
    manifest = nested / "manifest.json"
    manifest.write_bytes(legacy.read_bytes())
    assert has_bundled_transfers(transfer, source)
    assert TransferBundle(transfer, source).manifest == legacy
    (nested / "tile.npz").write_bytes((transfer / "tile.npz").read_bytes())
    assert has_bundled_transfers(transfer, source)
    for location in (transfer, nested, manifest):
        bundle = TransferBundle(location, source)
        assert bundle.manifest == manifest
        assert bundle.load("Head")[2] == {1: "Face"}
    assert TransferBundle(legacy, source).manifest == legacy
    with pytest.raises(ValueError, match="does not match"):
        TransferBundle(nested, SkinSource("G8.1", "Base Male", UBER, None, False))


def test_character_tab_offers_override_for_missing_specific_bundle(trial, monkeypatch):
    presets, _, transfer, _ = trial
    monkeypatch.setattr("forge.ui.pages.character_conversion_page.BUNDLED_TRANSFERS", transfer)
    page = CharacterConversionPage()
    page.set_source(presets / "Iray.duf")
    assert not page.form.isRowVisible(page.transfer_row)
    (transfer / "tile.npz").unlink()
    page.inspect()
    assert page.form.isRowVisible(page.transfer_row)
    page.close()


def test_character_tab_accepts_dsx_drop_and_requires_a_choice(trial):
    presets, library, _, _ = trial
    dsx = _make_product(presets, library)
    window = MainWindow()
    page = window.character_conversion_page
    window.tabs.setCurrentWidget(page)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(dsx))])
    drop = QDropEvent(QPointF(), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    window.dropEvent(drop)
    assert drop.isAccepted()
    assert page.skin_choices.count() == 2 and not page.convert_button.isEnabled()
    page.skin_choices.setCurrentIndex(1)
    assert page.convert_button.isEnabled() and page.route.text() == PBR
    window.close()


def test_missing_uv_needs_confirmation_and_mixed_uv_rejected(trial):
    doc = read_dson(trial[0]/"Iray.duf")
    for row in doc["scene"]["materials"]:
        row.pop("uv_set")
    with pytest.raises(ValueError, match="does not state its UVs"):
        inspect_skin(doc)
    assert inspect_skin(doc, "Base Male").routes == (UBER, PBR)
    rows = doc["scene"]["materials"]
    for row in rows:
        row["uv_set"] = "/data/Daz 3D/Genesis 8/Male/Base.dsf#Base Male"
    rows[1]["uv_set"] = "/data/Daz 3D/Genesis 8/Female/Base.dsf#Base Female"
    with pytest.raises(ValueError, match="mixed UVs"):
        inspect_skin(doc)


def test_export_choices_follow_source_shader(trial):
    page = CharacterConversionPage()
    page.preset.setText(str(trial[0]/"Iray.duf"))
    page.inspect()
    assert page.route.text() == UBER
    assert not page.include_pbr.isHidden() and not page.include_pbr.isChecked()
    page.include_pbr.setChecked(True)
    page.preset.setText(str(trial[0]/"PBR.duf"))
    page.inspect()
    assert page.route.text() == PBR
    assert page.include_pbr.isHidden() and not page.include_pbr.isChecked()
    page.close()


@pytest.mark.parametrize(("with_bundle", "use_override"), ((False, False), (True, False), (True, True)))
def test_character_tab_exports_on_worker_and_displays_review(trial, monkeypatch, with_bundle, use_override):
    presets, library, transfer, out = trial
    for relative in (G9_GEOMETRY, G9_UV):
        asset = library / relative
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_text("{}", encoding="utf-8")
    root = transfer if with_bundle else transfer / "Absent"
    monkeypatch.setattr("forge.ui.pages.character_conversion_page.BUNDLED_TRANSFERS", root)
    monkeypatch.setattr("forge.material_converter.character.BUNDLED_TRANSFERS", root)
    page = CharacterConversionPage(libraries=lambda: (transfer, library))
    page.preset.setText(str(presets/"Iray.duf"))
    page.name.setText("Worker Test")
    expected = transfer
    override = transfer
    if with_bundle:
        override = transfer / "Custom"
        override.mkdir()
        for name in ("G8 Base Male.json", "tile.npz"):
            (override / name).write_bytes((transfer / name).read_bytes())
        if use_override:
            expected = override
    page.transfer.setText(str(override))
    page.output.setText(str(out))
    page.inspect_button.click()
    assert page.form.isRowVisible(page.custom_transfer) == with_bundle
    if use_override:
        page.custom_transfer.setChecked(True)
    assert page.form.isRowVisible(page.transfer_row) == (not with_bundle or use_override)
    page.convert_button.click()
    loop = QEventLoop()
    page.thread.finished.connect(loop.quit)
    QTimer.singleShot(15_000, loop.quit)
    loop.exec()
    if page.is_running():
        page.thread.quit()
        page.thread.wait()
        pytest.fail(f"Character export did not finish: {page.status.text()}")
    assert page.open_button.isEnabled(), page.status.text()
    assert page.report_path.is_file()
    assert Path(json.loads(page.report_path.read_text())["uv_transfer"]).parent == expected
    assert "No variant folder selected" in page.review.toPlainText()
    page.close()
