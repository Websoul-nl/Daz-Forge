import json
from pathlib import Path
from random import Random
import struct
from urllib.parse import quote
from uuid import UUID
import xml.etree.ElementTree as ET
import zipfile

import pytest

from forge.analyzer.inference import infer_metadata
from forge.analyzer.inventory import classify_inventory
from forge.analyzer.review_contract import build_review_contract, contract_to_dict
from forge.analyzer.source import scan_source
from forge.analyzer.support import parse_support_metadata
from forge.cancellation import OperationCancelled
from forge.material_converter.package import build_dim_material_package
from forge.packager import dim
from forge.packager.dim_split import split_dim_package
from forge.packager.identity import dim_package_identity
from forge.pose_converter.product import build_converted_pose_dim_package


PRODUCT = "Props/Artist/Skin"
PRESET = f"{PRODUCT}/Apply.duf"
GUID = "11111111-2222-4333-8444-555555555555"


def write(root: Path, relative: str, payload: bytes) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def test_existing_destination_requires_explicit_overwrite(tmp_path):
    source = tmp_path / "Source"
    asset = write(source, PRESET, b"original content")
    scan = scan_source(source)
    output = tmp_path / "out"
    first = dim.build_dim_package(scan, {}, output)
    previous = first.zip_path.read_bytes()
    report = first.zip_path.with_suffix(".report.json")
    report.write_bytes(b"old report")
    asset.write_bytes(b"new content")

    with pytest.raises(FileExistsError, match=first.package_name):
        dim.build_dim_package(scan, {}, output)
    assert first.zip_path.read_bytes() == previous
    assert set(output.iterdir()) == {first.zip_path, report}

    second = dim.build_dim_package(scan, {}, output, overwrite=True)
    assert second.zip_path == first.zip_path
    with zipfile.ZipFile(second.zip_path) as archive:
        assert archive.read("Content/" + PRESET) == b"new content"
    assert set(output.iterdir()) == {second.zip_path}


def test_explicit_overwrite_preserves_destination_on_failed_build(tmp_path):
    source = tmp_path / "Source"
    asset = write(source, PRESET, b"original content")
    scan = scan_source(source)
    output = tmp_path / "out"
    first = dim.build_dim_package(scan, {}, output)
    previous = first.zip_path.read_bytes()
    asset.unlink()

    with pytest.raises(FileNotFoundError):
        dim.build_dim_package(scan, {}, output, overwrite=True)
    assert first.zip_path.read_bytes() == previous
    assert list(output.iterdir()) == [first.zip_path]


def test_destination_created_mid_build_is_not_replaced(tmp_path, monkeypatch):
    source = tmp_path / "Source"
    write(source, PRESET, b"content")
    output = tmp_path / "out"
    destination = output / "LOCAL00000001-01_Source.zip"
    original_copy = dim.shutil.copyfileobj

    def copy_and_create_destination(source, target):
        original_copy(source, target)
        destination.write_bytes(b"another build's package")

    monkeypatch.setattr(dim.shutil, "copyfileobj", copy_and_create_destination)
    with pytest.raises(FileExistsError):
        dim.build_dim_package(scan_source(source), {}, output)
    assert destination.read_bytes() == b"another build's package"
    assert list(output.iterdir()) == [destination]


def _oversize_source(tmp_path):
    source = tmp_path / "Source"
    random = Random(87)
    for index in range(4):
        write(source, f"Runtime/Textures/Artist/Map{index}.png", random.randbytes(4096))
    return source


