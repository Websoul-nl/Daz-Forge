"""Product inspection, task planning and publishing, independent of the Qt UI."""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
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
from forge.character_conversion.product_actor import integrate_actor
from forge.character_conversion.actor_fidelity import integrate_actor_fidelity
from forge.character_conversion.product_morphs import (
    calibration_for_source, integrate_primary_dials, local_shape_calibration, supports_primary_dials,
)
from forge.character_conversion.shape_controls import integrate_shape_controls
from forge.character_conversion.wearable_transfer import integrate_head_wearables, supports_head_wearables
from forge.library_setup import G9_LIBRARY_REQUIRED, has_g9_base
from forge.material_converter.character import (
    BUNDLED_TRANSFERS, PBR, SHADER_FILE, PreparedTransfer, compatible_prepared_transfer, convert_character,
    has_bundled_transfers, head_wearable_owners, inspect_skin,
)
from forge.material_converter.naming import g9_product_name
from forge.material_converter.pbr_presets import read_dson
from forge.material_converter.product import CharacterProduct, SkinCandidate, load_character_product
from forge.packager.dim import build_dim_package
from forge.pose_converter.converter import PoseConversionPreset, convert_pose
from forge.pose_converter.product import _g8_pose_variant, _is_g9_pose_path, build_converted_pose_dim_package
from forge.product_tokens import (
    ProductTokenEntry, ProductTokenRegistry, SourceProductIdentity, load_product_token_registry,
    record_product_token_build, support_source_identity,
)
from forge.settings import default_store_catalog

_ARCHIVE_INSPECTION_LIMIT = 32 * 1024 * 1024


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
    head_wearable: bool = False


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
class TaskOption:
    key: str
    label: str
    count: int
    status: str
    description: str = ""
    included_with: str = ""

    @property
    def ready(self) -> bool:
        return self.status == "Ready"


@dataclass(frozen=True)
class ProductRequest:
    mode: str
    metadata: ProductMetadata
    tasks: tuple[str, ...]
    preset: PoseConversionPreset = PoseConversionPreset.G8_TO_G9
    skin: Path | None = None
    include_pbr: bool = False
    uv: str | None = None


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
    if kind == "preset_pose" or "preset/pose" in hint or ("poses" in parts and parts[-1].endswith(".duf")):
        return "poses"
    if kind in {"character", "preset_shape", "preset_shaping", "preset_character"} or (
        parts[0] == "data" and "morphs" in parts and parts[-1].endswith(".dsf")
    ) or "character" in hint:
        return "shape"
    if kind == "preset_shader" or parts[0] in {"shaders", "shader presets"} or "preset/shader" in hint:
        return "shaders"
    if kind in {"preset_material", "preset_hierarchical_material", "preset_layered_image"} or any(
        word in hint for word in ("material", "layered")
    ):
        return "skin"
    if kind in {"wearable", "preset_wearables"} or hint.startswith("follower/attachment") or any(
        part in {"clothing", "wardrobe", "accessories", "hair"} for part in parts
    ):
        return "wardrobe"
    if parts[0] in {"props", "environments", "vehicles", "figures"} or "prop" in hint:
        return "props"
    return ""


def _describe_asset(path: str, document: object, hint: str) -> ProductAsset | None:
    info = document.get("asset_info", {}) if isinstance(document, dict) else {}
    kind = info.get("type", "") if isinstance(info, dict) else ""
    category = _file_category(path, kind, hint)
    if not category:
        return None
    generation = ""
    mapped = False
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
    head_wearable = category == "wardrobe" and bool(head_wearable_owners(path, document))
    return ProductAsset(path, category, generation, mapped, head_wearable)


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
            if file.content_path.casefold().endswith(".duf"):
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
        if available and path.suffix.casefold() == ".duf":
            try:
                document = read_dson(entry.file)
            except (OSError, ValueError, KeyError):
                pass
        if asset := _describe_asset(entry.path, document, hint):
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


