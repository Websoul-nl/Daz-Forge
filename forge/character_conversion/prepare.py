"""Prepare private, versioned G8/G8.1 skin transfers from installed stock assets."""
from __future__ import annotations

from dataclasses import dataclass
import gzip
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from urllib.parse import unquote
from uuid import uuid4

from forge.character_conversion.daz_environment import find_daz_studio, launch_external
from forge.library_setup import G9_GEOMETRY, anatomical_transfer_assets, find_g9_library


_HERE = Path(__file__).resolve().parent
SCENE = _HERE / "g8f_calibration.duf"
FEMALE_FIT_SCENE = _HERE / "female_ae_calibration.duf"
_FEMALE_FIT_SCRIPT = _HERE / "evaluate_female_ae_fit.dsa"
SIZES = (2048, 4096)
PARTS = ("Head", "Body", "Arms", "Legs")
ACCESSORY_PARTS = ("Eyes", "Mouth", "MouthCavity", "Lashes", "Tear", "Fingernails", "Toenails")
PROFILE = "g8-base-female-to-g9"
RECIPE = 1
ANATOMY_JOIN_RECIPE = 6
MALE_GRAFT_MAPPING = "welded-rim-fold-internal-v1"
FEMALE_ANATOMY_JOIN_RECIPE = 4
FEMALE_ON_MALE_RECIPE = 2
FEMALE_ON_MALE_PART = "FemaleAnatomyForMale"
MALE_ON_FEMALE_RECIPE = 1
MALE_ON_FEMALE_PART = "MaleAnatomyForFemale"


@dataclass(frozen=True)
class AtlasProfile:
    key: str
    gender: str
    generation: str = "G8"
    legacy_uv: bool = False

    @property
    def source_uv(self) -> str:
        prefix = "Base 8.1" if self.generation == "G8.1" and not self.legacy_uv else "Base"
        return f"{prefix} {self.gender}"

    @property
    def folder(self) -> str:
        gender = self.gender.lower()
        if self.generation == "G8":
            return f"g8-base-{gender}-to-g9"
        layout = "legacy" if self.legacy_uv else "native"
        return f"g8-1-{layout}-{gender}-to-g9"

    @property
    def label(self) -> str:
        name = f"Genesis {self.generation.removeprefix('G')} {self.gender}"
        if self.generation == "G8.1":
            return name + (" (G8 UVs)" if self.legacy_uv else " (native UVs)")
        return name

    @property
    def scene(self) -> Path:
        return _HERE / f"{self.key.removesuffix('-legacy')}_calibration.duf"

    @property
    def slots(self) -> dict[int, str]:
        if self.generation == "G8":
            names = ("Face", "Torso", "Arms", "Legs", "Face", "Arms", "Legs")
        else:
            names = ("Face", "Lips", "Ears", "EyeSocket", "Head", "Body",
                     "Arms", "Legs", "Fingernails", "Toenails")
        return dict(enumerate(names, 1))


ATLAS_PROFILES = {row.key: row for row in (
    AtlasProfile("g8f", "Female"),
    AtlasProfile("g8m", "Male"),
    AtlasProfile("g81f", "Female", "G8.1"),
    AtlasProfile("g81f-legacy", "Female", "G8.1", legacy_uv=True),
    AtlasProfile("g81m", "Male", "G8.1"),
    AtlasProfile("g81m-legacy", "Male", "G8.1", legacy_uv=True),
)}
DEFAULT_PROFILE = "g8f"


class PrepareCancelled(Exception):
    pass


@dataclass(frozen=True)
class PreparedAssets:
    source: Path
    source_uv: Path
    target: Path
    target_uv: Path
    clone: Path
    clone_value: float
    legacy_base: Path | None = None


def read_dson(path):
    with path.open("rb") as file:
        magic = file.read(2)
        file.seek(0)
        if magic == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=file) as stream:
                return json.load(stream)
        return json.load(file)


