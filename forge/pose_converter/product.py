from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from itertools import count
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from urllib.parse import quote, unquote
from uuid import uuid4
from zipfile import ZipFile, is_zipfile
from zlib import error as DecompressionError

from forge.analyzer.inference import infer_metadata
from forge.analyzer.inventory import classify_inventory
from forge.analyzer.review_contract import build_review_contract, contract_to_dict
from forge.analyzer.source import SourceScan, UnsafeArchivePathError, read_source_file, scan_source
from forge.analyzer.support import SupportAssetHint, SupportMetadata, SupportParseError, parse_support_metadata
from forge.packager.dim import DimPackageResult, build_dim_package
from forge.pose_converter.converter import PoseConversionPreset, convert_pose, rewrite_generation
from forge.pose_converter.duf import loads_duf, save_duf


@dataclass(frozen=True)
class PoseProductOutput:
    source_path: str
    output_path: str
    converted_channels: int
    skipped_channels: int
    unmapped_bones: tuple[str, ...]


@dataclass(frozen=True)
class PoseProductReport:
    source: str
    output_dir: str
    converted_count: int
    skipped_count: int
    outputs: tuple[PoseProductOutput, ...]
    skipped_files: tuple[str, ...]
    copied_images: tuple[str, ...]
    skip_reasons: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ConvertedPoseDimPackageResult:
    converted_folder: Path
    conversion_report: PoseProductReport
    package: DimPackageResult


@dataclass(frozen=True)
class _SourceFile:
    content_path: str
    data: bytes


@dataclass(frozen=True)
class _ConversionTarget:
    source_file: _SourceFile
    output_content_path: str
    preset: PoseConversionPreset
    suffix: str = ""


def build_converted_pose_dim_package(
    source: Path,
    output_dir: Path,
    *,
    metadata: dict | None = None,
    preset: PoseConversionPreset = PoseConversionPreset.G8_TO_G9,
    source_scan: SourceScan | None = None,
) -> ConvertedPoseDimPackageResult:
    source = Path(source)
    output_dir = Path(output_dir)
    source_files = _read_source_files(source, source_scan)
    converted_folder = _converted_staging_folder(source, output_dir)
    _reset_converted_folder(converted_folder, output_dir)

    conversion_report = _convert_pose_product(source, converted_folder, source_files, preset, source_scan)
    package_metadata = dict(metadata or {})
    if source_scan is not None:
        source_metadata = source_scan.support_metadata
        image = (_selected_scan_image(source_scan, source_files, str(package_metadata.get("product_image") or ""))
                 if "product_image" not in package_metadata or package_metadata["product_image"] else None)
        if image is not None:
            extension = PurePosixPath(image.content_path).suffix.lower()
            image_path = _output_path(converted_folder, f"product_image{extension}")
            image_path.write_bytes(image.data)
            package_metadata["product_image"] = str(image_path)
    else:
        source_metadata = _source_support_metadata(source, source_files)
    if source_scan is None and not package_metadata.get("product_image"):
        copied_support_image = _copy_source_support_image(source_files, converted_folder)
        if copied_support_image:
            package_metadata["product_image"] = copied_support_image
    scan = scan_source(converted_folder)
    inventory = classify_inventory(scan)
    inference = infer_metadata(scan, inventory)
    contract = contract_to_dict(build_review_contract(scan, inventory, inference))
    contract["product"].update(_package_metadata(source, conversion_report, package_metadata, source_metadata))
    _update_pose_rows(contract, conversion_report, source_scan.declared_hints if source_scan is not None else ())
    package = build_dim_package(scan, contract, output_dir)

    return ConvertedPoseDimPackageResult(
        converted_folder=converted_folder,
        conversion_report=conversion_report,
        package=package,
    )


def convert_pose_product(
    source: Path,
    output_dir: Path,
    *,
    preset: PoseConversionPreset = PoseConversionPreset.G8_TO_G9,
    source_scan: SourceScan | None = None,
) -> PoseProductReport:
    source = Path(source)
    output_dir = Path(output_dir)
    return _convert_pose_product(source, output_dir, _read_source_files(source, source_scan), preset, source_scan)


