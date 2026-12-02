import gzip
import json
import os
from pathlib import Path
from zipfile import ZipFile

import pytest

from forge.pose_converter.converter import PoseConversionPreset, convert_g8f_pose_to_g9, convert_pose
from forge.pose_converter.duf import load_duf, save_duf
from forge.pose_converter.product import build_converted_pose_dim_package, convert_pose_product


ROAD_TRIP_G8_PATH = "Content/People/Genesis 8 Female/Poses/Road Trip Poses for Genesis 8 Female/Road Trip 01.duf"
MOTHER_SITTING = Path(__file__).with_name("fixtures") / "mother-sitting-g8f.duf"
SOURCE_POSE = Path("Content/People/Genesis 8 Female/Poses/Test Poses/Mother Sitting.duf")
CONVERTED_POSE = Path("Content/People/Genesis 9/Poses/Test Poses/Mother Sitting.duf")


def _private_pose_sample(filename: str) -> Path:
    directory = os.environ.get("DAZ_FORGE_SAMPLES", "").strip()
    if not directory:
        pytest.skip("Set DAZ_FORGE_SAMPLES to run private pose regression tests")
    sample = Path(directory).expanduser() / filename
    if not sample.is_file():
        pytest.skip(f"Missing private pose sample: {filename}")
    return sample


@pytest.fixture(scope="module")
def road_trip_zip() -> Path:
    return _private_pose_sample("IM00083577-01_RoadTripPosesforGenesis8Female.zip")


@pytest.fixture(scope="module")
def road_trip_g9() -> Path:
    return _private_pose_sample("Road Trip 01 G9.duf")


@pytest.fixture
def pose_product(tmp_path: Path) -> tuple[Path, Path]:
    folder = tmp_path / "source"
    pose = load_duf(MOTHER_SITTING)
    destination = folder / SOURCE_POSE
    save_duf(pose, destination, compressed=True)
    write_file(destination.with_suffix(".duf.png"), b"pose thumbnail")
    write_file(destination.with_suffix(".tip.png"), b"pose tip")
    support = folder / "Content/Runtime/Support/Fixture_Test_Poses.dsx"
    write_text(support, '<ContentDBInstall VERSION="1.0"><Products>'
                        '<Product VALUE="Test Poses"/></Products></ContentDBInstall>')
    write_file(support.with_suffix(".jpg"), b"fixture product image")
    archive_path = tmp_path / "test-poses.zip"
    with ZipFile(archive_path, "w") as archive:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(folder).as_posix())
    return folder, archive_path


def test_load_and_save_plain_and_gzip_duf_round_trip(tmp_path: Path) -> None:
    pose = {
        "file_version": "0.6.0.0",
        "asset_info": {"type": "preset_pose"},
        "scene": {"animations": []},
    }
    plain_path = tmp_path / "plain.duf"
    gzip_path = tmp_path / "compressed.duf"

    save_duf(pose, plain_path, compressed=False)
    save_duf(pose, gzip_path, compressed=True)

    assert load_duf(plain_path) == pose
    assert load_duf(gzip_path) == pose
    assert gzip.decompress(gzip_path.read_bytes()).startswith(b"{")


def test_conversion_preset_labels_are_stable() -> None:
    assert [preset.label for preset in PoseConversionPreset] == [
        "Genesis 8 -> Genesis 9",
        "Genesis 9 -> Genesis 8 Female",
        "Genesis 9 -> Genesis 8 Male",
        "Genesis 9 -> Genesis 8 Female + Male",
        "Genesis 9 -> Genesis 8 Merged",
    ]


def test_convert_g9_pose_to_g8_inverts_representative_channels() -> None:
    pose = {
        "file_version": "0.6.1.0",
        "asset_info": {"id": "/People/Genesis%209/Poses/Carry/Pose.duf", "type": "preset_pose"},
        "scene": {
            "animations": [
                {"url": "name://@selection:?translation/x/value", "keys": [[0, 11]]},
                {"url": "name://@selection/hip:?translation/y/value", "keys": [[0, -4]]},
                {"url": "name://@selection/l_thigh:?rotation/z/value", "keys": [[0, 16]]},
                {"url": "name://@selection/l_upperarm:?rotation/x/value", "keys": [[0, 25]]},
                {"url": "name://@selection/l_forearm:?rotation/y/value", "keys": [[0, 30]]},
                {"url": "name://@selection/l_index1:?rotation/x/value", "keys": [[0, 5]]},
            ]
        },
    }

    result = convert_pose(pose, PoseConversionPreset.G9_TO_G8_FEMALE)
    converted = _meaningful_animation_map(result.pose)

    assert converted[("", "translation", "x")] == 11
    assert converted[("hip", "translation", "y")] == -4
    assert converted[("lThighBend", "rotation", "z")] == 10
    assert converted[("lShldrBend", "rotation", "x")] == 25
    assert converted[("lForearmBend", "rotation", "y")] == 30
    assert converted[("lIndex1", "rotation", "x")] == 5
    assert "Genesis%208%20Female" in result.pose["asset_info"]["id"]


