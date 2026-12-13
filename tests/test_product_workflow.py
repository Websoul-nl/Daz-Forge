from dataclasses import replace
import json
import os
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import pytest

from forge.analyzer.gather import gather_dsx
from forge.analyzer.scan_progress import ScanControl
from forge.analyzer.support import SupportAssetHint, parse_support_metadata
from forge.material_converter.character import PBR, SkinSource
from forge.material_converter.product import CharacterProduct, SkinCandidate
from forge import product_workflow
from forge.product_workflow import ProductRequest, export_product, inspect_product, suggest_output_name, task_options
from forge.pose_converter.converter import PoseConversionPreset
from forge.product_tokens import record_product_token_build, source_identity_from_path


POSE = "People/Genesis 8 Male/Poses/Darius/Stand.duf"
PROP = "Props/Darius/Stand#1%20.duf"
GUID = "238dbbed-4404-444a-b720-c3f6b6cd08c0"


def _write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, dict):
        payload = json.dumps(payload)
    path.write_text(payload, encoding="utf-8")
    return path


def _manifest(root, name="Darius 8", filename="Darius.dsx", *, paths=(POSE,), supporting=()):
    base = ET.Element("ContentDBInstall")
    product = ET.SubElement(ET.SubElement(base, "Products"), "Product", VALUE=name)
    for key, value in (("StoreID", "DAZ 3D"), ("ProductToken", "43210"), ("GlobalID", GUID),
                       ("Vendor", "Vendor Studio")):
        ET.SubElement(product, key, VALUE=value)
    ET.SubElement(ET.SubElement(product, "Artists"), "Artist", VALUE="A. Artist")
    assets = ET.SubElement(product, "Assets")
    for path in paths:
        asset = ET.SubElement(assets, "Asset", VALUE="/" + path)
        if path == POSE:
            ET.SubElement(asset, "ContentType", VALUE="Preset/Pose")
            ET.SubElement(asset, "Audience", VALUE="General")
            ET.SubElement(ET.SubElement(asset, "Categories"), "Category", VALUE="/Default/Poses/Darius")
            ET.SubElement(ET.SubElement(asset, "Compatibilities"), "Compatibility", VALUE="/Genesis 8/Male")
            ET.SubElement(ET.SubElement(asset, "Userwords"), "Userword", VALUE="standing")
    support = ET.SubElement(product, "SupportAssets")
    for path in supporting:
        ET.SubElement(support, "SupportAsset", VALUE="/" + path)
    return _write(root / "Runtime/Support" / filename, ET.tostring(base, encoding="unicode"))


def _mixed(tmp_path, *, missing=False):
    root = tmp_path / "Installed"
    _write(root / POSE, {"asset_info": {"type": "preset_pose"}, "scene": {"animations": [
        {"url": "name://@selection:?rotation/x/value", "keys": [[0, 0], [1, 25], [2, 0]]}
    ]}})
    _write(root / PROP, {"asset_info": {"type": "scene_subset"}})
    _write(root / "People/Genesis 8 Male/Characters/Darius.duf", {"asset_info": {"type": "character"}})
    src = _manifest(root, paths=(POSE, PROP, "People/Genesis 8 Male/Characters/Darius.duf"),
                    supporting=("Presets/Optional/Not Installed.duf",) if missing else ())
    return root, src


def _options(inspection, mode):
    return {option.key: option for option in task_options(
        inspection, mode=mode, preset=PoseConversionPreset.G8_TO_G9, skin=None, g9_library=None,
    )}


def _output_support(zip_path):
    with ZipFile(zip_path) as archive:
        name, = (name for name in archive.namelist() if name.startswith("Content/Runtime/Support/") and name.endswith(".dsx"))
        return parse_support_metadata(archive.read(name)), archive.namelist()


