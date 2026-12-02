import json

from forge.library_setup import ANATOMICAL_ASSETS, BASE_ASSETS, G9_GEOMETRY, G9_UV, check_setup, find_g9_library
from forge.settings import load_settings, save_settings


def _install(root, *files):
    for relative in files:
        asset = root / relative
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.touch()


def test_saved_g9_root_migrates_without_duplicate_and_survives_save(tmp_path):
    settings_path = tmp_path / "settings.json"
    original = tmp_path / "Existing"
    old_g9 = tmp_path / "Base Library"
    for libraries in ([str(original)], [str(original), str(old_g9)]):
        settings_path.write_text(json.dumps({
            "content_libraries": libraries,
            "g9_base_library": old_g9.as_posix() + "/",
            "default_output_folder": str(tmp_path),
        }))
        settings = load_settings(settings_path)
        assert tuple(map(type(tmp_path), settings.content_libraries)) == (original, old_g9)
        assert settings.default_output_folder == str(tmp_path)
        save_settings(settings_path, settings)
        assert "g9_base_library" not in json.loads(settings_path.read_text())
        assert load_settings(settings_path) == settings


def test_setup_checks_known_assets_without_scanning_and_exposes_partial_ae(tmp_path, monkeypatch):
    core, extras = tmp_path / "Base", tmp_path / "Extras"
    for spec in BASE_ASSETS:
        _install(core, *spec.files)
    _install(core, ANATOMICAL_ASSETS[0].files[1])
    _install(extras, *ANATOMICAL_ASSETS[-1].files)

    def no_scan(*args, **kwargs):
        raise AssertionError("Setup should only probe known paths")

    for method in ("iterdir", "glob", "rglob"):
        monkeypatch.setattr(type(tmp_path), method, no_scan)
    report = check_setup((extras, core))
    assert f"Genesis 9 skin library: {core}" in report
    assert "Genesis 8 Female: Found" in report
    assert "Genesis 8.1 Male: Found" in report
    assert "Genesis 8 Female AE: Partial" in report
    assert "Genesis 8 Male AE: Not found" in report
    assert "Genesis 9 Male AE: Found" in report
    assert str(extras / ANATOMICAL_ASSETS[-1].files[0]) in report
    assert "Missing: data/Daz 3D/Genesis 8/Female Genitalia/Genesis8FemaleGenitalia.dsf" in report


def test_g9_resolution_does_not_mix_files_across_libraries(tmp_path):
    geometry, uv, first, second = (tmp_path / name for name in ("Geometry", "UV", "First", "Second"))
    _install(geometry, G9_GEOMETRY)
    _install(uv, G9_UV)
    assert find_g9_library((geometry, uv)) is None
    assert "must be in the same library" in check_setup((geometry, uv))
    _install(first, G9_GEOMETRY, G9_UV)
    _install(second, G9_GEOMETRY, G9_UV)
    assert find_g9_library((geometry, uv, first, second)) == first
    assert str(second / G9_GEOMETRY) in check_setup((geometry, uv, first, second))
