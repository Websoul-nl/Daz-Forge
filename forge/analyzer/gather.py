"""Gather an installed DAZ product from its Runtime/Support DSX without repackaging DAZ base assets.

Only declared product files and dependencies with positive ownership evidence are
included. Referenced base, third-party and unresolved files stay in the report.
"""
from __future__ import annotations

from collections import deque
from functools import cache
from itertools import chain
from pathlib import Path, PurePosixPath
import json
import posixpath
import re
from typing import Iterable
from urllib.parse import unquote

from forge.analyzer.dson import DsonParseError, _decode_dson_bytes
from forge.analyzer.installed import InstalledProduct, find_library_file, load_installed_product, support_path_candidates
from forge.analyzer.scan_progress import ScanControl
from forge.analyzer.source import (
    DAZ_ROOTS, GatheredFile, SourceFile, SourceScan,
    SourceScanError, _find_duplicates,
)
from forge.analyzer.support import SupportParseError, parse_support_metadata

DSON_EXTENSIONS = frozenset({".duf", ".dsf", ".dse"})
REFERENCE_EXTENSIONS = frozenset({
    ".duf", ".dsf", ".dsa", ".dse", ".jpg", ".jpeg", ".png", ".tif",
    ".tiff", ".bmp", ".exr", ".hdr", ".tx", ".obj", ".mtl", ".dae",
    ".svg", ".webp",
})
THUMBNAIL_SUFFIXES = (".png", ".jpg", ".jpeg", ".tip.png", ".tip.jpg")
# Intentionally narrow. Never blacklist the entire DAZ 3D vendor directory:
# third-party products can legitimately have their own data there.
BASE_DATA = re.compile(
    r"^data/daz 3d/(?:genesis(?:[ /_-]|$)|victoria 4(?:/|$)|michael 4(?:/|$))",
    flags=re.IGNORECASE,
)
BASE_TEXTURES = re.compile(
    r"^runtime/textures/(?:daz(?: 3d)?/(?:characters/)?genesis(?:[ /_-]|$)"
    r"|daz/characters/(?:genesis(?:[ /_-]|$)|genesis\d))",
    flags=re.IGNORECASE,
)


def is_daz_base_file(content_path: str) -> bool:
    """Conservative built-in blacklist; installed base ownership is also checked."""
    normalized = content_path.replace("\\", "/").lstrip("/")
    lower = normalized.casefold()
    # Genesis morphs/UV sets can be third-party additions, but resources
    # specifically under DAZ 3D's own vendor namespace are protected.
    if BASE_DATA.search(normalized):
        if "/morphs/" in lower:
            return "/morphs/daz 3d/" in lower
        if "/uv sets/" in lower:
            return "/uv sets/daz 3d/" in lower
        return True
    return bool(BASE_TEXTURES.search(normalized))


def _normalized_path(raw: str, *, parent: str = "") -> str:
    """Convert DAZ URL paths to safe content-root-relative paths."""
    # Split the *encoded* URL first. %23 and %3F can be literal filename
    # characters and must not be mistaken for fragment/query delimiters.
    encoded = raw.strip().replace("\\", "/").split("#", 1)[0].split("?", 1)[0]
    value = unquote(encoded)
    if not value or value.startswith(("//", "http:", "https:", "file:")):
        return ""
    if re.match(r"^[a-zA-Z]:", value) or "\x00" in value:
        return ""
    if value.startswith("/"):
        value = value.lstrip("/")
    elif value.split("/", 1)[0].lower() not in DAZ_ROOTS and parent:
        value = posixpath.join(posixpath.dirname(parent), value)
    normalized = posixpath.normpath(value)
    parts = PurePosixPath(normalized).parts
    if not parts or any(part in {"..", "."} or ":" in part for part in parts):
        return ""
    if parts[0].lower() not in DAZ_ROOTS:
        return ""
    return "/".join(parts)


def _references(data: bytes, content_path: str, control: ScanControl | None = None) -> tuple[str, ...]:
    """Walk DSON JSON strings, including gzip/ZIP-compressed DAZ assets."""
    try:
        document = json.loads(_decode_dson_bytes(data))
    except (DsonParseError, ValueError, OSError, EOFError, ImportError, RecursionError) as exc:
        raise ValueError(f"Cannot inspect DSON {content_path}: {exc}") from exc
    result: set[str] = set()
    visited = 0

    def visit(node: object, *, image_metadata: bool = False) -> None:
        nonlocal visited
        if control:
            visited += 1
            if not visited % 1024:
                control.check()
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "asset_info" or (image_metadata and key in {"name", "label", "id"}):
                    continue
                visit(value, image_metadata=image_metadata or key == "image_library")
        elif isinstance(node, list):
            for value in node:
                visit(value, image_metadata=image_metadata)
        elif isinstance(node, str):
            normalized = _normalized_path(node, parent=content_path)
            if normalized and PurePosixPath(normalized).suffix.lower() in REFERENCE_EXTENSIONS:
                result.add(normalized)

    try:
        visit(document)
    except RecursionError as exc:
        raise ValueError(f"DSON reference tree is too deeply nested: {content_path}") from exc
    result.discard(content_path)
    return tuple(sorted(result, key=str.lower))