def test_head_wearables_are_counted_and_included_with_g81_male_skin(tmp_path):
    root = tmp_path / "Installed"
    anatomy = "People/Genesis 8 Male/Anatomy/Pablo 8.1/"
    beard, brows, shade = (anatomy + name for name in ("Beard.duf", "Eyebrows.duf", "Beard Color.duf"))
    for path, surface in ((beard, "Beard"), (brows, "Eyebrows")):
        _write(root / path, {"asset_info": {"type": "wearable"}, "scene": {
            "nodes": [{"name": surface, "parent": "name://@selection:", "conform_target": "name://@selection:",
                       "geometries": [{"id": "mesh"}]}],
            "materials": [{"geometry": "#mesh", "groups": [surface]}],
        }})
    _write(root / shade, {"asset_info": {"type": "preset_hierarchical_material"}})
    inspection = inspect_product(_manifest(root, name="Pablo 8.1", paths=(beard, brows, shade)))
    assert {a.path for a in inspection.assets if a.category == "wardrobe" and a.head_wearable} == {beard, brows}
    assert {a.path for a in inspection.assets if a.category == "skin"} == {shade}
    candidate = SkinCandidate(root / shade, shade, SkinSource("G8.1", "Base 8.1 Male", PBR, None, False))
    inspection = replace(inspection, skin_choices=(candidate,))
    option = _options(inspection, "convert")["wardrobe"]
    assert (option.count, option.status, option.included_with, option.ready) == (
        2, "Included with Skin & makeup", "skin", False,
    )
    older = replace(candidate, source=replace(candidate.source, generation="G8", uv="Base Male"))
    assert _options(replace(inspection, skin_choices=(older,)), "convert")["wardrobe"].included_with == "skin"


def test_converted_material_dim_carries_product_categories_without_duplicate_skin(tmp_path, monkeypatch):
    root, src = _mixed(tmp_path)
    inspection = inspect_product(src)
    source = SkinSource("G8.1", "Base 8.1 Male", PBR, None, False)
    prefix = "/Default/Materials/Iray"
    old = prefix + "/Masculine/Darius 8"
    rows = (
        ("Full Skin", "01 Skin - PBRSkin", "Skin", (f"{prefix}/Skin", f"{old}/Skin"), "Skin"),
        ("Eye 01", "Eyes 01", "Eyes", (f"{prefix}/Eyes/Eye Colors", f"{old}/Eyes/Eye Colors"), "Eyes/Eye Colors"),
        ("Eyebrow 01", "Eyebrow 01", "Eyebrows", (f"{old}/Eyebrows",), "Eyebrows"),
        ("Beard 01", "Beard 01", "Beard", (f"{prefix}/Hair/Hair Colors",), "Facial Hair"),
        ("Beard 02", "Beard 02", "Beard", (f"{old}/Facial Hair",), "Facial Hair"),
        ("SSS Strong", "SSS Strong", "Skin Variant", (f"{old}/Settings",), "Settings"),
        ("LIE", "Colorido", "LIE Overlay", (f"{old}/Makeup",), "Makeup"),
        (None, "Full Mat", "Anatomical Elements", (), "Genitalia"),
        (None, "Tear - Default", "Tear", (), "Eyes/Tears"),
    )
    labels = []
    hints = []
    preset_metadata = {}
    expected = {}
    conversion = tmp_path / "Conversion"
    hierarchical = {"Eyebrow 01", "Beard 01"}
    hmat_type = "Preset/Materials/Hierarchical/MDL"
    for original, name, role, categories, suffix in rows:
        path = f"People/Genesis 9/Materials/Darius 9/{name}.duf"
        asset_type = "preset_hierarchical_material" if name in hierarchical else "preset_material"
        _write(conversion / "Content" / path, {"asset_info": {"type": asset_type}, "scene": {"materials": []}})
        label = f"People/Genesis 8 Male/Materials/Iray/{original}.duf"
        if original:
            labels.append((root / label, label))
            source_type = hmat_type if role == "Beard" else ""
            hints.append((label, SupportAssetHint(label, content_type=source_type, audience="General",
                                                  categories=categories, userwords=("test",))))
        preset_metadata[path] = {"category": role, "source": str(root / label) if original else None}
        expected[name + ".duf"] = (f"{prefix}/Masculine/Darius 9/{suffix}",)
    selected = SkinCandidate(*labels[0], source)
    character = CharacterProduct(src, root, "Darius 8", (selected,), (), (), variant_labels=tuple(labels))
    inspection = replace(inspection, skin_choices=(selected,), character=character,
                         scan=replace(inspection.scan, declared_hints=tuple(hints)))
    report = _write(conversion / "Review.json", {"preset_metadata": preset_metadata, "review": []})
    monkeypatch.setattr(product_workflow, "convert_character",
                        lambda *args, **kwargs: SimpleNamespace(folder=conversion, report=report))
    edited = replace(inspection.metadata, name="Darius 9")
    request = ProductRequest("convert", edited, ("skin",), skin=selected.path)
    destination = tmp_path / "Packages"
    destination.mkdir()
    metadata = dict(product_name="Darius 9", store_id="DAZ 3D", store_prefix="IM",
                    product_token="90000000", global_id=GUID)

    zip_path, _ = product_workflow._build_material_dim(
        inspection, request, metadata, destination, None, lambda _: None, None, conversion,
    )

    product, _ = _output_support(zip_path)
    assert {Path(asset.path).name: asset.categories for asset in product.assets if asset.path.endswith(".duf")} == expected
    content_types = {Path(asset.path).stem: asset.content_type for asset in product.assets
                     if asset.path.endswith(".duf")}
    assert {name for name, kind in content_types.items() if kind == hmat_type} == hierarchical
    assert content_types["Beard 02"] == "Preset/Materials"
    eyes = next(asset for asset in product.assets if asset.path.endswith("Eyes 01.duf"))
    assert eyes.userwords == ("test",)
    assert eyes.compatibilities == ("/Genesis 9",)


