from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import errno
import json
import os
import tempfile
from pathlib import Path, PurePosixPath
import re
import shutil
from contextlib import ExitStack
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from forge.analyzer.source import SourceFile, SourceScan, read_source_file
from forge.cancellation import copy_checked, no_cancel
from forge.packager.dim_split import DIM_MAX_ARCHIVE_BYTES, split_dim_package
from forge.packager.identity import DimPackageIdentity, dim_package_identity


DIM_ARCHIVE_COMMENT = b"Packed with Daz Forge"


@dataclass(frozen=True)
class DimPackageResult:
    zip_path: Path
    package_name: str
    support_path: str
    installed_files: tuple[str, ...]
    skipped_existing_support_files: tuple[str, ...]
    additional_zip_paths: tuple[Path, ...] = ()

    @property
    def zip_paths(self) -> tuple[Path, ...]:
        return (self.zip_path, *self.additional_zip_paths)


def build_dim_package(
    scan: SourceScan,
    contract: dict,
    output_folder: Path,
    *,
    overwrite: bool = False,
    identity: DimPackageIdentity | None = None,
    check_cancel=no_cancel,
) -> DimPackageResult:
    """Build a DIM package, splitting archives at the DIM size limit.

    A selected identity or an explicit product package_version uses shared DIM
    identity rules. Unversioned callers retain their legacy naming and metadata.
    """
    check_cancel()
    copy_payload = shutil.copyfileobj if check_cancel is no_cancel else partial(copy_checked, check_cancel=check_cancel)
    if not isinstance(overwrite, bool):
        raise TypeError("overwrite must be a bool")
    if scan.hard_errors:
        raise ValueError("Cannot package incomplete source: " + "; ".join(scan.hard_errors))
    if scan.duplicates:
        raise ValueError(
            "Duplicate content paths must be resolved before packaging: "
            + ", ".join(item.normalized_key for item in scan.duplicates)
        )
    valid_paths = {item.content_path for item in scan.files}
    for content_path in valid_paths:
        _validate_content_path(content_path)
    missing_rows = [
        str(row.get("path", ""))
        for row in contract.get("rows", ())
        if row.get("final", {}).get("editable", True) and row.get("path") not in valid_paths
    ]
    if missing_rows:
        raise ValueError("Review references files absent from the source: " + ", ".join(missing_rows))
    if scan.source_kind == "dsx":
        from forge.analyzer.gather import is_daz_base_file
        forbidden = [item.content_path for item in scan.files if is_daz_base_file(item.content_path)]
        if forbidden:
            raise ValueError("DAZ base files are protected from DSX packaging: " + ", ".join(forbidden))
    product = contract.get("product", {})
    product_name = str(product.get("product_name") or Path(scan.source_path).stem)
    if identity is None and "package_version" in product:
        identity = dim_package_identity(product, product_name)
    if identity is not None:
        product = identity.metadata(product)
        contract = {**contract, "product": product}
        product_name = identity.product_name
        package_stem = identity.package_stem
        if not re.fullmatch(r"[A-Z0-9]{1,7}[0-9]{8}-[0-9]{2}_[A-Za-z0-9]+", package_stem):
            raise ValueError("Invalid DIM package name for selected identity.")
        support_content_path = identity.support_path
    else:
        token = _digits(str(product.get("product_token") or "1")) or "1"
        package_stem = f"{_package_code(product)}{token.zfill(8)}-01_{_compact_product_name(product_name)}"
        support_content_path = (
            f"Runtime/Support/{_support_store_name(product)}_{token}_{_support_product_name(product_name)}.dsx"
        )
    global_id = str(product.get("global_id") or "")
    zip_path = output_folder / f"{package_stem}.zip"
    if not overwrite and os.path.lexists(zip_path):
        raise FileExistsError(errno.EEXIST, "DIM package already exists", zip_path)
    output_folder.mkdir(parents=True, exist_ok=True)
    support_archive_path = f"Content/{support_content_path}"
    support_script_content_path = PurePosixPath(support_content_path).with_suffix(".dsa").as_posix()
    support_script_archive_path = f"Content/{support_script_content_path}"
    support_image_content_path = _support_image_path(support_content_path, str(product.get("product_image") or ""))

    file_payloads: dict[str, bytes] = {}
    source_entries: dict[str, SourceFile] = {}
    skipped_support_files: list[str] = []
    support_asset_paths: list[str] = []
    for source_file in scan.files:
        content_path = PurePosixPath(source_file.content_path).as_posix()
        if _is_existing_support_file(content_path):
            skipped_support_files.append(content_path)
            continue
        source_entries[f"Content/{content_path}"] = source_file
        support_asset_paths.append(content_path)

    product_image_payload = _product_image_payload(scan, str(product.get("product_image") or ""))
    if support_image_content_path and product_image_payload is not None:
        file_payloads[f"Content/{support_image_content_path}"] = product_image_payload
        support_asset_paths.append(support_image_content_path)
    support_xml = _support_xml(contract, support_content_path, tuple(sorted(set(support_asset_paths))))
    file_payloads[support_archive_path] = support_xml.encode("utf-8")
    file_payloads[support_script_archive_path] = _support_script(product).encode("utf-8")
    installed_files = tuple(sorted(set(file_payloads) | set(source_entries)))
    manifest_xml = _manifest_xml(global_id, installed_files)
    supplement_xml = _supplement_xml(product_name)

    # Write to a sibling temporary file and publish the destination only after
    # closing a valid ZIP. An interrupted build must not destroy an existing package.
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{zip_path.name}.", suffix=".tmp", dir=output_folder,
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    zip_paths = (zip_path,)
    try:
        with ExitStack() as stack:
            source_zip = stack.enter_context(ZipFile(scan.source_path)) if scan.source_kind == "zip" else None
            archive = stack.enter_context(ZipFile(temporary_path, "w", ZIP_DEFLATED))
            archive.comment = DIM_ARCHIVE_COMMENT
            archive.writestr("Manifest.dsx", manifest_xml)
            archive.writestr("Supplement.dsx", supplement_xml)
            for archive_path in installed_files:
                check_cancel()
                if archive_path in file_payloads:
                    archive.writestr(archive_path, file_payloads[archive_path])
                    continue
                source_file = source_entries[archive_path]
                member = ZipInfo(archive_path)
                member.compress_type = ZIP_DEFLATED
                if source_zip is not None:
                    source_member = source_zip.getinfo(source_file.source_path)
                    member.file_size = source_member.file_size
                    with source_zip.open(source_member) as input_file, archive.open(member, "w") as output:
                        copy_payload(input_file, output)
                else:
                    location = (
                        Path(source_file.source_path) if scan.source_kind == "dsx"
                        else Path(scan.source_path) / source_file.source_path
                    )
                    with location.open("rb") as input_file:
                        member.file_size = os.fstat(input_file.fileno()).st_size
                        with archive.open(member, "w") as output:
                            copy_payload(input_file, output)
        check_cancel()
        if temporary_path.stat().st_size >= DIM_MAX_ARCHIVE_BYTES:
            zip_paths = split_dim_package(temporary_path, output_folder, package_name=zip_path.name,
                                          max_bytes=DIM_MAX_ARCHIVE_BYTES, overwrite=overwrite,
                                          check_cancel=check_cancel)
        elif overwrite:
            os.replace(temporary_path, zip_path)
        elif os.name == "nt":
            # Windows rename fails if the destination appeared during the build.
            os.rename(temporary_path, zip_path)
        else:
            os.link(temporary_path, zip_path)
    finally:
        temporary_path.unlink(missing_ok=True)

    # Clean up the sidecar created by older Daz Forge builds of this package.
    # It is not needed for DIM installation. Failure to remove a locked legacy
    # report must not turn an otherwise successful ZIP build into an error.
    legacy_report = output_folder / f"{package_stem}.report.json"
    try:
        legacy_report.unlink(missing_ok=True)
    except OSError:
        pass

    return DimPackageResult(
        zip_path=zip_paths[0],
        package_name=zip_paths[0].name,
        support_path=support_content_path,
        installed_files=installed_files,
        skipped_existing_support_files=tuple(skipped_support_files),
        additional_zip_paths=zip_paths[1:],
    )