def female_fit_vertices(path, target):
    data = read_dson(Path(path))
    if data.get("error"):
        raise ValueError(str(data["error"]))
    faces = [row[2:] for row in target["polylist"]["values"]]
    rest = target["vertices"]["values"]
    vertices = data.get("vertices", [])
    if data.get("faces") != faces or len(vertices) != len(rest):
        raise ValueError("DAZ Studio returned a female fit with different Genesis 9 topology.")
    if not all(isinstance(row, list) and len(row) == 3 and
               all(type(value) in (int, float) and math.isfinite(value) for value in row) for row in vertices):
        raise ValueError("DAZ Studio returned invalid female fit coordinates.")
    if not any(math.dist(before, after) > .01 for before, after in zip(rest, vertices, strict=True)):
        raise ValueError("DAZ Studio returned the unfitted Genesis 9 base mesh.")
    return vertices


def scene_assets(libraries, profile: str = DEFAULT_PROFILE) -> PreparedAssets:
    spec = ATLAS_PROFILES[profile]
    scene = read_dson(spec.scene)["scene"]
    roots = tuple(Path(root).expanduser() for root in libraries)
    target_root = find_g9_library(roots)
    clone, = scene["modifiers"]
    if clone["parent"] != "#Forge_Target_G9":
        raise ValueError("The calibration scene must apply the clone to the G9 target.")

    def relative(url):
        relative = PurePosixPath(unquote(url.split("#", 1)[0]).lstrip("/"))
        if (not relative.parts or relative.parts[0] != "data" or ".." in relative.parts
                or any(":" in part or "\\" in part for part in relative.parts)):
            raise ValueError("The calibration scene contains an invalid stock asset reference.")
        return Path(*relative.parts)

    def figure(document, node, uv, candidates, name, *, geometry_only=False):
        nodes = {entry["id"]: entry for entry in document["nodes"]}
        uvs = {entry["id"]: entry for entry in document["uvs"]}
        geometry = relative(nodes[node]["geometries"][0]["url"])
        uv_set = relative(uvs[uv]["url"])
        for root in candidates:
            if root is not None and (root / geometry).is_file() and (geometry_only or (root / uv_set).is_file()):
                return root / geometry, root / uv_set
        missing = "base mesh was not found" if geometry_only else "base mesh and UV set were not found together"
        raise ValueError(f"{name}: {missing}. See Check Setup in Forge Settings.")

    def source_figure(source_spec, document, *, geometry_only=False):
        old_template = source_spec.key == DEFAULT_PROFILE
        return figure(document, "Forge_Source_G8F" if old_template else "Forge_Source",
                      "Forge_G8F_UV" if old_template else "Forge_Source_UV", roots, source_spec.label,
                      geometry_only=geometry_only)

    src, src_uv = source_figure(spec, scene, geometry_only=spec.legacy_uv)
    legacy_base = None
    if spec.legacy_uv:
        legacy = ATLAS_PROFILES["g8f" if spec.gender == "Female" else "g8m"]
        legacy_base, src_uv = source_figure(legacy, read_dson(legacy.scene)["scene"])
    dst, dst_uv = figure(scene, "Forge_Target_G9", "Forge_G9_UV", (target_root,), "Genesis 9")
    clone_path = relative(clone["url"])
    clone_file = next((root / clone_path for root in (target_root, *roots)
                       if root is not None and (root / clone_path).is_file()), None)
    if clone_file is None:
        raise ValueError(f"The installed Genesis 9 Starter Essentials are missing the Genesis 8 {spec.gender} clone.")
    value = float(clone["channel"]["current_value"])
    if value != 1.0:
        raise ValueError("The calibration scene must apply the stock Genesis 8 clone at 100%.")
    return PreparedAssets(src, src_uv, dst, dst_uv, clone_file, value, legacy_base)


def _blender_version(path: Path):
    version = tuple(int(part) for part in re.findall(r"\d+", path.parent.name))
    return version


