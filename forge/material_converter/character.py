"""Forge's deterministic G8/G8.1 material conversion entry points."""

from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from typing import TYPE_CHECKING
from urllib.parse import unquote

import numpy as np
from PySide6.QtGui import QImageReader

from forge.cancellation import no_cancel
from forge.character_conversion.wearable_transfer import discover_head_wearables, wearable_target
from forge.character_conversion.prepare import (
    ANATOMY_JOIN_RECIPE, FEMALE_ANATOMY_JOIN_RECIPE, FEMALE_ON_MALE_PART, FEMALE_ON_MALE_RECIPE,
    MALE_GRAFT_MAPPING, MALE_ON_FEMALE_PART, MALE_ON_FEMALE_RECIPE,
)
from forge.library_setup import (
    ANATOMICAL_ASSETS, G81_FEMALE_AE_FOR_MALE, G81_MALE_AE_FOR_FEMALE, G9_GEOMETRY, G9_PBR_SHADER, G9_UV,
)

from .atlas import (
    TransferGrid, opaque_color_coverage, project, read_pixels, read_transfer, sample, texel_centers,
    write_color_jpeg, write_pixels,
)
from .eye_lookup import pad_eye_roles
from .female_folds import blend_female_folds, prepare_female_folds
from .g81_skin import _uv, resolve_g81_skin_layout
from .g9_presets import G9_FEMALE_ANATOMY, G9_FIGURE, G9_MALE_ANATOMY, bind_g9_material_hierarchy, with_g9_male_anatomy_shape
from .graft_joins import (
    INTERNAL_CHANNELS, blend_fitted_join, match_internal_edge, match_internal_join, prepare_fitted_join,
    prepare_internal_join,
)
from .iray_optics import bake_diffuse_split, diffuse_plan, supports_baked_diffuse
from .iray_translation import Transfer, audit_iray_skin_channels, translated_iray_skin_values
from .layered_color import LIE_COLOR_SLOTS, LIE_PRESET_TYPE, as_native_lie_preset, rebase_color_stack
from .naming import g9_character_name, g9_texture_filename
from .normals import apply_transform
from .package import _references, _relative_path, _walk_error, build_material_package
from .pbr_presets import PBRSKIN_SHADER_URL, SurfaceMaterial, _update_channel, build_g9_material_preset, extract_surfaces, read_dson
from .preset_icons import original_preset_icons, write_preset_icons
from .skin_detail import NATIVE_DETAIL_CHANNELS, NATIVE_DETAIL_DEPENDENCIES, build_g9_skin_preset, native_graft_detail
from .skin_joins import compatible_skin_lighting, match_skin_lighting, reconcile_head_weight, reconcile_roughness
from .skin_readiness import LIP_ROUGHNESS, SKIN_ZONES, check_skin_readiness
from .source_iray import IRAY_UBER, build_g9_iray_uber_preset, rebind_iray_uber
from .source_pbr import Preservation, has_texture, pbr_preservation_map, rebind_pbr_skin
from .stock_accessories import StockAccessories
from .toe_maps import (
    TOE_SURFACES, repair_skin_gaps, repair_toe_coverage, stock_skin_footprint, stock_toe_footprint,
    toe_projection,
)
from .uv_lookup import decode_uv_lookup
from .uv_seams import paired_edges

if TYPE_CHECKING:
    from .product import CharacterProduct


UBER = "Iray Uber"
PBR = "PBRSkin"
UV_NAMES = ("Base Female", "Base Male", "Base 8.1 Female", "Base 8.1 Male")
TILES = {"Head": 1001, "Body": 1002, "Arms": 1004, "Legs": 1003, "Fingernails": 1005, "Toenails": 1005}
SOURCE_SKIN_SURFACES = TILES.keys() | {"Face", "Lips", "Ears", "EyeSocket", "Torso"}
ATTACHMENTS = {
    "Eyes": (1006, "Genesis9Eyes", {"Eye Left": "Irises", "Eye Right": "Irises"}, ("diffuse",)),
    "Mouth": (1007, "Genesis9Mouth", {"Mouth": "Mouth", "Teeth": "Teeth"}, ("diffuse", "Translucency Color")),
    "MouthCavity": (1001, G9_FIGURE, {"Mouth Cavity": "Mouth"}, ("diffuse", "Translucency Color")),
    "Lashes": (1008, "Genesis9Eyelashes", {"Eyelashes Upper": "Eyelashes", "Eyelashes Lower": "Eyelashes"},
               ("diffuse", "Cutout Opacity")),
    "Tear": (1009, "Genesis9Tear", {"Tear": "Tear"}, ("Cutout Opacity",)),
}
VARIANT_SURFACES = {
    "Eyes": {"Irises", "Pupils", "Sclera", "Cornea", "EyeMoisture", "EyeSocket"},
    "Mouth": {"Mouth", "Teeth"},
    "Lashes": {"Eyelashes"},
    "Tear": {"Tear"},
}
SKIN_DETAILS = ("Eyes", "Mouth", "MouthCavity")
EYE_REGIONS = {"Pupils", "Irises", "Sclera"}
ATTACHMENT_PREVIEWS = {
    "Eyes": ("Eyes", "EYES"),
    "Mouth": ("Mouth", "MOUTH"),
    "MouthCavity": ("Mouth Cavity", "CAVITY"),
    "Lashes": ("Eyelashes", "LASH"),
    "Tear": ("Tear", "TEAR"),
}
ANATOMY_MAPS = {"diffuse", "Translucency Color", "Bump Strength", "Dual Lobe Specular Reflectivity",
                "Glossy Layered Weight", "Glossy Roughness", "Specular Lobe 1 Roughness",
                "Specular Lobe 2 Roughness", "Specular Lobe 2 Roughness Mult", "Dual Lobe Specular Weight",
                "Ambient Occlusion Weight"}
ANATOMY_LIGHTING_MAPS = ANATOMY_MAPS - {"diffuse", "Translucency Color", "Bump Strength"}
SPECULAR_WEIGHT = "Dual Lobe Specular Weight"
OVERLAY_COLOR = "Diffuse Overlay Color"
OVERLAY_WEIGHT = "Diffuse Overlay Weight"
OVERLAY_CHANNELS = {OVERLAY_COLOR, OVERLAY_WEIGHT}
IRAY_VARIANT_CHANNELS = OVERLAY_CHANNELS | {"diffuse", "Normal Map", "Translucency Weight"}
SSS_VARIANT_CHANNELS = {"Translucency Weight", "Sub Surface Enable", "Transmission Enable",
                        "Transmitted Measurement Distance", "SSS Direction"}
MAKEUP_SWITCHES = {"Makeup Enable", "Makeup Metallicity Enable"}
MAKEUP_CHANNELS = MAKEUP_SWITCHES | {"Makeup Weight", "Makeup Base Color", "Makeup Roughness Mult"}
PBR_VARIANT_CHANNELS = SSS_VARIANT_CHANNELS | MAKEUP_CHANNELS | {
    "diffuse", "Translucency Color", "Normal Map", "Bump Strength", "Ambient Occlusion Weight",
    "Dual Lobe Specular Weight", "Dual Lobe Specular Reflectivity", "Dual Lobe Specular Ratio",
    "Specular Lobe 1 Roughness", "Specular Lobe 2 Roughness Mult",
}
FITTED_ATTACHMENT_SURFACES = {"beard": "Beard", "eyebrows": "Eyebrows", "eyebrow": "Eyebrows"}
_CROSS_GRAFTS = {
    FEMALE_ON_MALE_PART: ("male", "female", G81_FEMALE_AE_FOR_MALE),
    MALE_ON_FEMALE_PART: ("female", "male", G81_MALE_AE_FOR_FEMALE),
}
_EXPORT_ERRORS = (ValueError, KeyError, OSError)
SHADER_FILE = G9_PBR_SHADER.as_posix()
BUNDLED_TRANSFERS = Path(__file__).with_name("uv_transfers")
MAX_OUTPUT_SIZE = 4096
IMAGE_DEFAULTS = dict(scale=1, offset=0, invert=False, horizontal_tiles=1, vertical_tiles=1,
                      horizontal_tiling_offset=0, vertical_tiling_offset=0, grayscale_mode="average")
LAYER_DEFAULTS = dict(invert=False, rotation=0, xmirror=False, ymirror=False, xscale=1, yscale=1, xoffset=0, yoffset=0)
SURFACE_UV_DEFAULTS = {"Horizontal Tiles": 1, "Vertical Tiles": 1, "Horizontal Offset": 0, "Vertical Offset": 0}


@dataclass(frozen=True)
class SkinSource:
    generation: str
    uv: str
    shader: str
    owner: str | None
    hierarchical: bool

    @property
    def routes(self) -> tuple[str, ...]:
        return (PBR,) if self.shader == PBR else (UBER, PBR)


@dataclass(frozen=True)
class BatchSkinTextures:
    """Encoded maps already published to this batch's private content tree."""

    content: Path
    maps: dict[tuple, tuple[str, tuple[int, int]]] = field(default_factory=dict)


@dataclass(frozen=True)
class ConversionResult:
    folder: Path
    archive: Path | None
    report: Path
    presets: tuple[str, ...]
    review_count: int
    skin_maps: dict[tuple, tuple[str, tuple[int, int]]] = field(default_factory=dict, repr=False, compare=False)


def _shader(surface):
    if unquote(surface.shader_url or "").casefold() == unquote(PBRSKIN_SHADER_URL).casefold():
        return PBR
    return UBER if surface.shader_type == IRAY_UBER else None


def _is_pbr_normal_reset(surfaces):
    return (any(name in SOURCE_SKIN_SURFACES and _shader(surface) == PBR
                and "Detail Normal Map" in surface.channels for name, surface in surfaces.items())
            and all(surface.channels.keys() <= NATIVE_DETAIL_CHANNELS for surface in surfaces.values()))


def _same_detail_edit(original, update, key):
    reference = original.channels.get(key, {})
    edit = update.channels[key]
    for prop in ("value", "default_image_gamma", "image_modification"):
        if prop in edit and edit[prop] != reference.get(prop):
            return False
    if "image_file" in edit:
        return not reference.get("image") and edit["image_file"] == reference.get("image_file")
    if image := edit.get("image"):
        ref = reference.get("image")
        if not ref:
            return False
        authored = update.images[unquote(image.removeprefix("#"))]
        base = original.images[unquote(ref.removeprefix("#"))]
        return {k: v for k, v in authored.items() if k != "id"} == {k: v for k, v in base.items() if k != "id"}
    return True


def _head_wearable_role(owner, surfaces):
    normalized = {name.casefold() for name in surfaces}
    if "eyebrow" in owner.casefold() and normalized == {"color01", "color02"}:
        return "Eyebrows"
    if len(normalized) == 1:
        surface = next(iter(normalized))
        if surface in owner.casefold():
            return FITTED_ATTACHMENT_SURFACES.get(surface)
    return None


def head_wearable_owners(path, document):
    """Identify the fitted beard or brow nodes eligible for the head-wearable workflow."""
    relative = Path(path)
    if ("materials" in {part.casefold() for part in relative.parts[:-1]}
            or not any(word in relative.stem.casefold() for word in ("beard", "brow"))):
        return {}
    owners = {}
    try:
        if document["asset_info"]["type"] != "wearable":
            return owners
        scene = document["scene"]
        for node in scene.get("nodes", ()):
            name = node.get("name")
            if (not name or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_. -]*", name)
                    or node.get("parent") != "name://@selection:"
                    or node.get("conform_target") != "name://@selection:"):
                continue
            geometries = {unquote(g["id"]) for g in node.get("geometries", ())}
            surfaces = {group.casefold() for mat in scene.get("materials", ())
                        if unquote(mat.get("geometry", "")).removeprefix("#") in geometries
                        for group in mat.get("groups", ())}
            if _head_wearable_role(name, surfaces):
                owners[name] = surfaces
    except (AttributeError, KeyError, TypeError, ValueError):
        return {}
    return owners


def inspect_skin(document: dict, confirmed_uv: str | None = None) -> SkinSource:
    scene = document.get("scene", {})
    roots = [(unquote(n["id"]), n) for n in scene.get("nodes", ())
             if re.fullmatch(r"Genesis8(?:_1)?(?:Male|Female)(?:-\d+)?", unquote(n.get("id", "")))]
    if len(roots) > 1:
        raise ValueError("Choose a preset with one source figure")
    owner, root = roots[0] if roots else (None, {})
    if not owner and scene.get("nodes"):
        raise ValueError("No compatible Genesis 8 or 8.1 figure was found")
    surfaces = extract_surfaces(document, owner=owner)
    if _is_pbr_normal_reset(surfaces):
        raise ValueError("This normal-map reset is a material variant, not a full skin preset")
    if owner and "_1" in owner:
        layout = resolve_g81_skin_layout(document)
        generation, uv = "G8.1", layout.uv_name
    else:
        has_split = {"Head", "Body"} <= surfaces.keys() and "Torso" not in surfaces
        generation = "G8.1" if has_split else "G8"
        geometry = {"#" + unquote(g["id"]) for g in root.get("geometries", ())}
        main = {"Face", "Arms", "Legs"} | ({"Head", "Body"} if has_split else {"Torso"})
        group_paths = [row.get("uv_set") for row in scene.get("materials", ())
                       if main.intersection(row.get("groups", ()))
                       and (not owner or unquote(row.get("geometry", "")) in geometry)]
        if any(group_paths) and not all(group_paths):
            raise ValueError("The skin has a mix of declared and undeclared UVs")
        paths = {unquote(path) for path in group_paths if path}
        if len({p.casefold() for p in paths}) > 1:
            raise ValueError("The skin uses mixed UVs; one transfer cannot represent them")
        authored = next(iter(paths), "")
        uv = next((name for name in UV_NAMES if authored.partition("#")[2].casefold() == name.casefold()), "")
        if authored and (not uv or not authored.casefold().startswith("/data/daz 3d/genesis 8/")):
            raise ValueError("This UV set does not have a verified Base transfer")
        if not uv:
            if confirmed_uv not in UV_NAMES:
                raise ValueError("The preset does not state its UVs. Select the known source UV.")
            uv = confirmed_uv
        if generation == "G8" and uv.startswith("Base 8.1"):
            raise ValueError("A Torso-based skin requires legacy Base Male or Base Female UVs")
    if confirmed_uv and confirmed_uv != uv:
        raise ValueError(f"The selected UV does not match the authored {uv} UV")
    if owner and not owner.split("-")[0].endswith(uv.rsplit(" ", 1)[1]):
        raise ValueError("The source UV does not match the figure")
    if document.get("asset_info", {}).get("type") == "preset_hierarchical_material" and not owner:
        raise ValueError("The hierarchical material does not identify a supported figure")
    required = {"Face", "Arms", "Legs"} | ({"Head", "Body"} if generation == "G8.1" else {"Torso"})
    if not required <= surfaces.keys():
        raise ValueError("Choose a complete Genesis 8 or 8.1 skin preset")
    shaders = {_shader(surfaces[z]) for z in required}
    if len(shaders) != 1 or None in shaders:
        raise ValueError("The main skin mixes shaders or uses an unsupported shader")
    return SkinSource(generation, uv, shaders.pop(), owner,
                      document.get("asset_info", {}).get("type") == "preset_hierarchical_material")


def _inside(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"Path leaves the selected folder: {relative}")
    return path