def test_convert_road_trip_01_matches_key_g9_calibration_values(road_trip_zip: Path, road_trip_g9: Path) -> None:
    source = _load_road_trip_g8_pose(road_trip_zip)
    calibration = load_duf(road_trip_g9)

    result = convert_g8f_pose_to_g9(source)
    converted = _meaningful_animation_map(result.pose)
    expected = _meaningful_animation_map(calibration)

    expected_values = {
        ("l_shin", "rotation", "x"): expected[("l_shin", "rotation", "x")],
        ("l_thigh", "rotation", "x"): expected[("l_thigh", "rotation", "x")],
        ("l_thigh", "rotation", "y"): expected[("l_thigh", "rotation", "y")],
        ("l_thigh", "rotation", "z"): expected[("l_thigh", "rotation", "z")],
        ("r_thigh", "rotation", "z"): expected[("r_thigh", "rotation", "z")],
        ("l_foot", "rotation", "x"): expected[("l_foot", "rotation", "x")],
        ("l_forearm", "rotation", "y"): expected[("l_forearm", "rotation", "y")],
        ("l_upperarm", "rotation", "x"): expected[("l_upperarm", "rotation", "x")],
        ("l_shoulder", "rotation", "x"): expected[("l_shoulder", "rotation", "x")],
        ("neck1", "rotation", "y"): expected[("neck1", "rotation", "y")],
        ("neck2", "rotation", "y"): expected[("neck2", "rotation", "y")],
        ("spine1", "rotation", "x"): expected[("spine1", "rotation", "x")],
        ("spine2", "rotation", "x"): expected[("spine2", "rotation", "x")],
        ("", "translation", "x"): expected[("", "translation", "x")],
        ("", "translation", "z"): expected[("", "translation", "z")],
        ("", "rotation", "y"): expected[("", "rotation", "y")],
    }

    for key, value in expected_values.items():
        assert converted[key] == pytest.approx(value, abs=0.00001)


def test_convert_mother_sitting_maps_only_supported_channels() -> None:
    result = convert_g8f_pose_to_g9(load_duf(MOTHER_SITTING))

    assert _meaningful_animation_map(result.pose) == {
        ("hip", "translation", "y"): -34.69854,
        ("l_shin", "rotation", "x"): 100,
        ("r_thigh", "rotation", "x"): -96,
        ("l_forearm", "rotation", "y"): -56.68421,
        ("spine1", "rotation", "x"): 20,
    }
    assert len(result.pose["scene"]["animations"]) == result.converted_channels == 5
    assert result.unmapped_bones == ("lSmallToe4_2",)


def test_convert_preserves_root_selection_transforms() -> None:
    pose = {
        "file_version": "0.6.1.0",
        "asset_info": {"type": "preset_pose"},
        "scene": {
            "animations": [
                {"url": "name://@selection:?translation/x/value", "keys": [[0, 52.92363]]},
                {"url": "name://@selection:?translation/y/value", "keys": [[0, 0]]},
                {"url": "name://@selection:?translation/z/value", "keys": [[0, -210.5422]]},
                {"url": "name://@selection:?rotation/y/value", "keys": [[0, 180]]},
                {"url": "name://@selection/hip:?translation/y/value", "keys": [[0, -22.21478]]},
            ]
        },
    }

    result = convert_g8f_pose_to_g9(pose)
    converted = _meaningful_animation_map(result.pose)

    assert converted[("", "translation", "x")] == pytest.approx(52.92363)
    assert converted[("", "translation", "z")] == pytest.approx(-210.5422)
    assert converted[("", "rotation", "y")] == pytest.approx(180)
    assert converted[("hip", "translation", "y")] == pytest.approx(-22.21478)


