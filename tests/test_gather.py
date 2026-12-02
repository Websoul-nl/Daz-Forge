import json
from pathlib import Path
from threading import Event
from xml.sax.saxutils import quoteattr
from zipfile import ZipFile

import pytest

from forge.analyzer import gather
from forge.analyzer.gather import _normalized_path, is_daz_base_file
from forge.analyzer.scan_progress import InspectionCancelled, ScanControl
from forge.analyzer.source import SourceScanError, scan_source
from forge.analyzer.support import parse_support_metadata
from forge.packager.dim import build_dim_package
from forge.ui.main_window import analyze_source


def write(path: Path, data: bytes | str = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def dsx_xml(assets: list[str], supporting: list[str], name: str = "Sporty Swimsuit") -> str:
    def node(tag: str, value: str) -> str:
        return f"<{tag} VALUE={quoteattr(value)}/>"
    assets_xml = "".join(node("Asset", "/" + path) for path in assets)
    support_xml = "".join(node("SupportAsset", "/" + path) for path in supporting)
    return (
        '<ContentDBInstall VERSION="1.0"><Products>'
        f'<Product VALUE="{name}">'
        '<StoreID VALUE="LOCAL USER"/><ProductToken VALUE="424242"/>'
        '<Artists><Artist VALUE="Artist"/></Artists>'
        f'<Assets>{assets_xml}</Assets>'
        f'<SupportAssets VALUE="/Runtime/Support/Test.dsx">{support_xml}</SupportAssets>'
        '</Product></Products></ContentDBInstall>'
    )


def dson(path: str, references: list[str]) -> str:
    return json.dumps({
        "file_version": "0.6.1.0",
        "asset_info": {"id": "/" + path, "type": "wearable"},
        "scene": {
            "nodes": [{"url": reference} for reference in references],
        },
    })


SUIT = "People/Genesis 8 Female/Clothing/Artist/Sporty/Suit.duf"
EYES = "data/DAZ 3D/Genesis 8/Female/Genesis8FemaleEyes.dsf"
MORPH = "data/DAZ 3D/Genesis 8/Female/Morphs/Artist/Sporty/Fix.dsf"
TEXTURE = "Runtime/Textures/Artist/Sporty/Diffuse.jpg"
NORMAL = "Runtime/Textures/Artist/Sporty/Normal.jpg"
UNKNOWN = "Runtime/Textures/AnotherVendor/Shared.jpg"
FOREIGN = "Runtime/Textures/Artist/Sporty/OtherProduct.jpg"


def test_dson_image_display_labels_are_not_independent_dependencies():
    doc = {
        "asset_info": {"id": "/Props/Moved Preset.duf"},
        "image_library": [{"id": "image.png", "name": "image.png", "map": [
            {"label": "image.png", "url": "/Runtime/Textures/Artist/image.png"},
        ]}],
        "scene": {"nodes": [{"url": "relative.duf"}]},
    }
    assert set(gather._references(json.dumps(doc).encode(), "Props/Test.duf")) == {
        "Runtime/Textures/Artist/image.png", "Props/relative.duf",
    }


def test_ownership_progress_does_not_probe_unrelated_declarations(tmp_path, monkeypatch):
    root = tmp_path / "Library"
    asset = "Props/Wanted.duf"
    write(root / asset, dson(asset, []))
    selected = write(root / "Runtime/Support/Selected.dsx", dsx_xml([asset], []))
    for batch in range(4):
        names = [f"People/Unrelated/Bank{batch}/File{i}.duf" for i in range(20)]
        write(root / f"Runtime/Support/Bank{batch}.dsx", dsx_xml(names, []))
    lookups = []
    real_lookup = gather.find_library_file

    def track(roots, path):
        lookups.append(path)
        return real_lookup(roots, path)

    monkeypatch.setattr(gather, "find_library_file", track)
    updates = []
    scan = gather.gather_dsx(selected, control=ScanControl(notify=updates.append, interval=0))
    assert asset in {file.content_path for file in scan.files}
    assert not any("Unrelated" in path for path in lookups)
    assert max(event.checked for event in updates if event.unit == "neighboring manifests checked") == 4
    done = updates[-1]
    assert done.unit == "paths checked"
    assert done.resolved == 2 and done.queued == 0


def test_gather_can_stop_during_neighboring_manifest_scan(tmp_path):
    root = tmp_path / "Library"
    asset = "Props/Owned.duf"
    write(root / asset, dson(asset, []))
    selected = write(root / "Runtime/Support/Selected.dsx", dsx_xml([asset], []))
    write(root / "Runtime/Support/Other1.dsx", dsx_xml(["Props/Other1.duf"], []))
    write(root / "Runtime/Support/Other2.dsx", dsx_xml(["Props/Other2.duf"], []))
    stopped = Event()
    updates = []

    def on_progress(event):
        updates.append(event)
        if event.unit == "neighboring manifests checked" and event.checked == 1:
            stopped.set()

    with pytest.raises(InspectionCancelled):
        gather.gather_dsx(selected, control=ScanControl(notify=on_progress, cancelled=stopped.is_set, interval=0))
    assert updates[-1].checked == 1
    assert not any(event.resolved is not None for event in updates)


def test_escaped_ownership_only_applies_when_the_literal_name_is_absent(tmp_path):
    root = tmp_path / "Library"
    plain = "Props/Shared Cover.duf"
    literal = "Props/Shared%20Cover.duf"
    write(root / plain, dson(plain, []))
    literal_file = write(root / literal, dson(literal, []))
    selected = write(root / "Runtime/Support/Selected.dsx", dsx_xml([plain], []))
    write(root / "Runtime/Support/Other.dsx", dsx_xml([literal], []))
    assert plain in {file.content_path for file in gather.gather_dsx(selected).files}
    literal_file.unlink()
    assert next(item.status for item in gather.gather_dsx(selected).gathered_files
                if item.content_path == plain) == "external"


def product(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "DAZ Library"
    references = ["/" + EYES + "#eyes", "/" + MORPH + "#fix", "/" + TEXTURE,
                  "/" + NORMAL, "/" + UNKNOWN, "/" + FOREIGN]
    write(root / SUIT, dson(SUIT, references))
    write(root / MORPH, dson(MORPH, []))
    write(root / TEXTURE)
    write(root / NORMAL)
    write(root / UNKNOWN)
    write(root / FOREIGN)
    write(root / EYES)
    dsx = write(root / "Runtime/Support/Test.dsx", dsx_xml([SUIT], [MORPH, TEXTURE]))
    write(root / "Runtime/Support/Test.jpg", b"product image")
    write(root / "Runtime/Support/Other.dsx", dsx_xml([], [FOREIGN], "Another product"))
    return root, dsx


def test_support_parser_collects_support_assets() -> None:
    metadata = parse_support_metadata(dsx_xml([SUIT], [MORPH, TEXTURE]).encode())
    assert metadata.support_assets == ("/" + MORPH, "/" + TEXTURE)


def test_base_eyes_are_excluded_even_if_declared(tmp_path: Path) -> None:
    root, dsx = product(tmp_path)
    # Explicitly claiming DAZ eyes must not circumvent the safety restriction.
    dsx.write_text(dsx_xml([SUIT], [MORPH, TEXTURE, EYES]), encoding="utf-8")
    scan = scan_source(dsx)
    statuses = {entry.content_path: entry.status for entry in scan.gathered_files}
    included = {entry.content_path for entry in scan.files}

    assert statuses[EYES] == "base"
    assert EYES not in included
    assert MORPH in included  # Product-specific morphs under DAZ 3D are allowed.
    assert TEXTURE in included
    assert NORMAL in included  # Recursively discovered texture in same namespace.
    assert SUIT in included
    assert "Runtime/Support/Test.jpg" in included
    assert statuses[UNKNOWN] == "unknown"
    assert UNKNOWN not in included
    assert statuses[FOREIGN] == "external"
    assert FOREIGN not in included
    assert not scan.hard_errors
    assert scan.source_kind == "dsx"


def test_protect_base_data_without_blocking_vendor_morphs() -> None:
    assert is_daz_base_file(EYES)
    assert is_daz_base_file("data/DAZ 3D/Genesis 9/Base/Genesis9.dsf")
    assert not is_daz_base_file(MORPH)
    assert not is_daz_base_file("data/DAZ 3D/Genesis 8/Female/UV Sets/Artist/Custom.dsf")
    assert not is_daz_base_file("data/Artist/Swimsuit/mesh.dsf")


def test_build_gathered_zip_has_no_external_or_base_dependencies(tmp_path: Path) -> None:
    root, dsx = product(tmp_path)
    contract = analyze_source(dsx)
    assert contract["gathered_files"]
    assert contract["product"]["product_name"] == "Sporty Swimsuit"
    assert contract["product"]["source_kind"] == "dsx"
    assert contract["rows"][0]["final"]["content_type"] == "Follower/Wardrobe" or contract["rows"][0]["final"]["content_type"]

    result = build_dim_package(scan_source(dsx), contract, tmp_path / "out")
    with ZipFile(result.zip_path) as archive:
        names = set(archive.namelist())
        assert "Content/" + SUIT in names
        assert "Content/" + MORPH in names
        assert "Content/" + TEXTURE in names
        assert "Content/" + NORMAL in names
        assert "Content/" + EYES not in names
        assert "Content/" + UNKNOWN not in names
        assert "Content/" + FOREIGN not in names
        assert "Manifest.dsx" in names
        assert "Supplement.dsx" in names
    assert sorted(path.name for path in (tmp_path / "out").iterdir()) == [result.zip_path.name]
    assert any(entry.status == "base" and entry.content_path == EYES
               for entry in scan_source(dsx).gathered_files)


def test_missing_declared_file_blocks_packaging(tmp_path: Path) -> None:
    root, dsx = product(tmp_path)
    (root / MORPH).unlink()
    scan = scan_source(dsx)
    assert any("Product file missing:" in error for error in scan.hard_errors)
    assert any(entry.content_path == MORPH and entry.status == "missing"
               for entry in scan.gathered_files)
    with pytest.raises(ValueError, match="incomplete source"):
        build_dim_package(scan, analyze_source(dsx), tmp_path / "out")


def test_rejects_dsx_outside_runtime_support(tmp_path: Path) -> None:
    dsx = write(tmp_path / "Wrong.dsx", dsx_xml([SUIT], []))
    with pytest.raises(SourceScanError, match="Runtime/Support"):
        scan_source(dsx)


def test_cross_library_declared_dependency(tmp_path: Path) -> None:
    root, dsx = product(tmp_path)
    other_root = tmp_path / "Other Library"
    (root / TEXTURE).unlink()
    write(other_root / TEXTURE, b"second library")
    scan = scan_source(dsx, extra_libraries=(other_root,))
    assert TEXTURE in {entry.content_path for entry in scan.files}



def test_declared_shared_file_is_owned_by_other_product(tmp_path: Path) -> None:
    _root, dsx = product(tmp_path)
    dsx.write_text(dsx_xml([SUIT, FOREIGN], [MORPH, TEXTURE]), encoding="utf-8")
    scan = scan_source(dsx)
    statuses = {entry.content_path: entry.status for entry in scan.gathered_files}

    assert statuses[FOREIGN] == "external"
    assert FOREIGN not in {entry.content_path for entry in scan.files}


def test_base_morphs_and_uv_sets_are_protected_but_vendor_assets_are_allowed() -> None:
    assert is_daz_base_file(
        "data/DAZ 3D/Genesis 8/Female/Morphs/DAZ 3D/Expressions/Blink.dsf"
    )
    assert is_daz_base_file(
        "data/DAZ 3D/Genesis 9/Base/UV Sets/DAZ 3D/DefaultUV.dsf"
    )
    assert not is_daz_base_file(
        "data/DAZ 3D/Genesis 8/Female/Morphs/Artist/Sporty/Fix.dsf"
    )


def test_dependency_url_decode_preserves_encoded_filename_characters() -> None:
    assert _normalized_path(
        "/Runtime/Textures/Artist/Sporty/Tex%23One%3FTwo.jpg#image"
    ) == "Runtime/Textures/Artist/Sporty/Tex#One?Two.jpg"
    assert _normalized_path("/../../Runtime/Textures/Artist/Other.jpg") == ""
    assert _normalized_path("C:/Windows/System32/evil.jpg") == ""


def test_gather_tracks_file_modification_for_review_validation(tmp_path: Path) -> None:
    root, dsx = product(tmp_path)
    before = scan_source(dsx)
    path = root / TEXTURE
    original_mtime = path.stat().st_mtime_ns
    import os
    os.utime(path, ns=(original_mtime, original_mtime + 5_000_000_000))
    after = scan_source(dsx)
    original_record = next(entry for entry in before.gathered_files if entry.content_path == TEXTURE)
    updated_record = next(entry for entry in after.gathered_files if entry.content_path == TEXTURE)

    assert original_record.status == updated_record.status == "included"
    assert original_record.size_bytes == updated_record.size_bytes
    assert original_record.modified_ns != updated_record.modified_ns