def _variant_target(reference):
    """Recognize a stock figure or attachment, not a similarly named surface."""
    ref = unquote(reference or "").rstrip(":").casefold()
    if ref in {"", "name://@selection", "name://@selection#geometries", "name://@selection#geometries/geometry"}:
        return None
    if "/" in ref and not ref.startswith(("/data/daz 3d/genesis 8/", "/data/daz 3d/genesis 9/",
                                          "name://@selection/", "name://@selection#geometries/")):
        raise ValueError(f"Unsupported variant target: {reference}")
    base, separator, fragment = ref.partition("#")
    name = (base if separator and fragment == "geometry" and base.endswith(".dsf")
            else ref.rsplit("#", 1)[-1]).rsplit("/", 1)[-1].removesuffix(".dsf")
    name = re.sub(r"-\d+$", "", name).replace(" ", "").replace("_", "").replace(".", "")
    if name.startswith("genesis9"):
        raise ValueError("Variant already targets Genesis 9; no source UV projection")
    if name in {"g8mgenitalia", "genesis8malegenitalia"}:
        return "G8", "male", "Anatomy"
    if name == "genesis8femalegenitalia":
        return "G8", "female", "Anatomy"
    if match := re.fullmatch(r"(female|male)81tear", name):
        return "G8.1", match[1], "Tear"
    match = re.fullmatch(r"genesis(81|8)(female|male)(eyelashes|tear)?(?:geom)?", name)
    if not match:
        raise ValueError(f"Unsupported variant target: {reference}")
    generation, gender, attachment = match.groups()
    return ("G8.1" if generation == "81" else "G8", gender,
            {None: "Figure", "eyelashes": "Lashes", "tear": "Tear"}[attachment])


def _material_animations(scene):
    for row in scene.get("animations", ()):
        url = unquote(row.get("url", ""))
        target, marker, address = url.partition("#materials/")
        if marker:
            yield target, address
        elif url.startswith("#"):
            material, separator, prop = url[1:].partition("?")
            if separator:
                yield "", f"{material.removesuffix(':')}:?{prop}"


def _variant_label(path, labels, roots):
    path = path.resolve()
    label = labels.get(path)
    if label:
        return _relative_path(label)
    for root in roots:
        if path.is_relative_to(root):
            return path.relative_to(root).as_posix()
    root = _source_library(path)
    return path.relative_to(root).as_posix() if root else path.name


def _renderer_variant(label):
    renderer = ""
    relative = []
    for part in label.split("/"):
        if part.casefold() in {"iray", "3delight"}:
            renderer = part.casefold()
        else:
            relative.append(part.casefold())
    return renderer, "/".join(relative)


TRANSFER_MANIFEST = "manifest.json"
_TRANSFER_SCHEMA = "daz-forge-uv-transfer/1"
_TARGET_UV = "Base Multi UDIM"
_REQUIRED_TRANSFER_PARTS = {"Head", "Body", "Arms", "Legs"}


def transfer_bundle_name(generation: str, uv: str) -> str:
    """Keep the figure generation and its authored UV layout independent."""
    gender = uv.rsplit(" ", 1)[-1].lower()
    if generation == "G8.1":
        layout = "native" if uv.startswith("Base 8.1 ") else "legacy"
        return f"g8-1-{layout}-{gender}-to-g9"
    return f"g8-base-{gender}-to-g9"


def find_transfer_manifest(path: Path, source: SkinSource) -> Path | None:
    if path.is_file():
        return path.resolve()
    name = transfer_bundle_name(source.generation, source.uv)
    first = None
    for relative in (
        f"{name}/{TRANSFER_MANIFEST}", TRANSFER_MANIFEST,
        f"{source.generation} {source.uv}.json",
    ):
        candidate = path / relative
        if candidate.is_file():
            candidate = _inside(path, relative)
            if first is None:
                first = candidate
            if _has_transfer_payload(candidate, source):
                return candidate
    return first


def _read_transfer_manifest(manifest: Path, source: SkinSource | None = None) -> dict:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or (data.get("schema"), data.get("target_uv")) != (_TRANSFER_SCHEMA, _TARGET_UV):
        raise ValueError("Invalid Genesis 9 UV transfer manifest")
    if source and (data.get("generation"), data.get("source_uv")) != (source.generation, source.uv):
        raise ValueError("The UV transfer bundle does not match this source and Genesis 9")
    parts = data.get("parts")
    if not isinstance(parts, dict) or not _REQUIRED_TRANSFER_PARTS <= parts.keys():
        raise ValueError("The transfer bundle needs Head, Body, Arms and Legs")
    for zone, part in parts.items():
        if (not isinstance(part, dict) or not isinstance(part.get("slots"), dict)
                or not isinstance(part.get("file"), str) or not part["file"]
                or ("normal_transform" in part
                    and (not isinstance(part["normal_transform"], str) or not part["normal_transform"]))):
            raise ValueError(f"{zone}: invalid UV transfer part")
    return parts


def _has_transfer_payload(manifest: Path, source: SkinSource | None = None) -> bool:
    try:
        parts = _read_transfer_manifest(manifest, source)
        files = {part[key] for zone, part in parts.items() if zone != "Anatomy" and zone not in _CROSS_GRAFTS
                 for key in ("file", "normal_transform") if key in part}
        return all(_inside(manifest.parent, relative).is_file() for relative in files)
    except (OSError, ValueError):
        return False


def has_bundled_transfers(path: Path, source: SkinSource | None = None) -> bool:
    if source:
        try:
            manifest = find_transfer_manifest(path, source)
        except (OSError, ValueError):
            return False
        return manifest is not None and _has_transfer_payload(manifest, source)
    root = path.resolve()
    manifests = (path / TRANSFER_MANIFEST, *path.glob(f"*/{TRANSFER_MANIFEST}"), *path.glob("G8*.json"))
    for manifest in manifests:
        resolved = manifest.resolve()
        if resolved.is_relative_to(root) and _has_transfer_payload(resolved):
            return True
    return False


PreparedTransfer = Path | tuple[Path, ...] | None


def compatible_prepared_transfer(paths: PreparedTransfer, source: SkinSource) -> Path | None:
    if paths is None:
        return None
    candidates = (paths,) if isinstance(paths, Path) else paths
    return next((path for path in candidates if has_bundled_transfers(path, source)), None)


class TransferBundle:
    def __init__(self, path: Path, source: SkinSource):
        manifest = find_transfer_manifest(path, source)
        if manifest is None:
            raise ValueError(f"No transfer bundle for {source.generation} / {source.uv} in {path}")
        self.manifest = manifest
        self.root, self.parts = manifest.parent, _read_transfer_manifest(manifest, source)
        self._female_anatomy = source.uv.endswith(" Female")
        self._supplemented = {}

    def use_attachment_bundle(self, bundle):
        missing = ATTACHMENTS.keys() - self.parts.keys()
        supplement = {part: bundle.parts[part] for part in missing & bundle.parts.keys()}
        if supplement:
            self._supplemented.update({part: bundle for part in supplement})
            self.parts.update(supplement)

    def load(self, zone):
        if zone in self._supplemented:
            return self._supplemented[zone].load(zone)
        part = self.parts[zone]
        labels = part.get("labels", "source_id")
        if labels not in {"source_id", "roles"} or (labels == "roles" and zone != "Eyes"):
            raise ValueError(f"{zone}: unsupported donor label field")
        uv, ids = read_transfer(_inside(self.root, part["file"]), labels=labels)
        if labels == "roles":
            ids = pad_eye_roles(ids)
        present = set(np.unique(ids)) - {0}
        slots = {int(i): z for i, z in part["slots"].items()}
        if not present or present - slots.keys():
            raise ValueError(f"{zone}: missing UV donor regions")
        return uv, ids, {i: slots[i] for i in sorted(present)}

    def fitted_anatomy_coverage(self, zone, shape):
        part = self.parts[zone]
        with np.load(_inside(self.root, part["file"]), allow_pickle=False) as data:
            coverage = data["coverage"]
        if coverage.shape != shape or coverage.dtype != np.bool_:
            raise ValueError("Invalid fitted graft coverage mask")
        return coverage

    def fitted_anatomy_weld(self, zone, shape):
        part = self.parts[zone]
        with np.load(_inside(self.root, part["file"]), allow_pickle=False) as data:
            uv, ids, mix = (data[key] for key in ("weld_uv", "weld_ids", "weld_mix"))
        if (uv.shape != (*shape, 2) or uv.dtype != np.uint16 or ids.shape != shape
                or ids.dtype != np.uint8 or ids.max() > 2 or mix.shape != shape or mix.dtype != np.uint16
                or not np.array_equal(ids > 0, mix > 0)):
            raise ValueError("Invalid fitted graft weld mask")
        return TransferGrid(decode_uv_lookup(uv), ids), mix

    def anatomy_join(self, shape, zone="Anatomy"):
        part = self.parts[zone]
        female = self._female_anatomy and zone == "Anatomy"
        expected = (MALE_ON_FEMALE_RECIPE if zone == MALE_ON_FEMALE_PART else
                    FEMALE_ANATOMY_JOIN_RECIPE if female else ANATOMY_JOIN_RECIPE)
        if part.get("join_recipe") != expected:
            raise ValueError("This graft lookup is out of date. Run Prepare Forge again to rebuild the graft seam.")
        if female:
            return None
        with np.load(_inside(self.root, part["file"]), allow_pickle=False) as data:
            uv, mix = data["body_uv"], data["body_mix"]
            if uv.dtype != np.uint16 or mix.dtype != np.uint16 or uv.shape != (*shape, 2) or mix.shape != shape:
                raise ValueError("Invalid Anatomical Elements border lookup")
        return decode_uv_lookup(uv), mix

    def anatomy_refinements(self, shape, zone="Anatomy"):
        part = self.parts[zone]
        with np.load(_inside(self.root, part["file"]), allow_pickle=False) as data:
            layers = []
            for layer in ("rim", "fold"):
                uv, ids, mix = (data[f"{layer}_{key}"] for key in ("uv", "ids", "mix"))
                if (uv.shape != (*shape, 2) or uv.dtype != np.uint16 or ids.shape != shape
                        or ids.dtype != np.uint8 or ids.max() > (2 if layer == "rim" else 1)
                        or mix.shape != shape or mix.dtype != np.uint16 or np.any((ids == 0) != (mix == 0))):
                    raise ValueError(f"Invalid stock graft {layer} lookup")
                layers.append((TransferGrid(decode_uv_lookup(uv), ids), mix))
            pairs, mask = data["internal_pairs"], data["internal_mask"]
        if (pairs.shape[1:] != (2, 3, 2) or not 16 <= len(pairs) <= 22
                or not np.isfinite(pairs).all() or np.min(pairs) < 0 or np.max(pairs) > 1
                or mask.shape != shape or mask.dtype != np.uint8 or mask.max() != 2):
            raise ValueError("Invalid stock graft UV split lookup")
        return layers, pairs, mask

    def transform_normals(self, zone, pixels, ids, *, native_shape=None):
        relative = self.parts[zone].get("normal_transform")
        if not relative:
            raise ValueError("This UV bundle has no verified tangent calibration for the source normal")
        with np.load(_inside(self.root, relative), allow_pickle=False) as data:
            cs, sign, valid = data["cos_sin"], data["handedness"], data["valid"]
        native_shape = ids.shape if native_shape is None else native_shape
        if (cs.shape != (*native_shape, 2) or sign.shape != native_shape or valid.shape != native_shape
                or valid.dtype != np.bool_):
            raise ValueError("Tangent calibration dimensions do not match the UV bundle")
        # Sample the same nearest donor texel used by the resized lookup.
        yn = (texel_centers(native_shape[0], ids.shape[0]) + .5).astype(np.intp)
        xn = (texel_centers(native_shape[1], ids.shape[1]) + .5).astype(np.intp)
        covered = (ids != 0) & (pixels[..., 3] > .995)
        usable = covered & valid[yn[:, None], xn]
        if usable.sum() / max(np.count_nonzero(ids), 1) < .98:
            raise ValueError("Tangent calibration does not cover 98% of the projected normal")
        pixels[~usable, :3] = [.5, .5, 1]
        pixels[..., 3] = 1
        for start in range(0, len(ids), 64):
            y, x = np.nonzero(usable[start:start+64])
            y += start
            pixels[y, x, :3] = apply_transform(pixels[y, x, :3], cs[yn[y], xn[x]], sign[yn[y], xn[x]])
        return pixels


def _source_library(preset: Path) -> Path | None:
    return next((parent.parent for parent in reversed(preset.parents)
                 if parent.name.casefold() in {"people", "presets", "shaders", "shader presets"}), None)


def _gamma_ok(prop, color, *, grayscale="average"):
    return (prop.get("default_image_gamma", 0 if color else 1) == (0 if color else 1)
            and all((grayscale if k == "grayscale_mode" else IMAGE_DEFAULTS.get(k, object())) == v
                    for k, v in (prop.get("image_modification") or {}).items()))


def _color(key, prop):
    return key in {"diffuse", "Translucency Color", "Makeup Base Color"} or prop.get("type") in ("color", "float_color")


def _scale(value, color):
    if color and isinstance(value, (list, tuple)) and len(value) == 3 and all(
        type(n) in (float, int) and 0 <= n <= 1 for n in value
    ):
        return tuple(float(n) ** 2.2 for n in value)
    if not color and type(value) in (float, int) and 0 <= value <= 1:
        return value
    raise ValueError("Regional multiplier cannot be baked into a normalized atlas")


def _blend_graft_layer(pixels, ids, layer, mix, inputs, *, color, allow_constants=False):
    """Apply a calibrated local lookup, without adding coverage to the base atlas."""
    size = len(ids)
    uv, labels = layer.at_size(size)
    axis = np.minimum(((np.arange(size) + .5) * len(mix) / size).astype(int), len(mix) - 1)
    for slot, (path, scale) in inputs.items():
        if path is None and not allow_constants:
            continue
        image = None
        for start in range(0, size, 64):
            rows = slice(start, start + 64)
            opacity = mix[axis[rows, None], axis]
            y, x = np.nonzero((labels[rows] == slot) & (ids[rows] != 0) & (opacity != 0))
            if not x.size:
                continue
            alpha = opacity[y, x, None].astype(np.float32) / 65535
            y += start
            if path is None:
                donor = np.ones((len(x), 4), dtype=np.float32)
            else:
                if image is None:
                    image = read_pixels(path, color)
                donor = sample(image, uv[y, x])
            donor[:, :3] *= scale
            pixels[y, x] = pixels[y, x] * (1 - alpha) + donor * alpha