def _skin_candidate(inspection: ProductInspection, path: Path | None) -> SkinCandidate | None:
    if path is None:
        return inspection.skin_choices[0] if len(inspection.skin_choices) == 1 else None
    return next((candidate for candidate in inspection.skin_choices if candidate.path == Path(path).resolve()), None)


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
    result = [TaskOption("shape", "Shape", shape, "DAZ handoff" if shape else "Not in product",
                         "Rigging fits an imported G9 morph; automatic shape and JCM transfer are not available."
                         if shape else "")]
    candidate = _skin_candidate(inspection, skin)
    source = candidate.source if candidate else None
    skins = len(inspection.skin_choices)
    skin_count = max(skins, count("skin"))
    if preset is not PoseConversionPreset.G8_TO_G9:
        skin_status, skin_message = "Not supported", "Skin conversion currently targets Genesis 9 only."
    elif inspection.scan.source_kind == "zip" and skin_count:
        skin_status, skin_message = "Needs attention", "Install the ZIP and drop its DSX to convert skin materials."
    elif not skins:
        skin_status, skin_message = "Not supported", "No compatible full-skin preset was found."
    elif candidate is None:
        skin_status, skin_message = "Needs a choice", "Choose which full skin to convert."
    elif candidate.source is None and not uv:
        skin_status, skin_message = "Needs a choice", "Confirm the source UV from the preset or product notes."
    elif g9_library is None or not has_g9_base(Path(g9_library)):
        skin_status, skin_message = "Needs attention", G9_LIBRARY_REQUIRED
    else:
        try:
            source = candidate.source or inspect_skin(read_dson(candidate.path), uv)
            prepared = compatible_prepared_transfer(prepared_transfer, source)
            ready = prepared is not None or has_bundled_transfers(BUNDLED_TRANSFERS, source)
            if source.shader == PBR and not (Path(g9_library) / SHADER_FILE).is_file():
                ready = False
                skin_message = "The Genesis 9 library is missing the PBRSkin shader."
            else:
                skin_message = (f"{source.shader} base skin ready. Count is detected presets; variants checked at export."
                                if ready else
                                "No verified UV transfer bundle is installed for this skin.")
            skin_status = "Ready" if ready else "Needs attention"
        except (OSError, ValueError, KeyError) as exc:
            skin_status, skin_message = "Needs attention", str(exc)
    result.append(TaskOption("skin", "Skin & makeup", skin_count, skin_status if skin_count else "Not in product",
                             skin_message if skin_count else ""))
    if shape and skin_status == "Ready" and supports_primary_dials(inspection.installed, source, shape_calibration):
        result[0] = TaskOption("shape", "Shape", shape, "Included with Skin & makeup",
                               "Primary head and body dials. Rigging and JCMs remain a DAZ handoff.",
                               included_with="skin")
    elif shape and skin_status == "Ready":
        result[0] = TaskOption("shape", "Shape", shape, "DAZ handoff",
                               "No matching local shape calibration. Materials can still be exported.")
    poses = count("poses")
    expected = "G8" if preset is PoseConversionPreset.G8_TO_G9 else "G9"
    ready = sum(a.category == "poses" and a.generation == expected and a.mapped_pose for a in inspection.assets)
    if poses and inspection.scan.source_kind == "zip" and inspection.scan.duplicates:
        result.append(TaskOption("poses", "Poses", poses, "Needs attention", "Resolve duplicate paths in the ZIP."))
    else:
        result.append(TaskOption("poses", "Poses", poses, "Ready" if ready else "Not supported" if poses else "Not in product",
                                 f"{ready} pose(s) have mapped channels for this direction." if poses else ""))
    for key, label in (("wardrobe", "Wardrobe & accessories"), ("props", "Props"), ("shaders", "Shader presets")):
        found = count(key)
        if key == "wardrobe" and inspection.character and preset is PoseConversionPreset.G8_TO_G9:
            included = sum(a.head_wearable for a in inspection.assets if a.category == key)
            if included and supports_head_wearables(source):
                other = found - included
                description = f"{included} head wearable(s) included with the skin export. {other} copy only." if other else ""
                result.append(TaskOption(key, label, found, "Included with Skin & makeup", description,
                                         included_with="skin"))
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


def _converted_material_package(inspection, request, metadata, target, g9_library, progress, prepared_transfer, studio,
                                shape_calibration=None):
    with TemporaryDirectory(prefix=".materials-", dir=target) as staging:
        return _build_material_dim(inspection, request, metadata, target, g9_library, progress, prepared_transfer,
                                   Path(staging), studio=studio, shape_calibration=shape_calibration)


_MATERIAL_CATEGORY_FALLBACKS = {
    "Anatomical Elements": "Genitalia",
    "Beard": "Facial Hair",
    "LIE Overlay": "Makeup",
    "Mouth Cavity": "Mouth",
    "Skin Variant": "Skin",
    "Tear": "Eyes/Tears",
}


