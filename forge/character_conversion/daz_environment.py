from __future__ import annotations

from configparser import ConfigParser, Error as ConfigError
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from forge.library_setup import ANATOMICAL_ASSETS, BASE_ASSETS, G9_CLONES


@dataclass(frozen=True)
class DazProfile:
    executable: str
    settings_source: str
    label: str
    custom: bool = False


@dataclass(frozen=True)
class DazConnection:
    profile: DazProfile
    libraries: tuple[str, ...]
    cloud_content: str = ""

    @classmethod
    def from_dict(cls, raw) -> DazConnection | None:
        if not isinstance(raw, dict) or not isinstance(raw.get("profile"), dict):
            return None
        profile = raw["profile"]
        fields = [profile.get(key) for key in ("executable", "settings_source", "label")]
        roots = raw.get("libraries")
        if not all(isinstance(value, str) and value.strip() for value in fields) or not isinstance(roots, list):
            return None
        cloud = raw.get("cloud_content")
        return cls(DazProfile(*fields, custom=profile.get("custom") is True), merge_libraries(roots),
                   cloud.strip() if isinstance(cloud, str) else "")


@dataclass(frozen=True)
class DazSetup:
    connection: DazConnection
    report: str


def merge_libraries(*lists) -> tuple[str, ...]:
    unique = {}
    for libraries in lists:
        for root in libraries:
            if isinstance(root, str) and root.strip():
                root = root.strip()
                unique.setdefault(os.path.normcase(os.path.normpath(os.path.expanduser(root))), root)
    return tuple(unique.values())


def _daz_executables():
    candidates = []
    if exe := os.environ.get("DAZ_STUDIO_EXE"):
        candidates.append(Path(exe).expanduser())
    if roaming := os.environ.get("APPDATA"):
        config = ConfigParser(interpolation=None)
        try:
            config.read(Path(roaming) / "DAZ 3D" / "dzInstall.ini", encoding="utf-8-sig")
        except (ConfigError, UnicodeError):
            pass
        if config.has_section("ApplicationPath"):
            installs = [Path(folder) for key, folder in sorted(config.items("ApplicationPath"), reverse=True)
                        if key.startswith("dzstudio") and folder]
            candidates.extend(folder / "DAZStudio.exe" for folder in installs)
            for parent in dict.fromkeys(folder.parent for folder in installs):
                candidates.extend(sorted(parent.glob("DAZStudio*/DAZStudio.exe")))
    if exe := shutil.which("DAZStudio"):
        candidates.append(Path(exe))
    if program_files := os.environ.get("ProgramFiles"):
        candidates.extend(sorted((Path(program_files) / "DAZ 3D").glob("DAZStudio*/DAZStudio.exe")))
    candidates.append(Path("/Applications/DAZ 3D/DAZStudio4 64-bit/DAZStudio.app/Contents/MacOS/DAZStudio"))
    return tuple(dict.fromkeys(path.resolve() for path in candidates if path.is_file()))


def find_daz_studio() -> Path:
    if paths := _daz_executables():
        return paths[0]
    raise ValueError("DAZ Studio was not found. Use Browse under DAZ Studio in Forge Settings to connect it.")


def custom_daz_profile(value: str) -> DazProfile:
    path = Path(value.strip().strip('"')).expanduser()
    names = {"dazstudio.exe"} if os.name == "nt" else {"dazstudio"}
    if not path.is_absolute() or path.name.casefold() not in names:
        raise ValueError("Choose the DAZ Studio executable using Browse.")
    if not path.is_file():
        raise ValueError("That DAZ Studio executable could not be found.")
    return DazProfile(str(path.resolve()), ".", "Custom DAZ Studio", custom=True)


def is_temporary_forge_profile(settings_source: str) -> bool:
    _, bracket, name = settings_source.partition("[")
    return bool(bracket and name.casefold().startswith(("forgesetup_", "forgefemaleae", "forgeheadwear_")))