class _Export:
    def __init__(self, source, document, preset, bundle, daz_library, content, title, source_roots=(),
                 *, preset_folders=(), texture_folder="", skin_label="", batch_textures=None, check_cancel=no_cancel,
                 max_texture_quality=False, include_attachment_materials=True):
        self.source, self.document, self.preset, self.bundle = source, document, preset, bundle
        self.skin = extract_surfaces(document, owner=source.owner)
        self.content, self.title = content, title
        self.skin_label = skin_label
        self.check_cancel = check_cancel
        self.max_texture_quality = max_texture_quality
        self.libraries = tuple(dict.fromkeys((*source_roots, daz_library)))
        self.daz_library = daz_library
        self.product = (content / "People/Genesis 9/Materials/Daz Forge" / title).joinpath(*preset_folders)
        self.textures = content / "Runtime/Textures/DazForge" / title / texture_folder
        self.product.mkdir(parents=True)
        self.textures.mkdir(parents=True)
        self.report = {
            "source": str(preset), "detected": asdict(source), "uv_transfer": str(bundle.manifest),
            "presets": [], "preset_metadata": {}, "review": [], "dependencies": [], "texture_sizes": {},
            "texture_encoding": "png8-lossless" if max_texture_quality else "jpeg90-color-png8-data",
            "skin_texture_work": {"reused_maps": 0, "projections": 0, "pbr_diffuse_bakes": 0},
        }
        self.base = None
        self.skin_details = {}
        self.head_wearables = ()
        self.include_head_wearables = True
        self.alternate_transfers = None
        self.has_lip_bake = False
        self.saved_pixels = {}
        self.batch_textures = batch_textures
        self.skin_maps = {}
        self.image_sizes = {}
        self.overlay_maps = {}
        self.anatomy_maps = {}
        self.anatomy_presets = {}
        self.neutral_body_specular_weight = None
        self.graft_refinements = None
        self.graft_field = None
        self.fitted_field = None
        self.fitted_weld = None
        self.female_folds = {}
        self.fitted_wearables = {}
        self._toe_projection_unavailable = False
        self.include_attachment_materials = include_attachment_materials

    def review(self, route, target, reason, channel=None):
        item = {"route": route, "target": target, "reason": reason}
        if channel is not None:
            item["channel"] = channel
        if item not in self.report["review"]:
            self.report["review"].append(item)

    def attempt(self, route, target, action, *args):
        # Writers only create files inside Content; snapshot before any encoder
        # or icon writer can leave even a partially written file behind.
        def contents():
            return {folder / name for folder, dirs, files in self.content.walk(on_error=_walk_error)
                    for name in (*dirs, *files)}

        existing = contents()
        overlay_maps, anatomy_maps = self.overlay_maps.copy(), self.anatomy_maps.copy()
        report, saved = deepcopy(self.report), self.saved_pixels.copy()
        skin_maps = self.skin_maps.copy()
        base, has_lip_bake = self.base, self.has_lip_bake
        neutral_weight = self.neutral_body_specular_weight
        try:
            return action(*args)
        except _EXPORT_ERRORS as exc:
            for path in sorted(contents() - existing, key=lambda p: len(p.parts), reverse=True):
                if path.is_dir() and not path.is_symlink():
                    path.rmdir()
                else:
                    path.unlink()
            self.report, self.saved_pixels = report, saved
            self.skin_maps = skin_maps
            self.base, self.has_lip_bake = base, has_lip_bake
            self.neutral_body_specular_weight = neutral_weight
            self.overlay_maps = overlay_maps
            self.anatomy_maps = anatomy_maps
            self.review(route, target, f"Not exported: {exc}")

    def path(self, url):
        relative = unquote(url).lstrip("/")
        if "\\" in relative or [
            p.casefold() for p in Path(relative).parts[:2]
        ] != ["runtime", "textures"]:
            raise ValueError(f"Not a Runtime texture reference: {url}")
        for root in self.libraries:
            candidate = _inside(root, relative)
            if candidate.is_file():
                return candidate
        raise ValueError(f"Source texture not found: {relative}")

    def image(self, surface, key, color, *, grayscale="average"):
        prop = surface.channels.get(key, {})
        if not has_texture(prop):
            return None
        if not _gamma_ok(prop, color, grayscale=grayscale) or any(
            name in surface.channels and (surface.channels[name].get("value", default) != default
                                          or has_texture(surface.channels[name]))
            for name, default in SURFACE_UV_DEFAULTS.items()
        ):
            raise ValueError("Source image has nonstandard gamma or texture modifiers")
        url = prop.get("image_file")
        if prop.get("image"):
            image = surface.images[unquote(prop["image"].removeprefix("#"))]
            layers = image.get("map", ())
            if len(layers) != 1 or image.get("map_gamma", 0 if color else 1) != (0 if color else 1):
                raise ValueError("Source map needs layered or nonstandard gamma handling")
            layer = layers[0]
            if (layer.get("operation", "alpha_blend") != "alpha_blend" or layer.get("transparency", 1) != 1
                    or layer.get("mask") or layer.get("layers") or any(layer.get(k, v) != v for k, v in LAYER_DEFAULTS.items())):
                raise ValueError("Source image layer has an unsupported transform, mask, or blend")
            url = layer["url"]
        return self.path(url)

    def put(self, route, zone, key, pixels, color, *, coverage_ids=None):
        self.check_cancel()
        jpeg = (not self.max_texture_quality and color and coverage_ids is not None
                and opaque_color_coverage(pixels, coverage_ids))
        digest = hashlib.blake2b(np.ascontiguousarray(pixels), digest_size=16).digest()
        identity = (zone, color, jpeg, pixels.shape, digest)
        if identity in self.saved_pixels:
            return self.saved_pixels[identity]
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", key)
        if zone in _CROSS_GRAFTS:
            tile = 1012 if zone == FEMALE_ON_MALE_PART else 1011
        elif zone == "Anatomy":
            tile = 1012 if self.source.uv.endswith(" Female") else 1011
        else:
            tile = TILES[zone] if zone in TILES else ATTACHMENTS[zone][0]
        suffix = "jpg" if jpeg else "png"
        name = g9_texture_filename(f"{zone}_{safe}_{tile}.{suffix}", character_name=self.title)
        folder = self.textures / route
        folder.mkdir(exist_ok=True)
        path = folder / name
        if path.exists():
            raise ValueError(f"Duplicate output map: {name}")
        if jpeg:
            write_color_jpeg(path, pixels)
        else:
            write_pixels(path, pixels, color, bits=8)
        url = "/" + path.relative_to(self.content).as_posix()
        self.saved_pixels[identity] = url
        self.report["texture_sizes"][url] = [pixels.shape[1], pixels.shape[0]]
        return url

    def output_texture(self, relative):
        local = self.content / relative
        if self.batch_textures is not None and not local.is_file():
            return self.batch_textures.content / relative
        return local

    def _skin_map(self, recipe):
        match = self.skin_maps.get(recipe)
        if match is None and self.batch_textures is not None:
            match = self.batch_textures.maps.get(recipe)
        if match is not None:
            url, size = match
            self.report["texture_sizes"][url] = list(size)
            self.report["skin_texture_work"]["reused_maps"] += 1
            return url
        return None

    def _put_skin_map(self, recipe, route, zone, key, pixels, color, *, coverage_ids=None):
        url = self.put(route, zone, key, pixels, color, coverage_ids=coverage_ids)
        self.skin_maps[recipe] = url, (pixels.shape[1], pixels.shape[0])
        return url

    def _skin_projection_recipe(self, zone, key, inputs, color, size, mask_modes=None):
        def revision(path):
            stat = path.stat()
            return path, stat.st_mtime_ns, stat.st_size

        part = self.bundle.parts[zone]
        atlas = revision(self.bundle.root / part["file"])
        normal = revision(self.bundle.root / part["normal_transform"]) if key == "Normal Map" else None
        donors = tuple((slot, revision(path) if path is not None else None,
                        tuple(scale) if isinstance(scale, (list, tuple)) else scale)
                       for slot, (path, scale) in sorted(inputs.items()))
        # A shader route and its scalar bindings need not be the same to share pixels.
        return (zone, key, atlas, part.get("labels", "source_id"), normal, size, color, donors, self.max_texture_quality,
                None if mask_modes is None else tuple(sorted(mask_modes.items())))

    def _project_skin(self, grid, inputs, color, size, *, mask_modes=None):
        self.check_cancel()
        uv, ids = grid.at_size(size)
        self.report["skin_texture_work"]["projections"] += 1
        return project(uv, ids, inputs, color=color, mask_modes=mask_modes), ids

    def map_size(self, paths, default, route, zone, key):
        sizes = []
        for path in set(paths) - {None}:
            if path not in self.image_sizes:
                size = QImageReader(str(path)).size()
                self.image_sizes[path] = max(size.width(), size.height()) if not size.isEmpty() else max(
                    read_pixels(path, False).shape[:2]
                )
            sizes.append(self.image_sizes[path])
        requested = max(sizes, default=default)
        if requested > MAX_OUTPUT_SIZE:
            self.review(route, zone, f"Source exceeds the {MAX_OUTPUT_SIZE}px export limit.", key)
        return min(requested, MAX_OUTPUT_SIZE)

    def emit(self, relative, doc, source=None, *, category, symbol="", description="", title=None,
             inherit_source_metadata=True):
        self.check_cancel()
        path = self.product / relative
        maps, deps = _references(doc)
        for ref in maps:
            if not self.output_texture(ref).is_file() and ref not in NATIVE_DETAIL_DEPENDENCIES:
                raise ValueError(f"Missing exported texture: {ref}")
        dependencies = sorted(deps | (maps & NATIVE_DETAIL_DEPENDENCIES))
        self.report["dependencies"] = sorted(set(self.report["dependencies"]) | set(dependencies))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as file:
            json.dump(doc, file, indent=2)
            file.write("\n")
        write_preset_icons(path, title or path.stem, category, accent="#a9d8d1", source_preset=source,
                           symbol=symbol, description=description, conversion=f"{self.source.generation} TO G9")
        relative = path.relative_to(self.content).as_posix()
        self.report["presets"].append(relative)
        self.report.setdefault("preset_categories", {})[relative] = category
        self.report["preset_metadata"][relative] = {
            "category": category, "source": str(source) if source is not None and inherit_source_metadata else None,
        }

    def asset(self, relative):
        return "/" + (self.product / relative).relative_to(self.content).as_posix()

    def _skin_donors(self, zone, names, primary, skin=None):
        skin = self.skin if skin is None else skin
        donors = {}
        for i, name in names.items():
            s = skin.get(name)
            if s is None and name not in ("Lips", "Ears", "EyeSocket", "Fingernails", "Toenails"):
                raise ValueError(f"{zone}: source has no {name} UV donor")
            if s is None or _shader(s) != self.source.shader or (zone == "Head" and name == "EyeSocket"):
                if name != "EyeSocket":
                    self.review(self.source.shader, zone, f"Used {primary} instead of missing or incompatible {name}.")
                name, s = primary, skin[primary]
            if zone in ("Arms", "Legs") and name in ("Fingernails", "Toenails"):
                name = "Arms" if name == "Fingernails" else "Legs"
                s = skin[name]
            donors[i] = name, s
        return donors

    def _channel_projection(self, route, zone, key, primary, donors, grid, *, bake, rule=None):
        primary_prop = primary.channels.get(key, {})
        color = _color(key, primary_prop)
        initial = primary_prop.get("value", [1, 1, 1] if color else 1)
        inputs, values = {}, []
        for i, (name, donor) in donors.items():
            prop = donor.channels.get(key, {})
            value = prop.get("value", initial)
            values.append(value)
            inputs[i] = self.image(donor, key, color), value
        if not any(path for path, _ in inputs.values()) and not (
            rule or bake and any(v != initial for v in values)
        ):
            return None, initial
        mixed = any(value != initial for value in values)
        if mixed and not bake:
            self.review(route, zone, "Regional slider values differ; kept the primary value.", key)
        if rule is not None:
            inputs = {i: (None, rule.texels[donors[i][0]]) for i in inputs}
            slider = rule.slider
        elif mixed and bake:
            inputs = {i: (path, _scale(value, color)) for i, (path, value) in inputs.items()}
            slider = [1, 1, 1] if color else 1
        else:
            inputs = {i: (path, 1) for i, (path, _) in inputs.items()}
            slider = initial
        size = self.map_size((path for path, _ in inputs.values()), min(max(grid.ids.shape), 2048), route, zone, key)
        return (inputs, color, size), slider

    def _project_channel(self, route, zone, key, primary, donors, grid, *, bake, rule=None):
        projection, slider = self._channel_projection(route, zone, key, primary, donors, grid, bake=bake, rule=rule)
        if projection is None:
            return None, slider, None
        inputs, color, size = projection
        pixels, ids = self._project_skin(grid, inputs, color, size)
        return pixels, slider, self._repair_projection(route, zone, key, pixels, ids, donors, inputs)

    def _repair_projection(self, route, zone, key, pixels, ids, donors, inputs):
        if (zone in TOE_SURFACES and key != "Normal Map"
                and all((self.daz_library / asset).is_file() for asset in (G9_GEOMETRY, G9_UV))):
            ids = self._repair_toe_channel(route, zone, key, pixels, ids, donors, inputs)
        return self._repair_skin_gaps(route, zone, key, pixels, ids)

    def _repair_skin_gaps(self, route, zone, key, pixels, ids):
        if zone not in {"Head", "Legs"} or not all(
            (self.daz_library / asset).is_file() for asset in (G9_GEOMETRY, G9_UV)
        ):
            return ids
        try:
            footprint = stock_skin_footprint(self.daz_library, zone, len(ids))
            repaired, report = repair_skin_gaps(pixels, ids, footprint)
            self.report.setdefault("skin_gap_repairs", {})[f"{route}/{zone}/{key}"] = report
            if report["remaining"]:
                self.review(route, zone, "Some unmapped skin texels could not be recovered from neighboring skin.", key)
            return repaired
        except (ValueError, KeyError, OSError) as exc:
            self.review(route, zone, f"Skin gaps were not repaired: {exc}", key)
            return ids

    def _repair_toe_channel(self, route, zone, key, pixels, ids, donors, inputs):
        state = self.report.setdefault("toe_map_repairs", {})
        target = f"{route}/{zone}/{key}"
        corrected = False
        if zone == "Legs" and key == "diffuse" and not self._toe_projection_unavailable:
            slot = next((slot for slot, (name, _) in donors.items() if name == "Legs" and inputs[slot][0]), None)
            if slot is not None:
                try:
                    # Restrict the color projection to the matching digit. Data maps retain
                    # valid original samples; baked tangent normals are kept on their original lookup.
                    projection = toe_projection(self.libraries, self.source.generation, self.source.uv,
                                                max(2048, len(ids)))
                    ids = projection.apply(pixels, ids, slot, *inputs[slot])
                    corrected = True
                except (OSError, ValueError, KeyError) as exc:
                    self._toe_projection_unavailable = True
                    self.review(route, zone, f"Toe color refinement unavailable; repaired coverage only. {exc}", key)
        try:
            footprint = stock_toe_footprint(self.daz_library, zone, len(ids))
        except (ValueError, KeyError, OSError) as exc:
            self.review(route, zone, f"Toe coverage was not repaired: {exc}", key)
            return ids
        ids, report = repair_toe_coverage(pixels, ids, footprint)
        state[target] = {**report, "digit_matched_color": corrected}
        if report["remaining"]:
            self.review(route, zone, "Some toe-region UV samples could not be recovered from neighboring skin.", key)
        return ids

    def _regional_emission(self, zone, authored, donors, grid):
        color_key, gain_key = "Emission Color", "Luminance"
        def active(surface):
            channels = surface.channels
            return (any(channels.get(color_key, {}).get("value", (0, 0, 0)))
                    and channels.get(gain_key, {}).get("value", 0) > 0)

        emitters = {i: donor for i, (_, donor) in donors.items() if active(donor)}
        if not emitters or (len(emitters) == len(donors) and active(authored) and all(
            donor.channels.get(key, {}).get("value") == authored.channels.get(key, {}).get("value")
            for donor in emitters.values() for key in (color_key, gain_key, "Luminance Units")
        )):
            return None

        reference = authored if active(authored) else next(iter(emitters.values()))
        controls = tuple(key for key in reference.channels
                         if key.startswith("Emission ") or key.startswith("Luminance")
                         or key in ("Two Sided Light", "Use Temperature"))
        patch = {key: deepcopy(reference.channels[key]) for key in controls}
        for prop in patch.values():
            prop.pop("image", None)
            prop.pop("image_modification", None)
            prop["image_file"] = None
        try:
            if any(donor.channels.get(key, {}).get("value") != reference.channels[key].get("value")
                   or has_texture(donor.channels.get(key, {}))
                   for donor in emitters.values() for key in controls if key not in (color_key, gain_key)):
                raise ValueError("The emitting regions use incompatible emission settings.")
            peak = max(donor.channels[gain_key]["value"] for donor in emitters.values())
            for key, color, neutral in ((color_key, True, [1, 1, 1]), (gain_key, False, peak)):
                inputs = {}
                for slot in donors:
                    donor = emitters.get(slot)
                    if donor is None:
                        inputs[slot] = None, 0
                    else:
                        value = donor.channels[key]["value"]
                        scale = _scale(value, True) if color else value / peak
                        inputs[slot] = self.image(donor, key, color), scale
                size = self.map_size((path for path, _ in inputs.values()),
                                     min(max(grid.ids.shape), 2048), UBER, zone, key)
                recipe = self._skin_projection_recipe(zone, key, inputs, color, size)
                url = self._skin_map(recipe)
                if url is None:
                    pixels, _ = self._project_skin(grid, inputs, color, size)
                    url = self._put_skin_map(recipe, UBER, zone, key, pixels, color)
                patch[key].update(value=neutral, image_file=url)
        except (ValueError, KeyError) as exc:
            self.review(UBER, zone, f"Disabled mixed regional emission: {exc}", color_key)
            patch[color_key].update(value=[0, 0, 0], image_file=None)
            patch[gain_key]["image_file"] = None
        return patch

    def _overlay_patches(self, zone, donors, grid, tag=""):
        colors, weights, modes = {}, {}, {}
        for slot, (_, donor) in donors.items():
            weight = donor.channels.get(OVERLAY_WEIGHT, {})
            value = _scale(weight.get("value", 0), False)
            if not value:
                continue
            mode = (weight.get("image_modification") or {}).get("grayscale_mode", "average")
            if mode not in {"average", "alpha"}:
                raise ValueError(f"Unsupported overlay weight mode: {mode}")
            mask = self.image(donor, OVERLAY_WEIGHT, False, grayscale=mode)
            tint = _scale(donor.channels.get(OVERLAY_COLOR, {}).get("value", [1, 1, 1]), True)
            colors[slot] = self.image(donor, OVERLAY_COLOR, True), tint
            weights[slot] = mask, value
            if mask is not None:
                modes[slot] = mode
        disabled = {
            OVERLAY_WEIGHT: {"value": 0, "image_file": None, "type": "float", "default_image_gamma": 1},
            OVERLAY_COLOR: {"value": [1, 1, 1], "image_file": None, "type": "color", "default_image_gamma": 0},
        }
        if not colors:
            return disabled
        identity = (zone, tuple(colors.items()), tuple(weights.items()), tuple(modes.items()))
        if identity in self.overlay_maps:
            return self.overlay_maps[identity]
        size = self.map_size((p for p, _ in (*colors.values(), *weights.values())),
                             min(max(grid.ids.shape), 2048), UBER, zone, OVERLAY_COLOR)
        for key, inputs in ((OVERLAY_COLOR, colors), (OVERLAY_WEIGHT, weights)):
            color = key == OVERLAY_COLOR
            mask_modes = None if color else modes
            recipe = self._skin_projection_recipe(zone, key, inputs, color, size, mask_modes)
            url = self._skin_map(recipe)
            if url is None:
                pixels, ids = self._project_skin(grid, inputs, color, size, mask_modes=mask_modes)
                self._repair_skin_gaps(UBER, zone, key, pixels, ids)
                url = self._put_skin_map(recipe, UBER, zone, f"{tag}{key}", pixels, color)
            disabled[key].update(image_file=url, value=[1, 1, 1] if color else 1)
        self.overlay_maps[identity] = disabled
        return disabled

    def _surface(self, route, zone, primary, donors, grid, schema):
        authored = self.skin[primary]
        mapped = {k for k, p in authored.channels.items() if has_texture(p)}
        preserved = route == PBR and self.source.shader == PBR
        pbr_rules = {}
        if preserved:
            regions = {primary: authored} | {name: s for name, s in donors.values()}
            pbr_rules = pbr_preservation_map(regions, schema, native_detail=True, target_surface=zone)
            keys = {k for k, r in pbr_rules.items() if r.action in (Preservation.REMAP, Preservation.BAKE)
                    or k in schema.channels and any(has_texture(s.channels.get(k, {})) for s in regions.values())
                    and k not in NATIVE_DETAIL_CHANNELS and r.action != Preservation.INACTIVE}
        elif route == UBER:
            keys = mapped | {k for _, s in donors.values() for k, p in s.channels.items()
                             if k in authored.channels and has_texture(p)}
            keys -= OVERLAY_CHANNELS
        else:
            keys = {"diffuse", "Translucency Color", "Dual Lobe Specular Reflectivity"}
        maps, sliders = {}, {}
        emission = self._regional_emission(zone, authored, donors, grid) if route == UBER else None
        if emission is not None:
            keys -= emission.keys()
        base_projection = None
        base_pixels = base_ids = None
        for key in sorted(keys):
            if (key == "Normal Map" and route != UBER) or key in ("Detail Normal Map", "Detail Specular Roughness Mult"):
                self.review(route, zone, "Source detail needs a verified tangent-space transfer; not copied.", key)
                continue
            if key == "Normal Map" and not self.bundle.parts[zone].get("normal_transform"):
                self.review(route, zone, "This UV bundle has no verified tangent calibration; source normal was not copied.", key)
                continue
            if route == UBER and key.startswith("Top Coat ") and authored.channels.get("Top Coat Weight", {}).get("value") == 0:
                continue
            try:
                rule = pbr_rules.get(key)
                projection, value = self._channel_projection(
                    route, zone, key, authored, donors, grid, bake=preserved,
                    rule=rule.bake if rule else None,
                )
                if projection is None:
                    continue
                inputs, color, size = projection
                recipe = self._skin_projection_recipe(zone, key, inputs, color, size)
                if key == LIP_ROUGHNESS and zone == "Head" and rule and rule.bake:
                    self.has_lip_bake = rule.bake.texels.get("Lips") not in (None, 1) and all(
                        scale == 1 for region, scale in rule.bake.texels.items() if region != "Lips"
                    )
                if key == "Normal Map" and any(self.image(s, key, False) is None for _, s in donors.values()):
                    raise ValueError("Some donor regions have no source normal; review the mixed normal binding")
                url = self._skin_map(recipe)
                pixels = None
                if url is None:
                    pixels, ids = self._project_skin(grid, *projection)
                    if key == "Normal Map":
                        pixels = self.bundle.transform_normals(zone, pixels, ids, native_shape=grid.ids.shape)
                    ids = self._repair_projection(route, zone, key, pixels, ids, donors, inputs)
                    # Preserve black emissive texels exactly, including at the edges of UV regions.
                    url = self._put_skin_map(recipe, route, zone, key, pixels, color,
                                             coverage_ids=ids if key not in {"Normal Map", "Emission Color"} else None)
                if key == "diffuse" and route == PBR and not preserved:
                    base_projection = recipe, projection
                    base_pixels = pixels
                    base_ids = ids if pixels is not None else None
                maps[key] = url
                sliders[key] = value
            except ValueError as exc:
                self.review(route, zone, str(exc), key)
        if has_texture(authored.channels.get("diffuse", {})) and "diffuse" not in maps:
            raise ValueError(f"{zone}: cannot export without the source Base Color map")
        if route == UBER:
            result = rebind_iray_uber(authored, {k:v for k,v in maps.items() if k in mapped},
                                     omit_maps=frozenset(mapped - maps.keys()))
            for key, url in maps.items():
                result.channels[key].update(value=sliders[key], image_file=url)
            if emission is not None:
                for key, patch in emission.items():
                    result.channels.setdefault(key, {}).update(patch)
            if any(s.channels.keys() & OVERLAY_CHANNELS for _, s in donors.values()):
                try:
                    patches = self._overlay_patches(zone, donors, grid)
                except (ValueError, KeyError) as exc:
                    self.review(route, zone, f"Disabled diffuse overlay: {exc}", OVERLAY_WEIGHT)
                    patches = self._overlay_patches(zone, {}, grid)
                for key, patch in patches.items():
                    result.channels.setdefault(key, {}).update(patch)
            return result
        if preserved:
            for key, rule in pbr_rules.items():
                if rule.action == Preservation.REVIEW and key not in maps:
                    self.review(route, zone, rule.reason, key)
            result = rebind_pbr_skin(authored, {k:v for k,v in maps.items() if k in authored.channels}, native_detail=True)
            for key in authored.channels.keys() - schema.channels.keys():
                result.channels.pop(key, None)
            for key, url in maps.items():
                result.channels.setdefault(key, deepcopy(schema.channels[key])).update(value=sliders[key], image_file=url)
            return result
        result = deepcopy(schema)
        result.slots["diffuse"] = "diffuse"
        for key in ("diffuse", "Translucency Color", "Dual Lobe Specular Reflectivity",
                    "Dual Lobe Specular Ratio", "Translucency Weight"):
            if key in result.channels and key in authored.channels and "value" in authored.channels[key]:
                result.channels[key]["value"] = deepcopy(authored.channels[key]["value"])
        for key, url in maps.items():
            result.channels[key].update(image_file=url, default_image_gamma=0 if _color(key, result.channels[key]) else 1)
        plan = diffuse_plan(authored)
        pair = None
        if (base_projection is not None and plan and plan.mode in (1, 2) and supports_baked_diffuse(result)
                and all(diffuse_plan(s) == plan for _, s in donors.values())):
            recipe, projection = base_projection
            color_recipe = recipe, plan.base_tint, plan.reflectance_tint, "SplitColor"
            weight_recipe = recipe, plan, "SplitWeight"
            c, w = self._skin_map(color_recipe), self._skin_map(weight_recipe)
            if c is None or w is None:
                # The split needs the original linear pixels, not a decoded JPEG/PNG.
                if base_pixels is None:
                    base_pixels, base_ids = self._project_skin(grid, *projection)
                    base_ids = self._repair_projection(route, zone, "diffuse", base_pixels, base_ids,
                                                       donors, projection[0])
                alpha = base_pixels[..., 3:4]
                rgb = np.divide(base_pixels[..., :3], alpha, out=np.zeros_like(base_pixels[..., :3]), where=alpha > 0)
                self.report["skin_texture_work"]["pbr_diffuse_bakes"] += 1
                diffuse, weight = bake_diffuse_split(plan, np.clip(rgb, 0, 1), color=c is None, weight=w is None)
                if c is None:
                    c = self._put_skin_map(color_recipe, route, zone, "SplitColor",
                                           np.concatenate((diffuse*alpha, alpha), -1), True,
                                           coverage_ids=base_ids)
                if w is None:
                    data = base_pixels.copy()
                    data[..., :3], data[..., 3] = weight[..., None], 1
                    w = self._put_skin_map(weight_recipe, route, zone, "SplitWeight", data, False)
            pair = c, w
        for key, patch in translated_iray_skin_values(authored, result, baked_pair=pair).items():
            result.channels[key].update(patch)
        for key, rule in audit_iray_skin_channels(authored, result, baked_pair=pair).items():
            if rule.transfer in (Transfer.REVIEW, Transfer.UNMAPPED):
                self.review(route, zone, rule.note, key)
        return result

    def skin_preset(self, route, progress):
        schema = None
        if route == PBR:
            schema = extract_surfaces(read_dson(self.daz_library / SHADER_FILE))["PBRSkin"]
        target = {}
        for zone in TILES:
            self.check_cancel()
            primary = "Face" if zone == "Head" else "Torso" if zone == "Body" and self.source.generation == "G8" else zone
            if zone not in self.bundle.parts or primary not in self.skin or _shader(self.skin[primary]) != self.source.shader:
                self.review(route, zone, "No verified adapter or matching authored shader; keep the loaded G9 material.")
                continue
            uv, ids, names = self.bundle.load(zone)
            progress(f"Converting {route}: {zone}")
            donors = self._skin_donors(zone, names, primary)
            target[zone] = self._surface(route, zone, primary, donors, TransferGrid(uv, ids), schema)
        label = f"{self.skin_label} - " if self.skin_label else ""
        name = f"01 Skin - {label}{route}.duf"
        asset = self.asset(name)
        if body := target.get("Body"):
            for zone in ("Head", "Arms", "Legs"):
                if zone in target:
                    match_skin_lighting(body, target[zone])
        if all(z in target for z in SKIN_ZONES):
            self.align_skin_gloss(route, target, progress)
        if route == PBR:
            doc = build_g9_skin_preset(target, {z:z for z in target}, asset_id=asset,
                                      skin_profile="feminine" if self.source.uv.endswith("Female") else "masculine")
        else:
            doc = build_g9_iray_uber_preset(target, asset_id=asset)
        hierarchy = self.source.hierarchical or bool(self.skin_details)
        if hierarchy:
            parts = {ATTACHMENTS[part][1]: self._accessory_document(surfaces, asset)
                     for part, surfaces in self.skin_details.items() if part != "MouthCavity"}
            cavity = self.skin_details.get("MouthCavity")
            doc = bind_g9_material_hierarchy({G9_FIGURE: doc, **parts}, asset_id=asset,
                                             figure_patch=self._accessory_document(cavity, asset) if cavity else None)
        if route == PBR:
            readiness = check_skin_readiness(doc, allow_head_lip_map=self.has_lip_bake)
            for issue in readiness.issues:
                self.review(route, ", ".join(issue.surfaces), issue.kind.replace("_", " "), issue.channel)
            self.report["skin_readiness"] = {"ready": readiness.ready, **asdict(readiness)}
        self.emit(name, doc, self.preset, category="Skin", symbol="SKIN", description=route, title=self.skin_label or None)
        surfaces = extract_surfaces(doc, owner=G9_FIGURE if hierarchy else None)
        try:
            self.audit_joins(route, surfaces)
        except (ValueError, KeyError, OSError) as exc:
            self.review(route, "Skin joins", f"Could not check the UV edges: {exc}")
        if self.base is None:
            self.base = surfaces

    def align_skin_gloss(self, route, surfaces, progress):
        if not all(compatible_skin_lighting(surfaces["Body"], surfaces[z]) for z in SKIN_ZONES):
            return
        if route == PBR:
            self._align_pbr_weight(surfaces)
        keys = (LIP_ROUGHNESS,) if route == PBR else (LIP_ROUGHNESS, "Glossy Roughness")
        for key in keys:
            self._align_roughness_map(route, key, surfaces, progress)

    def _align_pbr_weight(self, surfaces):
        weight = SPECULAR_WEIGHT
        channels = {z: surfaces[z].channels.get(weight, {}) for z in SKIN_ZONES}
        mapped = {z for z,p in channels.items() if has_texture(p)}
        same_weight = len({p.get("value") for p in channels.values()}) == 1
        if mapped and same_weight:
            for zone, prop in channels.items():
                if not has_texture(prop) and type(prop.get("value")) in (float, int):
                    url = self.put(PBR, zone, "SpecularWeightNeutral", np.ones((4,4,4), np.float32), False)
                    prop.update(image_file=url, default_image_gamma=1)
                    if zone == "Body":
                        self.neutral_body_specular_weight = url
        head = channels["Head"]
        if mapped == {"Head"} and same_weight and head.get("image_file") and _gamma_ok(head, False):
            try:
                geometry, uv_set = self._target_geometry()
                path = self.output_texture(unquote(head["image_file"]).lstrip("/"))
                corrected = reconcile_head_weight(read_pixels(path, False), geometry, uv_set)
                head["image_file"] = self.put(PBR, "Head", "SpecularWeightJoin", corrected, False)
            except (OSError, ValueError, KeyError) as exc:
                self.review(PBR, "Head", f"Kept projected specular weight: {exc}", weight)

    def _align_roughness_map(self, route, key, surfaces, progress):
        props = {z: surfaces[z].channels.get(key, {}) for z in SKIN_ZONES}
        if not all(p.get("image_file") and _gamma_ok(p, False) for p in props.values()) or len(
            {p.get("value") for p in props.values()}
        ) != 1:
            return
        paths = {z: self.output_texture(unquote(p["image_file"]).lstrip("/")) for z,p in props.items()}
        dimensions = {zone: QImageReader(str(path)).size() for zone, path in paths.items()}
        if any(size.isEmpty() or size.width() != size.height() for size in dimensions.values()):
            return
        progress(f"Checking and aligning {route} roughness joins")
        replacements = {}
        try:
            geometry, uv_set = self._target_geometry()
            tag = "RoughnessJoin" if key == LIP_ROUGHNESS else f"{key}Join"
            reconcile_roughness(geometry, uv_set, lambda z: read_pixels(paths[z], False),
                                lambda z, pixels: replacements.update({z: self.put(route, z, tag, pixels, False)}),
                                {zone: size.width() for zone, size in dimensions.items()})
        except (ValueError, KeyError, OSError) as exc:
            self.review(route, "Skin joins", f"Kept original projected roughness maps: {exc}", key)
        else:
            for zone, url in replacements.items():
                props[zone]["image_file"] = url

    def _target_geometry(self):
        geometry = read_dson(self.daz_library / G9_GEOMETRY)["geometry_library"][0]
        uv_set = read_dson(self.daz_library / G9_UV)["uv_set_library"][0]
        return geometry, uv_set

    def audit_joins(self, route, surfaces):
        geometry, uv_set = self._target_geometry()
        stats = self.report.setdefault("gloss_joins", {}).setdefault(route, {})
        for zone in ("Head", "Arms", "Legs"):
            pairs = paired_edges(geometry, uv_set, "Body", zone)
            if not pairs:
                raise ValueError(f"No shared edges for Body / {zone}")
            edges = []
            for idx in (0, 1):
                points = []
                for pair in pairs:
                    edge, center = pair[idx]
                    pos = edge[0] + np.array([[.25], [.5], [.75]]) * (edge[1] - edge[0])
                    shift = center-pos
                    points.append((pos, shift))
                edges.append(tuple(np.concatenate(columns) for columns in zip(*points, strict=True)))
            for key in ("Specular Lobe 1 Roughness", "Dual Lobe Specular Reflectivity", "Dual Lobe Specular Weight"):
                values = []
                for surface, (pos, shift) in zip((surfaces["Body"], surfaces[zone]), edges, strict=True):
                    prop = surface.channels.get(key, {})
                    value = prop.get("value")
                    if type(value) not in (int, float):
                        break
                    url = prop.get("image_file")
                    if prop.get("image"):
                        definition = surface.images[unquote(prop["image"].removeprefix("#"))]
                        [layer] = definition["map"]
                        url = layer["url"]
                    samples = 1
                    if url:
                        image = read_pixels(self.output_texture(unquote(url).lstrip("/")), False)
                        length = np.maximum(np.linalg.norm(shift, axis=1, keepdims=True), 1e-8)
                        points = pos + shift * np.minimum(1, .5 / max(image.shape[:2]) / length)
                        samples = sample(image, points)[:,0]
                    values.append(samples * value)
                if len(values) == 2:
                    delta = np.abs(values[0]-values[1])
                    p95, worst = float(np.percentile(delta, 95)), float(np.max(delta))
                    stats.setdefault(zone, {})[key] = {"p95": p95, "max": worst}
                    if p95 > .025 or worst > .075:
                        self.review(route, f"Body / {zone}", f"Map × slider differs at the UV join (95th percentile {p95:.3f}, max {worst:.3f}).", key)

    def layered(self, source, document, index, source_label):
        edits = extract_surfaces(document)
        if not edits or any(set(s.channels) - set(LIE_COLOR_SLOTS) for s in edits.values()):
            raise ValueError("This overlay edits channels other than Base Color/Translucency Color")
        planned = {}
        matched = set()
        for zone in ("Head", "Body", "Arms", "Legs"):
            uv, ids, names = self.bundle.load(zone)
            grid = TransferGrid(uv, ids)
            for key in LIE_COLOR_SLOTS:
                stacks = {}
                for i, name in names.items():
                    donor = edits.get(name)
                    prop = donor.channels.get(key, {}) if donor else {}
                    if not prop:
                        continue
                    if not prop.get("image") or not _gamma_ok(prop, True) or "value" in prop:
                        raise ValueError(f"{name}/{key}: unsupported image binding")
                    definition = donor.images[unquote(prop["image"].removeprefix("#"))]
                    layers = definition.get("map", ())
                    if (len(layers) < 2 or definition.get("map_gamma", 0) != 0
                            or any(layer.get("mask") or layer.get("layers") or set(layer) - (
                                LAYER_DEFAULTS.keys() | {"label", "url", "operation", "transparency", "color"}
                            ) or any(layer.get(k, v) != v for k, v in LAYER_DEFAULTS.items()) for layer in layers)):
                        raise ValueError(f"{name}/{key}: unsupported LIE masks or transforms")
                    stacks[i] = layers
                    matched.add((name, key))
                if not stacks:
                    continue
                template = next(iter(stacks.values()))
                def signature(layers):
                    return [(p.get("operation"), p.get("transparency")) for p in layers]

                if any(signature(layers) != signature(template) for layers in stacks.values()) or any(
                    p.get("operation") not in {"alpha_blend", "multiply"} for p in template
                ):
                    raise ValueError(f"{zone}/{key}: incompatible layer order, blend mode or opacity")
                base = self.base[zone]
                prop = deepcopy(base.channels.get(key, {}))
                if prop.get("image"):
                    image = base.images[unquote(prop.pop("image").removeprefix("#"))]
                    [layer] = image["map"]
                    prop["image_file"] = layer["url"]
                stack = rebase_color_stack({"map_gamma": 0, "map": template}, prop)
                layers_by_donor = [{i: (self.path(layers[n]["url"]), 1) for i, layers in stacks.items()}
                                   for n in range(1, len(template))]
                base_path = self.output_texture(unquote(prop["image_file"]).lstrip("/"))
                paths = [base_path, *(path for inputs in layers_by_donor for path, _ in inputs.values())]
                size = self.map_size(paths, max(ids.shape), "Overlays", zone, key)
                stack["map_size"] = [size, size]
                layer_uv, layer_ids = grid.at_size(size)
                for n, (layer, inputs) in enumerate(zip(stack["map"][1:], layers_by_donor, strict=True), 1):
                    pixels = project(layer_uv, layer_ids, inputs, color=True)
                    name = f"Overlay{index}_{key}_{n}"
                    layer["url"] = self.put("Overlays", zone, name, pixels, True)
                planned.setdefault(zone, {})[key] = stack
        missing = {(z,k) for z,s in edits.items() for k in s.channels} - matched
        if missing:
            raise ValueError("No UV coverage for " + ", ".join(f"{z}/{k}" for z,k in sorted(missing)))
        surfaces = {
            z: SurfaceMaterial(channels={k: {"image": "#"+k} for k in stacks},
                               images=stacks, slots={"diffuse":"diffuse"})
            for z, stacks in planned.items()
        }
        name = (Path("Overlays") / source_label).as_posix()
        material = build_g9_material_preset(surfaces, {z:z for z in surfaces}, asset_id=self.asset(name), shader_url=None)
        self.emit(name, as_native_lie_preset(material), source, category="LIE Overlay", symbol="LIE",
                  description="Layered image preset")

    def _eye_lookup(self, uv, ids, names, eye_uvs):
        layout = next(iter(set(eye_uvs.values()) - {self.source.uv}), None)
        if layout is None:
            return uv
        source = replace(self.source, uv=layout)
        manifest = compatible_prepared_transfer(self.alternate_transfers, source)
        alternate = TransferBundle(manifest or BUNDLED_TRANSFERS, source)
        other_uv, other_ids, other_names = alternate.load("Eyes")
        if uv.shape != other_uv.shape or names != other_names or not np.array_equal(ids, other_ids):
            raise ValueError("The two verified eye UV lookups do not share the same target regions")
        updated = uv.copy()
        for slot, region in names.items():
            if eye_uvs.get(region) == layout:
                updated[ids == slot] = other_uv[ids == slot]
        return updated

    def _accessory_surfaces(self, part, materials, index, edits=None, eye_uvs=None):
        if part not in self.bundle.parts:
            raise ValueError(f"No verified {part} UV transfer in this bundle")
        _, _, targets, channels = ATTACHMENTS[part]
        if part == "Mouth" and self.source.shader == PBR:
            channels += ("Translucency Weight", "Specular Lobe 1 Roughness")
        uv, ids, names = self.bundle.load(part)
        if part == "Eyes" and eye_uvs:
            uv = self._eye_lookup(uv, ids, names, eye_uvs)
        grid = TransferGrid(uv, ids)
        if part == "Eyes" and not {"Pupils", "Irises", "Sclera"} <= set(names.values()):
            raise ValueError("Eyes need a surface-aware pupil, iris and sclera transfer")
        needed = set(names.values())
        if part == "Mouth" and edits is not None:
            needed &= edits.keys()
        missing = needed - materials.keys()
        if missing:
            raise ValueError("Missing source surfaces: " + ", ".join(sorted(missing)))
        output = {}
        saved = {}
        for zone, primary in targets.items():
            if edits is not None and part in ("Mouth", "MouthCavity") and primary not in edits:
                continue
            subset = names if part != "Mouth" else {i:n for i,n in names.items() if n == primary}
            if not subset:
                continue
            donors = {i: (n, materials[n]) for i, n in subset.items()}
            props = {}
            for key in channels:
                if edits is not None and not any(key in edits.get(n, ()) for n in subset.values()):
                    continue
                if not any(key in donor.channels for _, donor in donors.values()):
                    continue
                token = primary, key
                if token not in saved:
                    pixels, value, projected_ids = self._project_channel(
                        "Accessories", part, key, materials[primary], donors, grid, bake=True,
                    )
                    saved[token] = (
                        self.put("Accessories", part, f"{index}_{primary}_{key}", pixels,
                                 _color(key, materials[primary].channels.get(key, {})),
                                 coverage_ids=ids),
                        value,
                    ) if pixels is not None else (None, value)
                path, value = saved[token]
                if path or (key == "diffuse" and (part in SKIN_DETAILS or edits is not None)):
                    color = _color(key, materials[primary].channels.get(key, {}))
                    props[key] = {"image_file": path, "value": value,
                                  "type": "color" if color else "float"}
            if props:
                output[zone] = SurfaceMaterial(channels=props, slots={"diffuse":"diffuse"})
        if not output:
            raise ValueError("No compatible authored texture bindings")
        return output

    @staticmethod
    def _accessory_document(output, asset):
        return build_g9_material_preset(output, {z:z for z in output}, asset_id=asset, shader_url=None)

    def prepare_skin_details(self):
        for part in SKIN_DETAILS:
            self.check_cancel()
            if set(ATTACHMENTS[part][2].values()) <= self.skin.keys():
                detail = self.attempt("Accessories", part, self._accessory_surfaces, part, self.skin, 0)
                if detail:
                    self.skin_details[part] = detail
        if self.skin_details:
            self.report["included_skin_details"] = list(self.skin_details)

    def accessory(self, part, materials, file, name, index, edits=None, eye_uvs=None):
        output = self._accessory_surfaces(part, materials, index, edits=edits, eye_uvs=eye_uvs)
        asset = self.asset(name)
        doc = self._accessory_document(output, asset)
        owner = ATTACHMENTS[part][1]
        parts = {owner: doc}
        if part == "Mouth" and edits is not None and "Mouth" in edits and "MouthCavity" in self.bundle.parts:
            cavity = self.attempt("Accessories", name, self._accessory_surfaces, "MouthCavity", materials, index, edits)
            if cavity:
                parts[G9_FIGURE] = self._accessory_document(cavity, asset)
        title, symbol = ATTACHMENT_PREVIEWS[part]
        self.emit(name, bind_g9_material_hierarchy(parts, asset_id=asset), file, category=title,
                  symbol=symbol, description="Material preset", title=f"{title} - Default" if index == 0 else None,
                  inherit_source_metadata=index != 0)

    def _default_lash_artwork(self, lashes, product):
        if product is None or lashes is None:
            return None
        for file in product.variants:
            if "lash" not in file.stem.casefold():
                continue
            try:
                if not any(art and QImageReader(str(art)).canRead() for art in original_preset_icons(file)):
                    continue
                doc = read_dson(file)
                for group, rows, owner in self._variant_materials(doc):
                    if group.keys() != {"Eyelashes"}:
                        continue
                    self._validate_variant(doc, rows, "Lashes", owner)
                    material = group["Eyelashes"]
                    key = "Cutout Opacity"
                    if (self.image(lashes, key, False) == self.image(material, key, False)
                            and lashes.channels.get(key, {}).get("value", 1) == material.channels[key].get("value", 1)):
                        return file
            except _EXPORT_ERRORS:
                continue
        return None

    def default_accessories(self, product=None):
        self.stock_accessories = StockAccessories(self.source, self.libraries, self.path)
        materials = dict(self.skin)
        for node in self.document["scene"].get("nodes", ()):
            name = unquote(node.get("id", ""))
            if name != self.source.owner and (
                "eyelash" in name.casefold() or "tear" in name.casefold()
            ):
                try:
                    materials.update(extract_surfaces(self.document, owner=name))
                except (ValueError, KeyError) as exc:
                    self.review("Accessories", name, str(exc))
        for part, (_, _, zones, _) in ATTACHMENTS.items():
            if (part in SKIN_DETAILS or not set(zones.values()) <= materials.keys()
                    or self._stock_accessory(part, materials, part)):
                continue
            artwork = self._default_lash_artwork(materials.get("Eyelashes"), product) if part == "Lashes" else None
            self.attempt("Accessories", part, self.accessory,
                         part, materials, artwork, f"Accessories/{part} - Default.duf", 0)

    def _stock_accessory(self, part, materials, label):
        stock = getattr(self, "stock_accessories", None)
        if stock is not None and (match := stock.match(part, materials)):
            self.review("Accessories", label, f"Maps match stock {match}; kept the native G9 material.")
            return True
        return False

    def _resolve_default_eyes(self):
        presets = self.report["presets"]
        default = next((name for name in presets if name.endswith("/Accessories/Eyes - Default.duf")), None)
        if default is None:
            return
        original = self.content / default
        template = read_dson(original)
        matching = None
        for name in presets:
            if name == default or self.report["preset_metadata"][name]["category"] != "Eyes":
                continue
            candidate = read_dson(self.content / name)
            if all(template.get(key) == candidate.get(key) for key in ("scene", "image_library", "material_library")):
                matching = name
                break
        self.report.setdefault("appearance_defaults", {})["Eyes"] = matching or default
        if matching is None:
            return
        original.unlink()
        for thumbnail in (original.with_suffix(".png"), original.with_suffix(".tip.png")):
            thumbnail.unlink(missing_ok=True)
        presets.remove(default)
        del self.report["preset_metadata"][default]
        self.review("Accessories", "Eyes - Default", f"Uses the same material as {Path(matching).stem}; packaged once.")

    def _body_image(self, body, prop):
        url = prop.get("image_file")
        if prop.get("image"):
            definition = body.images[unquote(prop["image"].removeprefix("#"))]
            layers = definition["map"]
            if len(layers) != 1:
                raise ValueError("The converted body join needs a single map")
            url = layers[0]["url"]
        return _inside(self.content, unquote(url).lstrip("/")) if url else None

    def _anatomy_map(self, channel, source, body, donors, grid, join, tag, anatomy_part="Anatomy"):
        authored = source.channels[channel]
        color = _color(channel, authored)
        neutral = [1, 1, 1] if color else 1
        part = self.bundle.parts[anatomy_part]
        refinements = part.get("mapping") == MALE_GRAFT_MAPPING
        if refinements:
            donors = {**donors, 2: self.skin[part["rim_body"]]}
        protection = join
        if refinements and channel not in ANATOMY_LIGHTING_MAPS and anatomy_part != MALE_ON_FEMALE_PART:
            # Color blends through the fitted source rim, not a second body overlay.
            join = None
        body_prop = body.channels.get(channel, {})
        fallback = authored.get("value", neutral)
        values = {slot: surface.channels.get(channel, {}).get("value", fallback)
                  for slot, surface in donors.items()}
        body_value = body_prop.get("value", fallback)
        gain = 1
        if not color:
            numbers = [*values.values(), body_value]
            if not all(type(v) in (int, float) and np.isfinite(v) and v >= 0 for v in numbers):
                raise ValueError("Unsupported Anatomical Elements map strength")
            gain = max(1, *numbers)

        neutral_weight = self.neutral_body_specular_weight
        body_url = body_prop.get("image_file") or ""
        if (channel == SPECULAR_WEIGHT and join is not None and neutral_weight
                and neutral_weight in (body_url, unquote(body_url)) and not body_prop.get("image")
                and all(s.channels.get(channel, {}).get("value") == body_value
                        and not has_texture(s.channels.get(channel, {})) for s in donors.values())):
            # Projecting a constant 4x4 map into UV islands introduces transparent gaps.
            return neutral_weight, body_value

        def multiplier(value):
            return _scale(value, True) if color else value / gain

        inputs = {slot: (self.image(surface, channel, color), multiplier(values[slot]))
                  for slot, surface in donors.items()}
        body_file = self._body_image(body, body_prop) if join is not None else None
        body_scale = multiplier(body_value)
        signature = (anatomy_part, channel, tuple(inputs.items()), body_file, body_scale, gain)
        if signature in self.anatomy_maps:
            return self.anatomy_maps[signature]
        size = self.map_size([*(path for path, _ in inputs.values()), body_file], grid.ids.shape[0],
                             "Anatomical Elements", "Genitalia", channel)
        if join is None or anatomy_part == MALE_ON_FEMALE_PART:
            size = max(size, grid.ids.shape[0])
        uv, ids = grid.at_size(size)
        pixels = project(uv, ids, inputs, color=color)
        if refinements:
            if self.graft_refinements is None:
                self.graft_refinements = self.bundle.anatomy_refinements(grid.ids.shape, anatomy_part)
            for layer, mix in self.graft_refinements[0]:
                _blend_graft_layer(pixels, ids, layer, mix, inputs, color=color)
        if join is not None:
            body_pixels = read_pixels(body_file, color) if body_file else None
            body_uv, mix = join
            axis = np.minimum(((np.arange(size) + .5) * len(mix) / size).astype(int), len(mix) - 1)
            for start in range(0, size, 64):
                sl = slice(start, start + 64)
                opacity = mix[axis[sl, None], axis]
                if anatomy_part == MALE_ON_FEMALE_PART:
                    opacity = np.where(ids[sl] != 0, opacity, 0)
                y, x = np.nonzero(opacity)
                if not x.size:
                    continue
                alpha = opacity[y, x, None].astype(np.float32) / 65535
                if body_pixels is None:
                    target = np.empty((len(x), 4), dtype=np.float32)
                    target[:, :3], target[:, 3] = body_scale, 1
                else:
                    target = sample(body_pixels, body_uv[axis[y + start], axis[x]])
                    target[:, :3] *= body_scale
                pixels[y + start, x] = pixels[y + start, x] * (1 - alpha) + target * alpha
        if refinements and channel in INTERNAL_CHANNELS:
            if not self.graft_field or self.graft_field[0] != size:
                _, pairs, mask = self.graft_refinements
                self.graft_field = size, prepare_internal_join(pairs, mask, size)
            field = self.graft_field[1]
            protected = None
            if protection is not None:
                opacity = protection[1]
                axis = np.minimum(((np.arange(size) + .5) * len(opacity) / size).astype(int), len(opacity) - 1)
                y, x = field[0]
                protected = opacity[axis[y], axis[x]] > 0
            if anatomy_part == MALE_ON_FEMALE_PART:
                match_internal_edge(pixels, field, protected=protected)
            else:
                match_internal_join(pixels, field, color=color, protected=protected)
        if anatomy_part == FEMALE_ON_MALE_PART and channel in INTERNAL_CHANNELS:
            if self.fitted_field is None or self.fitted_field[0] != size:
                coverage = self.bundle.fitted_anatomy_coverage(anatomy_part, grid.ids.shape)
                if size != len(coverage):
                    axis = (texel_centers(len(coverage), size) + .5).astype(np.intp)
                    coverage = coverage[axis[:, None], axis]
                body_slot, = (int(slot) for slot, region in part["slots"].items() if region == "Body")
                self.fitted_field = size, prepare_fitted_join(ids, coverage, body_slot=body_slot)
            blend_fitted_join(pixels, self.fitted_field[1])
        if anatomy_part == FEMALE_ON_MALE_PART and part.get("join_recipe") == FEMALE_ON_MALE_RECIPE:
            if self.fitted_weld is None:
                self.fitted_weld = self.bundle.fitted_anatomy_weld(anatomy_part, grid.ids.shape)
            _blend_graft_layer(pixels, ids, *self.fitted_weld, inputs, color=color, allow_constants=True)
        if channel in INTERNAL_CHANNELS and (
            (anatomy_part == "Anatomy" and self.source.uv.endswith(" Female")
             and part.get("join_recipe") == FEMALE_ANATOMY_JOIN_RECIPE)
            or (anatomy_part == FEMALE_ON_MALE_PART and part.get("join_recipe") == FEMALE_ON_MALE_RECIPE)
        ):
            slot, = (int(slot) for slot, region in part["slots"].items() if region == "Genitalia")
            source_path, scale = inputs[slot]
            if source_path is not None:
                field_key = anatomy_part, size
                if field_key not in self.female_folds:
                    coverage = self.bundle.fitted_anatomy_coverage(anatomy_part, grid.ids.shape)
                    if size != len(coverage):
                        axis = (texel_centers(len(coverage), size) + .5).astype(np.intp)
                        coverage = coverage[axis[:, None], axis]
                    self.female_folds[field_key] = prepare_female_folds(ids, coverage)
                blend_female_folds(pixels, self.female_folds[field_key], read_pixels(source_path, color),
                                   scale, color=color)
        path = self.put("Anatomical Elements", anatomy_part, f"{tag}_{channel}", pixels, color,
                        coverage_ids=ids)
        result = path, neutral if color else gain
        self.anatomy_maps[signature] = result
        return result

    def _anatomy_preset(self, file, label, index, source, *, default=False, anatomy_part="Anatomy"):
        female_cross = anatomy_part == FEMALE_ON_MALE_PART
        male_cross = anatomy_part == MALE_ON_FEMALE_PART
        part = self.bundle.parts.get(anatomy_part, {})
        if female_cross and part.get("join_recipe") not in {1, FEMALE_ON_MALE_RECIPE}:
            raise ValueError("Run Prepare Forge for the selected Genesis 8.1 Male UV layout with the stock "
                             "Genesis 8 Female AE, Female Genitalia for Male, and Genesis 9 Female AE installed.")
        if female_cross and part.get("join_recipe") == 1:
            self.review("Anatomical Elements", label,
                        "Using the older female-for-male fit. Run Prepare Forge for the registered fit.")
        if male_cross and (part.get("join_recipe"), part.get("mapping")) != (MALE_ON_FEMALE_RECIPE, MALE_GRAFT_MAPPING):
            raise ValueError("Run Prepare Forge for the selected Genesis 8.1 Female UV layout with the stock "
                             "Male Genitalia for Female and Genesis 9 Male AE installed.")
        if anatomy_part not in self.bundle.parts:
            if self.source.uv.endswith(" Female"):
                raise ValueError("No welded female graft lookup. Select a local fit and run Prepare Forge with both stock AE assets indexed.")
            raise ValueError("No matching graft lookup. Run Prepare Forge with both stock AE assets indexed.")
        route = _shader(source)
        if route != self.source.shader or self.base is None or "Body" not in self.base:
            raise ValueError("Anatomical Elements require a matching converted body shader")
        uv, ids, names = self.bundle.load(anatomy_part)
        if "Genitalia" not in names.values() or not set(names.values()) <= {"Genitalia", "Torso", "Body", "Legs"}:
            raise ValueError("Invalid Anatomical Elements donor regions")
        if female_cross and set(names.values()) != {"Genitalia", "Body"}:
            raise ValueError("The female-for-male atlas needs both graft and male body donors.")
        if male_cross and (set(names.values()) != {"Genitalia"} or part.get("rim_body") != "Body"):
            raise ValueError("The male-for-female atlas needs the stock graft and a female Body rim donor.")
        donors = {slot: source if name == "Genitalia" else self.skin[name] for slot, name in names.items()}
        grid = TransferGrid(uv, ids)
        join = None if female_cross else self.bundle.anatomy_join(ids.shape, anatomy_part)
        authored = {name for name, channel in source.channels.items() if has_texture(channel)}
        if "diffuse" not in authored:
            raise ValueError("Anatomical Elements require an authored Base Color map")
        body = self.base["Body"]
        compatible_lighting = compatible_skin_lighting(body, source)
        requested = authored.copy()
        if compatible_lighting:
            # Male atlases have a G9 Body lookup. The fitted female atlas can
            # instead sample the authored body map at its existing donor slots.
            requested.update(key for key in ANATOMY_LIGHTING_MAPS if key in source.channels and (
                (join is not None and has_texture(body.channels.get(key, {})))
                or (join is None and any(has_texture(s.channels.get(key, {}))
                    for slot, s in donors.items() if names[slot] != "Genitalia"))))
        maps, values = {}, {}
        for channel in sorted(requested):
            if channel not in ANATOMY_MAPS:
                self.review("Anatomical Elements", label, "Map not transferred; no verified graft calibration for this channel.", channel)
                continue
            channel_join = None if channel in ANATOMY_LIGHTING_MAPS and not compatible_lighting else join
            try:
                maps[channel], values[channel] = self._anatomy_map(
                    channel, source, body, donors, grid, channel_join, f"Graft{index}", anatomy_part,
                )
            except (ValueError, KeyError) as exc:
                if channel == "diffuse":
                    raise
                self.review("Anatomical Elements", label, str(exc), channel)
        surface = (rebind_iray_uber(source, {k: v for k, v in maps.items() if k in authored},
                                    omit_maps=frozenset(authored - maps.keys()))
                   if route == UBER else rebind_pbr_skin(source, maps, native_detail=False))
        for channel, value in values.items():
            surface.channels[channel].update(value=value, image_file=maps[channel],
                                             default_image_gamma=0 if _color(channel, source.channels[channel]) else 1)
        match_skin_lighting(body, surface)
        if authored & OVERLAY_CHANNELS:
            surface.channels.setdefault(OVERLAY_WEIGHT, {})["value"] = 0
        female = female_cross or (not male_cross and self.source.uv.endswith(" Female"))
        owner = G9_FEMALE_ANATOMY if female else G9_MALE_ANATOMY
        leaf = ("Male Full Mat.duf" if male_cross else "Full Mat.duf") if default else Path(label).name
        name = "Anatomical Elements/" + leaf
        asset = self.asset(name)
        controls = [] if owner != G9_MALE_ANATOMY else [
            anim.get("keys", ()) for anim in read_dson(file)["scene"].get("animations", ())
            if unquote(anim.get("url", "")).endswith("#CTRLUncircumcisedHD:?value/value")
        ]
        shape = (controls[0][0][1] if len(controls) == 1 and len(controls[0]) == 1
                 and controls[0][0][0] == 0 and type(controls[0][0][1]) is bool else None)
        if route == PBR and body.channels.get("Detail Enable", {}).get("value") is True:
            detail = native_graft_detail(female=female, uncircumcised=shape)
            if detail:
                atlas = detail["Detail Normal Map"]["image_file"].lstrip("/")
                if any((root / atlas).is_file() for root in self.libraries):
                    surface.channels.update(detail)
                else:
                    self.review("Anatomical Elements", label, "Installed G9 detail atlas not found.", "Detail Normal Map")
        preset = (build_g9_iray_uber_preset({"Genitalia": surface}, asset_id=asset) if route == UBER else
                  build_g9_skin_preset({"Genitalia": surface}, {"Genitalia": "Genitalia"},
                                       asset_id=asset, detail_mode="original"))
        if shape is not None:
            preset = with_g9_male_anatomy_shape(preset, uncircumcised=shape, hierarchical=True)
        else:
            if controls:
                self.review("Anatomical Elements", label, "Unsupported male shape switch; the fitted G9 shape is left unchanged.")
            preset = bind_g9_material_hierarchy({owner: preset}, asset_id=asset)
        self.emit(name, preset, file, category="Anatomical Elements", symbol="Mat" if default else "AE", description=route,
                  inherit_source_metadata=not default)
        # A named preset with the same graft and skin maps is the upgrade path,
        # even when it also selects a shape or enables native detail.
        self.anatomy_presets[asset.lstrip("/")] = (
            default, owner, maps["diffuse"], maps.get("Translucency Color"),
        )

    def prune_anatomy_fallbacks(self):
        presets = self.report["presets"]
        rows = {path: variant for path, variant in self.anatomy_presets.items() if path in presets}
        named = {v[1:] for v in rows.values() if not v[0]}
        for path, variant in rows.items():
            if not variant[0] or variant[1:] not in named:
                continue
            file = self.content / path
            for suffix in (".duf", ".png", ".tip.png"):
                file.with_suffix(suffix).unlink(missing_ok=True)
            presets.remove(path)
            self.report["preset_metadata"].pop(path)

    def default_anatomy(self):
        female = self.source.uv.endswith(" Female")
        defaults = [("Genesis8FemaleGenitalia" if female else "G8MGenitalia", "Anatomy", "Default")]
        if female and self.source.generation == "G8.1":
            defaults.append(("G8MGenitalia", MALE_ON_FEMALE_PART, "Male Default"))
        nodes = {unquote(n["id"]): n for n in self.document["scene"].get("nodes", ())}
        for owner, part, label in defaults:
            if owner in nodes:
                self.attempt("Anatomical Elements", label, self._default_anatomy, nodes[owner], owner, part, label)

    def _default_anatomy(self, node, owner, part, label):
        material = extract_surfaces(self.document, owner=owner).get("Genitalia")
        if material is None or not has_texture(material.channels.get("diffuse", {})):
            return
        geometries = {unquote(g["id"]) for g in node.get("geometries", ())}
        rows = [row for row in self.document["scene"].get("materials", ())
                if unquote(row.get("geometry", "")).removeprefix("#") in geometries]
        self._validate_variant(self.document, rows, part, owner)
        self._anatomy_preset(self.preset, label, 0, material, default=True, anatomy_part=part)

    def _validate_variant(self, doc, rows, part, owner=None):
        scene = doc.get("scene", {})
        nodes = {unquote(n["id"]): n for n in scene.get("nodes", ())}
        geometry_owners = {unquote(g["id"]): name for name, node in nodes.items()
                           for g in node.get("geometries", ())}
        gender = self.source.uv.rsplit(" ", 1)[1]
        expected = (self.source.generation, gender.casefold())
        cross = _CROSS_GRAFTS.get(part)
        role = "Anatomy" if cross else part if part in {"Lashes", "Tear", "Anatomy"} else "Figure"
        if cross:
            body_gender, graft_gender, _ = cross
            node = nodes.get(owner, {})
            parent = nodes.get(unquote(node.get("parent", "")).removeprefix("#"), {})
            selection_only = part == MALE_ON_FEMALE_PART and owner is None and not nodes
            if (expected != ("G8.1", body_gender) or (not selection_only
                    and _variant_target(parent.get("url") or parent.get("id")) != (*expected, "Figure"))):
                raise ValueError(f"The {graft_gender}-for-{body_gender} graft preset must target Genesis 8.1 {gender}.")
        stock_assets = set()

        def check(reference, target_role):
            target = _variant_target(reference)
            required = ("G8", gender.casefold()) if target_role == "Anatomy" else expected
            if cross and target_role == "Anatomy":
                required = ("G8", cross[1])
            if target is not None and (target[:2] != required or target[2] != target_role):
                raise ValueError(f"Variant target {reference} is incompatible with {expected[0]} {gender} ({part})")
            path = unquote(reference or "").partition("#")[0]
            if target is not None and target_role == role and path.casefold().startswith("/data/"):
                stock_assets.add(path)

        def check_owner(name):
            node = nodes.get(name)
            if node is None:
                check(name, role)
                return
            url = node.get("url")
            check(url if _variant_target(url) is not None else name, role)
            if role != "Figure" and node.get("parent"):
                parent = unquote(node["parent"]).removeprefix("#")
                url = nodes.get(parent, {}).get("url")
                check(url if _variant_target(url) is not None else parent, "Figure")

        references = {unquote(row.get("geometry") or "").removeprefix("#") for row in rows} - {""}
        animations = list(_material_animations(scene))
        if owner is not None:
            check_owner(owner)
            animations = [(target, address) for target, address in animations
                          if target in {owner, "", "name://@selection"}]
        else:
            references.update(target for target, _ in animations if target not in {"", "name://@selection"})
            if not references and nodes:
                if len(nodes) != 1:
                    raise ValueError("Variant does not identify a single material target")
                references.update(nodes)
            for ref in sorted(references):
                check_owner(geometry_owners.get(ref, ref))
        geometries = [geo for name, node in nodes.items() for geo in node.get("geometries", ())
                      if unquote(geo["id"]) in references or not rows and name in (references | {owner})]
        for geo in geometries:
            url = geo.get("url", "")
            # A local geometry alias under a validated owner is not a figure ID.
            selection_alias = (owner is not None and
                               unquote(url).rstrip(":") == f"name://@selection#geometries/{unquote(geo['id'])}")
            if url and unquote(url).casefold() != "#geometry" and not selection_alias:
                check(url, role)

        uv_assignments = set()
        eye_assignments = {}

        def remember_eye_uv(region, url):
            native = self.source.generation == "G8.1"
            layouts = {_uv(gender, native).casefold(): f"Base {'8.1 ' if native else ''}{gender}"}
            if native:
                layouts[_uv(gender, False).casefold()] = f"Base {gender}"
            value = layouts.get(unquote(url).casefold())
            if not value or eye_assignments.get(region, value) != value:
                raise ValueError(f"{region}: UV does not match the verified eye layouts: {url}")
            eye_assignments[region] = value

        active_animations = set(animations)
        for row in scene.get("animations", ()):
            for target, address in _material_animations({"animations": (row,)}):
                if (target, address) not in active_animations or not re.match(
                    r"uv_set(?:/|$)", address.partition(":?")[2], re.IGNORECASE
                ):
                    continue
                keys = row.get("keys", ())
                if (len(keys) != 1 or len(keys[0]) != 2 or keys[0][0] != 0
                        or not isinstance(keys[0][1], str) or not keys[0][1]):
                    raise ValueError("Animated variant UV assignments are not supported")
                if part == "Eyes":
                    region = address.partition(":?")[0]
                    if region in EYE_REGIONS:
                        remember_eye_uv(region, keys[0][1])
                else:
                    uv_assignments.add(unquote(keys[0][1]).casefold())
        library = {unquote(row["id"]): row for row in doc.get("material_library", ())}
        if not rows and owner is None:
            rows = tuple(library.values())
        authored = uv_assignments
        for row in (*geometries, *rows):
            regions = EYE_REGIONS.intersection(row.get("groups", ())) if part == "Eyes" else ()
            seen = set()
            while row:
                if row.get("uv_set"):
                    url = unquote(row["uv_set"]).casefold()
                    if part == "Eyes":
                        for region in regions:
                            if region not in eye_assignments:
                                remember_eye_uv(region, url)
                    else:
                        authored.add(url)
                ref = unquote(row.get("url", ""))
                if not ref.startswith("#") or ref in seen:
                    break
                seen.add(ref)
                row = library.get(ref[1:])
        if part == "Eyes":
            return eye_assignments
        if not authored:
            if cross:
                raise ValueError(f"The preset does not explicitly identify the stock {cross[1]}-for-{cross[0]} graft UV.")
            if role == "Anatomy" and (owner is None or _variant_target(owner) is None):
                raise ValueError("Anatomical Elements preset does not identify a stock graft UV")
            return  # Selection-only presets inherit the selected source's layout.
        if role == "Figure":
            allowed = {_uv(gender, self.source.uv.startswith("Base 8.1")).casefold()}
        elif role == "Anatomy":
            asset = cross[2] if cross else ANATOMICAL_ASSETS[1 if gender == "Male" else 0]
            stock = asset.files[1]
            allowed = {("/" + stock.as_posix() + "#default").casefold()}
        else:
            # Fitted lashes and tears have their own stock UVs, not the skin UV.
            allowed = set()
            if role == "Lashes":
                g81 = self.source.generation == "G8.1"
                folder = f"{gender}{' 8_1' if g81 else ''} Eyelashes"
                filename = f"Genesis8{'_1' if g81 else ''}{gender}Eyelashes.dsf"
                stock_assets.add(f"/data/DAZ 3D/Genesis 8/{folder}/{filename}")
            for asset in stock_assets:
                paths = (_inside(root, asset.lstrip("/")) for root in self.libraries)
                if path := next((p for p in paths if p.is_file()), None):
                    for geometry in read_dson(path).get("geometry_library", ()):
                        if url := unquote(geometry.get("default_uv_set") or ""):
                            allowed.add((asset + url if url.startswith("#") else url).casefold())
        if len(authored) != 1 or not authored <= allowed:
            raise ValueError(f"Variant UV does not match the verified {part} transfer: {', '.join(sorted(authored))}")

    def _variant_materials(self, doc):
        scene = doc.get("scene", {})
        rows = scene.get("materials", ())
        if doc.get("asset_info", {}).get("type") == "preset_hierarchical_material":
            animated = {target for target, _ in _material_animations(scene)}
            for node in scene.get("nodes", ()):
                owner = unquote(node["id"])
                geometries = {unquote(g["id"]) for g in node.get("geometries", ())}
                selected = [r for r in rows if unquote(r.get("geometry") or "").removeprefix("#") in geometries]
                if selected or owner in animated:
                    yield extract_surfaces(doc, owner=owner), selected, owner
        else:
            yield extract_surfaces(doc), rows, None

    def _accessory_variant(self, doc, file, label, index):
        planned = []
        for group, rows, owner in self._variant_materials(doc):
            for part, allowed in VARIANT_SURFACES.items():
                required = set(ATTACHMENTS[part][2].values())
                if (group.keys() <= allowed and group.keys() & required
                        and required <= self.skin.keys() | group.keys()):
                    eye_uvs = self._validate_variant(doc, rows, part, owner)
                    planned.append((part, group, eye_uvs))
                    break
        if not planned:
            raise ValueError("Needs a separate material pass (e.g. shell, graft, volume, brow, or shader makeup).")
        for position, (part, group, eye_uvs) in enumerate(planned, 1):
            materials = dict(self.skin)
            for key, patch in group.items():
                donor = deepcopy(materials.get(key, SurfaceMaterial()))
                for ch, prop in patch.channels.items():
                    prop = deepcopy(prop)
                    if prop.get("image"):
                        ref = unquote(prop["image"].removeprefix("#"))
                        alias = "variant-" + ref
                        while alias in donor.images:
                            alias = "variant-" + alias
                        donor.images[alias] = patch.images[ref]
                        prop["image"] = "#" + alias
                    _update_channel(donor.channels.setdefault(ch, {}), prop)
                materials[key] = donor
            parent = Path("Accessories") / part
            if part == "Tear" and self._stock_accessory(part, materials, label):
                continue
            if len(planned) > 1:
                parent /= f"{part} {position}"
            self.accessory(part, materials, file, (parent / Path(label).name).as_posix(), f"{index}_{position}",
                           edits={n: patch.channels for n, patch in group.items()}, eye_uvs=eye_uvs)

    def _head_wearable_variant(self, file, label, groups):
        if len(groups) != 1:
            return False
        group, _, owner = groups[0]
        if not group or any(_shader(surface) != UBER for surface in group.values()):
            return False
        candidates = [item for item in self.head_wearables if group.keys() <= item[4]
                      and (owner == item[0] if owner is not None else
                           PurePosixPath(label).parent.parent == PurePosixPath(item[3]).parent
                           and ("brow" in file.stem.casefold() if item[1] == "Eyebrows" else
                                "beard" in file.stem.casefold()))]
        if len(candidates) != 1:
            return False
        target, role, source, source_label, _ = candidates[0]

        def rebase(url):
            image = self.path(url)
            with image.open("rb") as stream:
                token = hashlib.file_digest(stream, "sha256").hexdigest()[:24]
            destination = self.content / "Runtime/Textures/DazForge" / self.title / "Fitted Attachments"
            destination.mkdir(parents=True, exist_ok=True)
            destination /= token + image.suffix.lower()
            if not destination.exists():
                shutil.copyfile(image, destination)
            return "/" + destination.relative_to(self.content).as_posix()

        surfaces = {}
        for name, material in group.items():
            props, images = {}, {}
            for key in ("diffuse", "Cutout Opacity", "Translucency Color", "Translucency Weight"):
                if key not in material.channels:
                    continue
                prop = deepcopy(material.channels[key])
                if prop.get("image_file"):
                    prop["image_file"] = rebase(prop["image_file"])
                if prop.get("image"):
                    ref = unquote(prop["image"].removeprefix("#"))
                    image = deepcopy(material.images[ref])
                    for layer in image.get("map", ()):
                        if set(layer) - {*LAYER_DEFAULTS, "url", "operation", "transparency", "label"}:
                            raise ValueError("The attachment image has unsupported nested layers")
                        if layer.get("url"):
                            layer["url"] = rebase(layer["url"])
                    images[ref] = image
                props[key] = prop
            surfaces[name] = SurfaceMaterial(channels=props, slots=material.slots, images=images)
        name = f"Fitted Attachments/{role}/{Path(label).name}"
        asset = self.asset(name)
        patch = self._accessory_document(surfaces, asset)
        _, fitted_target = wearable_target(self.title, source_label, target, role)
        self.emit(name, bind_g9_material_hierarchy({fitted_target: patch}, asset_id=asset,
                                                  fitted_owners=frozenset({fitted_target})),
                  file, category=role, symbol="BROWS" if role == "Eyebrows" else "BEARD")
        entry = self.report.setdefault("fitted_materials", {}).setdefault(target, {
            "role": role, "source": str(source), "label": source_label, "presets": [],
        })
        entry["presets"].append(self.report["presets"][-1])
        return True

    def _overlay_variant(self, doc, file, label, index):
        self._validate_variant(doc, doc.get("scene", {}).get("materials", ()), "Overlay")
        self.layered(file, doc, index, label)

    def _variant_channel(self, zone, key, primary, donors, reference, grid, tag):
        color = _color(key, primary.channels.get(key, {}))
        original = self.base[zone]
        def sources(group):
            return {slot: (self.image(s, key, color), s.channels.get(key, {}).get("value"))
                    for slot, (_, s) in group.items()}

        paths = sources(donors)
        if key in SSS_VARIANT_CHANNELS and all(path is None for path, _ in paths.values()):
            value = primary.channels.get(key, {}).get("value")
            if value is not None and all(other is None or other == value for _, other in paths.values()):
                return {"value": value}
            raise ValueError(f"{zone}: conflicting regional values for {key}")
        unchanged = paths == sources(reference)
        if unchanged and key in original.channels:
            prop = original.channels[key]
            patch = {k: deepcopy(prop[k]) for k in ("value", "default_image_gamma", "image_file") if k in prop}
            if prop.get("image"):
                image = original.images[unquote(prop["image"].removeprefix("#"))]
                patch["image_file"] = image["map"][0]["url"]
            return patch
        if key == "Normal Map" and not any(path for path, _ in paths.values()):
            return {"value": 0, "image_file": None}
        pixels, value, ids = self._project_channel(
            self.source.shader, zone, key, primary, donors, grid, bake=True,
        )
        patch = {"value": value, "image_file": None}
        if pixels is not None:
            if key == "Normal Map":
                if not self.bundle.parts[zone].get("normal_transform") or not all(path for path, _ in paths.values()):
                    raise ValueError(f"{zone}: variant needs a calibrated normal map on every donor region")
                pixels = self.bundle.transform_normals(zone, pixels, ids, native_shape=grid.ids.shape)
                ids = self._repair_skin_gaps(self.source.shader, zone, key, pixels, ids)
            patch["type"] = "color" if color else "float"
            patch["default_image_gamma"] = 0 if color else 1
            patch["image_file"] = self.put(UBER, zone, f"{tag}{key}", pixels, color,
                                           coverage_ids=ids if key != "Normal Map" else None)
        return patch

    def _normal_reset_variant(self, doc, file, label, groups):
        if self.source.shader != PBR:
            raise ValueError("The normal-map reset needs a matching PBR Skin base preset")
        skin = {}
        for group, rows, owner in groups:
            self._validate_variant(doc, rows, "Skin", owner)
            skin.update((name, surface) for name, surface in group.items() if name in SOURCE_SKIN_SURFACES)
        for name, edit in skin.items():
            if name not in self.skin or any(not _same_detail_edit(self.skin[name], edit, key)
                                            for key in edit.channels):
                raise ValueError(f"{name}: normal-map variant differs from the base skin and needs a verified transfer")

        # Restore the converted detail bindings, not the source UV maps or any color channels.
        output = {}
        for zone, material in self.base.items():
            donors = {zone}
            if zone == "Head":
                donors |= {"Face", "Lips", "Ears", "EyeSocket"}
            elif zone == "Body":
                donors.add("Torso")
            keys = set().union(*(skin[name].channels.keys() for name in donors & skin.keys()))
            if keys:
                channels = {key: deepcopy(material.channels[key]) for key in sorted(keys & material.channels.keys())}
                if channels:
                    output[zone] = SurfaceMaterial(channels=channels, images=material.images)
        if not output:
            raise ValueError("No matching converted G9 skin detail bindings to reset")
        name = self._skin_variant_name(label, "Skin Variants")
        preset = build_g9_material_preset(output, {zone: zone for zone in output},
                                          asset_id=self.asset(name), shader_url=None)
        self.emit(name, preset, file, category="Skin Variant", symbol="SKIN", description=self.source.shader)

    @staticmethod
    def _skin_variant_name(label, folder):
        parts = Path(label).parts
        renderer_at = next((i + 1 for i, part in enumerate(parts) if part.casefold() == "iray"), 0)
        return (Path(folder) / Path(*parts[renderer_at:])).as_posix()

    def _skin_variant(self, doc, file, label, index, groups, graft_settings=None):
        patched = dict(self.skin)
        edits = {}
        supported = PBR_VARIANT_CHANNELS if self.source.shader == PBR else IRAY_VARIANT_CHANNELS
        for group, rows, owner in groups:
            self._validate_variant(doc, rows, "Skin", owner)
            for name, override in group.items():
                donor = deepcopy(self.skin[name])
                keys = override.channels.keys() & supported
                for key in keys:
                    prop = deepcopy(override.channels[key])
                    if prop.get("image"):
                        ref = unquote(prop["image"].removeprefix("#"))
                        alias = "variant-" + ref
                        while alias in donor.images:
                            alias = "variant-" + alias
                        donor.images[alias] = override.images[ref]
                        prop["image"] = "#" + alias
                    _update_channel(donor.channels.setdefault(key, {}), prop)
                patched[name] = donor
                edits[name] = keys
        if not any(edits.values()):
            raise ValueError("No supported skin property edits")

        output = {}
        for zone in ("Head", "Body", "Arms", "Legs"):
            primary = "Face" if zone == "Head" else "Torso" if zone == "Body" and self.source.generation == "G8" else zone
            related = {primary}
            if zone == "Head":
                related.update(("Lips", "Ears", "EyeSocket"))
            keys = set().union(*(edits.get(name, set()) for name in related))
            if not keys:
                continue
            uv, ids, names = self.bundle.load(zone)
            grid = TransferGrid(uv, ids)
            donors = self._skin_donors(zone, names, primary, patched)
            reference = self._skin_donors(zone, names, primary)
            channels = {}
            if keys & OVERLAY_CHANNELS:
                channels.update(self._overlay_patches(zone, donors, grid, f"Variant{index}_"))
            for key in sorted(keys & MAKEUP_SWITCHES):
                values = {patched[name].channels[key].get("value") for name in related if key in edits.get(name, ())}
                if len(values) != 1 or type(next(iter(values))) is not bool:
                    raise ValueError(f"{zone}: conflicting regional makeup switches for {key}")
                channels[key] = {"value": values.pop()}
            for key in sorted(keys - OVERLAY_CHANNELS - MAKEUP_SWITCHES):
                channels[key] = self._variant_channel(zone, key, patched[primary], donors, reference, grid,
                                                      f"Variant{index}_")
            output[zone] = SurfaceMaterial(channels=channels, slots={"diffuse": "diffuse"})
        makeup = any(keys & MAKEUP_CHANNELS for keys in edits.values())
        name = self._skin_variant_name(label, "Makeup" if makeup else "Skin Variants")
        asset = self.asset(name)
        preset = build_g9_material_preset(output, {z:z for z in output}, asset_id=asset, shader_url=None)
        if graft_settings:
            owner = G9_FEMALE_ANATOMY if self.source.uv.endswith(" Female") else G9_MALE_ANATOMY
            graft = SurfaceMaterial(channels=graft_settings)
            patch = build_g9_material_preset({"Genitalia": graft}, {"Genitalia": "Genitalia"},
                                            asset_id=asset, shader_url=None)
            preset = bind_g9_material_hierarchy({G9_FIGURE: preset, owner: patch}, asset_id=asset)
        self.emit(name, preset, file, category="Skin Variant", symbol="SKIN", description=self.source.shader)

    def _variant_anatomy_part(self, doc, rows, owner):
        if self.source.generation != "G8.1":
            return "Anatomy"
        target = _variant_target(owner)
        if self.source.uv.endswith(" Male") and target == ("G8", "female", "Anatomy"):
            return FEMALE_ON_MALE_PART
        if not self.source.uv.endswith(" Female"):
            return "Anatomy"
        if target == ("G8", "male", "Anatomy"):
            return MALE_ON_FEMALE_PART
        if owner is None:
            expected = ("/" + G81_MALE_AE_FOR_FEMALE.files[1].as_posix() + "#default").casefold()
            if any(unquote(row.get("uv_set") or "").casefold() == expected for row in rows):
                return MALE_ON_FEMALE_PART
            for anim in doc["scene"].get("animations", ()):
                url, keys = unquote(anim.get("url") or "").casefold(), anim.get("keys", ())
                if (url == "name://@selection#materials/genitalia:?uv_set" and len(keys) == 1
                        and len(keys[0]) == 2 and keys[0][0] == 0 and isinstance(keys[0][1], str)
                        and unquote(keys[0][1]).casefold() == expected):
                    return MALE_ON_FEMALE_PART
        return "Anatomy"

    def _find_fitted_wearables(self, product):
        if product is None:
            return
        for path, label in product.variant_labels:
            if "materials" in (segment.casefold() for segment in Path(label).parts[:-1]):
                continue
            if not any(word in path.stem.casefold() for word in ("beard", "brow")):
                continue
            try:
                for name, surfaces in head_wearable_owners(label, read_dson(path)).items():
                    self.fitted_wearables.setdefault(name, []).append((path, label, surfaces))
            except _EXPORT_ERRORS:
                continue

    def _fitted_attachment_variant(self, doc, file, label, groups):
        if len(groups) != 1:
            return False
        group, _, owner = groups[0]
        if not group or not owner:
            return False
        category = _head_wearable_role(owner, group)
        if category is None or any(_shader(material) != UBER for material in group.values()):
            return False
        wearables = self.fitted_wearables.get(owner, ())
        supported = len(wearables) == 1 and {name.casefold() for name in group} <= wearables[0][2]
        if len(group) > 1 and not supported:
            return False
        nodes = {unquote(row["id"]): row for row in doc["scene"].get("nodes", ())}
        node = nodes.get(owner, {})
        parent = nodes.get(unquote(node.get("parent", "")).removeprefix("#"), {})
        reference = parent.get("url", "")
        try:
            expected = (self.source.generation, self.source.uv.rsplit(" ", 1)[1].casefold(), "Figure")
            if not reference or _variant_target(reference) != expected:
                return False
        except ValueError:
            return False
        if unquote(node.get("url", "")).rstrip(":") != f"name://@selection/{owner}":
            return False
        if not self.include_attachment_materials:
            self.review("Fitted Attachments", label, "Excluded from the materials-only export.")
            return True

        def rebase(url):
            source = self.path(url)
            with source.open("rb") as stream:
                fingerprint = hashlib.file_digest(stream, "sha256").hexdigest()
            destination = self.textures / "Fitted Attachments" / (fingerprint[:24] + source.suffix.lower())
            destination.parent.mkdir(exist_ok=True)
            if not destination.exists():
                shutil.copyfile(source, destination)
            return "/" + destination.relative_to(self.content).as_posix()

        def rebase_images(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if key == "url":
                        value[key] = rebase(child)
                    else:
                        rebase_images(child)
            elif isinstance(value, list):
                for child in value:
                    rebase_images(child)

        surfaces = {}
        for surface_name, material in group.items():
            channels = {key: deepcopy(prop) for key, prop in material.channels.items()
                        if key in {"diffuse", "Cutout Opacity"}}
            images = {}
            for prop in channels.values():
                if prop.get("image_file"):
                    prop["image_file"] = rebase(prop["image_file"])
                if ref := prop.get("image"):
                    key = unquote(ref.removeprefix("#"))
                    images[key] = deepcopy(material.images[key])
                    rebase_images(images[key])
            if not channels:
                return False
            surfaces[surface_name] = SurfaceMaterial(channels=channels, slots=material.slots, images=images)
        name = (Path("Fitted Attachments") / owner / Path(label).name).as_posix()
        preset = build_g9_material_preset(surfaces, {name: name for name in surfaces},
                                          asset_id=self.asset(name), shader_url=None)
        if supported:
            preset = bind_g9_material_hierarchy({owner: preset}, asset_id=self.asset(name),
                                               fitted_owners=frozenset({owner}))
            self.review("Fitted Attachments", label, f"Fit {wearables[0][1]} to Genesis 9 in DAZ and select Genesis 9. "
                        f"The hierarchical preset targets {owner} with its original UVs.")
        else:
            self.review("Fitted Attachments", label, f"Select the fitted {owner} attachment itself. Keeps its original UVs.")
        self.emit(name, preset, file, category=category, symbol="MAT", description="Original fitted attachment")
        if supported:
            path, label, _ = wearables[0]
            row = self.report.setdefault("fitted_materials", {}).setdefault(owner, {
                "source": str(path), "label": label, "role": category, "presets": [],
            })
            row["presets"].append(self.report["presets"][-1])
        return True


    def _material_variant(self, doc, file, label, index):
        groups = list(self._variant_materials(doc))
        if any(_is_pbr_normal_reset(group) for group, _, _ in groups) and all(
            surface.channels.keys() <= NATIVE_DETAIL_CHANNELS
            for group, _, _ in groups for surface in group.values()
        ):
            self._normal_reset_variant(doc, file, label, groups)
            return
        if self._head_wearable_variant(file, label, groups):
            return
        grafts = [(group, rows, owner) for group, rows, owner in groups if group.keys() == {"Genitalia"}
                  and has_texture(group["Genitalia"].channels.get("diffuse", {}))]
        for group, rows, owner in grafts:
            part = self._variant_anatomy_part(doc, rows, owner)
            self._validate_variant(doc, rows, part, owner)
            self._anatomy_preset(file, label, index, group["Genitalia"], anatomy_part=part)
        if grafts:
            groups = [entry for entry in groups if entry not in grafts]
            if not groups:
                return
        skin = [(group, rows, owner) for group, rows, owner in groups if group and group.keys() <= SOURCE_SKIN_SURFACES
                and set(group) <= self.skin.keys()
                and all(_shader(patch) in {None, self.source.shader} for patch in group.values())]
        if skin:
            graft_settings = None
            handled = list(skin)
            if any("/Anatomical Elements/" in path for path in self.report["presets"]):
                for entry in groups:
                    group, rows, owner = entry
                    if group.keys() != {"Genitalia"} or owner is None:
                        continue
                    channels = group["Genitalia"].channels
                    value = channels.get("Translucency Weight", {}).get("value")
                    scalar_sss = (self.source.shader == PBR and channels and channels.keys() <= SSS_VARIANT_CHANNELS
                                  and all("value" in prop and not has_texture(prop) for prop in channels.values()))
                    weight_only = channels.keys() == {"Translucency Weight"} and type(value) in (int, float) and 0 <= value <= 1
                    if scalar_sss or weight_only:
                        try:
                            self._validate_variant(doc, rows, "Anatomy", owner)
                        except ValueError:
                            continue
                        graft_settings = {key: {"value": prop["value"]} for key, prop in channels.items()}
                        handled.append(entry)
                        break
            self._skin_variant(doc, file, label, index, skin, graft_settings)
            skipped = sorted({surface for group, rows, owner in groups
                              if (group, rows, owner) not in handled for surface in group})
            if skipped:
                self.review(self.source.shader, label, "Converted skin only; unsupported separate surfaces: " + ", ".join(skipped))
            return
        if not self._fitted_attachment_variant(doc, file, label, groups):
            self._accessory_variant(doc, file, label, index)

    def variants(self, variants_folder, product=None, product_roots=(), progress=lambda message: None):
        self._find_fitted_wearables(product)
        if product is not None:
            if self.include_head_wearables:
                self.head_wearables = discover_head_wearables(product, self.libraries)
            labels = {path.resolve(): label for path, label in product.variant_labels}
            entries = ((_variant_label(p, labels, product_roots), p) for p in product.variants)
        elif variants_folder is not None:
            entries = ((p.relative_to(variants_folder).as_posix(), p) for p in sorted(variants_folder.rglob("*.duf")))
        else:
            self.review("Accessories", "Variants", "No variant folder selected. Separate presets were not converted.")
            return
        entries = tuple(entries)
        labels_to_check = [label for label, _ in entries]
        if product is not None:
            labels_to_check.extend(c.label for c in product.skins)
        equivalents = {key for renderer, key in map(_renderer_variant, labels_to_check) if renderer == "iray"}
        skipped = []
        for index, (label, file) in enumerate(entries, 1):
            if file.resolve() == self.preset:
                continue
            renderer, key = _renderer_variant(label)
            if renderer == "3delight" and key in equivalents:
                skipped.append(label)
                continue
            progress(f"Checking {file.stem}")
            try:
                doc = read_dson(file)
            except _EXPORT_ERRORS as exc:
                self.review("Accessories", label, str(exc))
                continue
            if doc.get("asset_info", {}).get("type") == LIE_PRESET_TYPE:
                self.attempt("Overlays", label, self._overlay_variant, doc, file, label, index)
            elif renderer == "3delight":
                self.review("Legacy", label, "Not exported: no matching Iray preset; 3Delight materials are not translated.")
            else:
                self.attempt("Materials", label, self._material_variant, doc, file, label, index)
        self.report["skipped_3delight_with_iray"] = sorted(skipped)


def convert_character(
    preset: Path, daz_library: Path, transfer_folder: Path | None, output: Path, *,
    character_name: str, include_pbr: bool = False, confirmed_uv: str | None = None,
    variants_folder: Path | None = None, product_dsx: Path | None = None,
    character_product: "CharacterProduct | None" = None, progress=lambda message: None,
    build_archive: bool = True,
    preset_folders: tuple[str, ...] = (), texture_folder: str = "", skin_label: str = "",
    skin_only: bool = False, check_cancel=no_cancel,
    batch_textures: BatchSkinTextures | None = None, alternate_transfers: PreparedTransfer = None,
    max_texture_quality: bool = False, include_attachment_materials: bool = True,
) -> ConversionResult:
    """Write a private archive and editable review report; never write into a source library."""
    check_cancel()
    if batch_textures is not None and build_archive:
        raise ValueError("Batch textures can only be used when building a combined material package")
    if skin_only:
        variants_folder = None
    preset, daz_library, output = preset.resolve(), daz_library.resolve(), output.resolve()
    if preset.suffix.casefold() != ".duf" or not preset.is_file():
        raise ValueError("Select an existing .duf skin preset")
    if not daz_library.is_dir() or not output.is_dir() or (variants_folder and not variants_folder.is_dir()):
        raise ValueError("Select existing DAZ, variant (if supplied), and export folders")
    if product_dsx is not None and character_product is not None:
        raise ValueError("Select either a product DSX or an inspected character product, not both")
    product = character_product
    if product_dsx is not None:
        from .product import load_character_product

        product = load_character_product(product_dsx)
    product_roots = ()
    if product is not None:
        if variants_folder is not None or not any(c.path.resolve() == preset for c in product.skins):
            raise ValueError("Select a full-skin preset from this DSX product")
        product_roots = tuple(dict.fromkeys(root.resolve() for root in (*product.roots, product.root)))
    source_root = max((root for root in product_roots if preset.is_relative_to(root)),
                      key=lambda root: len(root.parts), default=_source_library(preset))
    source_roots = (source_root, *product_roots) if source_root is not None else product_roots
    if any(output.is_relative_to(root) for root in (*source_roots, daz_library)):
        raise ValueError("Choose an export folder outside the source and DAZ libraries")
    if variants_folder and output.is_relative_to(variants_folder.resolve()):
        raise ValueError("Choose an export folder outside the variant folder")
    title = g9_character_name(character_name)
    if (re.search(r'[\\/:*?"<>|\x00-\x1f]', title) or title in {".", ".."} or
            title.rstrip(" .") != title or len(title) > 85):
        raise ValueError("The character name cannot be used as an export folder name")
    for part in preset_folders + tuple(part for part in (texture_folder, skin_label) if part):
        if not part or part.rstrip(" .") != part or re.search(r'[\\/:*?"<>|\x00-\x1f]', part):
            raise ValueError("Invalid material group folder name")
    doc = read_dson(preset)
    source = inspect_skin(doc, confirmed_uv)
    bundle = TransferBundle(transfer_folder or BUNDLED_TRANSFERS, source)
    supplemental = None
    if transfer_folder is not None and ATTACHMENTS.keys() - bundle.parts.keys():
        if has_bundled_transfers(BUNDLED_TRANSFERS, source):
            candidate = TransferBundle(BUNDLED_TRANSFERS, source)
            if candidate.manifest != bundle.manifest:
                bundle.use_attachment_bundle(candidate)
                if bundle._supplemented:
                    supplemental = candidate.manifest
    scope = "Skin Only" if skin_only else "Character Conversion"
    dest = output / f"{title} - {scope}"
    if dest.exists():
        raise FileExistsError(f"Export already exists: {dest}")
    routes = source.routes if source.shader == PBR or include_pbr else (UBER,)
    with tempfile.TemporaryDirectory(prefix=".daz-forge-", dir=output) as temp:
        stage = Path(temp) / "publish"
        exporter = _Export(source, doc, preset, bundle, daz_library, stage / "Content", title, source_roots,
                           preset_folders=preset_folders, texture_folder=texture_folder, skin_label=skin_label,
                           batch_textures=batch_textures, check_cancel=check_cancel,
                           max_texture_quality=max_texture_quality, include_attachment_materials=include_attachment_materials)
        exporter.alternate_transfers = alternate_transfers
        exporter.include_head_wearables = not build_archive
        exporter.report["requested_routes"] = list(routes)
        exporter.report["export_scope"] = "skin_only" if skin_only else "materials"
        if supplemental:
            exporter.report["attachment_uv_transfer"] = str(supplemental)
        if product is not None:
            exporter.report["product_dsx"] = str(product.manifest)
            if not skin_only:
                for missing in product.missing:
                    exporter.review("Product", missing, "Listed in the selected DSX but not found in its library")
                for candidate in product.skins:
                    if candidate.path != preset:
                        exporter.review("Product", candidate.label, "Alternate full skin; not applied to the selected skin")
        progress("Preparing included eye and mouth materials")
        exporter.prepare_skin_details()
        for index, route in enumerate(routes):
            check_cancel()
            progress(f"Converting {route} skin")
            if index:
                exporter.attempt(route, "Optional skin", exporter.skin_preset, route, progress)
                continue
            try:
                exporter.skin_preset(route, progress)
            except _EXPORT_ERRORS as exc:
                raise ValueError(f"{route} export could not be built: {exc}") from exc
        if not skin_only:
            extra_groups = sorted(set(exporter.skin) - {
                "Face", "Head", "Lips", "Ears", "EyeSocket", "Body", "Torso", "Arms", "Legs", "Fingernails", "Toenails",
            })
            if extra_groups or source.hierarchical:
                exporter.review("Accessories", "Figure and fittings",
                                "Shape, shell and graft geometry are not transferred. Fit native G9 accessories before applying their presets.")
            exporter.default_accessories(product)
            check_cancel()
            exporter.default_anatomy()
            progress("Checking material variants")
            exporter.variants(variants_folder, product, product_roots, progress)
            exporter.prune_anatomy_fallbacks()
        check_cancel()
        report = stage / "Review.json"
        report.write_text(json.dumps(exporter.report, indent=2) + "\n", encoding="utf-8")
        archive = None
        if build_archive:
            progress("Validating private content archive")
            archive = stage / f"{title} {'Skin' if skin_only else 'Materials'}.zip"
            build_material_package(exporter.content, exporter.product.relative_to(exporter.content).as_posix(),
                                   archive, product_name=title, check_cancel=check_cancel)
        check_cancel()
        if dest.exists():
            raise FileExistsError(f"Export already exists: {dest}")
        stage.rename(dest)
    return ConversionResult(dest, dest/archive.name if archive else None, dest/report.name, tuple(exporter.report["presets"]),
                            len(exporter.report["review"]), exporter.skin_maps)