def _material_categories(root: str, role: str, categories: tuple[str, ...], source_names: set[str]) -> list[str]:
    # Base skin belongs in one branch even when the vendor also lists it in a generic Skin category.
    if role == "Skin":
        return [f"{root}/Skin"]
    product_categories = {}
    for category in categories:
        parts = PurePosixPath(category.lstrip("/")).parts
        if tuple(part.casefold() for part in parts[:2]) != ("default", "materials"):
            continue
        branch = next((i for i in range(2, len(parts) - 1) if parts[i].casefold() in source_names), None)
        if branch is not None:
            path = f"{root}/{'/'.join(parts[branch + 1:])}"
            product_categories.setdefault(path.casefold(), path)
    if product_categories:
        return list(product_categories.values())
    return [f"{root}/{_MATERIAL_CATEGORY_FALLBACKS.get(role, role or 'Other')}"]


def _build_material_dim(inspection, request, metadata, target, g9_library, progress, prepared_transfer, staging,
                        *, studio=None, shape_calibration=None):
    candidate = _skin_candidate(inspection, request.skin)
    source = candidate.source or inspect_skin(read_dson(candidate.path), request.uv)
    transfer = compatible_prepared_transfer(prepared_transfer, source)
    result = convert_character(candidate.path, g9_library, transfer, staging, character_name=request.metadata.name,
                               include_pbr=request.include_pbr, confirmed_uv=request.uv,
                               character_product=inspection.character, progress=progress, build_archive=False)
    content = result.folder / "Content"
    details = json.loads(result.report.read_text(encoding="utf-8"))
    integrate_head_wearables(content, details, inspection.character, source, g9_library, request.metadata.name,
                             progress, studio=studio)
    calibration = calibration_for_source(source, shape_calibration)
    if inspection.installed is not None and calibration is not None:
        integrate_primary_dials(content, details, inspection.installed, g9_library, calibration, source,
                                request.metadata.name, progress, studio=studio)
        libraries = tuple(dict.fromkeys((*inspection.installed.roots, g9_library)))
        title = g9_product_name(request.metadata.name)
        integrate_shape_controls(content, details, inspection.installed, libraries, calibration, title)
        original_actors = {
            entry.file for entry in inspection.installed.declarations
            if entry.file and entry.file.suffix.casefold() == ".duf"
            and entry.hint and entry.hint.content_type.casefold() == "actor/character"
        }
        source_preset = next(iter(original_actors)) if len(original_actors) == 1 else None
        integrate_actor(content, details, libraries, title, progress, studio=studio, source_preset=source_preset)
        integrate_actor_fidelity(content, details, inspection.installed, libraries, calibration,
                                 progress, studio=studio)
    elif any(asset.category == "shape" for asset in inspection.assets):
        details["review"].append({"route": "Shape", "target": "Character actor",
                                  "reason": f"Not exported: no matching local {source.generation} "
                                            f"{source.uv.rsplit(' ', 1)[-1]} shape calibration."})
    scan = scan_source(content)
    contract = _working_contract(scan)
    contract["product"].update(metadata)
    preset_metadata = {path.casefold(): entry for path, entry in details["preset_metadata"].items()}
    hints = {label.casefold(): hint for label, hint in inspection.scan.declared_hints}
    labels = dict(inspection.character.variant_labels) if inspection.character else {}
    labels[candidate.path] = candidate.label
    names = {inspection.metadata.name.casefold()}
    if inspection.character:
        names.add(inspection.character.name.casefold())
    gender = "Feminine" if source.uv.endswith(" Female") else "Masculine"
    root = f"/Default/Materials/Iray/{gender}/{request.metadata.name.strip()}"
    for row in contract["rows"]:
        if row["path"] == details.get("actor"):
            row["final"].update(content_type="Actor/Character", categories=["/Default/Figures/People"],
                                compatibilities=["/Genesis 9"])
        elif wearable := details.get("wearables", {}).get(row["path"]):
            final = row["final"]
            original = hints.get(wearable["source_label"].casefold())
            final.update(content_type=wearable["content_type"], categories=[wearable["category"]],
                         compatibility_base=f"/{request.metadata.name.strip()}/{wearable['target']}",
                         compatibilities=["/Genesis 9"])
            if original:
                final["audience"] = original.audience
                final["userwords"] = original.userwords
        elif preset := preset_metadata.get(row["path"].casefold()):
            final = row["final"]
            if (preset["category"] in {"Beard", "Eyebrows"}
                    and row["asset_type"] == "preset_hierarchical_material"):
                final["content_type"] = "Preset/Materials/Hierarchical/MDL"
            label = labels.get(Path(preset["source"]), "") if preset["source"] else ""
            source_hint = hints.get(label.casefold())
            if source_hint:
                final["audience"] = source_hint.audience
                final["userwords"] = source_hint.userwords
            final["categories"] = _material_categories(root, preset["category"],
                                                       source_hint.categories if source_hint else (), names)
            final["compatibilities"] = ["/Genesis 9"]
    progress("Building the DIM package")
    package = build_dim_package(scan, contract, target)
    return package.zip_path, details