def test_convert_selected_pose_with_original_metadata_while_other_categories_need_attention(tmp_path):
    root, src = _mixed(tmp_path, missing=True)
    preview = inspect_product(src)
    assert preview.metadata.name == "Darius 8"
    assert preview.metadata.store_id == "DAZ 3D"
    assert preview.metadata.vendor == "Vendor Studio"
    assert suggest_output_name(preview, "convert", PoseConversionPreset.G8_TO_G9) == "Darius 9"
    options = _options(preview, "convert")
    assert options["shape"].status == "DAZ handoff"
    assert options["props"].status == "Copy only"
    assert options["skin"].status == "Not in product"
    assert options["poses"].ready
    assert not _options(preview, "repack")["package"].ready
    edited = replace(preview.metadata, name="Darius 9", vendor="Edited Vendor")
    request = ProductRequest("convert", edited, ("poses", "shape"))
    result = export_product(preview, request, output_dir=tmp_path / "Output",
                            token_registry_path=tmp_path / "tokens.json")
    pose, shape = result.outcomes
    assert (pose.status, shape.status) == ("Converted", "Needs review")
    assert not (result.folder / "props").exists()
    assert not (result.folder / "shape").exists()
    product, members = _output_support(pose.files[0])
    assert (product.product_name, product.store_id, product.vendor, product.artists) == (
        "Darius 9", "DAZ 3D", "Edited Vendor", ("A. Artist",),
    )
    assert product.global_id != GUID and product.product_token != preview.metadata.token
    assert not any(name.startswith("Content/Props/") for name in members)
    hints = [asset for asset in product.assets if asset.path.endswith("Stand.duf")]
    assert hints and hints[0].categories == ("/Default/Poses/Darius",)
    assert hints[0].audience == "General" and hints[0].userwords == ("standing",)
    assert any("Genesis 9" in item for item in hints[0].compatibilities)
    report = json.loads(result.report.read_text(encoding="utf-8"))
    assert report["source_metadata"]["vendor"] == "Vendor Studio"
    assert report["output_metadata"]["vendor"] == "Edited Vendor"
    assert report["install_identities"][0]["product_token"] == product.product_token
    assert parse_support_metadata(src.read_bytes()).product_name == "Darius 8"
    assert (root / POSE).is_file()