def test_oversized_build_splits_into_one_product_with_two_labeled_dim_parts(tmp_path, monkeypatch):
    source = _oversize_source(tmp_path)
    preset_files = (
        PRESET,
        PRESET.removesuffix(".duf") + ".png",
        "People/Genesis 9/Shapes/Apply.duf",
        "People/Genesis 9/Shapes/Apply.tip.png",
    )
    for file in preset_files:
        write(source, file, b"fixture")
    limit = 16_000
    monkeypatch.setattr(dim, "DIM_MAX_ARCHIVE_BYTES", limit)
    contract = {"product": {"product_name": "Test Skin", "product_token": "12345", "global_id": GUID}}

    result = dim.build_dim_package(scan_source(source), contract, tmp_path / "Output")

    assert [p.name for p in result.zip_paths] == ["LOCAL00012345-01_TestSkin.zip", "LOCAL00012345-02_TestSkin.zip"]
    files = set()
    support = []
    for number, path in enumerate(result.zip_paths, 1):
        assert path.stat().st_size < limit
        with zipfile.ZipFile(path) as archive:
            assert archive.comment == dim.DIM_ARCHIVE_COMMENT
            manifest = ET.fromstring(archive.read("Manifest.dsx"))
            assert manifest.find("GlobalID").get("VALUE") == GUID
            supplement = ET.fromstring(archive.read("Supplement.dsx"))
            assert supplement.find("ProductName").get("VALUE") == f"Test Skin (Part {number} of 2)"
            members = set(archive.namelist()) - {"Manifest.dsx", "Supplement.dsx"}
            assert {f"Content/{file}" for file in preset_files} & members == (
                {f"Content/{file}" for file in preset_files} if number == 2 else set()
            )
            assert members == {row.get("VALUE") for row in manifest.findall("File")}
            assert not files & members
            files.update(members)
            for name in members:
                if name.startswith("Content/Runtime/Support/"):
                    if name.endswith(".dsx"):
                        support.append((number, parse_support_metadata(archive.read(name))))
                else:
                    assert archive.read(name) == (source / name.removeprefix("Content/")).read_bytes()
    assert files == set(result.installed_files)
    (part, metadata), = support
    assert part == 2 and metadata.global_id == GUID and metadata.product_token == "12345"
    assert len(metadata.support_assets) == 8


def test_splitting_an_existing_zip_leaves_it_and_any_colliding_part_alone(tmp_path):
    original = dim.build_dim_package(scan_source(_oversize_source(tmp_path)), {}, tmp_path / "Original").zip_path
    before = original.read_bytes()
    output = tmp_path / "Parts"
    collision = write(output, original.name.replace("-01_", "-02_"), b"already here")
    with pytest.raises(FileExistsError, match=collision.name):
        split_dim_package(original, output, max_bytes=14_000)
    assert list(output.iterdir()) == [collision]
    assert collision.read_bytes() == b"already here"
    assert original.read_bytes() == before


def test_cancelling_a_split_does_not_publish_any_parts(tmp_path):
    original = dim.build_dim_package(scan_source(_oversize_source(tmp_path)), {}, tmp_path / "Original").zip_path
    output = tmp_path / "Parts"
    checks = 0

    def cancel_during_copy():
        nonlocal checks
        checks += 1
        if checks == 4:
            raise OperationCancelled()

    with pytest.raises(OperationCancelled):
        split_dim_package(original, output, max_bytes=14_000, check_cancel=cancel_during_copy)
    assert list(output.iterdir()) == []
    assert original.is_file()


@pytest.mark.parametrize("source_kind", ["folder", "zip", "dsx"])
def test_streamed_members_use_zip64_only_when_needed(tmp_path, monkeypatch, source_kind):
    payloads = {"Props/Large.txt": b"A" * 4096, "Props/Small.txt": b"small"}
    source = tmp_path / "Source"
    if source_kind == "zip":
        source = source.with_suffix(".zip")
        with zipfile.ZipFile(source, "w", zipfile.ZIP_DEFLATED) as archive:
            for path, payload in payloads.items():
                archive.writestr("Content/" + path, payload)
    else:
        for path, payload in payloads.items():
            write(source, path, payload)
        if source_kind == "dsx":
            source = write(source, "Runtime/Support/Source.dsx", b"""\
<ContentDBInstall><Products><Product VALUE="Source"><SupportAssets>
<SupportAsset VALUE="/Props/Large.txt"/><SupportAsset VALUE="/Props/Small.txt"/>
</SupportAssets></Product></Products></ContentDBInstall>""")
    scan = scan_source(source)
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 2048)

    result = dim.build_dim_package(scan, {}, tmp_path / "out")

    with zipfile.ZipFile(result.zip_path) as archive, result.zip_path.open("rb") as raw:
        assert archive.testzip() is None
        for path, payload in payloads.items():
            info = archive.getinfo("Content/" + path)
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert archive.read(info) == payload
            raw.seek(info.header_offset + 4)
            version, = struct.unpack("<H", raw.read(2))
            assert (version >= 45) == (len(payload) > zipfile.ZIP64_LIMIT)


