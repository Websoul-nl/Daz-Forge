import json
import hashlib
from threading import Event

import numpy as np
import pytest

from forge.character_conversion.prepare import (
    ANATOMY_JOIN_RECIPE, ATLAS_PROFILES, FEMALE_ANATOMY_JOIN_RECIPE, PARTS, PROFILE, RECIPE, SCENE,
    PrepareCancelled, _female_fit_scene, active_transfer, female_fit_vertices, preferred_transfer,
    prepare_transfer, prepared_transfers, resolution_cache, scene_assets,
)
from forge.library_setup import BASE_ASSETS, G9_GEOMETRY, G9_UV
from forge.character_conversion.prepare import add_accessory_parts
from forge.material_converter.character import SkinSource, TransferBundle, UBER, compatible_prepared_transfer
from forge.settings import AppSettings


CLONE = G9_GEOMETRY.parent / "Morphs/Daz 3D/Clones/CloneGenesis8Female.dsf"


@pytest.mark.parametrize("spec", ATLAS_PROFILES.values(), ids=lambda spec: spec.key)
def test_accessories_extend_only_the_matching_prepared_profile(tmp_path, spec):
    profile = {"schema": "daz-forge-uv-transfer/1", "generation": spec.generation,
               "source_uv": spec.source_uv, "target_uv": "Base Multi UDIM"}
    library = tmp_path / "accessory-transfers"
    bundle = library / spec.folder
    bundle.mkdir(parents=True)
    target = tmp_path / "prepared"
    target.mkdir()
    payload = b"fixture transfer"
    (bundle / "eyes_uv.npz").write_bytes(payload)
    manifest = {**profile, "parts": {"Head": {"file": "head_uv.npz"}}}
    seed = {**profile, "parts": {"Eyes": {"file": "eyes_uv.npz", "slots": {"1": "Irises"}},
                                 "Anatomy": {"file": "do_not_import.npz", "slots": {}}},
            "sha256": {"eyes_uv.npz": hashlib.sha256(payload).hexdigest()}}
    (bundle / "manifest.json").write_text(json.dumps({**seed, "source_uv": "Other"}))
    with pytest.raises(ValueError, match="does not match"):
        add_accessory_parts(target, manifest, library)
    (bundle / "manifest.json").write_text(json.dumps(seed))
    (bundle / "eyes_uv.npz").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="could not be verified"):
        add_accessory_parts(target, manifest, library)
    assert not list(target.iterdir())
    (bundle / "eyes_uv.npz").write_bytes(payload)
    assert add_accessory_parts(target, manifest, library) == ("Eyes",)
    assert manifest["parts"].keys() == {"Head", "Eyes"}
    assert (target / "eyes_uv.npz").read_bytes() == payload


def _install(root, *paths):
    for path in paths:
        asset = root / path
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.write_text("{}")


def test_calibration_scene_references_installed_assets_only(tmp_path):
    document = json.loads(SCENE.read_text())
    assert set(document) == {"file_version", "asset_info", "scene"}
    assert [node["id"] for node in document["scene"]["nodes"]] == ["Forge_Source_G8F", "Forge_Target_G9"]
    source, target = tmp_path / "G8", tmp_path / "G9"
    _install(source, *BASE_ASSETS[0].files)
    _install(target, G9_GEOMETRY, G9_UV)
    with pytest.raises(ValueError, match="missing the Genesis 8 Female clone"):
        scene_assets((source, target))
    _install(target, CLONE)
    assets = scene_assets((source, target))
    assert assets.source == source / BASE_ASSETS[0].files[0]
    assert assets.target_uv == target / G9_UV
    assert assets.clone == target / CLONE
    assert assets.clone_value == 1


@pytest.mark.parametrize("key", tuple(ATLAS_PROFILES))
def test_profile_uses_the_correct_installed_mesh_uv_and_clone(tmp_path, key):
    spec = ATLAS_PROFILES[key]
    refs = json.loads(spec.scene.read_text(encoding="utf-8"))
    assert set(refs) == {"file_version", "asset_info", "scene"}
    base = next(item for item in BASE_ASSETS if item.label == spec.label.partition(" (")[0])
    donor = next(item for item in BASE_ASSETS if item.label == f"Genesis 8 {spec.gender}") if spec.legacy_uv else base
    src, legacy, target = (tmp_path / name for name in ("Source", "Legacy", "Target"))
    clone = G9_GEOMETRY.parent / f"Morphs/Daz 3D/Clones/CloneGenesis8{spec.gender}.dsf"
    _install(src, *base.files)
    _install(legacy, *donor.files)
    _install(target, G9_GEOMETRY, G9_UV, clone)
    assets = scene_assets((src, legacy, target), key)
    assert assets.source == src / base.files[0]
    assert assets.source_uv == (legacy if spec.legacy_uv else src) / donor.files[1]
    assert assets.clone == target / clone
    assert assets.legacy_base == (legacy / donor.files[0] if spec.legacy_uv else None)