def test_full_product_keeps_only_ready_skin_package_at_export_root(tmp_path, monkeypatch):
    _, src = _mixed(tmp_path)
    inspection = inspect_product(src)
    monkeypatch.setattr(product_workflow, "task_options", lambda *args, **kwargs: (
        product_workflow.TaskOption("shape", "Shape", 1, "DAZ handoff"),
        product_workflow.TaskOption("skin", "Skin & makeup", 1, "Ready"),
    ))

    def package_skin(inspection, request, metadata, target, *args):
        package = target / "Mira.zip"
        with ZipFile(package, "w") as archive:
            archive.writestr("Manifest.dsx", "<DAZInstallManifest/>")
        return package, {"presets": ["Skin.duf"], "review": []}

    monkeypatch.setattr(product_workflow, "_converted_material_package", package_skin)
    request = ProductRequest("convert", replace(inspection.metadata, name="Mira"), ("shape", "skin"))
    result = export_product(inspection, request, output_dir=tmp_path / "Output")
    shape, skin = result.outcomes
    assert (shape.status, skin.status) == ("Needs review", "Converted")
    assert skin.files == (result.folder / "Mira.zip",)
    assert skin.files[0].is_file() and result.report.is_file()
    assert not (result.folder / "skin").exists()


def test_repack_round_trip_keeps_identity_and_literal_filenames(tmp_path):
    _, src = _mixed(tmp_path)
    preview = inspect_product(src)
    registry = tmp_path / "tokens.json"
    record_product_token_build(
        registry, source_identity=source_identity_from_path(src), workflow_label="DIM Packager",
        output_store_id="DAZ 3D", generated_product_name="Darius 8", assigned_token="43210", token_source="source",
    )
    result = export_product(preview, ProductRequest("repack", preview.metadata, ("package",)),
                            output_dir=tmp_path / "Out", token_registry_path=registry)
    package, members = _output_support(result.outcomes[0].files[0])
    assert (package.product_name, package.global_id, package.product_token) == ("Darius 8", GUID, "43210")
    assert "Content/" + PROP in members
    with ZipFile(result.outcomes[0].files[0]) as archive:
        archive.extractall(tmp_path / "Reinstalled")
    rebuilt = next((tmp_path / "Reinstalled/Content/Runtime/Support").glob("*.dsx"))
    scan = gather_dsx(rebuilt)
    assert not scan.hard_errors
    assert PROP in {file.content_path for file in scan.files}
    again = export_product(preview, ProductRequest("repack", preview.metadata, ("package",)),
                           output_dir=tmp_path / "Out")
    assert again.folder != result.folder


def test_unreadable_optional_preset_does_not_hide_valid_pose(tmp_path):
    root, src = _mixed(tmp_path)
    loose = "Presets/Darius/Broken.duf"
    _write(root / loose, "[]")
    src = _manifest(root, paths=(POSE,), supporting=(loose,))
    preview = inspect_product(src)
    assert _options(preview, "convert")["poses"].ready


def test_selected_manifest_keeps_metadata_and_cross_library_owner_cannot_veto(tmp_path):
    root, old_manifest = _mixed(tmp_path)
    old_manifest.unlink()
    sidecar = _manifest(root, "Wrong Sidecar", "A-Sidecar.dsx", paths=(PROP,))
    src = _manifest(root, "Darius 8", "Z-Selected.dsx", paths=(POSE,),
                    supporting=(sidecar.relative_to(root).as_posix(), "Presets/Darius/Extra.duf"))
    extra = tmp_path / "Extra"
    _write(extra / "Presets/Darius/Extra.duf", {"asset_info": {"type": "preset_properties"}})
    _manifest(extra, "Unrelated Stale Claim", "Elsewhere.dsx", paths=(POSE,))
    preview = inspect_product(src, libraries=(extra,))
    assert preview.metadata.name == "Darius 8"
    assert preview.scan.support_metadata.product_name == "Darius 8"
    assert {file.content_path for file in preview.scan.files} >= {POSE, "Presets/Darius/Extra.duf"}
    extra_record = next(item for item in preview.installed.declarations if item.path.startswith("Presets/"))
    assert extra_record.library == extra.resolve()
    assert _options(preview, "convert")["poses"].ready


def test_source_change_after_inspect_blocks_publication(tmp_path):
    root, src = _mixed(tmp_path)
    preview = inspect_product(src)
    pose = root / POSE
    stamp = pose.stat().st_mtime_ns
    os.utime(pose, ns=(stamp, stamp + 5_000_000_000))
    with pytest.raises(ValueError, match="changed after inspection"):
        export_product(preview, ProductRequest("repack", preview.metadata, ("package",)),
                       output_dir=tmp_path / "Out")
    assert not (tmp_path / "Out").exists()