def _convert_pose_product(
    source: Path,
    output_dir: Path,
    source_files: list[_SourceFile],
    preset: PoseConversionPreset,
    source_scan: SourceScan | None,
) -> PoseProductReport:
    files_by_path = {item.content_path: item for item in source_files}
    path_counts = Counter(path.casefold() for path in files_by_path)
    unique_folded_paths = {
        path.casefold(): item for path, item in files_by_path.items() if path_counts[path.casefold()] == 1
    }
    report_path = _output_path(output_dir, "pose_conversion_report.json")
    require_pose_type = source_scan is not None or source.suffix.lower() == ".dsx"

    outputs: list[PoseProductOutput] = []
    skip_reasons: dict[str, str] = {}
    copied_images: list[str] = []

    for target in _conversion_targets(source_files, preset):
        source_file = target.source_file
        if source_file.content_path in skip_reasons:
            continue

        try:
            pose = loads_duf(source_file.data)
        except (OSError, EOFError, DecompressionError, UnicodeDecodeError, json.JSONDecodeError):
            skip_reasons[source_file.content_path] = "Unreadable DUF"
            continue

        if not isinstance(pose, dict) or not all(isinstance(pose.get(key, {}), dict) for key in ("scene", "asset_info")):
            skip_reasons[source_file.content_path] = "Invalid DUF document"
            continue

        if require_pose_type and pose.get("asset_info", {}).get("type") != "preset_pose":
            skip_reasons[source_file.content_path] = "Not a pose preset"
            continue

        result = convert_pose(pose, target.preset)
        if not result.converted_channels:
            skip_reasons[source_file.content_path] = "No mapped channels with usable keys"
            continue

        output_content_path = target.output_content_path
        _set_asset_id(result.pose, output_content_path)
        output_file = _output_path(output_dir, f"Content/{output_content_path}")
        save_duf(result.pose, output_file, compressed=True)

        for image_source, image_output in _thumbnail_pairs(source_file.content_path, output_content_path):
            source_image = files_by_path.get(image_source) or unique_folded_paths.get(image_source.casefold())
            if source_image is None:
                continue
            image_file = _output_path(output_dir, f"Content/{image_output}")
            image_file.parent.mkdir(parents=True, exist_ok=True)
            image_file.write_bytes(source_image.data)
            copied_images.append(image_output)

        outputs.append(
            PoseProductOutput(
                source_path=source_file.content_path,
                output_path=output_content_path,
                converted_channels=result.converted_channels,
                skipped_channels=result.skipped_channels,
                unmapped_bones=result.unmapped_bones,
            )
        )

    report = PoseProductReport(
        source=str(source),
        output_dir=str(output_dir),
        converted_count=len(outputs),
        skipped_count=len(skip_reasons),
        outputs=tuple(outputs),
        skipped_files=tuple(skip_reasons),
        copied_images=tuple(copied_images),
        skip_reasons=skip_reasons,
    )
    if outputs or skip_reasons:
        _write_report(report, report_path)
    if not outputs:
        raise ValueError(f"No convertible pose files found for {preset.label} in {source}")
    return report


def _conversion_targets(
    source_files: list[_SourceFile],
    preset: PoseConversionPreset,
) -> list[_ConversionTarget]:
    targets: list[_ConversionTarget] = []
    for source_file in sorted(source_files, key=lambda item: (item.content_path.casefold(), item.content_path)):
        targets.extend(_targets_for_source(source_file, preset))

    counts = Counter(target.output_content_path.casefold() for target in targets)
    directories = {
        parent.as_posix().casefold()
        for target in targets
        for parent in PurePosixPath(target.output_content_path).parents
    }
    used = set(directories)
    resolved = targets.copy()
    # Give unsuffixed names first claim so a generated suffix cannot take over
    # a real pose name. Reserve companion image names with their pose.
    indices = sorted(range(len(targets)), key=lambda index: counts[targets[index].output_content_path.casefold()] > 1)
    for index in indices:
        target = targets[index]
        preferred = target.output_content_path
        if target.suffix and counts[preferred.casefold()] > 1:
            preferred = _suffix_pose_path(preferred, target.suffix)
        path = preferred
        for number in count(2):
            keys = _output_bundle_keys(path)
            if used.isdisjoint(keys):
                break
            path = _suffix_pose_path(preferred, f"_{number}")
        used.update(keys)
        resolved[index] = replace(target, output_content_path=path)
    return resolved