def test_cancel_before_start_leaves_no_cache(tmp_path):
    stop = Event()
    stop.set()
    settings = tmp_path / "settings.json"
    with pytest.raises(PrepareCancelled):
        prepare_transfer((), settings, 2048, stop)
    assert not resolution_cache(settings, 2048).exists()


def test_female_fit_requires_evaluated_coordinates_with_matching_face_order(tmp_path):
    fit = tmp_path / "fit.json"
    vertices = [[0, 0, 0], [0, 1, 0], [0, 0, 1]]
    mesh = {"vertices": {"values": vertices}, "polylist": {"values": [[5, 8, 0, 1, 2]]}}
    fit.write_text(json.dumps({"vertices": vertices, "faces": [[0, 1, 2]]}))
    with pytest.raises(ValueError, match="unfitted"):
        female_fit_vertices(fit, mesh)
    posed = [[.1, 0, 0], *vertices[1:]]
    fit.write_text(json.dumps({"vertices": posed, "faces": [[0, 1, 2]]}))
    assert female_fit_vertices(fit, mesh) == posed
    mesh["polylist"]["values"][0][-2:] = [2, 1]
    with pytest.raises(ValueError, match="different Genesis 9 topology"):
        female_fit_vertices(fit, mesh)


def test_female_scene_references_stock_hierarchy_skin_binding_and_clone():
    stock = {"node_library": [
        {"id": "Genesis9", "type": "figure"},
        {"id": "hip", "type": "bone", "parent": "#Genesis9", "orientation": [1, 2, 3]},
        {"id": "pelvis", "type": "bone", "parent": "#hip"},
    ], "geometry_library": [{"private": True}]}
    doc = _female_fit_scene(stock)
    assert set(doc) == {"file_version", "asset_info", "scene"}
    root, hip, pelvis = doc["scene"]["nodes"]
    assert hip == {"id": "hip", "parent": f"#{root['id']}", "url": root["url"].replace("#Genesis9", "#hip")}
    assert pelvis["parent"] == "#hip"
    binding, clone = doc["scene"]["modifiers"]
    assert binding["parent"] == f"#{root['geometries'][0]['id']}"
    assert binding["url"].endswith(".dsf#SkinBinding")
    assert clone["url"].endswith(".dsf#CloneGenesis8Female")
    assert clone["channel"]["current_value"] == 1


def test_failed_automatic_female_fit_keeps_active_pointer(tmp_path, monkeypatch):
    import forge.character_conversion.prepare as prep

    settings = tmp_path / "settings.json"
    pointer = resolution_cache(settings, 2048) / "current-g81f"
    pointer.parent.mkdir(parents=True)
    pointer.write_text("a" * 32)
    monkeypatch.setattr(prep, "scene_assets", lambda *_: object())
    monkeypatch.setattr(prep, "find_blender", lambda: tmp_path / "blender")
    requests = []

    def grafts(libraries, gender, **options):
        requests.append((gender, options))
        return {"target_geometry": tmp_path / "graft"}

    monkeypatch.setattr(prep, "anatomical_transfer_assets", grafts)

    def fail(stage, assets, libraries, stop, progress):
        assert stage.parent == pointer.parent
        raise ValueError("DAZ fit failed")

    monkeypatch.setattr(prep, "_evaluate_female_fit", fail)
    with pytest.raises(ValueError, match="DAZ fit failed"):
        prepare_transfer((), settings, 2048, Event(), profile="g81f")
    assert requests == [("Female", {}), ("Female", {"male_on_female": True})]
    assert list(pointer.parent.iterdir()) == [pointer]
    assert pointer.read_text() == "a" * 32


def test_legacy_fit_path_is_ignored():
    settings = AppSettings.from_dict({"female_ae_fit": "missing.duf", "prepared_uv_size": 4096})
    assert settings.prepared_uv_size == 4096
    assert "female_ae_fit" not in settings.to_dict()