def export_product(inspection: ProductInspection, request: ProductRequest, *, output_dir: Path,
                   g9_library: Path | None = None, token_registry_path: Path | None = None,
                   progress=lambda message: None, prepared_transfer: PreparedTransfer = None,
                   studio: Path | None = None) -> ProductExportResult:
    output = Path(output_dir).resolve()
    library_roots = inspection.installed.roots if inspection.installed else inspection.archive_roots
    roots = library_roots + ((Path(g9_library).resolve(),) if g9_library else ())
    if any(output.is_relative_to(root) for root in roots):
        raise ValueError("Choose an export folder outside the installed DAZ libraries.")
    _check_snapshot(inspection, "after inspection")
    shape_calibration = local_shape_calibration(token_registry_path)
    options = {o.key: o for o in task_options(inspection, mode=request.mode, preset=request.preset, skin=request.skin,
                                               g9_library=g9_library, uv=request.uv,
                                               prepared_transfer=prepared_transfer,
                                               shape_calibration=shape_calibration)}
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
            option = options[key]
            if not option.ready:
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
                        package = build_dim_package(inspection.scan, contract, task_dir)
                        files, status, message = (package.zip_path,), "Copied", "Original files packaged."
                    elif key == "poses":
                        result = build_converted_pose_dim_package(
                            inspection.source, task_dir, metadata=metadata, preset=request.preset,
                            source_scan=_pose_scan(inspection, request.preset),
                        )
                        pose_report = result.converted_folder / "pose_conversion_report.json"
                        details = json.loads(pose_report.read_text(encoding="utf-8"))
                        details["output_dir"] = str(destination / key / result.converted_folder.relative_to(task_dir))
                        pose_report.write_text(json.dumps(details, indent=2) + "\n", encoding="utf-8")
                        files = (result.package.zip_path, pose_report)
                        status, message = "Converted", f"{result.conversion_report.converted_count} pose(s) converted."
                        if result.conversion_report.skipped_count:
                            message += f" {result.conversion_report.skipped_count} skipped."
                    elif key == "skin":
                        shape_options = {"shape_calibration": shape_calibration} if shape_calibration else {}
                        package, details = _converted_material_package(
                            inspection, request, metadata, task_dir, g9_library, progress, prepared_transfer, studio,
                            **shape_options,
                        )
                        files = (package,)
                        status = "Converted"
                        skipped = sum(row["reason"].startswith("Not exported:") for row in details["review"])
                        message = f"{len(details['presets'])} material preset(s) packaged."
                        if wearables := len(details.get("wearables", {})):
                            message += f" {wearables} Genesis 9 wearable(s) packaged."
                        if dials := len(details.get("primary_morphs", ())):
                            message += f" {dials} Genesis 9 morph dial(s) packaged."
                        if details.get("actor"):
                            message += " Character actor and master dial packaged."
                        message += f" {skipped} not exported; see report for details."
                    else:
                        raise ValueError("No verified exporter is available for this task.")
                    if key == "skin" and flat_skin:
                        package.rename(publish / package.name)
                        published_files = (destination / package.name,)
                    else:
                        published_files = tuple(destination / key / file.relative_to(task_dir) for file in files)
                        task_dir.rename(publish / key)
                    if key == "skin":
                        task_details[key] = details
                records.append((identity, workflow, metadata))
                registry = _reserve(registry, identity, workflow, metadata, request.mode)
                outcomes.append(TaskOutcome(key, status, message, published_files))
            except (OSError, ValueError, KeyError) as exc:
                outcomes.append(TaskOutcome(key, "Needs review", str(exc)))
        # Ownership can change without altering a reviewed DUF (e.g. another
        # DSX was installed). Re-resolve the inventory before publishing.
        _check_snapshot(inspection, "during export")
        if inspection.installed:
            fresh = gather_dsx(inspection.source, inspection.installed.roots)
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