def _other_product_claims(roots: tuple[Path, ...], selected: Path, control: ScanControl | None
                          ) -> dict[tuple[Path, str], list[tuple[str, str | None]]]:
    """Index names only; check the filesystem when a selected path matches a claim."""
    claims: dict[tuple[Path, str], list[tuple[str, str | None]]] = {}
    checked = 0
    phase = "Checking other products for shared files"
    if control:
        control.report(phase, checked, "neighboring manifests checked")
    for root in roots:
        support_dir = root / "Runtime" / "Support"
        if not support_dir.is_dir() or not support_dir.resolve().is_relative_to(root):
            continue
        for path in support_dir.glob("*.dsx"):
            resolved = path.resolve()
            if resolved == selected or not resolved.is_relative_to(root):
                continue
            if control:
                control.report(phase, checked, "neighboring manifests checked")
            checked += 1
            try:
                metadata = parse_support_metadata(path.read_bytes())
            except (OSError, SupportParseError):
                continue
            owner = metadata.product_name or path.stem
            for index, raw in enumerate(chain((asset.path for asset in metadata.assets), metadata.support_assets)):
                if control and not index % 256:
                    control.check()
                candidates = support_path_candidates(raw)
                for position, name in enumerate(candidates):
                    if is_daz_base_file(name):
                        continue
                    bucket = claims.setdefault((root, name.casefold()), [])
                    # Preserve declaration order, but nothing can win after an exact match.
                    if not bucket or bucket[-1][1] is not None:
                        bucket.append((owner, candidates[0] if position else None))
    if control:
        control.report(phase, checked, "neighboring manifests checked", force=True)
    return claims


def _product_prefixes(declared: set[str]) -> set[str]:
    prefixes: set[str] = set()
    for content_path in declared:
        parts = content_path.split("/")
        lower = [part.casefold() for part in parts]
        if lower[0] == "data" and len(parts) >= 4:
            if lower[1:3] == ["daz 3d", "genesis 8"] or (
                lower[1] == "daz 3d" and lower[2].startswith("genesis ")
            ):
                for index, segment in enumerate(lower):
                    if segment in {"morphs", "uv sets"} and len(parts) > index + 2:
                        # Include only this vendor's subdirectory, not all
                        # Genesis morphs from other installed products.
                        # If a product directory exists after the author,
                        # keep the inferred ownership within that product.
                        depth = index + 3 if len(parts) > index + 3 else index + 2
                        prefixes.add("/".join(lower[:depth]) + "/")
                        break
            else:
                prefixes.add("/".join(lower[:3]) + "/")
        elif lower[:2] == ["runtime", "textures"] and len(parts) >= 5:
            prefixes.add("/".join(lower[:4]) + "/")
        elif lower[0] in {"people", "props", "environments", "figures"} and len(parts) >= 6:
            prefixes.add("/".join(lower[:-1]) + "/")
    return prefixes


def _product_related(content_path: str, prefixes: set[str]) -> bool:
    key = content_path.casefold()
    return any(key.startswith(prefix) for prefix in prefixes)