@pytest.mark.parametrize("selection", ["contract version", "identity object"])
def test_explicit_identity_matches_material_dim_writer(tmp_path, selection):
    source = tmp_path / "Source"
    write(source, PRESET, json.dumps({"asset_info": {"type": "preset_material"}}).encode())
    image = write(tmp_path, "promo.jpg", b"product image")
    product = {
        "product_name": "  Skin for G9  ", "store_prefix": "SHA", "store_code": "UNCV",
        "product_token": "0007", "package_version": 2, "global_id": GUID,
        "product_image": str(image), "artists": ["Original Artist"],
    }
    rows = [{"path": PRESET, "final": {"content_type": "Preset/Materials/MDL"}}]
    contract = {"product": product, "rows": rows}
    material = build_dim_material_package(
        source, PRODUCT, tmp_path / "material", contract=contract, product_image=image,
    )
    options = {}
    if selection == "identity object":
        options["identity"] = dim_package_identity(product, product["product_name"])
        contract = {"product": {"product_name": "Old Name", "product_image": str(image)}, "rows": rows}

    result = dim.build_dim_package(scan_source(source), contract, tmp_path / "dim", **options)

    assert result.package_name == material.zip_path.name == "SHAUNCV00000007-02_SkinforG9.zip"
    assert result.support_path == "Runtime/Support/3D_SHARDS_7_Skin_for_G9.dsx"
    with zipfile.ZipFile(result.zip_path) as archive, zipfile.ZipFile(material.zip_path) as other:
        assert archive.comment == other.comment == b"Packed with Daz Forge"
        assert set(archive.namelist()) == set(other.namelist())
        for name in ("Manifest.dsx", "Supplement.dsx"):
            assert archive.read(name) == other.read(name)
        support = "Content/" + result.support_path
        metadata = parse_support_metadata(archive.read(support))
        assert (metadata.product_name, metadata.store_id, metadata.product_token, metadata.global_id) == (
            "Skin for G9", "3D SHARDS", "7", GUID,
        )
        assert archive.read(support.replace(".dsx", ".dsa")) == other.read(support.replace(".dsx", ".dsa"))
        assert archive.read(support.replace(".dsx", ".jpg")) == image.read_bytes()


def test_unversioned_call_retains_legacy_identity(tmp_path):
    source = tmp_path / "Source"
    write(source, PRESET, b"content")
    contract = {"product": {
        "product_name": "Skin for G9", "store_prefix": "SHA", "store_code": "UNCV",
        "product_token": "0007", "store_id": "3D SHARDS",
    }}

    result = dim.build_dim_package(scan_source(source), contract, tmp_path / "out")

    assert result.package_name == "SHAUNC00000007-01_SkinforG9.zip"
    assert result.support_path == "Runtime/Support/3D_SHARDS_0007_Skin_for_G9.dsx"
    with zipfile.ZipFile(result.zip_path) as archive:
        manifest = ET.fromstring(archive.read("Manifest.dsx"))
        metadata = parse_support_metadata(archive.read("Content/" + result.support_path))
        assert manifest.find("GlobalID").get("VALUE") == metadata.global_id == ""
        assert metadata.product_token == "0007"


