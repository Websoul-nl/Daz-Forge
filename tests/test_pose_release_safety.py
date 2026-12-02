import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from forge.analyzer.source import SourceFile, SourceScan, UnsafeArchivePathError
from forge.analyzer.support import SupportAssetHint, SupportMetadata, parse_support_metadata
from forge.pose_converter.converter import PoseConversionPreset, convert_pose
from forge.pose_converter.duf import load_duf, save_duf
from forge.pose_converter import product


def _track(channel: str, *keys: list) -> dict:
    return {"url": f"name://@selection{channel}/value", "keys": list(keys)}


def _pose(*tracks: dict) -> dict:
    return {"asset_info": {"type": "preset_pose"}, "scene": {"animations": list(tracks)}}


def _write_zip(path: Path, members: list[tuple[str, bytes | str]]) -> None:
    with ZipFile(path, "w") as archive:
        for name, data in members:
            archive.writestr(name, data)


@pytest.mark.parametrize("name", [
    "/absolute", "folder/../name", "folder/./name", "folder//name",
    "C:/file", "folder/name:stream", "folder/name.", "folder/NUL.png",
])
def test_rejects_nonportable_relative_paths(name: str) -> None:
    with pytest.raises(ValueError, match="Unsafe relative path"):
        product._validate_relative_path(name)


def test_archive_rejected_before_existing_staging_is_reset(tmp_path: Path) -> None:
    source = tmp_path / "source.zip"
    output = tmp_path / "output"
    staging = output / "_pose_converter_staging" / "source"
    staging.mkdir(parents=True)
    sentinel = staging / "untouched.txt"
    sentinel.write_bytes(b"existing work")
    pose = _pose(_track(":?translation/x", [0, 0]))
    _write_zip(source, [
        ("Content/People/Genesis 8 Female/Poses/Valid.duf", json.dumps(pose)),
        ("Content/Documentation/Invalid?.txt", b"unrelated file"),
    ])

    with pytest.raises(UnsafeArchivePathError, match="Unsafe archive member path"):
        product.build_converted_pose_dim_package(source, output)

    assert sentinel.read_bytes() == b"existing work"
    assert list(staging.iterdir()) == [sentinel]


def test_linked_output_directory_is_rejected(tmp_path: Path) -> None:
    source = tmp_path / "source.zip"
    output = tmp_path / "output"
    outside = tmp_path / "other"
    output.mkdir()
    outside.mkdir()
    try:
        (output / "Content").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("This Windows account cannot create directory symlinks")
    pose = _pose(_track(":?translation/x", [0, 0]))
    _write_zip(source, [("Content/People/Genesis 8 Female/Poses/Neutral.duf", json.dumps(pose))])

    with pytest.raises(ValueError, match="Output path resolves through a link"):
        product.convert_pose_product(source, output)
    assert list(outside.iterdir()) == []


def test_final_case_insensitive_names_and_thumbnails_are_unique_in_either_archive_order(tmp_path: Path) -> None:
    female = "People/genesis 8 female/Poses/Carry g8f/"
    male = "People/Genesis 8 Male/Poses/Carry G8M/"
    pose_paths = [
        female + "Stand.duf",
        female + "stand.DUF",
        female + "Stand_F.duf",
        female + "Stand_F_2.duf",
        male + "Stand.duf",
    ]
    pose = _pose(_track(":?rotation/x", [0, 0]))
    members = [(f"Content/{path}", json.dumps(pose)) for path in pose_paths]
    members.extend(
        (f"Content/{path}.png", str(index)) for index, path in enumerate(pose_paths)
    )
    mappings = []
    for index, entries in enumerate((members, list(reversed(members)))):
        source = tmp_path / f"source{index}.zip"
        _write_zip(source, entries)
        output = tmp_path / f"output{index}"
        report = product.convert_pose_product(source, output)
        mappings.append({item.source_path: item.output_path for item in report.outputs})
        assert report.converted_count == 5
        assert len({path.casefold() for path in report.copied_images}) == 5
        for item in report.outputs:
            assert item.output_path.startswith("People/Genesis 9/Poses/Carry G9/")
            target = output / "Content" / item.output_path
            assert "Genesis%209" in load_duf(target)["asset_info"]["id"]
            assert target.with_suffix(target.suffix + ".png").read_text() == str(pose_paths.index(item.source_path))

    assert mappings[0] == mappings[1]
    assert {Path(path).name.casefold() for path in mappings[0].values()} == {
        "stand_f.duf", "stand_f_2.duf", "stand_f_3.duf", "stand_f_4.duf", "stand_m.duf",
    }