def _output_bundle_keys(path: str) -> set[str]:
    return {path.casefold(), *(output.casefold() for _, output in _thumbnail_pairs(path, path))}


def _targets_for_source(source_file: _SourceFile, preset: PoseConversionPreset) -> tuple[_ConversionTarget, ...]:
    path = source_file.content_path
    if preset == PoseConversionPreset.G8_TO_G9:
        g8_variant = _g8_pose_variant(path)
        if not g8_variant:
            return ()
        return (
            _ConversionTarget(
                source_file=source_file,
                output_content_path=rewrite_generation(path, preset),
                preset=PoseConversionPreset.G8_TO_G9,
                suffix=f"_{g8_variant}",
            ),
        )
    if not _is_g9_pose_path(path):
        return ()
    if preset == PoseConversionPreset.G9_TO_G8_BOTH:
        return tuple(
            _ConversionTarget(source_file, rewrite_generation(path, variant), variant)
            for variant in (PoseConversionPreset.G9_TO_G8_FEMALE, PoseConversionPreset.G9_TO_G8_MALE)
        )
    return (_ConversionTarget(source_file, rewrite_generation(path, preset), preset),)


def _read_source_files(source: Path, source_scan: SourceScan | None) -> list[_SourceFile]:
    if source_scan is not None:
        return _read_scan_files(source_scan)
    if source.is_file() and source.suffix.lower() == ".dsx":
        return _read_scan_files(scan_source(source))
    if source.is_file() and is_zipfile(source):
        return _read_zip_source(source)
    if source.is_dir():
        return _read_folder_source(source)
    raise ValueError(f"Source must be a zip file, folder or product DSX file: {source}")


def _read_scan_files(scan: SourceScan) -> list[_SourceFile]:
    if scan.hard_errors:
        raise ValueError("Cannot convert incomplete source: " + "; ".join(scan.hard_errors))
    if scan.duplicates:
        raise ValueError("Cannot convert source with duplicate content paths")
    for item in scan.files:
        _validate_relative_path(item.content_path)
    if scan.source_kind == "zip":
        with ZipFile(scan.source_path) as archive:
            return [_SourceFile(item.content_path, archive.read(item.source_path)) for item in scan.files]
    return [_SourceFile(item.content_path, read_source_file(scan, item)) for item in scan.files]


_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")


def _selected_scan_image(scan: SourceScan, files: list[_SourceFile], requested: str) -> _SourceFile | None:
    images = {
        item.content_path.casefold(): item
        for item in files
        if PurePosixPath(item.content_path).suffix.lower() in _IMAGE_SUFFIXES
    }
    if requested:
        if Path(requested).is_absolute() and Path(requested).is_file():
            return None  # The DIM packager accepts an explicit absolute image path.
        return images.get(_content_key(requested)) or images.get(_content_key(unquote(requested)))

    selected_dsx = Path(scan.source_path)
    content_root = Path(scan.content_root)
    if selected_dsx.is_relative_to(content_root):
        image = _matching_support_image(PurePosixPath(selected_dsx.relative_to(content_root).as_posix()), images)
        if image is not None:
            return image
    if scan.support_metadata is not None:
        for reference in scan.support_metadata.support_assets:
            if image := images.get(_content_key(reference)) or images.get(_content_key(unquote(reference))):
                return image
    return None


def _content_key(path: str) -> str:
    key = path.replace("\\", "/").lstrip("/").casefold()
    return key.removeprefix("content/")


def _update_pose_rows(
    contract: dict, report: PoseProductReport, declared_hints: tuple[tuple[str, SupportAssetHint], ...]
) -> None:
    hints = {_content_key(path): hint for path, hint in declared_hints}
    source_paths = {_content_key(output.output_path): output.source_path for output in report.outputs}
    compatibilities = {
        "genesis 9": ("/Genesis 9/Base",),
        "genesis 8 female": ("/Genesis 8/Female", "/Genesis 8.1/Female"),
        "genesis 8 male": ("/Genesis 8/Male", "/Genesis 8.1/Male"),
        "genesis 8": ("/Genesis 8/Female", "/Genesis 8/Male"),
    }
    for row in contract["rows"]:
        path = _content_key(row["path"])
        if path not in source_paths:
            continue
        final = row["final"]
        parts = path.split("/")
        for parent, figure, group in zip(parts, parts[1:], parts[2:]):
            if parent == "people" and group == "poses" and figure in compatibilities:
                final["compatibility_base"] = ""
                final["compatibilities"] = list(compatibilities[figure])
                break
        if hint := hints.get(_content_key(source_paths[path])):
            if hint.categories:
                final["categories"] = list(hint.categories)
            final["audience"] = hint.audience
            final["userwords"] = list(hint.userwords)


