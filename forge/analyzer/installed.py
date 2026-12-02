"""Canonical DSX declarations and the library that actually supplies each file."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Iterable
from urllib.parse import unquote
from itertools import chain

from forge.analyzer.scan_progress import ScanControl
from forge.analyzer.source import DAZ_ROOTS, SourceScan, SourceScanError, read_source_file
from forge.analyzer.support import SupportAssetHint, SupportMetadata, SupportParseError, parse_support_metadata


@dataclass(frozen=True)
class Declaration:
    path: str
    file: Path | None
    library: Path | None
    hint: SupportAssetHint | None = None


@dataclass(frozen=True)
class InstalledProduct:
    manifest: Path
    library: Path
    roots: tuple[Path, ...]
    metadata: SupportMetadata
    declarations: tuple[Declaration, ...]
    rejected: tuple[str, ...]
    image: Path | None
    manifest_digest: str


def _literal_path(raw: str) -> str:
    value = raw.strip().replace("\\", "/")
    if value.startswith("//"):
        return ""
    value = value.removeprefix("/")
    parts = value.split("/")
    if (parts[0].casefold() not in DAZ_ROOTS
            or any(part in {"", ".", ".."} or ":" in part or "\x00" in part for part in parts)):
        return ""
    return "/".join(parts)


def support_path_candidates(raw: str) -> tuple[str, ...]:
    # DSX values are file paths, not DSON URLs. Try the literal filename first,
    # then accept older manifests that percent-escaped some of their paths.
    literal = _literal_path(raw)
    if not literal:
        return ()
    if "%" not in raw:
        return (literal,)
    decoded = _literal_path(unquote(raw))
    return tuple(dict.fromkeys(path for path in (literal, decoded) if path))


def find_library_file(roots: tuple[Path, ...], content_path: str) -> tuple[Path | None, Path | None]:
    for root in roots:
        candidate = root.joinpath(*PurePosixPath(content_path).parts)
        if candidate.is_file() and candidate.resolve().is_relative_to(root):
            return candidate, root
    return None, None


def resolve_declaration(raw: str, roots: tuple[Path, ...], hint: SupportAssetHint | None = None) -> Declaration | None:
    candidates = support_path_candidates(raw)
    if not candidates:
        return None
    # Library precedence wins over the legacy encoding fallback.
    for root in roots:
        for path in candidates:
            location, library = find_library_file((root,), path)
            if location is not None:
                return Declaration(path, location, library, hint)
    if len(candidates) == 1 and _literal_path(unquote(raw)) == "" and unquote(raw) != raw:
        return None
    return Declaration(candidates[-1], None, None, hint)


def load_installed_product(path: Path, extra_libraries: Iterable[Path] = (),
                           *, control: ScanControl | None = None) -> InstalledProduct:
    if control:
        control.check()
    source = Path(path).resolve()
    if (not source.is_file() or source.suffix.casefold() != ".dsx"
            or source.parent.name.casefold() != "support" or source.parent.parent.name.casefold() != "runtime"):
        raise SourceScanError("Select an installed product DSX from its library's Runtime/Support folder.")
    root = source.parent.parent.parent
    roots = tuple(dict.fromkeys([root, *(Path(p).resolve() for p in extra_libraries if Path(p).is_dir())]))
    try:
        raw_manifest = source.read_bytes()
        metadata = parse_support_metadata(raw_manifest)
    except (OSError, SupportParseError) as exc:
        raise SourceScanError(f"Cannot read product DSX: {exc}") from exc
    if not metadata.assets and not metadata.support_assets:
        raise SourceScanError("DSX contains no Assets or SupportAssets to inspect.")
    entries: dict[str, Declaration] = {}
    rejected = []
    total = len(metadata.assets) + len(metadata.support_assets)
    declared = chain(((asset.path, asset) for asset in metadata.assets),
                     ((path, None) for path in metadata.support_assets))
    for checked, (raw, hint) in enumerate(declared):
        if control:
            control.report("Reading selected product", checked, "declarations checked", total=total)
        entry = resolve_declaration(raw, roots, hint)
        if entry is None:
            rejected.append(raw)
        else:
            entries.setdefault(entry.path.casefold(), entry)
    if control:
        control.report("Reading selected product", total, "declarations checked", total=total, force=True)
    image = next((p for ext in (".jpg", ".jpeg", ".png")
                  if (p := source.with_suffix(ext)).is_file() and p.resolve().is_relative_to(root)), None)
    if image is None:
        support_images = [e.file for e in entries.values() if e.file is not None
                          and e.path.casefold().startswith("runtime/support/")
                          and e.file.suffix.casefold() in {".jpg", ".jpeg", ".png"}]
        if len(support_images) == 1:
            image = support_images[0]
    return InstalledProduct(source, root, roots, metadata, tuple(entries.values()), tuple(rejected),
                            image, sha256(raw_manifest).hexdigest())


def scan_support_metadata(scan: SourceScan):
    """Use only the selected DSX for installed jobs; other source types can bundle metadata."""
    if scan.support_metadata is not None:
        yield scan.support_metadata
        return
    for file in scan.files:
        path = file.content_path.casefold()
        if path.startswith("runtime/support/") and path.endswith(".dsx"):
            try:
                yield parse_support_metadata(read_source_file(scan, file))
            except (OSError, SupportParseError):
                continue


def scan_support_hints(scan: SourceScan):
    if scan.support_metadata is not None:
        yield from scan.declared_hints
        return
    files = {f.content_path.casefold(): f.content_path for f in scan.files}
    for metadata in scan_support_metadata(scan):
        for hint in metadata.assets:
            for candidate in support_path_candidates(hint.path):
                if key := files.get(candidate.casefold()):
                    yield key, hint
                    break