def test_reverse_rewrite_collisions_include_file_directory_conflicts(tmp_path: Path) -> None:
    source = tmp_path / "source.zip"
    pose = json.dumps(_pose(_track(":?rotation/x", [0, 0])))
    _write_zip(source, [
        ("People/genesis 9/Poses/Carry g9/Pose.duf", pose),
        ("People/Genesis 9/Poses/Carry G8F/Pose.DUF", pose),
        ("People/Genesis 9/Poses/Carry G8F/Pose.duf/Child.duf", pose),
    ])

    report = product.convert_pose_product(source, tmp_path / "out", preset=PoseConversionPreset.G9_TO_G8_FEMALE)

    assert {item.output_path.casefold() for item in report.outputs} == {
        "people/genesis 8 female/poses/carry g8f/pose_2.duf",
        "people/genesis 8 female/poses/carry g8f/pose_3.duf",
        "people/genesis 8 female/poses/carry g8f/pose.duf/child.duf",
    }


def test_g8_reset_keys_and_merged_motion_survive_without_transferring_rig_scale() -> None:
    result = convert_pose(_pose(
        _track(":?translation/x", [0, 0]),
        _track(":?scale/general", [0, 1], [1, 1.25], [2, 1]),
        _track("/hip:?scale/general", [0, 1]),
        _track("/lShldrBend:?rotation/x", [0, 0], [1, 10], [3, 0]),
        _track("/lShldrTwist:?rotation/x", [0, 0], [2, 1], [3, 0]),
        _track("/lShldrBend:?scale/general", [0, 1.5]),
        _track("/lShldrTwist:?scale/general", [0, 1]),
        _track("/head:?scale/x", [0, 1], [1, 1.25], [2, 1]),
    ), PoseConversionPreset.G8_TO_G9)

    assert result.pose["scene"]["animations"] == [
        _track(":?scale/general", [0, 1], [1, 1.25], [2, 1]),
        _track(":?translation/x", [0, 0]),
        _track("/hip:?scale/general", [0, 1]),
        _track("/l_upperarm:?rotation/x", [0, 0], [1, 10.5], [2, 6], [3, 0]),
    ]
    assert result.skipped_channels == 3


def test_reverse_keeps_neutral_after_calibration_and_scale_reset() -> None:
    result = convert_pose(_pose(
        _track("/l_thigh:?rotation/z", [0, 6], [1, 16], [2, 6]),
        _track("/l_forearm:?scale/x", [0, 1.2], [0.0000001, 1]),
    ), PoseConversionPreset.G9_TO_G8_MALE)

    assert result.pose["scene"]["animations"] == [
        _track("/lForearmBend:?scale/x", [0, 1.2], [0.0000001, 1]),
        _track("/lThighBend:?rotation/z", [0, 0], [1, 10], [2, 0]),
    ]


def test_zero_mapped_and_invalid_key_poses_are_reported_but_reset_pose_is_usable(tmp_path: Path) -> None:
    source = tmp_path / "source.zip"
    output = tmp_path / "output"
    folder = "People/Genesis 9/Poses/"
    unmapped = folder + "Unmapped.duf"
    broken = folder + "Invalid keys.duf"
    reset = folder + "Reset.duf"
    unusable = [
        (unmapped, json.dumps(_pose(_track("/unknown:?rotation/x", [0, 4])))),
        (unmapped + ".png", b"not copied"),
        (broken, json.dumps(_pose(_track(":?rotation/x", [0], [None, 0], [0, "NaN"])))),
    ]
    _write_zip(source, unusable + [(reset, json.dumps(_pose(_track(":?rotation/x", [0, 0]))))])
    report = product.convert_pose_product(source, output, preset=PoseConversionPreset.G9_TO_G8_BOTH)

    assert report.converted_count == 2
    assert {item.converted_channels for item in report.outputs} == {1}
    assert report.skipped_count == 2
    assert set(report.skipped_files) == {unmapped, broken}
    assert not report.copied_images
    assert set(report.skip_reasons.values()) == {"No mapped channels with usable keys"}
    _write_zip(source, unusable)
    empty_output = tmp_path / "empty"
    with pytest.raises(ValueError, match="No convertible pose"):
        product.convert_pose_product(source, empty_output, preset=PoseConversionPreset.G9_TO_G8_BOTH)
    saved_report = json.loads((empty_output / "pose_conversion_report.json").read_text())
    assert saved_report["converted_count"] == 0
    assert saved_report["skip_reasons"] == report.skip_reasons
    assert not (empty_output / "Content").exists()


