"""Rewrite a Forge DIM archive as complete, independently readable DIM parts."""

import errno
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import xml.etree.ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_FILECOUNT_LIMIT, ZipFile, ZipInfo

from forge.cancellation import copy_checked, no_cancel


DIM_MAX_ARCHIVE_BYTES = 2_000_000_000
_CONTROL_FILES = {"Manifest.dsx", "Supplement.dsx"}
_SUPPLEMENT_FIELDS = {"ProductName", "InstallTypes", "ProductTags"}
_PACKAGE_NAME = re.compile(r"([A-Z][A-Z0-9]{0,6}\d{8})-(\d{2})_([A-Za-z0-9]+)\.zip")
_METADATA_LIMIT = 32 * 1024 * 1024
_ZIP_AND_CONTROL_RESERVE = 1024


def _read_xml(archive, name, tag):
    info = archive.getinfo(name)
    if info.file_size > _METADATA_LIMIT:
        raise ValueError(f"DIM control file exceeds the metadata size limit: {name}")
    try:
        root = ET.fromstring(archive.read(info))
    except ET.ParseError as exc:
        raise ValueError(f"Invalid DIM control file: {name}") from exc
    if root.tag != tag:
        raise ValueError(f"Unexpected DIM control file: {name}")
    return root


def _members(archive):
    names = set()
    members = {}
    for info in archive.infolist():
        name = info.filename
        if name.casefold() in names:
            raise ValueError(f"Duplicate path in DIM archive: {name}")
        names.add(name.casefold())
        if name in _CONTROL_FILES:
            continue
        parts = name.split("/")
        if (len(parts) < 3 or parts[0] != "Content" or info.is_dir()
                or any(part in {"", ".", ".."} or ":" in part or "\\" in part or "\0" in part for part in parts)):
            raise ValueError(f"Unexpected path in DIM archive: {name}")
        members[name] = info
    return members