def test_only_fitted_welded_recipe_is_accepted_for_female_anatomy(tmp_path):
    source = SkinSource("G8.1", "Base 8.1 Female", UBER, None, False)
    manifest = tmp_path / "manifest.json"
    parts = dict.fromkeys(PARTS, {"file": "skin.npz", "slots": {"1": "Body"}})
    anatomy = {"file": "anatomy.npz", "slots": {"1": "Genitalia", "2": "Body"},
               "join_recipe": ANATOMY_JOIN_RECIPE}
    parts["Anatomy"] = anatomy
    data = {"schema": "daz-forge-uv-transfer/1", "generation": source.generation, "source_uv": source.uv,
            "target_uv": "Base Multi UDIM", "parts": parts}
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="out of date"):
        TransferBundle(manifest, source).anatomy_join((4, 4))
    anatomy["join_recipe"] = FEMALE_ANATOMY_JOIN_RECIPE
    manifest.write_text(json.dumps(data))
    np.savez(tmp_path / "anatomy.npz", uv=np.zeros((4, 4, 2), np.uint16), source_id=np.ones((4, 4), np.uint8))
    bundle = TransferBundle(manifest, source)
    assert bundle.anatomy_join((4, 4)) is None
    assert bundle.load("Anatomy")[2] == {1: "Genitalia"}


def test_prepared_cache_only_applies_to_matching_source_and_resolution(tmp_path):
    settings = tmp_path / "settings.json"
    root = resolution_cache(settings, 4096)
    key = "a" * 32
    bundle = root / key / PROFILE
    bundle.mkdir(parents=True)
    (root / "current").write_text(key)
    parts = {}
    for zone in PARTS:
        name = zone.lower()
        parts[zone] = {"file": f"{name}_uv.npz", "normal_transform": f"{name}_tangent.npz",
                       "slots": {"1": "Face"}}
        np.savez(bundle / parts[zone]["file"], uv=np.zeros((4, 4, 2), np.uint16),
                 source_id=np.ones((4, 4), np.uint8))
        (bundle / parts[zone]["normal_transform"]).touch()
    manifest = bundle / "manifest.json"
    manifest.write_text(json.dumps({
        "schema": "daz-forge-uv-transfer/1", "generation": "G8", "source_uv": "Base Female",
        "target_uv": "Base Multi UDIM", "forge_recipe": RECIPE, "resolution": 4096, "parts": parts,
    }))
    female = SkinSource("G8", "Base Female", UBER, None, False)
    legacy = SkinSource("G8.1", "Base Female", UBER, None, False)
    assert active_transfer(settings, 2048) is None
    assert active_transfer(settings, 4096) == manifest
    assert preferred_transfer(settings, 2048) == manifest
    assert compatible_prepared_transfer(manifest, female) == manifest
    assert compatible_prepared_transfer(manifest, legacy) is None
    (bundle / "head_uv.npz").unlink()
    assert active_transfer(settings, 4096) is None


def test_prepared_profiles_keep_separate_pointers_and_fallbacks(tmp_path):
    settings = tmp_path / "settings.json"

    def publish(profile, size, key):
        spec = ATLAS_PROFILES[profile]
        root = resolution_cache(settings, size)
        bundle = root / key / spec.folder
        bundle.mkdir(parents=True)
        (root / ("current" if profile == "g8f" else f"current-{profile}")).write_text(key)
        parts = {}
        for zone in PARTS:
            prefix = zone.lower()
            parts[zone] = {"file": f"{prefix}_uv.npz", "normal_transform": f"{prefix}_tangent.npz",
                           "slots": spec.slots}
            for file in (parts[zone]["file"], parts[zone]["normal_transform"]):
                (bundle / file).touch()
        manifest = bundle / "manifest.json"
        manifest.write_text(json.dumps({
            "schema": "daz-forge-uv-transfer/1", "generation": spec.generation, "source_uv": spec.source_uv,
            "target_uv": "Base Multi UDIM", "forge_recipe": RECIPE, "resolution": size, "parts": parts,
        }))
        return manifest

    g8 = publish("g8m", 2048, "a" * 32)
    native_2k = publish("g81m", 2048, "b" * 32)
    native_4k = publish("g81m", 4096, "c" * 32)
    legacy = publish("g81m-legacy", 2048, "d" * 32)
    assert active_transfer(settings, 2048, "g81m") == native_2k
    options = prepared_transfers(settings, 4096)
    assert options == (g8, native_4k, legacy)
    assert compatible_prepared_transfer(options, SkinSource("G8", "Base Male", UBER, None, False)) == g8
    assert compatible_prepared_transfer(options, SkinSource("G8.1", "Base 8.1 Male", UBER, None, False)) == native_4k
    assert compatible_prepared_transfer(options, SkinSource("G8.1", "Base Male", UBER, None, False)) == legacy