@pytest.mark.parametrize("explicit_image", [False, True])
def test_supplied_scan_uses_canonical_product_and_hints_without_resolving_dsx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_image: bool
) -> None:
    library = tmp_path / "Library"
    source = library / "Runtime/Support/Selected.dsx"
    pose = "People/Genesis 9/Poses/G3F Series/Reset.duf"
    save_duf(_pose(_track(":?rotation/x", [0, 0])), library / pose)
    save_duf(_pose(_track(":?rotation/x", [0, 0])), library / pose.replace("Reset", "Unselected"))
    canonical_image = "Runtime/Support/Selected.jpg"
    alternate_image = "Runtime/Support/Other.jpg"
    tip_image = str(Path(pose).with_suffix(".tip.JPG")).replace("\\", "/")
    asset_paths = (pose, pose + ".png", tip_image, canonical_image, alternate_image)
    for path in asset_paths[1:]:
        asset = library / path
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_bytes(path.encode())
    hint = SupportAssetHint(
        path="/legacy/duplicate/path.duf", audience="Advanced", categories=("/Custom/Poses",),
        compatibility_base="/Old/Compatibility Base", compatibilities=("/Genesis 9/Base",),
        userwords=("reset", "gesture"),
    )
    scan = SourceScan(
        source_kind="dsx", source_path=str(source), content_root=str(library),
        files=tuple(SourceFile(str(library / path), path) for path in asset_paths),
        duplicates=(), support_metadata=SupportMetadata(
            product_name="Canonical", store_id="Canonical Store", global_id="", product_token="88",
            artists=("Canonical Artist",), assets=(hint,),
        ), declared_hints=((pose.swapcase(), hint),),
    )
    original_scan = product.scan_source

    def scan_staging_only(path: Path):
        assert path.is_dir()
        return original_scan(path)

    monkeypatch.setattr(product, "scan_source", scan_staging_only)
    assert product.convert_pose_product(
        source, tmp_path / "converted", preset=PoseConversionPreset.G9_TO_G8_BOTH, source_scan=scan
    ).converted_count == 2
    result = product.build_converted_pose_dim_package(
        source, tmp_path / "packages", preset=PoseConversionPreset.G9_TO_G8_BOTH, source_scan=scan,
        metadata={"product_image": alternate_image} if explicit_image else None,
    )
    with ZipFile(result.package.zip_path) as archive:
        names = archive.namelist()
        assert not any("Unselected" in name for name in names)
        assert sum(name.endswith("Reset.duf.png") for name in names) == 2
        assert sum(name.endswith("Reset.tip.jpg") for name in names) == 2
        image = next(name for name in names if name.startswith("Content/Runtime/Support/") and name.endswith(".jpg"))
        assert archive.read(image).decode() == (alternate_image if explicit_image else canonical_image)
        support = parse_support_metadata(archive.read(image.removesuffix(".jpg") + ".dsx"))
        assert support.store_id == "Canonical Store"
        assert support.artists == ("Canonical Artist",)
        assert len(support.assets) == 2
        for asset in support.assets:
            variant = "Female" if "Genesis 8 Female/" in asset.path else "Male"
            assert asset.categories == ("/Custom/Poses",)
            assert asset.audience == "Advanced"
            assert asset.userwords == ("reset", "gesture")
            assert asset.compatibility_base == ""
            assert asset.compatibilities == (f"/Genesis 8/{variant}", f"/Genesis 8.1/{variant}")