def _validate_content_path(content_path: str) -> None:
    if (
        not content_path
        or content_path.startswith(("/", "\\"))
        or "\x00" in content_path
        or any(segment in {"", ".", ".."} or ":" in segment for segment in content_path.split("/"))
        or "\\" in content_path
    ):
        raise ValueError(f"Unsafe content path in source: {content_path!r}")


def _support_xml(contract: dict, support_content_path: str, support_asset_paths: tuple[str, ...]) -> str:
    # DSX contains literal paths, not DSON URLs. ElementTree handles XML escaping.
    product = contract.get("product", {})
    root = ET.Element("ContentDBInstall", {"VERSION": "1.0"})
    products = ET.SubElement(root, "Products")
    product_element = ET.SubElement(products, "Product", {"VALUE": str(product.get("product_name", ""))})
    _child(product_element, "StoreID", str(product.get("store_id") or product.get("store_display_name") or ""))
    _child(product_element, "GlobalID", str(product.get("global_id") or ""))
    _child(product_element, "ProductToken", str(product.get("product_token") or ""))
    if vendor := product.get("vendor"):
        _child(product_element, "Vendor", str(vendor))
    artists_element = ET.SubElement(product_element, "Artists")
    for artist in product.get("artists", []):
        if str(artist):
            _child(artists_element, "Artist", str(artist))
    assets_element = ET.SubElement(product_element, "Assets")
    for row in contract.get("rows", []):
        final = row.get("final", {})
        if not final.get("editable", True):
            continue
        asset = ET.SubElement(assets_element, "Asset", {"VALUE": f"/{row.get('path', '')}"})
        _child(asset, "ContentType", str(final.get("content_type", "")))
        if audience := final.get("audience"):
            _child(asset, "Audience", str(audience))
        categories = ET.SubElement(asset, "Categories")
        for category in _values(final.get("categories", [])):
            _child(categories, "Category", category)
        if final.get("compatibility_base"):
            _child(asset, "CompatibilityBase", str(final.get("compatibility_base", "")))
        compatibilities = ET.SubElement(asset, "Compatibilities")
        for compatibility in _values(final.get("compatibilities", [])):
            _child(compatibilities, "Compatibility", compatibility)
        if userwords := _values(final.get("userwords") or ()):
            words = ET.SubElement(asset, "Userwords")
            for word in userwords:
                _child(words, "Userword", word)
    support_assets_element = ET.SubElement(product_element, "SupportAssets", {"VALUE": f"/{support_content_path}"})
    for content_path in support_asset_paths:
        _child(support_assets_element, "SupportAsset", f"/{content_path}")
    return _xml_string(root)


