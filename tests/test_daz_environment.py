import json
from pathlib import Path

import pytest

from forge.character_conversion import daz_environment as daz
from forge.library_setup import G9_GEOMETRY
from forge.settings import AppSettings


def test_custom_executable_requires_absolute_daz_path(tmp_path):
    wrong_application = tmp_path / "Other.exe"
    wrong_application.touch()
    for invalid in ("DAZStudio.exe", str(wrong_application)):
        with pytest.raises(ValueError, match="using Browse"):
            daz.custom_daz_profile(invalid)


def test_install_discovery_finds_primary_and_named_instances_in_dim_install(tmp_path, monkeypatch):
    home = tmp_path / "DAZ 3D"
    app = tmp_path / "Apps/DAZStudio6 Public Build"
    app.mkdir(parents=True)
    (app / "DAZStudio.exe").touch()
    for name in (
        "Studio6 Public Build [Test]", "Studio6 Public Build [ForgeSetup_1234]",
        "Studio6 Public Build [ForgeFemaleAE]", "Studio6 Public Build [ForgeFemaleAE_1234]",
        "Studio6 Public Build [ForgeHeadWear_1234]", "Studio6 Public Build [forgeheadwear_5678]", "Studio6",
    ):
        (home / name).mkdir(parents=True)
    (home / "dzInstall.ini").write_text(f"[ApplicationPath]\ndzStudio6InstallDir-64={app.as_posix()}\n")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.delenv("DAZ_STUDIO_EXE", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.setattr(daz.shutil, "which", lambda _: None)
    root, named = daz.daz_profiles()
    assert (root.settings_source, named.settings_source) == (".", "PublicBuild[Test]")
    assert named.executable == root.executable == str(app / "DAZStudio.exe")


def test_probe_uses_selected_profile_and_reports_only_assets_daz_resolves(tmp_path, monkeypatch):
    exe = tmp_path / "DAZStudio.exe"
    exe.touch()
    profile = daz.DazProfile(str(exe), "PublicBuild[Test]", "DAZ Studio [Test]")
    first, second = tmp_path / "First", tmp_path / "Second"

    class Process:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def wait(self, *, timeout):
            return 3221225477

    def launch(command, output):
        assert command[0] == str(exe)
        assert command[command.index("-copyAppSettings") + 1] == profile.settings_source
        assert "-headless" in command and "-noDefaultScene" in command
        output, *asset_args = [value for option, value in zip(command, command[1:]) if option == "-scriptArg"]
        Path(output).write_text(json.dumps({
            "libraries": [str(first), str(second), str(first)],
            "assets": [str(first / G9_GEOMETRY) if path == G9_GEOMETRY.as_posix() else "" for path in asset_args],
        }))
        return Process()

    monkeypatch.setattr(daz, "launch_external", launch)
    setup = daz.probe_daz_environment(profile)
    assert setup.connection.libraries == (str(first), str(second))
    assert "Genesis 9: Partial" in setup.report
    assert "Genesis 8 Female clone: Not found" in setup.report
    assert "error while closing" in setup.report
    settings = AppSettings(daz_connection=setup.connection, content_libraries=(str(second), "Additional"))
    assert AppSettings.from_dict(settings.to_dict()) == settings
    assert settings.effective_libraries == (str(first), str(second), "Additional")