def _weight(info):
    # Budget for expansion when deflating incompressible data, both ZIP headers,
    # and this member's manifest entry. Check the actual ZIP size as well.
    return info.file_size + (info.file_size // 1024 + 1) * 8 + 256 + 10 * len(info.filename.encode("utf-8"))


def _partition(members, capacity, max_parts):
    support, content = [], []
    for info in members.values():
        path = info.filename.casefold()
        # DIM imports Smart Content while installing a part. Keep the browsable
        # presets and their artwork with the DSX that registers them.
        if path.startswith("content/runtime/support/") or not path.startswith(("content/data/", "content/runtime/")):
            support.append(info)
        else:
            content.append(info)
    support_weight = sum(map(_weight, support))
    max_members = ZIP_FILECOUNT_LIMIT - len(_CONTROL_FILES)
    if support_weight > capacity or len(support) > max_members:
        raise ValueError("The product's presets, artwork, and Smart Content metadata cannot fit together in one DIM part.")
    content.sort(key=lambda info: (-_weight(info), info.filename))
    for info in content:
        if _weight(info) > capacity:
            raise ValueError(f"One file is too large for a DIM part: {info.filename}")
    total = sum(map(_weight, content)) + support_weight
    least = max(2, (total + capacity - 1) // capacity, (len(members) + max_members - 1) // max_members)
    for count in range(least, max_parts + 1):
        bins = [[] for _ in range(count)]
        bins[-1].extend(support)
        loads = [0] * (count - 1) + [support_weight]
        for info in content:
            index = min((i for i in range(count) if len(bins[i]) < max_members), key=loads.__getitem__, default=None)
            size = _weight(info)
            if index is None or loads[index] + size > capacity:
                break
            bins[index].append(info)
            loads[index] += size
        else:
            return tuple(tuple(sorted(part, key=lambda member: member.filename)) for part in bins if part)
    raise ValueError("There are not enough available package numbers for this split DIM product.")


def _publish(parts, output, overwrite):
    targets = tuple(output / part.name for part in parts)
    for index, target in enumerate(targets):
        if os.path.lexists(target) and not (index == 0 and overwrite):
            raise FileExistsError(errno.EEXIST, "DIM package part already exists", target)
    created = []
    try:
        # Replace an existing primary ZIP only after every new part is published.
        for index in reversed(range(len(parts))):
            part, target = parts[index], targets[index]
            if index == 0 and overwrite:
                os.replace(part, target)
            else:
                if os.name == "nt":
                    os.rename(part, target)
                else:
                    os.link(part, target)
                created.append(target)
    except BaseException:
        for target in created:
            target.unlink(missing_ok=True)
        raise
    return targets


def split_dim_package(source: Path, output_folder: Path, *, package_name: str | None = None,
                      max_bytes: int = DIM_MAX_ARCHIVE_BYTES, overwrite=False, check_cancel=no_cancel) -> tuple[Path, ...]:
    """Split an existing content-only DIM ZIP without changing its payload or product identity."""
    source, output_folder = Path(source), Path(output_folder)
    name = _PACKAGE_NAME.fullmatch(package_name or source.name)
    if not name or int(name[2]) < 1:
        raise ValueError("Use a numbered DIM ZIP to split a product package.")
    if not _ZIP_AND_CONTROL_RESERVE < max_bytes <= DIM_MAX_ARCHIVE_BYTES:
        raise ValueError("DIM split size must be above the header reserve and at most 2 GB.")
    if source.resolve() == (output_folder / name[0]).resolve():
        raise ValueError("Choose a separate output folder; splitting must preserve the original ZIP.")
    output_folder.mkdir(parents=True, exist_ok=True)
    check_cancel()
    with TemporaryDirectory(prefix=".forge-dim-parts-", dir=output_folder) as staged:
        with ZipFile(source) as archive:
            members = _members(archive)
            manifest = _read_xml(archive, "Manifest.dsx", "DAZInstallManifest")
            supplement = _read_xml(archive, "Supplement.dsx", "ProductSupplement")
            try:
                files = {row.attrib["VALUE"]: row for row in manifest if row.tag == "File"
                         and row.get("TARGET") == "Content" and row.get("ACTION") == "Install"}
            except KeyError as exc:
                raise ValueError("The DIM manifest contains an invalid file entry.") from exc
            if (not members or set(files) != members.keys() or len(list(manifest)) != len(files) + 1
                    or manifest.find("GlobalID") is None):
                raise ValueError("Only matching content-only DIM manifests can be split.")
            title = supplement.find("ProductName")
            if title is None or not title.get("VALUE"):
                raise ValueError("The DIM package is missing its product name.")
            if any(field.tag not in _SUPPLEMENT_FIELDS for field in supplement):
                raise ValueError("The package has additional DIM install rules. Repack it in Forge before splitting.")
            # Keep Forge's supplement fields and let DIM derive each part ID from the filename.
            product_name = title.attrib["VALUE"]
            clean_supplement = ET.Element(supplement.tag, supplement.attrib)
            for field in supplement:
                ET.SubElement(clean_supplement, field.tag, field.attrib)
            title = clean_supplement.find("ProductName")
            reserve = _ZIP_AND_CONTROL_RESERVE + len(ET.tostring(clean_supplement)) + len(archive.comment)
            if reserve >= max_bytes:
                raise ValueError("The DIM package headers exceed the part size limit.")
            parts = _partition(members, max_bytes - reserve, 100 - int(name[2]))
            staged_paths = []
            for index, part in enumerate(parts):
                check_cancel()
                target = Path(staged) / f"{name[1]}-{int(name[2]) + index:02d}_{name[3]}.zip"
                staged_paths.append(target)
                root = ET.Element(manifest.tag, manifest.attrib)
                ET.SubElement(root, "GlobalID", manifest.find("GlobalID").attrib)
                for info in part:
                    ET.SubElement(root, "File", files[info.filename].attrib)
                title.set("VALUE", f"{product_name} (Part {index + 1} of {len(parts)})" if len(parts) > 1 else product_name)
                with ZipFile(target, "w", ZIP_DEFLATED, allowZip64=False) as output:
                    output.comment = archive.comment
                    output.writestr("Manifest.dsx", ET.tostring(root, encoding="utf-8"))
                    output.writestr("Supplement.dsx", ET.tostring(clean_supplement, encoding="utf-8"))
                    for info in part:
                        member = ZipInfo(info.filename, info.date_time)
                        member.file_size = info.file_size
                        member.compress_type = ZIP_DEFLATED
                        with archive.open(info) as content, output.open(member, "w") as stream:
                            copy_checked(content, stream, check_cancel)
                if target.stat().st_size >= max_bytes:
                    raise ValueError(f"{target.name} exceeds the DIM part size limit.")
        check_cancel()
        return _publish(staged_paths, output_folder, overwrite)
