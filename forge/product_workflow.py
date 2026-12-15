"""Product inspection, task planning and publishing, independent of the Qt UI."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import unquote
from tempfile import TemporaryDirectory
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import BadZipFile, ZipFile

from forge.analyzer.dson import DsonParseError, _decode_dson_bytes
from forge.analyzer.gather import gather_dsx
from forge.analyzer.inference import infer_metadata
from forge.analyzer.installed import InstalledProduct, load_installed_product, support_path_candidates
from forge.analyzer.inventory import classify_inventory
from forge.analyzer.review_contract import build_review_contract, contract_to_dict
from forge.analyzer.scan_progress import ScanControl
from forge.analyzer.source import SourceScan, scan_source, source_snapshot
from forge.analyzer.support import parse_support_metadata
from forge.character_conversion.figure_profiles import FIGURE_PROFILES, figure_profile
from forge.character_conversion.preset_shape_export import SCHEMA as REVIEWED_SHAPE_SCHEMA
from forge.character_conversion.preset_shape_export import integrate_preset_shapes, reviewed_recipe
from forge.character_conversion.automatic_body_rig import integrate_primary_body_rig
from forge.character_conversion.actor_fidelity import integrate_actor_fidelity
from forge.character_conversion.product_actor import integrate_actor
from forge.character_conversion.product_morphs import calibration_for_source, integrate_primary_dials, local_shape_calibration
from forge.character_conversion.shape_controls import integrate_shape_controls
from forge.character_conversion.wearable_transfer import discover_head_wearables
from forge.character_conversion.review_preset_shapes import describe_preset_shapes
from forge.cancellation import no_cancel
from forge.character_conversion.prepare import ATLAS_PROFILES
from forge.library_setup import G9_GEOMETRY, has_g9_base
from forge.material_converter.character import (
    BUNDLED_TRANSFERS, PBR, SHADER_FILE, UBER, BatchSkinTextures, PreparedTransfer, SkinSource,
    compatible_prepared_transfer, convert_character, has_bundled_transfers, inspect_skin, transfer_bundle_name,
)
from forge.material_converter.naming import g9_product_name
from forge.material_converter.pbr_presets import read_dson
from forge.material_converter.product import CharacterProduct, SkinCandidate, load_character_product
from forge.material_converter.product_batch import material_groups, merge_material_content
from forge.packager.dim import build_dim_package
from forge.pose_converter.converter import PoseConversionPreset, convert_pose
from forge.pose_converter.product import _g8_pose_variant, _is_g9_pose_path, build_converted_pose_dim_package
from forge.product_tokens import (
    ProductTokenEntry, ProductTokenRegistry, SourceProductIdentity, load_product_token_registry,
    record_product_token_build, support_source_identity,
)
from forge.settings import default_store_catalog

_ARCHIVE_INSPECTION_LIMIT = 32 * 1024 * 1024
_STOCK_GEOMETRY_PATHS = frozenset(
    [G9_GEOMETRY.as_posix().casefold(), *(p.geometry.as_posix().casefold() for p in FIGURE_PROFILES.values())]
)


@dataclass(frozen=True)
class ProductMetadata:
    name: str
    store_id: str = ""
    vendor: str = ""
    artists: tuple[str, ...] = ()
    token: str = ""
    guid: str = ""
    image: str = ""


@dataclass(frozen=True)
class ProductAsset:
    path: str
    category: str
    generation: str = ""
    mapped_pose: bool = False
    label: str = ""
    group: str = ""
    surfaces: tuple[str, ...] = ()
    available: bool = True
    control_id: str = ""


@dataclass(frozen=True)
class ProductInspection:
    source: Path
    metadata: ProductMetadata
    generation: str
    skin_choices: tuple[SkinCandidate, ...]
    diagnostics: tuple[str, ...]
    scan: SourceScan
    snapshot: str
    installed: InstalledProduct | None
    character: CharacterProduct | None
    assets: tuple[ProductAsset, ...]
    archive_image: str = ""
    archive_roots: tuple[Path, ...] = ()


@dataclass(frozen=True)
class PresetStatus:
    path: str
    status: str
    reason: str = ""


@dataclass(frozen=True)
class TaskOption:
    key: str
    label: str
    count: int
    status: str
    description: str = ""
    setup_action: str = ""
    setup_profile: str = ""
    can_export_pbr: bool = False
    requires_setup: bool = False
    presets: tuple[PresetStatus, ...] = ()
    included_paths: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.status == "Ready"


@dataclass(frozen=True)
class ProductRequest:
    mode: str
    metadata: ProductMetadata
    tasks: tuple[str, ...]
    preset: PoseConversionPreset = PoseConversionPreset.G8_TO_G9
    skin: Path | None = None  # None selects all compatible full skins.
    include_pbr: bool = False
    uv: str | None = None
    max_texture_quality: bool = False


@dataclass(frozen=True)
class TaskOutcome:
    key: str
    status: str
    message: str
    files: tuple[Path, ...] = ()


@dataclass(frozen=True)
class ProductExportResult:
    folder: Path
    report: Path
    outcomes: tuple[TaskOutcome, ...]


def _file_category(path: str, kind: str, hint: str) -> str:
    parts = PurePosixPath(path.casefold()).parts
    if parts[-1].endswith(".duf") and (
        hint == "follower/attachment" or hint.startswith("follower/attachment/")
        or (kind in {"wearable", "preset_wearables"} and "anatomy" in parts)
    ):
        return "attachments"
    if kind == "preset_pose" or "preset/pose" in hint or ("poses" in parts and parts[-1].endswith(".duf")):
        return "poses"
    if kind in {"character", "preset_shape", "preset_shaping", "preset_character"} or (
        parts[0] == "data" and "morphs" in parts and parts[-1].endswith(".dsf")
    ) or "character" in hint or hint == "preset/morph":
        return "shape"
    if kind == "preset_shader" or parts[0] in {"shaders", "shader presets"} or "preset/shader" in hint:
        return "shaders"
    if kind in {"preset_material", "preset_hierarchical_material", "preset_layered_image"} or any(
        word in hint for word in ("material", "layered")
    ):
        return "skin"
    if kind in {"wearable", "preset_wearables"} or any(part in {"clothing", "wardrobe", "accessories", "hair"} for part in parts):
        return "wardrobe"
    if parts[0] in {"props", "environments", "vehicles", "figures"} or "prop" in hint:
        return "props"
    return ""


def _describe_asset(path: str, document: object, hint: str, *, available: bool = True) -> ProductAsset | None:
    document = document if isinstance(document, dict) else {}
    info = document.get("asset_info", {})
    kind = info.get("type", "") if isinstance(info, dict) else ""
    category = _file_category(path, kind, hint)
    if not category:
        return None
    generation = ""
    mapped = False
    label = PurePosixPath(path).stem
    group = ""
    surfaces = ()
    control_id = ""
    if category == "poses":
        if _g8_pose_variant(path):
            generation = "G8"
        elif _is_g9_pose_path(path):
            generation = "G9"
        if kind == "preset_pose" and generation:
            direction = (PoseConversionPreset.G8_TO_G9 if generation == "G8"
                         else PoseConversionPreset.G9_TO_G8_FEMALE)
            try:
                mapped = convert_pose(document, direction).converted_channels > 0
            except (AttributeError, KeyError, TypeError, ValueError):
                pass
    elif category == "shape":
        if path.casefold().endswith(".duf"):
            group = "Character presets" if kind in {"character", "preset_character"} else "Shaping presets"
        else:
            modifiers = document.get("modifier_library")
            modifier = modifiers[0] if isinstance(modifiers, list) and modifiers and isinstance(modifiers[0], dict) else {}
            parent = modifier.get("parent")
            channel = modifier.get("channel")
            channel = channel if isinstance(channel, dict) else {}
            title = channel.get("label")
            if isinstance(title, str) and title.strip():
                label = title.strip()
            if not isinstance(parent, str) or not parent:
                group = "Other shape files"
            elif unquote(parent).partition("#")[0].lstrip("/").casefold() not in _STOCK_GEOMETRY_PATHS:
                group = "Attachment shapes"
            elif channel.get("visible") is False:
                group = "Hidden controls and correctives"
            elif modifier.get("morph"):
                group = "Figure dials"
                identifier = modifier.get("id")
                control_id = identifier if isinstance(identifier, str) else ""
            else:
                group = "Shape controls"
    elif category == "skin":
        scene = document.get("scene")
        materials = scene.get("materials") if isinstance(scene, dict) else None
        if isinstance(materials, list):
            surfaces = tuple(dict.fromkeys(
                name for row in materials if isinstance(row, dict) and isinstance(row.get("groups"), list)
                for name in row["groups"] if isinstance(name, str) and name
            ))
    return ProductAsset(path, category, generation, mapped, label, group, surfaces, available, control_id)


def _read_archive_metadata(archive: ZipFile, member: str, control: ScanControl | None) -> bytes | None:
    # Inspection is a preview, not extraction. Keep unusually large presets
    # repackable without decompressing them just to populate the checklist.
    if archive.getinfo(member).file_size > _ARCHIVE_INSPECTION_LIMIT:
        return None
    with archive.open(member) as stream:
        data = bytearray()
        while chunk := stream.read(512 * 1024):
            if control:
                control.check()
            data.extend(chunk)
    return bytes(data)


def _inspect_zip(source: Path, libraries: tuple[Path, ...], control: ScanControl | None) -> ProductInspection:
    scan = scan_source(source, control=control)
    snapshot = source_snapshot(scan)
    assets = []
    diagnostics = list((*scan.hard_errors, *scan.warnings))
    metadata = None
    image = ""
    hints = {}
    members = {file.content_path.casefold(): file for file in scan.files}
    ignored_presets = 0
    with ZipFile(source) as archive:
        for file in scan.files:
            if control:
                control.check()
            path = file.content_path.casefold()
            if not (path.startswith("runtime/support/") and path.endswith(".dsx")):
                continue
            try:
                data = _read_archive_metadata(archive, file.source_path, control)
                if data is None:
                    continue
                metadata = parse_support_metadata(data)
            except (OSError, ValueError, RuntimeError, BadZipFile):
                continue
            for hint in metadata.assets:
                for candidate in support_path_candidates(hint.path):
                    if matched := members.get(candidate.casefold()):
                        hints[matched.content_path] = hint
                        break
            base = path.removesuffix(".dsx")
            image = next((members[base + ext].content_path for ext in (".jpg", ".jpeg", ".png")
                          if base + ext in members), "")
            break
        presets = [file for file in scan.files if file.content_path.casefold().endswith((".duf", ".dsf"))]
        for checked, file in enumerate(presets):
            if control:
                control.report("Finding tasks in ZIP", checked, "presets checked", total=len(presets),
                               resolved=len(scan.files))
            document = {}
            lower = file.content_path.casefold()
            if lower.endswith(".duf") or (lower.startswith("data/") and "/morphs/" in lower):
                try:
                    data = _read_archive_metadata(archive, file.source_path, control)
                    if data is None:
                        ignored_presets += 1
                    else:
                        document = json.loads(_decode_dson_bytes(data, max_size=_ARCHIVE_INSPECTION_LIMIT))
                except (OSError, ValueError, RuntimeError, EOFError, BadZipFile, DsonParseError):
                    ignored_presets += 1
            hint = hints.get(file.content_path)
            if asset := _describe_asset(file.content_path, document, hint.content_type.casefold() if hint else ""):
                assets.append(asset)
        if control:
            control.report("Finding tasks in ZIP", len(presets), "presets checked", total=len(presets),
                           resolved=len(scan.files), force=True)
    if ignored_presets:
        diagnostics.append(f"{ignored_presets:,} ZIP presets were too large or could not be inspected; "
                           "they remain available for repacking.")
    if source_snapshot(scan) != snapshot:
        raise ValueError("The ZIP changed during inspection. Drop it again to refresh the product.")
    scan = replace(scan, support_metadata=metadata, declared_hints=tuple(hints.items()))
    name = re.sub(r"^[A-Z][A-Z0-9]{0,6}\d{8}-\d{2}_", "", source.stem, flags=re.I)
    product = (ProductMetadata(metadata.product_name or name or source.stem, metadata.store_id, metadata.vendor,
                               metadata.artists, metadata.product_token, metadata.global_id)
               if metadata else ProductMetadata(name or source.stem))
    return ProductInspection(source, product, ", ".join(sorted({a.generation for a in assets if a.generation})),
                             (), tuple(diagnostics), scan, snapshot, None, None, tuple(assets), image,
                             tuple(Path(root).resolve() for root in libraries))


def _catalog_art(store_id: str, token: str, cloud_content: Path | None) -> Path | None:
    if cloud_content is None or store_id.casefold() != "daz 3d" or not re.fullmatch(r"[0-9]{1,10}", token):
        return None
    meta = cloud_content.expanduser().resolve() / "data/cloud/meta"
    cover = meta / f"1_{int(token)}.jpg"
    return cover if cover.is_file() else None


def inspect_product(source: Path, *, libraries: tuple[Path, ...] = (), progress=lambda message: None,
                    cloud_content: Path | None = None,
                    control: ScanControl | None = None) -> ProductInspection:
    source = Path(source).resolve()
    if source.suffix.casefold() == ".zip":
        progress("Reading ZIP")
        try:
            return _inspect_zip(source, libraries, control)
        except BadZipFile as exc:
            raise ValueError(f"Cannot read ZIP: {exc}") from exc
    progress("Reading selected product")
    installed = load_installed_product(source, libraries, control=control)
    scan = gather_dsx(installed.manifest, product=installed, control=control)
    snapshot = source_snapshot(scan, control=control)
    character = load_character_product(installed.manifest, product=installed, scan=scan, control=control)
    included = {f.content_path.casefold() for f in scan.files}
    assets = []
    for checked, entry in enumerate(installed.declarations):
        if control:
            control.report("Finding conversion tasks", checked, "declarations checked",
                           total=len(installed.declarations), resolved=len(scan.files))
        hint = entry.hint.content_type.casefold() if entry.hint else ""
        path = PurePosixPath(entry.path)
        document = {}
        available = entry.file is not None and entry.path.casefold() in included
        is_morph = path.suffix.casefold() == ".dsf" and _file_category(entry.path, "", hint) == "shape"
        if available and (path.suffix.casefold() == ".duf" or is_morph):
            try:
                document = read_dson(entry.file)
            except (OSError, ValueError, KeyError):
                pass
        if asset := _describe_asset(entry.path, document, hint, available=entry.file is not None):
            assets.append(asset)
    if control:
        control.report("Finding conversion tasks", len(installed.declarations), "declarations checked",
                       total=len(installed.declarations), resolved=len(scan.files), force=True)
    generations = {c.source.generation for c in character.skins if c.source is not None}
    generations.update(a.generation for a in assets if a.generation)
    if {"G8", "G8.1"} <= generations:
        generations.discard("G8")
    metadata = installed.metadata
    if sha256(installed.manifest.read_bytes()).hexdigest() != installed.manifest_digest:
        raise ValueError("The DSX changed during inspection. Drop it again to refresh the product.")
    owned_image = installed.image if installed.image and any(
        Path(file.source_path) == installed.image for file in scan.files
    ) else None
    cover = _catalog_art(metadata.store_id, metadata.product_token, cloud_content) or owned_image
    return ProductInspection(
        installed.manifest,
        ProductMetadata(metadata.product_name or installed.manifest.stem, metadata.store_id, metadata.vendor,
                        metadata.artists, metadata.product_token, metadata.global_id,
                        str(cover) if cover else ""),
        ", ".join(sorted(generations)), character.skins,
        tuple(dict.fromkeys((*scan.hard_errors, *scan.warnings))), scan, snapshot, installed, character, tuple(assets),
    )


@dataclass(frozen=True)
class _SkinPlan:
    candidate: SkinCandidate
    source: SkinSource | None = None
    transfer: Path | None = None
    reason: str = ""
    needs_uv: bool = False
    setup_action: str = ""
    setup_profile: str = ""
    alternate_transfers: PreparedTransfer = None

    @property
    def ready(self) -> bool:
        return self.source is not None and not self.reason


@lru_cache(maxsize=256)
def _inspect_confirmed_skin(path: Path, uv: str, _file_revision: tuple[int, int, int]) -> SkinSource:
    return inspect_skin(read_dson(path), uv)


def _skin_plans(inspection, skin, uv, g9_library, prepared_transfer) -> tuple[_SkinPlan, ...]:
    selected = None if skin is None else Path(skin).resolve()
    library = Path(g9_library) if g9_library else None
    has_target = library is not None and has_g9_base(library)
    has_pbr = has_target and (library / SHADER_FILE).is_file()
    plans = []
    transfers = {}
    for candidate in inspection.skin_choices:
        if selected is not None and candidate.path != selected:
            continue
        source = candidate.source
        if source is None and not uv:
            plans.append(_SkinPlan(candidate, reason="Confirm the source UV from the preset or product notes.",
                                   needs_uv=True))
            continue
        try:
            if source is None:
                stamp = candidate.path.stat()
                source = _inspect_confirmed_skin(candidate.path, uv, (stamp.st_mtime_ns, stamp.st_size, stamp.st_ino))
            if not has_target:
                plans.append(_SkinPlan(candidate, source, reason="Add the library containing Genesis 9 Starter Essentials.",
                                       setup_action="libraries"))
                continue
            if source.shader == PBR and not has_pbr:
                plans.append(_SkinPlan(candidate, source, reason="The Genesis 9 library is missing the PBRSkin shader.",
                                       setup_action="libraries"))
                continue
            layout = (source.generation, source.uv)
            if layout not in transfers:
                transfer = compatible_prepared_transfer(prepared_transfer, source)
                transfers[layout] = (transfer, transfer is not None or has_bundled_transfers(BUNDLED_TRANSFERS, source))
            transfer, ready = transfers[layout]
            if ready:
                plans.append(_SkinPlan(candidate, source, transfer, alternate_transfers=prepared_transfer))
            else:
                folder = transfer_bundle_name(*layout)
                profile = next((key for key, spec in ATLAS_PROFILES.items() if spec.folder == folder), "")
                plans.append(_SkinPlan(candidate, source, reason="Prepare this Genesis base to transfer its skin.",
                                       setup_action="atlas", setup_profile=profile))
        except (OSError, ValueError, KeyError) as exc:
            plans.append(_SkinPlan(candidate, source, reason=str(exc), needs_uv=source is None))
    return tuple(plans)


def _reviewed_shape_inclusions(recipe_path: Path, assets: tuple[ProductAsset, ...]) -> tuple[str, ...]:
    # Preview the recorded export scope. The exporter revalidates the recipe and source assets.
    try:
        recipe = read_dson(recipe_path)
    except (OSError, ValueError, EOFError):
        return ()
    if not isinstance(recipe, dict) or recipe.get("schema") != REVIEWED_SHAPE_SCHEMA:
        return ()
    inputs = recipe.get("inputs")
    states = recipe.get("validated_states")
    if not isinstance(inputs, dict) or not isinstance(states, dict):
        return ()
    paths = {path.casefold() for path in inputs}
    return tuple(
        asset.path for asset in assets
        if asset.category == "shape" and asset.available and asset.path.casefold() in paths
        and (asset.group == "Shaping presets" or
             asset.group == "Figure dials" and f"dial.{asset.control_id.casefold()}" in states)
    )


def task_options(inspection: ProductInspection, *, mode: str, preset: PoseConversionPreset,
                 skin: Path | None, g9_library: Path | None, uv: str | None = None,
                 prepared_transfer: PreparedTransfer = None,
                 shape_calibration: Path | None = None) -> tuple[TaskOption, ...]:
    if mode == "repack":
        ready = bool(inspection.scan.files) and not (inspection.scan.hard_errors or inspection.scan.duplicates)
        return (TaskOption("package", "Original product", len(inspection.scan.files),
                           "Ready" if ready else "Needs attention",
                           "Package the verified original files without converting them." if ready
                           else "Resolve the missing or conflicting files listed in review."),)
    if mode != "convert":
        raise ValueError(f"Unknown product mode: {mode}")

    def count(key):
        return sum(a.category == key for a in inspection.assets)

    shape = count("shape")
    has_reviewed_fit = shape and preset is PoseConversionPreset.G8_TO_G9 and any(
        reviewed_recipe(shape_calibration, profile, inspection.installed) for profile in FIGURE_PROFILES.values()
    )
    if has_reviewed_fit:
        shapes = TaskOption("shape", "Shapes", shape, "Waiting for skin",
                            "A reviewed fit is available. It is included when the matching skin can be exported.")
    else:
        shapes = TaskOption("shape", "Shapes", shape, "DAZ handoff" if shape else "Not in product",
                            "No reviewed fit for export. Character > Advanced can fit the rig to an imported G9 morph."
                            if shape else "")
    result = [shapes]
    skins = len(inspection.skin_choices)
    skin_count = skins or count("skin")
    setup_action = setup_profile = ""
    can_export_pbr = False
    requires_setup = False
    presets = ()
    ready = ()
    if preset is not PoseConversionPreset.G8_TO_G9:
        skin_status, skin_message = "Not supported", "Skin conversion currently targets Genesis 9 only."
    elif inspection.scan.source_kind == "zip" and skin_count:
        skin_status, skin_message = "Needs attention", "Install the ZIP and drop its DSX to convert skin materials."
    elif not skins:
        skin_status, skin_message = "Not supported", "No compatible full-skin preset was found."
    else:
        plans = _skin_plans(inspection, skin, uv, g9_library, prepared_transfer)
        ready = tuple(plan for plan in plans if plan.ready)
        blocked = tuple(plan for plan in plans if not plan.ready)
        needs_uv = any(plan.needs_uv for plan in blocked)
        recovery = next((plan for plan in blocked if plan.setup_action == "libraries"), None)
        recovery = recovery or next((plan for plan in blocked if plan.setup_action), None)
        if recovery is not None:
            setup_action, setup_profile = recovery.setup_action, recovery.setup_profile
        requires_setup = bool(needs_uv or recovery)
        presets = tuple(PresetStatus(
            plan.candidate.label, "Ready" if plan.ready else "Needs UV" if plan.needs_uv
            else "Needs setup" if plan.setup_action else "Not converted", plan.reason,
        ) for plan in plans)
        can_export_pbr = any(plan.source.shader == UBER for plan in ready)
        if not plans:
            skin_status, skin_message = "Needs a choice", "Choose an inspected skin preset."
        elif len(plans) == 1:
            plan = plans[0]
            skin_status = "Ready" if ready else "Needs a choice" if plan.needs_uv else "Needs attention"
            skin_message = (f"Use the prepared base-skin atlas with {plan.source.shader}." if plan.transfer else
                            f"Keep the native {plan.source.shader} route.") if ready else plan.reason
        else:
            # Direct exporters can process a ready subset; Full Product checks requires_setup first.
            skin_status = ("Ready" if ready else "Needs a choice" if needs_uv
                           else "Needs attention" if recovery else "Not supported")
            skin_message = f"{len(ready)} of {len(plans)} full skins ready for one DIM package."
            if blocked:
                reasons = tuple(dict.fromkeys(plan.reason for plan in blocked))
                summary = " ".join(reasons[:2])
                skin_message += f" {len(blocked)} not ready. {summary}"
        if shape and skin_status == "Ready" and not requires_setup:
            recipe = next((path for plan in ready if
                           (path := reviewed_recipe(shape_calibration, figure_profile(plan.source), inspection.installed))),
                          None)
            if recipe:
                result[0] = TaskOption("shape", "Shapes", shape, "Included with Skin & makeup",
                                       "Reviewed Genesis 9 dials and presets. Rigging and grafts are separate.",
                                       included_paths=_reviewed_shape_inclusions(recipe, inspection.assets))
            elif len(ready) == 1 and inspection.installed and calibration_for_source(ready[0].source, shape_calibration):
                result[0] = TaskOption("shape", "Shapes", shape, "Attempted with Skin & makeup",
                                       "Forge checks the primary dials against the local fit before packaging.")
    result.append(TaskOption("skin", "Skin & makeup", skin_count, skin_status if skin_count else "Not in product",
                             skin_message if skin_count else "", setup_action, setup_profile, can_export_pbr,
                             requires_setup, presets))
    poses = count("poses")
    expected = "G8" if preset is PoseConversionPreset.G8_TO_G9 else "G9"
    included_poses = tuple(a.path for a in inspection.assets
                           if a.category == "poses" and a.available and a.generation == expected and a.mapped_pose)
    if poses and inspection.scan.source_kind == "zip" and inspection.scan.duplicates:
        result.append(TaskOption("poses", "Poses", poses, "Needs attention", "Resolve duplicate paths in the ZIP."))
    else:
        result.append(TaskOption("poses", "Poses", poses,
                                 "Ready" if included_poses else "Not supported" if poses else "Not in product",
                                 f"{len(included_poses)} pose(s) have mapped channels for this direction." if poses else "",
                                 included_paths=included_poses))
    attachments = count("attachments")
    if attachments:
        target = "Genesis 9" if preset is PoseConversionPreset.G8_TO_G9 else "Genesis 8"
        result.append(TaskOption("attachments", "Attachments", attachments, "Not included",
                                 "Separate attachment meshes are not converted. They need a compatible "
                                 f"{target} version. Repack as-is keeps the original files."))
    for key, label in (("wardrobe", "Wardrobe & accessories"), ("props", "Props"), ("shaders", "Shader presets")):
        found = count(key)
        if key == "wardrobe" and found and inspection.character and any(figure_profile(p.source) for p in ready):
            paths = tuple(item[3] for item in discover_head_wearables(
                inspection.character, (*inspection.character.roots, inspection.character.root),
            ))
            if paths:
                description = "Head wearables can be fitted during the skin export. Other wearables are copy only."
                result.append(TaskOption(key, label, found, "Included with Skin & makeup", description,
                                         included_paths=paths))
                continue
        result.append(TaskOption(key, label, found, "Copy only" if found else "Not in product",
                                 "Use Repack as-is to include the original files." if found else ""))
    return tuple(result)


def suggest_output_name(inspection: ProductInspection, mode: str, preset: PoseConversionPreset) -> str:
    name = inspection.metadata.name
    if mode != "convert":
        return name
    if preset is PoseConversionPreset.G8_TO_G9:
        updated = g9_product_name(name)
        if inspection.generation in {"G8", "G8.1"}:
            updated = re.sub(r"(?<=\s)8(?:\.1)?$", "9", updated)
        return updated if updated != name or re.search(r"\b(?:G9|Genesis 9)\b|\s9$", updated, re.I) else f"{name} G9"
    updated = re.sub(r"\bGenesis 9\b", "Genesis 8", name, flags=re.I)
    updated = re.sub(r"\bG9\b", "G8", updated, flags=re.I)
    if inspection.generation == "G9":
        updated = re.sub(r"(?<=\s)9$", "8", updated)
    return updated if updated != name else f"{name} G8"


def _working_contract(scan: SourceScan) -> dict:
    inventory = classify_inventory(scan)
    return contract_to_dict(build_review_contract(scan, inventory, infer_metadata(scan, inventory)))


def _safe_destination(output: Path, name: str) -> Path:
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if not safe or len(safe) > 85:
        raise ValueError("Enter an output name between 1 and 85 usable characters.")
    base = f"{safe} - Forge Export"
    for i in range(1, 1000):
        dest = output / (base if i == 1 else f"{base} ({i})")
        if not dest.exists() and not dest.is_symlink():
            return dest
    raise FileExistsError("Too many exports already exist with this name.")


def _validate_metadata(metadata: ProductMetadata) -> None:
    for value in (metadata.name, metadata.store_id, metadata.vendor, *metadata.artists):
        if any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF or ord(c) in {0xFFFE, 0xFFFF} for c in value):
            raise ValueError("Output metadata contains characters that cannot be stored in Smart Content.")
    if metadata.image.strip():
        file = Path(metadata.image).expanduser()
        if not file.is_file() or file.suffix.casefold() not in {".jpg", ".jpeg", ".png"}:
            raise ValueError("Select an existing JPG or PNG for the product image, or clear that field.")


def _check_snapshot(inspection: ProductInspection, phase: str) -> None:
    try:
        unchanged = source_snapshot(inspection.scan) == inspection.snapshot
    except OSError:
        unchanged = False
    if not unchanged:
        raise ValueError(f"The product files changed {phase}. Reinspect before exporting; no output was published.")


def _identity(inspection, request, key, ready_count, registry):
    source = inspection.metadata
    edit = request.metadata
    store = edit.store_id.strip() or "LOCAL USER"
    suffix = {"poses": "Poses", "skin": "Materials"}.get(key, "")
    name = f"{edit.name.strip()} - {suffix}" if ready_count > 1 and suffix else edit.name.strip()
    workflow = "DIM Packager" if key == "package" else f"Product: {request.preset.label} / {key}"
    source_metadata = inspection.scan.support_metadata
    identity = (support_source_identity(source_metadata) if source_metadata else None) or SourceProductIdentity(
        str(inspection.source), source.store_id, source.token, source.name
    )
    stable_source = (f"{source.store_id.casefold()}:{source.token.strip().lstrip('0')}"
                     if source.store_id and source.token else inspection.source.as_posix().casefold())
    derived_id = uuid5(NAMESPACE_URL, f"daz-forge:{stable_source}:{store.casefold()}:{workflow}")
    existing = registry.find(source_identity=identity, output_store_id=store, workflow_label=workflow)
    token = edit.token.strip() if key == "package" else ""
    if not token and existing:
        token = existing.assigned_token
    if not token:
        reserved = {entry.assigned_token.strip().lstrip("0") for entry in registry.entries
                    if entry.output_store_id.casefold() == store.casefold()}
        reserved.add(source.token.strip().lstrip("0"))
        start = derived_id.int % 10000000
        token = next(str(90000000 + (start + i) % 10000000)
                     for i in range(len(reserved) + 1)
                     if str(90000000 + (start + i) % 10000000) not in reserved)
    if not re.fullmatch(r"[0-9]+", token) or not 1 <= len(token.lstrip("0")) <= 8:
        raise ValueError("Choose a positive DIM product token with at most eight digits.")
    token = token.lstrip("0")
    # A backup and its exact original are one product; unrelated registry collisions still block.
    conflicts = registry.collisions_for(output_store_id=store, assigned_token=token, source_identity=identity,
                                       workflow_label=workflow)
    if conflicts:
        raise ValueError(f"Product token {token} is already assigned to {conflicts[0].product_name}.")
    guid = edit.guid.strip() if key == "package" else ""
    guid = str(UUID(guid)) if guid else str(derived_id)
    catalog = next((s for s in default_store_catalog() if s.store_id.casefold() == store.casefold()), None)
    return {
        "product_name": name, "store_id": store, "store_prefix": catalog.dim_prefix if catalog else "",
        "product_token": token, "global_id": guid, "vendor": edit.vendor.strip(), "artists": edit.artists,
        "product_image": str(Path(edit.image).expanduser().resolve()) if edit.image.strip() else inspection.archive_image,
    }, identity, workflow


def _reserve(registry, identity, workflow, metadata, mode):
    return registry.upsert(ProductTokenEntry.from_identity(
        identity, workflow_label=workflow, output_store_id=metadata["store_id"],
        generated_product_name=metadata["product_name"], assigned_token=metadata["product_token"],
        token_source="source" if mode == "repack" else "generated",
    ))


def preview_install_identities(inspection: ProductInspection, request: ProductRequest,
                               token_registry_path: Path | None = None) -> tuple[dict, ...]:
    registry = load_product_token_registry(token_registry_path) if token_registry_path else ProductTokenRegistry()
    result = []
    for key in request.tasks:
        metadata, identity, workflow = _identity(inspection, request, key, len(request.tasks), registry)
        registry = _reserve(registry, identity, workflow, metadata, request.mode)
        result.append(metadata)
    return tuple(result)


def _pose_scan(inspection: ProductInspection, preset: PoseConversionPreset) -> SourceScan:
    generation = "G8" if preset is PoseConversionPreset.G8_TO_G9 else "G9"
    candidates = {asset.path.casefold() for asset in inspection.assets
                  if asset.category == "poses" and asset.generation == generation}
    support_image = inspection.installed.image if inspection.installed else None
    suffixes = (".png", ".jpg", ".jpeg", ".tip.png", ".tip.jpg")
    adjacent = {path + suffix for path in candidates for suffix in suffixes}
    files = tuple(f for f in inspection.scan.files
                  if f.content_path.casefold() in candidates | adjacent or f.content_path == inspection.archive_image or
                  (support_image is not None and Path(f.source_path) == support_image))
    return replace(inspection.scan, files=files, hard_errors=(), duplicates=())


def _converted_material_package(inspection, request, metadata, target, g9_library, progress, prepared_transfer, control,
                                *, shape_calibration=None, studio=None):
    with TemporaryDirectory(prefix=".mat-", dir=target) as staging:
        return _build_material_dim(inspection, request, metadata, target, g9_library, progress, prepared_transfer,
                                   Path(staging), control, shape_calibration=shape_calibration, studio=studio)


def _material_preset_categories(role, source_hint=None):
    root = "/Default/Materials/Iray"
    if role == "Skin":
        if source_hint and any(path.rstrip("/").casefold().endswith("/makeup") for path in source_hint.categories):
            return [f"{root}/Makeup"]
        return [f"{root}/Skin"]
    leaf = {"Skin Variant": "Makeup", "LIE Overlay": "Makeup", "Mouth Cavity": "Mouth",
            "MouthCavity": "Mouth", "Tear": "Eyes/Tears", "Beard": "Facial Hair",
            "Anatomical Elements": "Genitalia", "Eyebrows": "Eyebrows"}.get(role, role)
    return [f"{root}/{leaf}"] if leaf else []


def _integrate_calibrated_actor(content, details, installed, library, calibration, source, name, progress,
                                *, studio, check_cancel):
    integrate_primary_dials(content, details, installed, library, calibration, source, name, progress, studio=studio)
    check_cancel()
    libraries = tuple(dict.fromkeys((*installed.roots, library)))
    title = g9_product_name(name)
    integrate_shape_controls(content, details, installed, libraries, calibration, title)
    integrate_primary_body_rig(content, details, library, figure_profile(source).gender, progress,
                               studio=studio, check_cancel=check_cancel)
    actors = {entry.file for entry in installed.declarations
              if entry.file and entry.file.suffix.casefold() == ".duf"
              and entry.hint and entry.hint.content_type.casefold() == "actor/character"}
    integrate_actor(content, details, libraries, title, progress, studio=studio,
                    source_preset=next(iter(actors)) if len(actors) == 1 else None)
    check_cancel()
    integrate_actor_fidelity(content, details, installed, libraries, calibration, progress, studio=studio)


def _build_material_dim(inspection, request, metadata, target, g9_library, progress, prepared_transfer, staging, control,
                        *, shape_calibration=None, studio=None):
    check_cancel = control.check if control else no_cancel
    check_cancel()
    plans = _skin_plans(inspection, request.skin, request.uv, g9_library, prepared_transfer)
    if len(plans) == 1 and plans[0].ready:
        plan = plans[0]
        result = _convert_skin(plan, request, g9_library, staging, inspection.character, progress,
                               check_cancel=check_cancel)
        details = json.loads(result.report.read_text(encoding="utf-8"))
        hints_by_preset = {path: plan.candidate.label for path in details["presets"]}
        content = result.folder / "Content"
    else:
        content = staging / "Content"
        details, hints_by_preset = _convert_material_batch(plans, inspection.character, request, g9_library,
                                                         staging, content, progress, check_cancel)
        if not details["presets"]:
            return None, details
    check_cancel()
    if details.get("fitted_materials"):
        from forge.character_conversion.wearable_transfer import integrate_head_wearables

        source = next((p.source for p in plans if p.ready and figure_profile(p.source)), None)
        integrate_head_wearables(content, details, inspection.character, source, g9_library,
                                 request.metadata.name, progress, studio=studio, check_cancel=check_cancel)
    if inspection.installed and any(asset.category == "shape" for asset in inspection.assets):
        sources = [plan.source for plan in plans if plan.ready and figure_profile(plan.source)]
        source = next((source for source in sources
                       if reviewed_recipe(shape_calibration, figure_profile(source), inspection.installed)),
                      sources[0] if sources else None)
        reviewed = integrate_preset_shapes(content, details, inspection.installed, g9_library, shape_calibration,
                                           source, request.metadata.name, progress, automatic_rig=True,
                                           studio=studio, check_cancel=check_cancel)
        calibration = calibration_for_source(source, shape_calibration) if len(sources) == 1 else None
        if not reviewed and calibration is not None:
            _integrate_calibrated_actor(content, details, inspection.installed, g9_library, calibration, source,
                                        request.metadata.name, progress, studio=studio, check_cancel=check_cancel)
        elif not reviewed:
            details["review"].append({"route": "Shape", "target": "Shaping presets",
                                      "reason": "Not exported: no reviewed Genesis 9 fit for this product."})
            if source:
                try:
                    plan, discovery = describe_preset_shapes(inspection.installed, figure_profile(source), g9_library)
                    if plan.presets or plan.rejected:
                        details["shape_fit_plan"] = discovery
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    details["review"].append({"route": "Shape", "target": "Shape discovery",
                                              "reason": f"Could not inspect the source controls: {exc}"})
    scan = scan_source(content, control=control)
    contract = _working_contract(scan)
    contract["product"].update(metadata)
    hints = dict(inspection.scan.declared_hints)
    for row in contract["rows"]:
        if row["path"] == details.get("actor"):
            row["final"].update(content_type="Actor/Character", categories=["/Default/Figures/People"],
                                compatibilities=["/Genesis 9"])
        elif row["path"].casefold().endswith(".duf"):
            final = row["final"]
            if wearable := details.get("wearables", {}).get(row["path"]):
                final.update(content_type=wearable["content_type"], categories=[wearable["category"]],
                             compatibilities=["/Genesis 9"])
                continue
            if shaping := details.get("shape_presets", {}).get(row["path"]):
                action = "Remove" if shaping["kind"] == "reset" else "Apply"
                region = shaping.get("region", "Body")
                final.update(content_type=f"Preset/Morph/{action}/{region}",
                             categories=[f"/Default/Shaping/{action}/{region}"],
                             compatibilities=["/Genesis 9"])
                continue
            preset = details.get("preset_metadata", {}).get(row["path"], {})
            labels = dict(inspection.character.variant_labels) if inspection.character else {}
            source_label = labels.get(Path(preset["source"])) if preset.get("source") else None
            source_hint = hints.get(source_label or hints_by_preset.get(row["path"]))
            role = details.get("preset_categories", {}).get(row["path"])
            if role is None and PurePosixPath(row["path"]).name.casefold().startswith("01 skin - "):
                role = "Skin"
            if source_hint:
                final["audience"] = source_hint.audience
                final["userwords"] = source_hint.userwords
            if categories := _material_preset_categories(role, source_hint):
                content_type = ("Preset/Materials/Hierarchical/MDL"
                                if row["asset_type"] == "preset_hierarchical_material" else "Preset/Materials/MDL")
                final.update(content_type=content_type, categories=categories)
            final["compatibilities"] = ["/Genesis 9"]
    progress("Building the DIM package")
    package = build_dim_package(scan, contract, target, check_cancel=check_cancel)
    return package, details


def _convert_skin(plan, request, library, output, character, progress, **group):
    return convert_character(
        plan.candidate.path, library, plan.transfer, output, character_name=request.metadata.name,
        include_pbr=request.include_pbr, confirmed_uv=request.uv if plan.candidate.source is None else None,
        character_product=character, progress=progress, build_archive=False,
        alternate_transfers=plan.alternate_transfers, max_texture_quality=request.max_texture_quality, **group,
    )


def _blocked_skin_records(plans):
    return [{"source": plan.candidate.label, "status": "Skipped", "reason": plan.reason}
            for plan in plans if not plan.ready]


def _convert_material_batch(plans, character, request, library, staging, content, progress, check_cancel):
    ready = tuple(plan.candidate for plan in plans if plan.ready)
    records = _blocked_skin_records(plans)
    details = {"presets": [], "preset_categories": {}, "preset_metadata": {}, "review": [], "skins": records}
    hints = {}
    if not ready:
        return details, hints
    if character is None:
        raise ValueError("A multi-skin export requires an inspected, installed product.")
    groups, review = material_groups(character, ready)
    details["review"].extend(review)
    details["review"].extend({"route": "Product", "target": name, "reason": "Listed in the DSX but not installed."}
                             for name in character.missing)
    textures = {}
    batch_textures = BatchSkinTextures(content)
    for index, plan in enumerate((plan for plan in plans if plan.ready), 1):
        check_cancel()
        candidate = plan.candidate
        group = groups[candidate.path]
        title = f"Skin {index}/{len(ready)}: {candidate.path.stem}"
        progress(title)
        subset = replace(character, skins=(candidate,), variants=group.variants, missing=())
        with TemporaryDirectory(prefix="s-", dir=staging) as job:
            try:
                result = _convert_skin(
                    plan, request, library, Path(job), subset, lambda message: progress(f"{title} | {message}"),
                    preset_folders=group.folders, texture_folder=group.texture_folder, skin_label=group.skin_label,
                    batch_textures=batch_textures, check_cancel=check_cancel,
                )
                report = json.loads(result.report.read_text(encoding="utf-8"))
            except (OSError, ValueError, KeyError) as exc:
                records.append({"source": candidate.label, "status": "Failed", "reason": str(exc)})
                labels = dict(character.variant_labels)
                details["review"].extend(
                    {"route": "Product", "target": labels.get(path, path.name),
                     "reason": "The reference full skin failed to export."} for path in group.variants
                )
                continue
            report, aliases = merge_material_content(result.folder / "Content", content, textures, report,
                                                     check_cancel=check_cancel)
            # Only publish successful recipes, using the final, deduplicated URLs.
            batch_textures.maps.update({recipe: (aliases.get(url, url), size)
                                        for recipe, (url, size) in result.skin_maps.items()})
        records.append({"source": candidate.label, "status": "Converted", "details": report})
        details["presets"].extend(report["presets"])
        details["preset_categories"].update(report.get("preset_categories", {}))
        details["preset_metadata"].update(report.get("preset_metadata", {}))
        for owner, entry in report.get("fitted_materials", {}).items():
            fitted = details.setdefault("fitted_materials", {})
            if owner in fitted and fitted[owner]["source"] == entry["source"]:
                fitted[owner]["presets"].extend(entry["presets"])
            elif owner not in fitted:
                fitted[owner] = entry
        details["review"].extend({**issue, "skin": candidate.label} for issue in report["review"])
        hints.update({path: candidate.label for path in report["presets"]})
    return details, hints


def export_product(inspection: ProductInspection, request: ProductRequest, *, output_dir: Path,
                   g9_library: Path | None = None, token_registry_path: Path | None = None,
                   progress=lambda message: None, prepared_transfer: PreparedTransfer = None,
                   control: ScanControl | None = None, studio: Path | None = None) -> ProductExportResult:
    check_cancel = control.check if control else no_cancel
    check_cancel()
    output = Path(output_dir).resolve()
    library_roots = inspection.installed.roots if inspection.installed else inspection.archive_roots
    roots = library_roots + ((Path(g9_library).resolve(),) if g9_library else ())
    if any(output.is_relative_to(root) for root in roots):
        raise ValueError("Choose an export folder outside the installed DAZ libraries.")
    _check_snapshot(inspection, "after inspection")
    shape_calibration = local_shape_calibration(token_registry_path)
    options = {o.key: o for o in task_options(inspection, mode=request.mode, preset=request.preset, skin=request.skin,
                                               g9_library=g9_library, uv=request.uv,
                                               prepared_transfer=prepared_transfer, shape_calibration=shape_calibration)}
    requested = tuple(dict.fromkeys(request.tasks))
    if not requested or any(key not in options for key in requested):
        raise ValueError("Choose at least one valid product task.")
    if not request.metadata.name.strip():
        raise ValueError("Enter an output name.")
    _validate_metadata(request.metadata)
    output.mkdir(parents=True, exist_ok=True)
    destination = _safe_destination(output, request.metadata.name)
    registry = load_product_token_registry(token_registry_path) if token_registry_path else ProductTokenRegistry()
    ready_count = sum(options[key].ready for key in requested)
    flat_skin = ready_count == 1 and "skin" in requested and options["skin"].ready
    outcomes = []
    records = []
    diagnostics = list(inspection.diagnostics)
    task_details = {}
    with TemporaryDirectory(prefix=".forge-job-", dir=output) as temp:
        publish = Path(temp) / "publish"
        publish.mkdir()
        for key in requested:
            check_cancel()
            option = options[key]
            if not option.ready:
                if key == "skin" and request.preset is PoseConversionPreset.G8_TO_G9 and inspection.skin_choices:
                    plans = _skin_plans(inspection, request.skin, request.uv, g9_library, prepared_transfer)
                    task_details[key] = {"presets": [], "review": [], "skins": _blocked_skin_records(plans)}
                outcomes.append(TaskOutcome(key, "Needs review", option.description or option.status))
                continue
            progress(f"Exporting {option.label}")
            try:
                metadata, identity, workflow = _identity(inspection, request, key, ready_count, registry)
                with TemporaryDirectory(prefix=f".{key}-", dir=temp) as task_temp:
                    task_dir = Path(task_temp) / key
                    task_dir.mkdir()
                    if key == "package":
                        contract = _working_contract(inspection.scan)
                        contract["product"].update(metadata)
                        package = build_dim_package(inspection.scan, contract, task_dir, check_cancel=check_cancel)
                        files, status, message = package.zip_paths, "Copied", "Original files packaged."
                    elif key == "poses":
                        result = build_converted_pose_dim_package(
                            inspection.source, task_dir, metadata=metadata, preset=request.preset,
                            source_scan=_pose_scan(inspection, request.preset),
                        )
                        pose_report = result.converted_folder / "pose_conversion_report.json"
                        details = json.loads(pose_report.read_text(encoding="utf-8"))
                        details["output_dir"] = str(destination / key / result.converted_folder.relative_to(task_dir))
                        pose_report.write_text(json.dumps(details, indent=2) + "\n", encoding="utf-8")
                        files = (*result.package.zip_paths, pose_report)
                        status, message = "Converted", f"{result.conversion_report.converted_count} pose(s) converted."
                        if result.conversion_report.skipped_count:
                            message += f" {result.conversion_report.skipped_count} skipped."
                    elif key == "skin":
                        package, details = _converted_material_package(
                            inspection, request, metadata, task_dir, g9_library, progress, prepared_transfer, control,
                            shape_calibration=shape_calibration, studio=studio,
                        )
                        task_details[key] = details
                        failed = sum(record["status"] != "Converted" for record in details.get("skins", ()))
                        if package is None:
                            outcomes.append(TaskOutcome(key, "Needs review", "No full skins could be exported. See Review.json."))
                            continue
                        files = package.zip_paths
                        status = "Needs review" if failed else "Converted"
                        message = f"{len(details['presets'])} material preset(s) packaged."
                        if shapes := len(details.get("shape_presets", ())):
                            message += f" {shapes} shaping preset(s) packaged."
                        message += f" {len(details['review'])} item(s) to review."
                        if failed:
                            message += f" {failed} full skin(s) skipped or failed."
                    else:
                        raise ValueError("No verified exporter is available for this task.")
                    zip_count = sum(file.suffix.casefold() == ".zip" for file in files)
                    if zip_count > 1:
                        message += f" Split into {zip_count} DIM ZIPs; install every part."
                    if key == "skin" and flat_skin:
                        for file in files:
                            file.rename(publish / file.name)
                        published_files = tuple(destination / file.name for file in files)
                    else:
                        published_files = tuple(destination / key / file.relative_to(task_dir) for file in files)
                        task_dir.rename(publish / key)
                records.append((identity, workflow, metadata))
                registry = _reserve(registry, identity, workflow, metadata, request.mode)
                outcomes.append(TaskOutcome(key, status, message, published_files))
            except (OSError, ValueError, KeyError) as exc:
                outcomes.append(TaskOutcome(key, "Needs review", str(exc)))
        # Ownership can change without altering a reviewed DUF (e.g. another
        # DSX was installed). Re-resolve the inventory before publishing.
        check_cancel()
        _check_snapshot(inspection, "during export")
        if inspection.installed:
            fresh = gather_dsx(inspection.source, inspection.installed.roots, control=control)
            if fresh.gathered_files != inspection.scan.gathered_files or source_snapshot(fresh) != inspection.snapshot:
                raise ValueError("Product ownership or library resolution changed. Reinspect before exporting.")
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Export already exists: {destination}")
        report = {
            "schema": "daz-forge-product-review/1",
            "source": str(inspection.source), "source_metadata": asdict(inspection.metadata),
            "source_image": inspection.metadata.image or inspection.archive_image or None,
            "output_metadata": asdict(request.metadata), "mode": request.mode,
            "pose_direction": request.preset.label if request.mode == "convert" else None,
            "install_identities": [metadata for _, _, metadata in records],
            "review": diagnostics,
            "inventory": [asdict(item) for item in inspection.scan.gathered_files],
            "task_options": [asdict(option) for option in options.values()],
            "task_details": task_details,
            "tasks": [
                {"key": item.key, "status": item.status, "message": item.message,
                 "files": [file.relative_to(destination).as_posix() for file in item.files]}
                for item in outcomes
            ],
        }
        name = "Review.json"
        (publish / name).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        check_cancel()
        publish.rename(destination)
    if token_registry_path:
        try:
            for identity, workflow, metadata in records:
                record_product_token_build(
                    token_registry_path, source_identity=identity, workflow_label=workflow,
                    output_store_id=metadata["store_id"], generated_product_name=metadata["product_name"],
                    assigned_token=metadata["product_token"], token_source="source" if request.mode == "repack" else "generated",
                )
        except (OSError, ValueError) as exc:
            report["review"].append(f"Output published, but product token registry was not updated: {exc}")
            (destination / name).write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return ProductExportResult(destination, destination / name, tuple(outcomes))