def daz_profiles() -> tuple[DazProfile, ...]:
    roaming = os.environ.get("APPDATA")
    profiles = []
    for path in _daz_executables():
        tag = re.fullmatch(r"DAZStudio(\d+)(.*)", path.parent.name, flags=re.IGNORECASE)
        version, release = tag.groups() if tag else ("", "")
        label = f"DAZ Studio {version}{release}".strip()
        profiles.append(DazProfile(str(path), ".", label))
        if tag and roaming:
            folder = f"Studio{version}{release}"
            for entry in sorted((Path(roaming) / "DAZ 3D").glob(f"{folder} [[]*]")):
                name = entry.name.removeprefix(folder + " ")
                if (entry.is_dir() and re.fullmatch(r"\[[A-Za-z0-9_-]+\]", name)
                        and not is_temporary_forge_profile(name)):
                    profiles.append(DazProfile(str(path), release.replace(" ", "") + name, f"{label} {name}"))
    return tuple(profiles)


def launch_external(command, output):
    kwargs = {"stdout": output, "stderr": subprocess.STDOUT,
              "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    dll_directory = getattr(sys, "_MEIPASS", None)
    if os.name != "nt" or not dll_directory:
        return subprocess.Popen(command, **kwargs)

    import ctypes

    # Do not let the frozen app's DLL search path leak into a child application.
    set_dll_directory = ctypes.windll.kernel32.SetDllDirectoryW
    if not set_dll_directory(None):
        raise ctypes.WinError()
    try:
        return subprocess.Popen(command, **kwargs)
    finally:
        set_dll_directory(dll_directory)


def _setup_report(profile, libraries, resolved):
    lines = [f"DAZ Studio: {profile.label}", "", f"Mapped libraries ({len(libraries)})"]
    lines.extend(f"  {path}" for path in libraries)
    if not libraries:
        lines.append("  No DAZ Studio format libraries are mapped in this instance.")
    for heading, specs in (("Starter Essentials", BASE_ASSETS), ("Genesis 9 clones", G9_CLONES),
                           ("Anatomical Elements (optional)", ANATOMICAL_ASSETS)):
        lines.extend(("", heading))
        for spec in specs:
            paths = [resolved[path] for path in spec.files]
            found = sum(bool(path) for path in paths)
            status = "Found" if found == len(paths) else "Partial" if found else "Not found"
            lines.append(f"{spec.label}: {status}")
            for file, path in zip(spec.files, paths, strict=True):
                lines.append(f"  {path}" if path else f"  Missing: {file.as_posix()}")
    return "\n".join(lines)


def probe_daz_environment(profile: DazProfile) -> DazSetup:
    executable = Path(profile.executable)
    if not executable.is_file():
        raise ValueError("This DAZ Studio installation could not be found.")
    files = tuple(dict.fromkeys(path for spec in (*BASE_ASSETS, *G9_CLONES, *ANATOMICAL_ASSETS) for path in spec.files))
    script = Path(__file__).with_name("probe_daz_environment.dsa")
    with TemporaryDirectory(prefix="forge-daz-setup-") as temp:
        output = Path(temp) / "setup.json"
        command = [str(executable), "-instanceName", f"ForgeSetup_{uuid4().hex}",
                   "-copyAppSettings", profile.settings_source, "-cleanOnExit", "1",
                   "-noDefaultScene", "-noPrompt", "-headless", "-scriptArg", output.as_posix()]
        for path in files:
            command.extend(("-scriptArg", path.as_posix()))
        command.append(str(script))
        with launch_external(command, subprocess.DEVNULL) as process:
            try:
                result = process.wait(timeout=90)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                raise ValueError("DAZ Studio did not finish checking the saved instance.") from exc
        if not output.is_file():
            raise ValueError("DAZ Studio did not return its settings. Open this instance once in DAZ and try again.")
        data = json.loads(output.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("DAZ Studio returned an invalid setup report.")
    paths = data.get("assets")
    roots = data.get("libraries")
    if (not isinstance(roots, list) or not all(isinstance(root, str) for root in roots)
            or not isinstance(paths, list) or len(paths) != len(files)
            or not all(path is None or isinstance(path, str) for path in paths)):
        raise ValueError("DAZ Studio returned an invalid setup report.")
    libraries = merge_libraries(roots)
    cloud = data.get("cloudContent")
    connection = DazConnection(profile, libraries, cloud.strip() if isinstance(cloud, str) else "")
    report = _setup_report(profile, libraries, dict(zip(files, paths, strict=True)))
    if result:
        report += "\n\nDAZ Studio returned its mappings but reported an error while closing the background session."
    return DazSetup(connection, report)