def test_convert_pose_product_zip_writes_g9_output_folder_and_report(tmp_path: Path, pose_product) -> None:
    output_dir = tmp_path / "converted"
    _, archive = pose_product

    report = convert_pose_product(archive, output_dir)

    converted_pose = output_dir / CONVERTED_POSE
    report_path = output_dir / "pose_conversion_report.json"

    assert report.converted_count == 1
    assert report.skipped_count == 0
    assert converted_pose.exists()
    assert converted_pose.with_suffix(".duf.png").read_bytes() == b"pose thumbnail"
    assert converted_pose.with_suffix(".tip.png").read_bytes() == b"pose tip"
    assert report_path.exists()
    assert load_duf(converted_pose)["asset_info"]["type"] == "preset_pose"
    assert "Genesis%209" in load_duf(converted_pose)["asset_info"]["id"]

    report_payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert report_payload["converted_count"] == 1
    assert report_payload["outputs"][0]["source_path"] == SOURCE_POSE.as_posix().removeprefix("Content/")
    assert report_payload["outputs"][0]["output_path"] == CONVERTED_POSE.as_posix().removeprefix("Content/")


def test_convert_pose_product_folder_source(tmp_path: Path, pose_product) -> None:
    source_dir, _ = pose_product
    output_dir = tmp_path / "converted"

    report = convert_pose_product(source_dir, output_dir)

    assert report.converted_count == 1
    assert (output_dir / CONVERTED_POSE).is_file()