def test_dsx_repack_retains_identity_while_pose_conversion_gets_a_new_guid(tmp_path):
    library = tmp_path / "Library"
    pose = "People/Genesis 8 Female/Poses/Carry/Original #1%20pose.duf"
    write(library, pose, json.dumps({
        "file_version": "0.6.1.0",
        "asset_info": {"id": quote("/" + pose), "type": "preset_pose"},
        "scene": {"animations": [
            {"url": "name://@selection:?translation/x/value", "keys": [[0, 11]]},
        ]},
    }).encode())
    original_product = {
        "product_name": "Carry for Genesis 8", "store_id": "Original Store",
        "product_token": "123", "global_id": GUID, "vendor": "Original Vendor",
    }
    rows = [{"path": pose, "final": {
        "content_type": "Preset/Pose", "audience": "Adult", "userwords": ["Carry"],
    }}]
    original = dim.build_dim_package(
        scan_source(library), {"product": original_product, "rows": rows}, tmp_path / "original",
    )
    with zipfile.ZipFile(original.zip_path) as archive:
        dsx = write(library, original.support_path, archive.read("Content/" + original.support_path))
    write(library, pose.replace("%20", " "), b"not owned by the selected DSX")
    installed_scan = scan_source(dsx)
    assert not installed_scan.hard_errors
    assert {file.content_path for file in installed_scan.files} == {pose, original.support_path}

    inventory = classify_inventory(installed_scan)
    inference = infer_metadata(installed_scan, inventory)
    review = contract_to_dict(build_review_contract(installed_scan, inventory, inference))
    assert review["product"]["vendor"] == "Original Vendor"
    review["product"]["vendor"] = "Reviewed Vendor"
    repack = dim.build_dim_package(installed_scan, review, tmp_path / "repack")
    converted = build_converted_pose_dim_package(dsx, tmp_path / "converted").package

    assert repack.package_name == original.package_name
    assert repack.support_path == original.support_path
    assert converted.package_name != repack.package_name
    for package in (repack, converted):
        with zipfile.ZipFile(package.zip_path) as archive:
            manifest = ET.fromstring(archive.read("Manifest.dsx"))
            metadata = parse_support_metadata(archive.read("Content/" + package.support_path))
            assert manifest.find("GlobalID").get("VALUE") == metadata.global_id
            if package is repack:
                assert (metadata.store_id, metadata.product_token, metadata.global_id) == ("Original Store", "123", GUID)
                assert metadata.vendor == "Reviewed Vendor"
                asset, = metadata.assets
                assert (asset.path, asset.audience, asset.userwords) == ("/" + pose, "Adult", ("Carry",))
            else:
                assert UUID(metadata.global_id) != UUID(GUID)


def test_emitted_dsx_paths_round_trip_as_literals(tmp_path):
    # A ZIP source also lets us test '?' without creating a Windows filename.
    paths = ("Props/Spac\u00e9 & #1?.duf", "Props/Literal%20%2F.duf", "Props/Literal .duf")
    source = tmp_path / "Source.zip"
    with zipfile.ZipFile(source, "w") as archive:
        for path in paths:
            archive.writestr("Content/" + path, b"content")
    contract = {
        "product": {"vendor": "Vendor & Artist"},
        "rows": [
            {"path": paths[0], "final": {"audience": "Adult", "userwords": ["Search & Find", "#one%20"]}},
            {"path": paths[1], "final": {"audience": "", "userwords": None}},
            {"path": paths[2], "final": {"editable": False, "audience": "Do not emit", "userwords": ["Skip"]}},
        ],
    }

    result = dim.build_dim_package(scan_source(source), contract, tmp_path / "out")

    with zipfile.ZipFile(result.zip_path) as archive:
        support = archive.read("Content/" + result.support_path)
        metadata = parse_support_metadata(support)
        assert metadata.vendor == "Vendor & Artist"
        assert ET.fromstring(support).find("Products/Product/Vendor").get("VALUE") == metadata.vendor
        assert tuple(asset.path for asset in metadata.assets) == tuple("/" + path for path in paths[:2])
        with_metadata, without_metadata = metadata.assets
        assert (with_metadata.audience, with_metadata.userwords) == ("Adult", ("Search & Find", "#one%20"))
        assert (without_metadata.audience, without_metadata.userwords) == ("", ())
        assert set(metadata.support_assets) == {"/" + path for path in paths}
        manifest = ET.fromstring(archive.read("Manifest.dsx"))
        assert {file.get("VALUE") for file in manifest.findall("File")} == set(archive.namelist()) - {
            "Manifest.dsx", "Supplement.dsx",
        }