def _copy_source_support_image(source_files: list[_SourceFile], converted_folder: Path) -> str:
    files_by_lower_path = {item.content_path.lower(): item for item in source_files}
    for source_file in sorted(source_files, key=lambda item: item.content_path.lower()):
        path = PurePosixPath(source_file.content_path)
        if len(path.parts) < 3 or path.parts[0].lower() != "runtime" or path.parts[1].lower() != "support":
            continue
        if path.suffix.lower() != ".dsx":
            continue
        image = _matching_support_image(path, files_by_lower_path)
        if image is None:
            continue
        output_path = _output_path(converted_folder, f"Content/{image.content_path}")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_bytes(image.data)
        return image.content_path
    return ""


def _source_support_metadata(source: Path, source_files: list[_SourceFile]) -> SupportMetadata | None:
    if source.is_file() and source.suffix.lower() == ".dsx":
        return parse_support_metadata(source.read_bytes())
    for source_file in sorted(source_files, key=lambda item: item.content_path.lower()):
        path = PurePosixPath(source_file.content_path)
        if len(path.parts) < 3 or path.parts[0].lower() != "runtime" or path.parts[1].lower() != "support":
            continue
        if path.suffix.lower() != ".dsx":
            continue
        try:
            return parse_support_metadata(source_file.data)
        except SupportParseError:
            continue
    return None


def _matching_support_image(
    support_path: PurePosixPath,
    files_by_lower_path: dict[str, _SourceFile],
) -> _SourceFile | None:
    stem = support_path.with_suffix("").as_posix()
    for suffix in _IMAGE_SUFFIXES:
        image = files_by_lower_path.get(f"{stem}{suffix}".lower())
        if image is not None:
            return image
    return None


def _converted_staging_folder(source: Path, output_dir: Path) -> Path:
    return output_dir / "_pose_converter_staging" / _safe_stem(source)


def _reset_converted_folder(converted_folder: Path, output_dir: Path) -> None:
    _output_path(output_dir, f"_pose_converter_staging/{converted_folder.name}")
    if converted_folder.exists():
        shutil.rmtree(converted_folder)
    converted_folder.mkdir(parents=True, exist_ok=True)


def _package_metadata(
    source: Path,
    report: PoseProductReport,
    metadata: dict,
    source_metadata: SupportMetadata | None = None,
) -> dict:
    product_name = str(metadata.get("product_name") or _converted_product_name(source, report))
    artists = _metadata_list(metadata.get("artists"))
    if "artists" not in metadata and source_metadata is not None:
        artists = list(source_metadata.artists)
    primary_artist = str(metadata.get("primary_artist") or (artists[0] if artists else ""))
    store_display_name = str(metadata.get("store_display_name") or "")
    store_id = str(metadata.get("store_id") or store_display_name or (source_metadata.store_id if source_metadata else ""))
    return {
        "product_name": product_name,
        "store_display_name": store_display_name,
        "store_id": store_id,
        "store_prefix": str(metadata.get("store_prefix") or ""),
        "store_code": str(metadata.get("store_code") or ""),
        "product_token": str(metadata.get("product_token") or "1"),
        "global_id": str(metadata.get("global_id") or uuid4()),
        "artists": artists,
        "vendor": str(metadata.get("vendor", source_metadata.vendor if source_metadata else "")),
        "primary_artist": primary_artist,
        "product_image": str(metadata.get("product_image") or ""),
    }


def _converted_product_name(source: Path, report: PoseProductReport) -> str:
    if report.outputs:
        parts = PurePosixPath(report.outputs[0].output_path).parts
        lowered = tuple(part.lower() for part in parts)
        if "poses" in lowered:
            index = lowered.index("poses")
            if len(parts) > index + 1:
                return parts[index + 1]
    return _source_name_without_dim_prefix(source).replace("Genesis8Female", "Genesis9")