def test_new_ownership_claim_after_inspect_blocks_publication(tmp_path):
    root, src = _mixed(tmp_path)
    preview = inspect_product(src)
    _manifest(root, "Owns this pose", "Other.dsx", paths=(POSE,))
    out = tmp_path / "Out"
    with pytest.raises(ValueError, match="ownership or library resolution changed"):
        export_product(preview, ProductRequest("convert", preview.metadata, ("poses",)), output_dir=out)
    assert not list(out.iterdir())


def test_excluded_assets_do_not_supply_thumbnail_or_default_product_art(tmp_path):
    root, src = _mixed(tmp_path)
    _write(root / (PROP + ".png"), "thumbnail from a different product")
    cover = src.with_suffix(".jpg")
    _write(cover, "cover claimed by a different product")
    _manifest(root, "Other Owner", "Other.dsx", paths=(PROP,),
              supporting=(cover.relative_to(root).as_posix(),))
    preview = inspect_product(src)
    assert preview.metadata.image == ""
    result = export_product(preview, ProductRequest("repack", preview.metadata, ("package",)),
                            output_dir=tmp_path / "Out")
    _, members = _output_support(result.outcomes[0].files[0])
    assert not any(name.endswith((".png", ".jpg")) for name in members)


def test_repack_refuses_non_numeric_product_token(tmp_path):
    _, src = _mixed(tmp_path)
    preview = inspect_product(src)
    request = ProductRequest("repack", replace(preview.metadata, token="sku42"), ("package",))
    result = export_product(preview, request, output_dir=tmp_path / "Out")
    assert result.outcomes[0].status == "Needs review"
    assert not result.outcomes[0].files
    assert "positive DIM product token" in result.outcomes[0].message


def test_product_zip_inspects_and_exports_without_extracting_source(tmp_path):
    root, src = _mixed(tmp_path)
    material = "People/Genesis 8 Male/Materials/Darius/Skin.duf"
    _write(root / material, {"asset_info": {"type": "preset_material"}, "scene": {"materials": []}})
    src = _manifest(root, paths=(POSE, PROP, material))
    cover = src.with_suffix(".png")
    cover.write_bytes(b"fixture cover")
    source_zip = tmp_path / "Darius.zip"
    with ZipFile(source_zip, "w") as archive:
        for path in (root / POSE, root / PROP, root / material, src, cover):
            archive.write(path, "Content/" + path.relative_to(root).as_posix())
    updates = []
    preview = inspect_product(source_zip, control=ScanControl(notify=updates.append, interval=0))
    assert preview.scan.source_kind == "zip" and preview.installed is None
    assert preview.metadata.name == "Darius 8" and preview.metadata.vendor == "Vendor Studio"
    assert preview.archive_image == "Runtime/Support/Darius.png"
    assert _options(preview, "convert")["poses"].ready
    assert _options(preview, "convert")["skin"].status == "Needs attention"
    assert "install the zip" in _options(preview, "convert")["skin"].description.casefold()
    assert max(event.resolved or 0 for event in updates) == 5
    assert set(tmp_path.iterdir()) == {root, source_zip}
    for mode, task, expected in (("repack", "package", "Copied"), ("convert", "poses", "Converted")):
        request = ProductRequest(mode, replace(preview.metadata, name=suggest_output_name(
            preview, mode, PoseConversionPreset.G8_TO_G9)), (task,))
        result = export_product(preview, request, output_dir=tmp_path / "Out")
        outcome = result.outcomes[0]
        assert outcome.status == expected, outcome.message
        meta, names = _output_support(outcome.files[0])
        assert meta.store_id == "DAZ 3D" and meta.vendor == "Vendor Studio"
        image, = (name for name in names if name.startswith("Content/Runtime/Support/") and name.endswith(".png"))
        with ZipFile(outcome.files[0]) as archive:
            assert archive.read(image) == b"fixture cover"


def test_export_folder_cannot_be_inside_an_installed_library(tmp_path):
    root, src = _mixed(tmp_path)
    preview = inspect_product(src)
    with pytest.raises(ValueError, match="outside the installed"):
        export_product(preview, ProductRequest("convert", preview.metadata, ("poses",)), output_dir=root / "Out")
    assert not (root / "Out").exists()