def test_convert_g9_product_writes_female_male_and_merged_targets(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    pose_path = source_dir / "Content" / "People" / "Genesis 9" / "Poses" / "CarryG9" / "Carry 01.duf"
    save_duf(_synthetic_pose("/People/Genesis%209/Poses/CarryG9/Carry%2001.duf"), pose_path, compressed=False)

    female_output = tmp_path / "female"
    male_output = tmp_path / "male"
    both_output = tmp_path / "both"
    merged_output = tmp_path / "merged"

    female_report = convert_pose_product(source_dir, female_output, preset=PoseConversionPreset.G9_TO_G8_FEMALE)
    male_report = convert_pose_product(source_dir, male_output, preset=PoseConversionPreset.G9_TO_G8_MALE)
    both_report = convert_pose_product(source_dir, both_output, preset=PoseConversionPreset.G9_TO_G8_BOTH)
    merged_report = convert_pose_product(source_dir, merged_output, preset=PoseConversionPreset.G9_TO_G8_MERGED)

    assert female_report.converted_count == 1
    assert (female_output / "Content" / "People" / "Genesis 8 Female" / "Poses" / "CarryG8F" / "Carry 01.duf").exists()
    assert male_report.converted_count == 1
    assert (male_output / "Content" / "People" / "Genesis 8 Male" / "Poses" / "CarryG8M" / "Carry 01.duf").exists()
    assert both_report.converted_count == 2
    assert (both_output / "Content" / "People" / "Genesis 8 Female" / "Poses" / "CarryG8F" / "Carry 01.duf").exists()
    assert (both_output / "Content" / "People" / "Genesis 8 Male" / "Poses" / "CarryG8M" / "Carry 01.duf").exists()
    assert merged_report.converted_count == 1
    assert (merged_output / "Content" / "People" / "Genesis 8" / "Poses" / "CarryG8" / "Carry 01.duf").exists()


def test_convert_g8_male_and_female_inputs_land_in_g9_with_collision_suffixes(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    female_pose = (
        source_dir
        / "Content"
        / "People"
        / "Genesis 8 Female"
        / "Poses"
        / "Carry"
        / "Carry 01.duf"
    )
    male_pose = source_dir / "Content" / "People" / "Genesis 8 Male" / "Poses" / "Carry" / "Carry 01.duf"
    save_duf(_synthetic_pose("/People/Genesis%208%20Female/Poses/Carry/Carry%2001.duf"), female_pose, compressed=False)
    save_duf(_synthetic_pose("/People/Genesis%208%20Male/Poses/Carry/Carry%2001.duf"), male_pose, compressed=False)
    write_file(female_pose.with_suffix(".duf.png"), b"female-thumbnail")
    write_file(male_pose.with_suffix(".duf.png"), b"male-thumbnail")

    output_dir = tmp_path / "converted"

    report = convert_pose_product(source_dir, output_dir, preset=PoseConversionPreset.G8_TO_G9)

    assert report.converted_count == 2
    assert (output_dir / "Content" / "People" / "Genesis 9" / "Poses" / "Carry" / "Carry 01_F.duf").exists()
    assert (output_dir / "Content" / "People" / "Genesis 9" / "Poses" / "Carry" / "Carry 01_M.duf").exists()
    assert (output_dir / "Content" / "People" / "Genesis 9" / "Poses" / "Carry" / "Carry 01_F.duf.png").read_bytes() == b"female-thumbnail"
    assert (output_dir / "Content" / "People" / "Genesis 9" / "Poses" / "Carry" / "Carry 01_M.duf.png").read_bytes() == b"male-thumbnail"


def test_build_converted_pose_dim_package_writes_dim_zip(tmp_path: Path, pose_product) -> None:
    output_dir = tmp_path / "packages"
    _, archive_path = pose_product

    result = build_converted_pose_dim_package(
        archive_path,
        output_dir,
        metadata={
            "product_name": "Test Poses for Genesis 9",
            "store_display_name": "Websoul",
            "store_id": "WEBSOUL",
            "store_prefix": "WEB",
            "product_token": "90000001",
            "global_id": "11111111-2222-4333-8444-555555555555",
            "artists": ["Websoul"],
            "primary_artist": "Websoul",
        },
    )

    assert result.conversion_report.converted_count == 1
    assert result.package.zip_path.name == "WEB90000001-01_TestPosesforGenesis9.zip"
    assert (result.converted_folder / "pose_conversion_report.json").is_file()

    with ZipFile(result.package.zip_path) as archive:
        names = set(archive.namelist())
        converted_pose = CONVERTED_POSE.as_posix()
        support_stem = "Content/Runtime/Support/WEBSOUL_90000001_Test_Poses_for_Genesis_9"
        assert "Manifest.dsx" in names
        assert "Supplement.dsx" in names
        assert converted_pose in names
        assert SOURCE_POSE.as_posix() not in names
        assert archive.read(f"{support_stem}.jpg") == b"fixture product image"
        support = archive.read(f"{support_stem}.dsx").decode("utf-8")
        support_script = archive.read(f"{support_stem}.dsa").decode("utf-8")
        assert '<Product VALUE="Test Poses for Genesis 9">' in support
        assert f'<Asset VALUE="/{converted_pose.removeprefix("Content/")}">' in support
        assert '<ContentType VALUE="Preset/Pose"/>' in support
        assert '<Compatibility VALUE="/Genesis 9/Base"/>' in support
        relative_support = support_stem.removeprefix("Content/")
        assert f'<SupportAssets VALUE="/{relative_support}.dsx">' in support
        assert f'<SupportAsset VALUE="/{converted_pose.removeprefix("Content/")}"/>' in support
        assert f'<SupportAsset VALUE="/{relative_support}.jpg"/>' in support
        assert "queueDBMetaFile" in support_script


def test_build_converted_pose_dim_package_accepts_reverse_preset(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    pose_path = source_dir / "Content" / "People" / "Genesis 9" / "Poses" / "CarryG9" / "Carry 01.duf"
    save_duf(_synthetic_pose("/People/Genesis%209/Poses/CarryG9/Carry%2001.duf"), pose_path, compressed=False)
    output_dir = tmp_path / "packages"

    result = build_converted_pose_dim_package(
        source_dir,
        output_dir,
        preset=PoseConversionPreset.G9_TO_G8_MERGED,
        metadata={
            "product_name": "Carry Poses for Genesis 8",
            "store_display_name": "Websoul",
            "store_id": "WEBSOUL",
            "store_prefix": "WEB",
            "product_token": "90000002",
            "global_id": "11111111-2222-4333-8444-555555555555",
            "artists": ["Websoul"],
            "primary_artist": "Websoul",
        },
    )

    with ZipFile(result.package.zip_path) as archive:
        names = set(archive.namelist())
        converted_pose = "Content/People/Genesis 8/Poses/CarryG8/Carry 01.duf"
        assert converted_pose in names
        support = archive.read("Content/Runtime/Support/WEBSOUL_90000002_Carry_Poses_for_Genesis_8.dsx").decode("utf-8")
        assert '<Product VALUE="Carry Poses for Genesis 8">' in support
        assert f'<Asset VALUE="/{converted_pose.removeprefix("Content/")}">' in support


def test_build_converted_pose_dim_package_copies_artists_from_source_support(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    pose_path = (
        source_dir
        / "Content"
        / "People"
        / "Genesis 9"
        / "Poses"
        / "FNTitanMkActionPose"
        / "Pose 01.duf"
    )
    save_duf(_synthetic_pose("/People/Genesis%209/Poses/FNTitanMkActionPose/Pose%2001.duf"), pose_path, compressed=False)
    write_text(
        source_dir / "Content" / "Runtime" / "Support" / "DAZ_3D_112833_FN_Titan_Mk_Action_Pose_for_Genesis_9.dsx",
        """
        <ContentDBInstall VERSION="1.0">
          <Products>
            <Product VALUE="FN Titan Mk Action Pose for Genesis 9">
              <Artists>
                <Artist VALUE="FenixPhoenix"/>
                <Artist VALUE="Daz Originals"/>
              </Artists>
            </Product>
          </Products>
        </ContentDBInstall>
        """,
    )

    result = build_converted_pose_dim_package(
        source_dir,
        tmp_path / "packages",
        metadata={
            "product_name": "FN Titan Mk Action Pose for Genesis 8 Female",
            "store_display_name": "DAZ 3D",
            "store_id": "DAZ 3D",
            "store_prefix": "IM",
            "product_token": "112833",
            "global_id": "11111111-2222-4333-8444-555555555555",
        },
        preset=PoseConversionPreset.G9_TO_G8_FEMALE,
    )

    with ZipFile(result.package.zip_path) as archive:
        support = archive.read(
            "Content/Runtime/Support/DAZ_3D_112833_FN_Titan_Mk_Action_Pose_for_Genesis_8_Female.dsx"
        ).decode("utf-8")

    assert '<Artist VALUE="FenixPhoenix"/>' in support
    assert '<Artist VALUE="Daz Originals"/>' in support


def _installed_pose_product(tmp_path: Path, figure: str = "Genesis 8 Female") -> tuple[Path, Path]:
    root = tmp_path / "Library"
    pose = root / "People" / figure / "Poses" / "Carry" / "Carry 01.duf"
    save_duf(_synthetic_pose("/" + pose.relative_to(root).as_posix()), pose, compressed=True)
    write_file(pose.with_suffix(".duf.png"), b"thumbnail")
    write_file(pose.with_suffix(".tip.png"), b"tip image")
    # A neighboring product must not be picked up by a recursive library scan.
    save_duf(_synthetic_pose("/Other.duf"), pose.with_name("Other.duf"), compressed=False)
    dsx = root / "Runtime" / "Support" / "Selected.dsx"
    write_text(dsx, f'''<ContentDBInstall VERSION="1.0"><Products>
      <Product VALUE="Carry for {figure}">
        <StoreID VALUE="DAZ 3D"/><ProductToken VALUE="83577"/>
        <Artists><Artist VALUE="Original Artist"/></Artists>
        <Assets><Asset VALUE="/{pose.relative_to(root).as_posix()}"/></Assets>
      </Product></Products></ContentDBInstall>''')
    write_file(dsx.with_suffix(".jpg"), b"product image")
    return dsx, pose


def test_build_converted_pose_package_from_installed_dsx(tmp_path: Path) -> None:
    dsx, source_pose = _installed_pose_product(tmp_path)
    original = source_pose.read_bytes()
    result = build_converted_pose_dim_package(
        dsx, tmp_path / "packages",
        metadata={"product_name": "Carry for Genesis 9", "store_id": "LOCAL USER",
                  "store_prefix": "WEB", "product_token": "83577"},
    )

    assert result.conversion_report.converted_count == 1
    assert source_pose.read_bytes() == original
    with ZipFile(result.package.zip_path) as archive:
        names = archive.namelist()
        target = "Content/People/Genesis 9/Poses/Carry/Carry 01.duf"
        assert target in names
        assert archive.read(target + ".png") == b"thumbnail"
        assert archive.read(target.removesuffix(".duf") + ".tip.png") == b"tip image"
        assert not any("Other.duf" in name or "Genesis 8 Female" in name for name in names)
        support_name = next(name for name in names if name.startswith("Content/Runtime/Support/") and name.endswith(".dsx"))
        support = archive.read(support_name).decode("utf-8")
        assert '<Artist VALUE="Original Artist"/>' in support
        assert '<Compatibility VALUE="/Genesis 9/Base"/>' in support
        assert archive.read(support_name.removesuffix(".dsx") + ".jpg") == b"product image"


def test_dsx_pose_conversion_rejects_missing_product_files(tmp_path: Path) -> None:
    dsx, pose = _installed_pose_product(tmp_path)
    pose.unlink()
    with pytest.raises(ValueError, match="Product file missing"):
        build_converted_pose_dim_package(dsx, tmp_path / "packages")
    assert not list((tmp_path / "packages").glob("*.zip"))


def test_dsx_pose_conversion_rejects_wrong_direction(tmp_path: Path) -> None:
    dsx, _pose = _installed_pose_product(tmp_path, "Genesis 9")
    with pytest.raises(ValueError, match="No .*pose"):
        build_converted_pose_dim_package(dsx, tmp_path / "packages")
    assert not list((tmp_path / "packages").glob("*.zip"))


def test_dsx_pose_conversion_supports_reverse_direction(tmp_path: Path) -> None:
    dsx, _pose = _installed_pose_product(tmp_path, "Genesis 9")
    report = convert_pose_product(dsx, tmp_path / "converted", preset=PoseConversionPreset.G9_TO_G8_BOTH)
    assert report.converted_count == 2
    assert {output.output_path for output in report.outputs} == {
        "People/Genesis 8 Female/Poses/Carry/Carry 01.duf",
        "People/Genesis 8 Male/Poses/Carry/Carry 01.duf",
    }


def test_dsx_pose_conversion_keeps_female_and_male_pose_collisions(tmp_path: Path) -> None:
    dsx, female = _installed_pose_product(tmp_path)
    male = Path(str(female).replace("Genesis 8 Female", "Genesis 8 Male"))
    save_duf(_synthetic_pose("/Male.duf"), male, compressed=False)
    xml = dsx.read_text(encoding="utf-8")
    male_path = male.relative_to(dsx.parents[2]).as_posix()
    dsx.write_text(xml.replace("</Assets>", f'<Asset VALUE="/{male_path}"/></Assets>'), encoding="utf-8")

    report = convert_pose_product(dsx, tmp_path / "converted")

    assert report.converted_count == 2
    assert {Path(output.output_path).name for output in report.outputs} == {"Carry 01_F.duf", "Carry 01_M.duf"}


def test_dsx_pose_conversion_skips_non_pose_presets_in_pose_folders(tmp_path: Path) -> None:
    dsx, pose = _installed_pose_product(tmp_path)
    document = _synthetic_pose("/Material.duf")
    document["asset_info"]["type"] = "preset_material"
    save_duf(document, pose, compressed=False)

    with pytest.raises(ValueError, match="No convertible pose"):
        convert_pose_product(dsx, tmp_path / "converted")


def _load_road_trip_g8_pose(road_trip_zip: Path) -> dict:
    with ZipFile(road_trip_zip) as archive:
        raw = archive.read(ROAD_TRIP_G8_PATH)
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def write_file(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _synthetic_pose(asset_id: str) -> dict:
    return {
        "file_version": "0.6.1.0",
        "asset_info": {"id": asset_id, "type": "preset_pose"},
        "scene": {
            "animations": [
                {"url": "name://@selection:?translation/x/value", "keys": [[0, 1]]},
                {"url": "name://@selection/hip:?translation/y/value", "keys": [[0, 2]]},
                {"url": "name://@selection/l_index1:?rotation/x/value", "keys": [[0, 3]]},
            ]
        },
    }


def _meaningful_animation_map(pose: dict) -> dict[tuple[str, str, str], float]:
    values = {}
    for animation in pose.get("scene", {}).get("animations", []):
        parsed = _parse_animation_url(animation.get("url", ""))
        keys = animation.get("keys", [])
        if parsed is None or not keys or len(keys[0]) < 2:
            continue
        value = float(keys[0][1])
        bone, group, axis = parsed
        if group == "scale" and abs(value - 1.0) < 0.000001:
            continue
        if abs(value) < 0.000001:
            continue
        values[(bone, group, axis)] = value
    return values


def _parse_animation_url(url: str) -> tuple[str, str, str] | None:
    bone_prefix = "name://@selection/"
    root_prefix = "name://@selection"
    marker = ":?"
    suffix = "/value"
    if not url.endswith(suffix) or marker not in url:
        return None
    if url.startswith(bone_prefix):
        bone, channel = url[len(bone_prefix) : -len(suffix)].split(marker, 1)
    elif url.startswith(root_prefix + marker):
        bone = ""
        channel = url[len(root_prefix + marker) : -len(suffix)]
    else:
        return None
    parts = channel.split("/")
    if len(parts) != 2:
        return None
    return bone, parts[0], parts[1]