def find_blender() -> Path:
    found = shutil.which("blender")
    if found:
        return Path(found)
    candidates = []
    for key in ("ProgramFiles", "ProgramW6432"):
        if base := os.environ.get(key):
            folder = Path(base) / "Blender Foundation"
            candidates.extend(path for path in folder.glob("Blender */blender.exe") if path.is_file())
    if candidates:
        return max(candidates, key=_blender_version)
    for path in (Path("/Applications/Blender.app/Contents/MacOS/Blender"),):
        if path.is_file():
            return path
    raise ValueError("Blender was not found. Prepare Forge needs Blender 4.3 or later installed.")


def resolution_cache(settings_file: Path, size: int) -> Path:
    return settings_file.parent / "prepared-uv" / str(size)


def _active_pointer(root: Path, profile: AtlasProfile) -> Path:
    return root / ("current" if profile.key == DEFAULT_PROFILE else f"current-{profile.key}")


def active_transfer(settings_file: Path, size: int, profile: str = DEFAULT_PROFILE) -> Path | None:
    root = resolution_cache(settings_file, size)
    spec = ATLAS_PROFILES[profile]
    try:
        key = _active_pointer(root, spec).read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            return None
        manifest = root / key / spec.folder / "manifest.json"
        data = json.loads(manifest.read_text(encoding="utf-8"))
        if ((data.get("forge_recipe"), data.get("resolution")) == (RECIPE, size)
                and (data.get("generation"), data.get("source_uv"), data.get("target_uv"))
                == (spec.generation, spec.source_uv, "Base Multi UDIM")
                and all((manifest.parent / f"{zone.lower()}_{kind}.npz").is_file()
                        for zone in PARTS for kind in ("uv", "tangent"))):
            return manifest
    except (OSError, ValueError, AttributeError):
        pass
    return None


def preferred_transfer(settings_file: Path, size: int, profile: str = DEFAULT_PROFILE) -> Path | None:
    return active_transfer(settings_file, size, profile) or next(
        (path for alternate in SIZES if alternate != size
         if (path := active_transfer(settings_file, alternate, profile)) is not None), None,
    )


def prepared_transfers(settings_file: Path, size: int) -> tuple[Path, ...]:
    return tuple(path for profile in ATLAS_PROFILES
                 if (path := preferred_transfer(settings_file, size, profile)) is not None)


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def add_accessory_parts(payload: Path, manifest: dict, library: Path) -> tuple[str, ...]:
    """Publish only verified accessory maps for this exact source and target UV."""
    spec = next((row for row in ATLAS_PROFILES.values()
                 if (row.generation, row.source_uv) == (manifest["generation"], manifest["source_uv"])), None)
    if spec is None:
        raise ValueError("Unsupported accessory transfer profile.")
    root = library.resolve()
    folder = (root / spec.folder).resolve()
    if not folder.is_relative_to(root):
        raise ValueError("Accessory transfer folder leaves the selected library.")
    source = folder / "manifest.json"
    if not source.is_file():
        return ()
    data = read_dson(source)
    if any(data.get(key) != manifest[key] for key in ("schema", "generation", "source_uv", "target_uv")):
        raise ValueError("Accessory transfer does not match the prepared figure and UVs.")
    parts = {zone: data["parts"][zone] for zone in ACCESSORY_PARTS
             if zone in data["parts"] and zone not in manifest["parts"]}
    hashes = {}
    for zone, part in parts.items():
        if not isinstance(part.get("slots"), dict):
            raise ValueError(f"{zone}: missing accessory donor slots.")
        for key in ("file", "normal_transform"):
            if key not in part and key == "normal_transform":
                continue
            name = part.get(key)
            if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_]+\.npz", name):
                raise ValueError(f"{zone}: invalid accessory map path.")
            transfer = (folder / name).resolve()
            if not transfer.is_relative_to(folder) or not transfer.is_file():
                raise ValueError(f"{zone}: missing accessory map {name}.")
            digest = _digest(transfer)
            if digest != data.get("sha256", {}).get(name) or (payload / name).exists():
                raise ValueError(f"{zone}: accessory map could not be verified: {name}.")
            hashes[name] = digest
    for name in hashes:
        shutil.copyfile(folder / name, payload / name)
    manifest["parts"].update(parts)
    manifest.setdefault("sha256", {}).update(hashes)
    if parts:
        manifest["accessory_source"] = "Verified local accessory transfers"
        manifest["scope"] = "Skin, optional matching Anatomical Elements, and verified local accessory transfers."
    return tuple(parts)