def gather_dsx(dsx: Path, extra_libraries: Iterable[Path] = (), *, product: InstalledProduct | None = None,
               control: ScanControl | None = None) -> SourceScan:
    product = product or load_installed_product(dsx, extra_libraries, control=control)
    if product.manifest != Path(dsx).resolve():
        raise SourceScanError("The inspected product does not match the selected DSX.")
    selected, root, roots = product.manifest, product.library, product.roots
    own_dsx = selected.relative_to(root).as_posix()
    declarations = {entry.path.casefold(): entry for entry in product.declarations}
    declared = {entry.path for entry in declarations.values()} | {own_dsx}
    claims = _other_product_claims(roots, selected, control)

    @cache
    def locate(path: str) -> tuple[Path | None, Path | None]:
        entry = declarations.get(path.casefold())
        return (entry.file, entry.library) if entry else find_library_file(roots, path)

    @cache
    def claimed_owner(library: Path | None, key: str) -> str | None:
        if library is not None:
            for owner, literal in claims.get((library, key), ()):
                # An escaped spelling only wins if the literal name is absent.
                if literal is None or find_library_file((library,), literal)[0] is None:
                    return owner
        return None

    # Product image and asset thumbnails are often omitted from SupportAssets.
    for suffix in (".jpg", ".jpeg", ".png"):
        image = selected.with_suffix(suffix)
        if image.is_file() and image.resolve().is_relative_to(root):
            declared.add(image.relative_to(root).as_posix())
    thumbnail_sources = tuple(declared)
    for checked, path in enumerate(thumbnail_sources):
        if control:
            control.report("Finding product thumbnails", checked, "files checked", total=len(thumbnail_sources))
        if PurePosixPath(path).suffix.lower() not in DSON_EXTENSIONS:
            continue
        location, library = locate(path)
        if location is None or is_daz_base_file(path) or claimed_owner(library, path.casefold()):
            continue
        for suffix in THUMBNAIL_SUFFIXES:
            thumbnail = locate(path + suffix)[0]
            if thumbnail:
                declared.add(path + suffix)
            if suffix.startswith(".tip."):
                tip_path = PurePosixPath(path).with_suffix(suffix).as_posix()
                if locate(tip_path)[0]:
                    declared.add(tip_path)

    owned_paths = set()
    for path in declared:
        if control:
            control.check()
        if not is_daz_base_file(path) and not claimed_owner(locate(path)[1], path.casefold()):
            owned_paths.add(path)
    prefixes = _product_prefixes(owned_paths)
    found: dict[str, SourceFile] = {}
    records: dict[str, GatheredFile] = {}
    warnings: list[str] = []
    hard_errors = [f"Invalid product declaration: {raw!r}" for raw in product.rejected]
    queue: deque[tuple[str, str]] = deque(
        (path, "Declared in product metadata") for path in sorted(declared, key=str.lower)
    )
    scheduled = {path.casefold() for path in declared}
    resolved_count = 0

    while queue:
        if control:
            control.report("Resolving product files", len(records), "paths checked",
                           resolved=resolved_count, queued=len(queue))
        content_path, via = queue.popleft()
        key = content_path.casefold()
        if key in records:
            continue
        explicitly_owned = content_path in declared
        if is_daz_base_file(content_path):
            records[key] = GatheredFile(content_path, "base", "Protected DAZ base asset")
            continue

        location, library = locate(content_path)
        if location is None:
            records[key] = GatheredFile(content_path, "missing", f"Referenced by {via}")
            if explicitly_owned:
                hard_errors.append(f"Product file missing: {content_path}")
            else:
                warnings.append(f"Unresolved dependency: {content_path} (from {via})")
            continue
        resolved_count += 1

        # Another product's ownership claim beats mere references, even if
        # the selected DSX also happens to list that shared dependency.
        owner = claimed_owner(library, key)
        if owner and content_path != own_dsx:
            records[key] = GatheredFile(
                content_path, "external", f"Owned by installed product: {owner}",
                str(location),
            )
            continue
        if not explicitly_owned:
            if not _product_related(content_path, prefixes):
                records[key] = GatheredFile(
                    content_path, "unknown",
                    "No ownership evidence; excluded from package", str(location),
                )
                warnings.append(f"Review unknown dependency: {content_path} (from {via})")
                continue

        source_file = SourceFile(str(location), content_path)
        details = location.stat()
        found[key] = source_file
        records[key] = GatheredFile(
            content_path, "included",
            "Declared by DSX" if explicitly_owned else f"Same product namespace; from {via}",
            str(location), details.st_size, details.st_mtime_ns,
        )
        if not explicitly_owned:
            warnings.append(f"Inferred product dependency: {content_path} (from {via})")

        if PurePosixPath(content_path).suffix.lower() in DSON_EXTENSIONS:
            try:
                references = _references(location.read_bytes(), content_path, control)
            except ValueError as exc:
                warnings.append(str(exc))
                continue
            for reference in references:
                key = reference.casefold()
                if key not in scheduled:
                    queue.append((reference, content_path))
                    scheduled.add(key)
        elif PurePosixPath(content_path).suffix.lower() in {".dsa", ".dse"}:
            warnings.append(f"Dynamic script references cannot be fully inspected: {content_path}")

    if control:
        control.report("Resolving product files", len(records), "paths checked",
                       resolved=resolved_count, queued=0, force=True)
    files = tuple(sorted(found.values(), key=lambda item: item.content_path.casefold()))
    if not any(not file.content_path.casefold().startswith("runtime/support/") for file in files):
        hard_errors.append("No owned product files were found to repackage.")
    records_sorted = tuple(sorted(records.values(), key=lambda item: (item.status, item.content_path.casefold())))
    return SourceScan(
        source_kind="dsx",
        source_path=str(selected),
        content_root=str(root),
        files=files,
        duplicates=_find_duplicates(files),
        warnings=tuple(dict.fromkeys(warnings)),
        hard_errors=tuple(dict.fromkeys(hard_errors)),
        gathered_files=records_sorted,
        support_metadata=product.metadata,
        declared_hints=tuple((entry.path, entry.hint) for entry in declarations.values() if entry.hint is not None),
    )