def _manifest_xml(global_id: str, installed_files: tuple[str, ...]) -> str:
    root = ET.Element("DAZInstallManifest", {"VERSION": "0.1"})
    _child(root, "GlobalID", global_id)
    for archive_path in installed_files:
        ET.SubElement(root, "File", {"TARGET": "Content", "ACTION": "Install", "VALUE": archive_path})
    return _xml_string(root)


def _supplement_xml(product_name: str) -> str:
    root = ET.Element("ProductSupplement", {"VERSION": "0.1"})
    _child(root, "ProductName", product_name)
    _child(root, "InstallTypes", "Content")
    _child(root, "ProductTags", "DAZStudio4_5")
    return _xml_string(root)


def _support_script(product: dict) -> str:
    store_id = str(product.get("store_id") or product.get("store_display_name") or "")
    store_token = str(product.get("store_token") or "")
    store_url = str(product.get("store_url") or "")
    store_registration = ""
    if store_id.upper() not in {"", "LOCAL USER", "DAZ 3D"}:
        store_registration = f"""\t\tif( typeof oAssetMgr.createStore == "function" )
\t\t{{
\t\t\toAssetMgr.createStore({json.dumps(store_id)}, {json.dumps(store_token)}, {json.dumps(store_url)});
\t\t\tif( typeof oAssetMgr.refreshStores == "function" )
\t\t\t{{
\t\t\t\toAssetMgr.refreshStores();
\t\t\t}}
\t\t}}
"""
    return f"""// DAZ Studio version 0.0.0.0 filetype DAZ Script

if( App.version >= 67109158 ) //4.0.0.294
{{
\tvar oFile = new DzFile( getScriptFileName() );
\tvar oAssetMgr = App.getAssetMgr();
\tif( oAssetMgr )
\t{{
\t\t// Custom package stores must exist before DAZ imports the product metadata.
{store_registration}
\t\toAssetMgr.queueDBMetaFile( oFile.baseName() );
\t}}
}}
"""


def _child(parent: ET.Element, tag: str, value: str) -> ET.Element:
    return ET.SubElement(parent, tag, {"VALUE": value})


def _xml_string(root: ET.Element) -> str:
    ET.indent(root, space=" ")
    return ET.tostring(root, encoding="unicode", short_empty_elements=True).replace(" />", "/>") + "\n"


def _is_existing_support_file(content_path: str) -> bool:
    lower = content_path.lower()
    return lower.startswith("runtime/support/") and lower.endswith((".dsx", ".dsa", ".jpg", ".jpeg", ".png"))


def _support_image_path(support_content_path: str, product_image: str) -> str:
    if not product_image:
        return ""
    suffix = PurePosixPath(product_image).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png"}:
        suffix = ".jpg"
    return PurePosixPath(support_content_path).with_suffix(suffix).as_posix()


def _product_image_payload(scan: SourceScan, product_image: str) -> bytes | None:
    if not product_image:
        return None
    image_path = Path(product_image)
    if image_path.is_absolute():
        if image_path.exists():
            return image_path.read_bytes()
        return None
    normalized = PurePosixPath(product_image).as_posix().lower()
    for source_file in scan.files:
        if source_file.content_path.lower() == normalized:
            return read_source_file(scan, source_file)
    return None


def _values(value) -> list[str]:
    if isinstance(value, str):
        return [value] if value else []
    return [str(item) for item in value if str(item)]


def _digits(value: str) -> str:
    return "".join(character for character in value if character.isdigit())


def _package_code(product: dict) -> str:
    prefix = str(product.get("store_prefix") or "")
    code = str(product.get("store_code") or "")
    combined = prefix + code
    if not combined:
        combined = str(product.get("store_id") or product.get("store_display_name") or "LOCAL")
    cleaned = re.sub(r"[^A-Za-z0-9]", "", combined).upper()
    return cleaned[:6] or "LOCAL"


def _support_store_name(product: dict) -> str:
    store_id = str(product.get("store_id") or product.get("store_display_name") or "LOCAL USER").strip()
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", store_id).strip("_").upper()
    return cleaned or "LOCAL_USER"


def _compact_product_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "", value)
    return cleaned or "Product"


def _support_product_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_")
    return cleaned or "Product"