def _female_fit_scene(stock):
    document = read_dson(FEMALE_FIT_SCENE)
    nodes = document["scene"]["nodes"]
    [root] = nodes
    asset, figure = root["url"].split("#")
    # Instantiate only references to the installed rig, with no mesh, weights or morph data.
    for bone in stock["node_library"]:
        if bone.get("type") != "bone":
            continue
        name, parent = bone["id"], bone["parent"]
        nodes.append({"id": name, "url": f"{asset}#{name}",
                      "parent": f"#{root['id']}" if parent == f"#{figure}" else parent})
    return document


def _evaluate_female_fit(stage, assets, libraries, stop, progress, *, studio: Path | None = None):
    if stop.is_set():
        raise PrepareCancelled
    executable = studio or find_daz_studio()
    if not executable.is_file():
        raise ValueError("The connected DAZ Studio installation is missing. Check Setup to reconnect.")
    stock = read_dson(assets.target)
    [target] = stock["geometry_library"]
    scene = stage / "female_ae_fit.duf"
    scene.write_text(json.dumps(_female_fit_scene(stock)), encoding="utf-8")
    result = stage / "female_ae_fit.json"
    roots = dict.fromkeys(path.resolve().as_posix() for path in
                          (assets.target.parents[len(G9_GEOMETRY.parts) - 1], *map(Path, libraries)))
    instance = f"ForgeFemaleAE_{uuid4().hex}"
    command = [str(executable), "-instanceName", instance, "-noPrompt", "-headless", "-noDefaultScene",
               "-cleanOnExit", "1"]
    for arg in (scene.as_posix(), result.as_posix(), *roots):
        command.extend(("-scriptArg", arg))
    command.append(str(_FEMALE_FIT_SCRIPT))
    progress("Fitting female Anatomical Elements in a separate DAZ Studio session...")
    deadline = monotonic() + 180
    with launch_external(command, subprocess.DEVNULL) as process:
        while process.poll() is None:
            if stop.wait(.25):
                process.terminate()
                raise PrepareCancelled
            if monotonic() >= deadline:
                process.terminate()
                raise ValueError("DAZ Studio timed out preparing the female fit. No atlas was activated.")
        if not result.is_file():
            raise ValueError("DAZ Studio did not return a female fit. Check that Genesis 9 and its stock clones are installed.")
        female_fit_vertices(result, target)
        if process.returncode:
            raise ValueError("DAZ Studio exited with an error after evaluating the female fit. No atlas was activated.")
    return result