def _source_name_without_dim_prefix(source: Path) -> str:
    stem = source.stem
    return re.sub(r"^[A-Z]{0,6}\d{8}-\d{2}_", "", stem)


def _safe_stem(source: Path) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", source.stem).strip("._-")
    return cleaned or "pose-product"


def _metadata_list(value) -> list[str]:
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[;,]", value) if part.strip()]
    if value is None:
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _g8_pose_variant(path: str) -> str:
    lowered = path.lower()
    if not lowered.endswith(".duf"):
        return ""
    normalized = f"/{lowered}"
    if "/people/genesis 8 female/poses/" in normalized:
        return "F"
    if "/people/genesis 8 male/poses/" in normalized:
        return "M"
    return ""


def _is_g9_pose_path(path: str) -> bool:
    lowered = path.lower()
    return lowered.endswith(".duf") and "/people/genesis 9/poses/" in f"/{lowered}"


def _read_zip_source(source: Path) -> list[_SourceFile]:
    with ZipFile(source) as archive:
        members = {}
        for info in archive.infolist():
            name = info.orig_filename.replace("\\", "/")
            directory = name.endswith("/")
            try:
                _validate_relative_path(name[:-1] if directory else name)
            except ValueError as exc:
                raise UnsafeArchivePathError(f"Unsafe archive member path: {info.orig_filename!r}") from exc
            if stat.S_ISLNK(info.external_attr >> 16):
                raise UnsafeArchivePathError(f"Archive contains a symbolic-link entry: {info.orig_filename!r}")
            if directory:
                continue
            path = _content_path(name)
            if path in members:
                raise ValueError(f"Archive contains duplicate content path: {path}")
            members[path] = info
        return [_SourceFile(path, archive.read(info)) for path, info in members.items()]


def _read_folder_source(source: Path) -> list[_SourceFile]:
    files = []
    root = source.resolve()
    seen: set[str] = set()
    for path in source.rglob("*"):
        if not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"Source contains a file linked outside its root: {path}")
        content_path = _content_path(path.relative_to(source).as_posix())
        if content_path in seen:
            raise ValueError(f"Folder contains duplicate content path: {content_path}")
        seen.add(content_path)
        files.append(_SourceFile(content_path, path.read_bytes()))
    return files


def _content_path(path: str) -> str:
    normalized = path.replace("\\", "/")
    _validate_relative_path(normalized)
    if normalized.lower().startswith("content/"):
        normalized = normalized[len("Content/") :]
    return normalized


_WINDOWS_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9\u00b9\u00b2\u00b3])", re.IGNORECASE)


def _validate_relative_path(path: str) -> None:
    # Validate raw components before pathlib can collapse them.
    for part in path.split("/"):
        if (
            not part
            or part.endswith((".", " "))
            or _WINDOWS_DEVICE.fullmatch(part.partition(".")[0].rstrip(" "))
            or any(ord(char) < 32 or char in '<>:"\\|?*' for char in part)
        ):
            raise ValueError(f"Unsafe relative path: {path!r}")


def _output_path(root: Path, relative_path: str) -> Path:
    _validate_relative_path(relative_path)
    anchor = root.resolve()
    expected = anchor / relative_path
    if expected.resolve() != expected:
        raise ValueError(f"Output path resolves through a link: {relative_path!r}")
    return expected


def _suffix_pose_path(path: str, suffix: str) -> str:
    pose_path = PurePosixPath(path)
    return pose_path.with_name(f"{pose_path.stem}{suffix}{pose_path.suffix}").as_posix()


def _set_asset_id(pose: dict, output_content_path: str) -> None:
    asset_info = pose.setdefault("asset_info", {})
    asset_info["id"] = "/" + quote(output_content_path, safe="/._-!")


def _thumbnail_pairs(source_path: str, output_path: str) -> tuple[tuple[str, str], ...]:
    source = PurePosixPath(source_path)
    output = PurePosixPath(output_path)
    return tuple((source_path + suffix, output_path + suffix) for suffix in _IMAGE_SUFFIXES) + tuple(
        (source.with_suffix(f".tip{suffix}").as_posix(), output.with_suffix(f".tip{suffix}").as_posix())
        for suffix in _IMAGE_SUFFIXES
    )


def _write_report(report: PoseProductReport, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(report), indent=2), encoding="utf-8")