def prepare_transfer(libraries, settings_file: Path, size: int, stop: Event, progress=lambda _: None,
                     *, profile: str = DEFAULT_PROFILE, studio: Path | None = None) -> Path:
    if size not in SIZES:
        raise ValueError("Choose 2K or 4K.")
    if stop.is_set():
        raise PrepareCancelled
    if profile not in ATLAS_PROFILES:
        raise ValueError("Choose a supported base figure and UV layout.")
    spec = ATLAS_PROFILES[profile]
    libraries = tuple(libraries)
    assets = scene_assets(libraries, profile)
    anatomy = anatomical_transfer_assets(libraries, spec.gender)
    female_on_male = (anatomical_transfer_assets(libraries, spec.gender, female_on_male=True)
                      if (spec.gender, spec.generation) == ("Male", "G8.1") else {})
    male_on_female = (anatomical_transfer_assets(libraries, spec.gender, male_on_female=True)
                      if (spec.gender, spec.generation) == ("Female", "G8.1") else {})
    female = spec.gender == "Female"
    blender = find_blender()
    root = resolution_cache(settings_file, size)
    if any(root.resolve().is_relative_to(Path(library).expanduser().resolve()) for library in libraries):
        raise ValueError("The Forge cache must not be stored in a DAZ library.")
    root.mkdir(parents=True, exist_ok=True)
    key = uuid4().hex
    with TemporaryDirectory(prefix=".prepare-", dir=root) as temp:
        stage = Path(temp)
        payload = stage / spec.folder
        payload.mkdir()
        if female and (anatomy or male_on_female):
            options = {"studio": studio} if studio is not None else {}
            fit = _evaluate_female_fit(stage, assets, libraries, stop, progress, **options)
            if anatomy:
                anatomy["female_fit"] = fit
            if male_on_female:
                male_on_female["female_fit"] = fit
        if female_on_male:
            reference = anatomical_transfer_assets(libraries, "Female")
            try:
                if not reference:
                    raise ValueError("The stock Genesis 8 Female AE is needed as a fit reference.")
                fit = _evaluate_female_fit(stage, assets, libraries, stop, progress, studio=studio)
            except (OSError, ValueError) as exc:
                progress(f"Female graft for the male body not prepared: {exc}")
                female_on_male = {}
            else:
                female_on_male.update(female_fit=fit, reference_geometry=reference["source_geometry"],
                                      reference_uv=reference["source_uv"])
        arguments = {
            "assets": {name: str(value) if isinstance(value, Path) else value
                       for name, value in vars(assets).items()},
            "payload": str(payload), "size": size, "profile": profile,
            "anatomy": {key: str(path) for key, path in anatomy.items()},
            "female_on_male": {key: str(path) for key, path in female_on_male.items()},
            "male_on_female": {key: str(path) for key, path in male_on_female.items()},
        }
        inputs = stage / "inputs.json"
        inputs.write_text(json.dumps(arguments), encoding="utf-8")
        command = [str(blender), "--background", "--factory-startup", "--disable-autoexec",
                   "--python-exit-code", "1", "--python-expr", "import sys; sys.dont_write_bytecode = True",
                   "--python", str(_HERE / "bake_g8f_uv.py"), "--", str(inputs)]
        progress("Starting background bake...")
        log_path = stage / "bake.log"
        with log_path.open("wb") as output, log_path.open(encoding="utf-8", errors="replace") as log:
            with launch_external(command, output) as process:
                message = None
                while True:
                    if stop.wait(.25):
                        process.kill()
                        raise PrepareCancelled
                    # The child has its own file descriptor; resume at our previous read position.
                    for line in log:
                        if line.startswith("FORGE: "):
                            text = line.removeprefix("FORGE: ").strip()
                            if text != message:
                                progress(text)
                                message = text
                    if process.poll() is not None:
                        break
                if process.returncode:
                    log.seek(0)
                    raise ValueError("The Blender bake failed: " + "\n".join(log.read().splitlines()[-16:]))
        if stop.is_set():
            raise PrepareCancelled
        progress("Verifying and saving atlas...")
        report = json.loads((payload / "bake-report.json").read_text(encoding="utf-8"))
        if set(report) != set(PARTS):
            raise ValueError("The bake did not produce all four skin tiles. No atlas was activated.")
        failed = [f"{zone}: {row['coverage']:.2%} UV, {row['normal_coverage']:.2%} normals"
                  for zone, row in report.items()
                  if not .985 <= row["coverage"] <= 1 or not .98 <= row["normal_coverage"] <= 1]
        if failed:
            raise ValueError("The bake did not meet coverage requirements. No atlas was activated. " + "; ".join(failed))
        parts = {zone: {
            "file": f"{zone.lower()}_uv.npz", "normal_transform": f"{zone.lower()}_tangent.npz",
            "slots": spec.slots,
        } for zone in PARTS}
        anatomy_report = payload / "anatomy-report.json"
        anatomy_qa = json.loads(anatomy_report.read_text(encoding="utf-8")) if anatomy_report.is_file() else {}
        if female and anatomy and not ("surface_texels" in anatomy_qa and (payload / "anatomy_uv.npz").is_file()):
            reason = anatomy_qa.get("error", "No graft lookup was produced.")
            raise ValueError(f"The automatic female AE bake failed: {reason} No atlas was activated.")
        if "surface_texels" in anatomy_qa and (payload / "anatomy_uv.npz").is_file():
            parts["Anatomy"] = {"file": "anatomy_uv.npz",
                                "join_recipe": FEMALE_ANATOMY_JOIN_RECIPE if female else ANATOMY_JOIN_RECIPE,
                                "slots": ({1: "Genitalia", 2: "Torso" if spec.generation == "G8" else "Body"}
                                          if female else {1: "Genitalia"})}
            if not female and anatomy_qa.get("mapping") == MALE_GRAFT_MAPPING:
                parts["Anatomy"].update(mapping=MALE_GRAFT_MAPPING,
                                        rim_body="Torso" if spec.generation == "G8" else "Body")
        cross_report = payload / "female-on-male-report.json"
        cross_qa = json.loads(cross_report.read_text(encoding="utf-8")) if cross_report.is_file() else {}
        if "surface_texels" in cross_qa and (payload / "female_on_male_uv.npz").is_file():
            parts[FEMALE_ON_MALE_PART] = {"file": "female_on_male_uv.npz", "join_recipe": FEMALE_ON_MALE_RECIPE,
                                        "slots": {1: "Genitalia", 2: "Body"}}
        male_cross_report = payload / "male-on-female-report.json"
        male_cross_qa = json.loads(male_cross_report.read_text(encoding="utf-8")) if male_cross_report.is_file() else {}
        if male_cross_qa.get("mapping") == MALE_GRAFT_MAPPING and (payload / "male_on_female_uv.npz").is_file():
            parts[MALE_ON_FEMALE_PART] = {"file": "male_on_female_uv.npz", "join_recipe": MALE_ON_FEMALE_RECIPE,
                                        "slots": {1: "Genitalia"}, "mapping": MALE_GRAFT_MAPPING, "rim_body": "Body"}
        manifest = {
            "schema": "daz-forge-uv-transfer/1", "generation": spec.generation, "source_uv": spec.source_uv,
            "target_uv": "Base Multi UDIM", "forge_recipe": RECIPE, "resolution": size, "parts": parts,
            "sha256": {name: _digest(payload / name) for part in parts.values()
                       for name in (part["file"], part.get("normal_transform")) if name},
            "input_sha256": {name: _digest(path) for name, path in vars(assets).items() if isinstance(path, Path)},
            "scene_sha256": _digest(spec.scene),
            "scope": "Base skin and optional matching Anatomical Elements; eyes, lashes, mouth and nails are not calibrated.",
        }
        if anatomy_qa:
            manifest["anatomy"] = {**anatomy_qa, "input_sha256": {name: _digest(path) for name, path in anatomy.items()}}
        if cross_qa:
            manifest["female_on_male"] = {**cross_qa, "input_sha256": {
                name: _digest(path) for name, path in female_on_male.items()
            }}
        if male_cross_qa:
            manifest["male_on_female"] = {**male_cross_qa, "input_sha256": {
                name: _digest(path) for name, path in male_on_female.items()
            }}
        try:
            accessories = add_accessory_parts(payload, manifest, settings_file.parent / "accessory-transfers")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            manifest["accessory_warning"] = str(exc)
            progress(f"Accessory lookups not added: {exc}")
        else:
            if accessories:
                progress("Added verified accessory lookups: " + ", ".join(accessories))
        (payload / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if stop.is_set():
            raise PrepareCancelled
        version = root / key
        version.mkdir()
        payload.rename(version / spec.folder)
        pointer = stage / "current"
        pointer.write_text(key + "\n", encoding="ascii")
        pointer.replace(_active_pointer(root, spec))
        return version / spec.folder / "manifest.json"
