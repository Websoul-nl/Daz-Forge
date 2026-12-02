from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path, PurePosixPath
import stat
from typing import Iterable
from zipfile import ZipFile

from forge.analyzer.scan_progress import ScanControl
from forge.analyzer.support import SupportAssetHint, SupportMetadata


DAZ_ROOTS = frozenset(
    {
        "animals",
        "cameras",
        "camera presets",
        "data",
        "documentation",
        "environments",
        "figures",
        "general",
        "light presets",
        "lights",
        "people",
        "presets",
        "props",
        "render presets",
        "runtime",
        "scenes",
        "scripts",
        "shader presets",
        "shaders",
        "vehicles",
    }
)


class SourceScanError(ValueError):
    """Raised when a source cannot be scanned as a DAZ content source."""


class UnsafeArchivePathError(SourceScanError):
    """Raised when a zip member path could escape the intended source root."""


@dataclass(frozen=True)
class SourceFile:
    source_path: str
    content_path: str


@dataclass(frozen=True)
class DuplicateContentPath:
    normalized_key: str
    content_paths: tuple[str, ...]


@dataclass(frozen=True)
class GatheredFile:
    content_path: str
    status: str
    reason: str
    source_path: str = ""
    size_bytes: int = 0
    modified_ns: int = 0


@dataclass(frozen=True)
class SourceScan:
    source_kind: str
    source_path: str
    content_root: str
    files: tuple[SourceFile, ...]
    duplicates: tuple[DuplicateContentPath, ...]
    warnings: tuple[str, ...] = ()
    hard_errors: tuple[str, ...] = ()
    gathered_files: tuple[GatheredFile, ...] = ()
    support_metadata: SupportMetadata | None = None
    declared_hints: tuple[tuple[str, SupportAssetHint], ...] = ()


def source_snapshot(scan: SourceScan, *, control: ScanControl | None = None) -> str:
    """Fingerprint a review's source and on-disk files without loading textures into memory."""
    digest = sha256()
    def add(parts):
        digest.update(repr(parts).encode("utf-8", errors="surrogatepass"))
        digest.update(b"\0")

    source = Path(scan.source_path).resolve()
    add((scan.source_kind, str(source)))
    if scan.source_kind in {"zip", "dsx"}:
        info = source.stat()
        add((info.st_size, info.st_mtime_ns, info.st_ino))
        if scan.source_kind == "dsx":
            digest.update(source.read_bytes())
    for checked, file in enumerate(scan.files):
        if control:
            control.report("Verifying inventory", checked, "files checked", total=len(scan.files))
        add((file.content_path, file.source_path))
        if scan.source_kind != "zip":
            path = Path(file.source_path) if scan.source_kind == "dsx" else source / file.source_path
            info = path.stat()
            add((info.st_size, info.st_mtime_ns, info.st_ino))
    if control:
        control.report("Verifying inventory", len(scan.files), "files checked", total=len(scan.files), force=True)
    return digest.hexdigest()


def scan_source(path: Path, extra_libraries: Iterable[Path] = (), *, control: ScanControl | None = None) -> SourceScan:
    source = Path(path)
    if source.is_dir():
        return _scan_folder(source)
    if source.is_file() and source.suffix.lower() == ".zip":
        return _scan_zip(source, control)
    if source.is_file() and source.suffix.lower() == ".dsx":
        from forge.analyzer.gather import gather_dsx
        return gather_dsx(source, extra_libraries, control=control)
    raise SourceScanError(f"Source must be a folder, zip or product DSX file: {source}")


def read_source_file(scan: SourceScan, source_file: SourceFile) -> bytes:
    if scan.source_kind == "dsx":
        return Path(source_file.source_path).read_bytes()
    if scan.source_kind == "folder":
        return (Path(scan.source_path) / source_file.source_path).read_bytes()
    if scan.source_kind == "zip":
        with ZipFile(scan.source_path) as archive:
            return archive.read(source_file.source_path)
    raise SourceScanError(f"Unknown source kind: {scan.source_kind}")


def _scan_folder(path: Path) -> SourceScan:
    resolved_root = path.resolve()
    names = []
    for file in path.rglob("*"):
        if not file.is_file():
            continue
        if not file.resolve().is_relative_to(resolved_root):
            raise SourceScanError(f"Source contains a file linked outside its root: {file}")
        names.append(_path_to_posix(file.relative_to(path)))
    names.sort()
    try:
        return _build_scan("folder", str(path), names)
    except SourceScanError:
        zip_names = [name for name in names if PurePosixPath(name).suffix.lower() == ".zip"]
        if len(zip_names) == 1:
            scan = _scan_zip(path / zip_names[0])
            return replace(scan, warnings=scan.warnings + ("folder-wrapper-single-zip",))
        raise


def _scan_zip(path: Path, control: ScanControl | None = None) -> SourceScan:
    if control:
        control.report("Reading ZIP directory", 0, "archive entries checked")
    with ZipFile(path) as archive:
        names = []
        members = archive.infolist()
        for checked, info in enumerate(members):
            if control:
                control.report("Checking ZIP contents", checked, "archive entries checked", total=len(members))
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise SourceScanError(f"Archive contains a symbolic-link entry: {info.filename}")
            names.append(_validate_archive_member(info.filename))
        names.sort()
    if control:
        control.check()
    scan = _build_scan("zip", str(path), names)
    if control:
        control.report("Checking ZIP contents", len(members), "archive entries checked", total=len(members),
                       resolved=len(scan.files), force=True)
    return scan


def _build_scan(source_kind: str, source_path: str, source_names: list[str]) -> SourceScan:
    content_root = _detect_content_root(source_names)
    content_files = tuple(
        SourceFile(source_path=name, content_path=_strip_root(name, content_root))
        for name in source_names
        if _is_under_root(name, content_root)
    )
    duplicates = _find_duplicates(content_files)
    return SourceScan(
        source_kind=source_kind,
        source_path=source_path,
        content_root=content_root,
        files=content_files,
        duplicates=duplicates,
    )


def _detect_content_root(names: list[str]) -> str:
    if not names:
        raise SourceScanError("Source does not contain files.")

    for name in names:
        top = name.split("/", 1)[0]
        if top.casefold() == "content" and _has_daz_root_at_prefix(names, top):
            return top

    if _has_daz_root_at_prefix(names, ""):
        return ""

    top_levels = {name.split("/", 1)[0] for name in names}
    if len(top_levels) == 1:
        wrapper = next(iter(top_levels))
        for name in names:
            parts = name.split("/")
            if len(parts) > 1 and parts[0] == wrapper and parts[1].casefold() == "content":
                wrapper_content = f"{wrapper}/{parts[1]}"
                if _has_daz_root_at_prefix(names, wrapper_content):
                    return wrapper_content
        if _has_daz_root_at_prefix(names, wrapper):
            return wrapper

    raise SourceScanError("Could not detect a DAZ content root.")


def _has_daz_root_at_prefix(names: list[str], prefix: str) -> bool:
    prefix_parts = _parts(prefix)
    root_index = len(prefix_parts)
    for name in names:
        parts = _parts(name)
        if len(parts) <= root_index:
            continue
        if prefix_parts and tuple(parts[: len(prefix_parts)]) != tuple(prefix_parts):
            continue
        if parts[root_index].lower() in DAZ_ROOTS:
            return True
    return False


def _strip_root(name: str, root: str) -> str:
    if root == "":
        return name
    prefix = f"{root}/"
    if not name.startswith(prefix):
        raise SourceScanError(f"Path is not under content root {root}: {name}")
    return name[len(prefix) :]


def _is_under_root(name: str, root: str) -> bool:
    if root == "":
        return True
    return name.startswith(f"{root}/")


def _find_duplicates(files: tuple[SourceFile, ...]) -> tuple[DuplicateContentPath, ...]:
    seen: dict[str, list[str]] = {}
    for file in files:
        key = file.content_path.casefold()
        seen.setdefault(key, []).append(file.content_path)

    duplicates = [
        DuplicateContentPath(normalized_key=key, content_paths=tuple(paths))
        for key, paths in sorted(seen.items())
        if len(paths) > 1
    ]
    return tuple(duplicates)


def _validate_archive_member(name: str) -> str:
    normalized = name.replace("\\", "/")
    if not normalized or normalized.endswith("/"):
        return normalized
    if normalized.startswith("/"):
        raise UnsafeArchivePathError(f"Archive member uses an absolute path: {name}")
    # PurePosixPath silently drops '.' and empty segments, leaving a path that
    # differs from the real ZIP member name. Validate raw segments first.
    parts = normalized.split("/")
    if "\x00" in normalized or any(part in {"", ".", ".."} or ":" in part for part in parts):
        raise UnsafeArchivePathError(f"Archive member contains an unsafe path segment: {name}")
    return PurePosixPath(normalized).as_posix()


def _parts(value: str) -> tuple[str, ...]:
    if value == "":
        return ()
    return tuple(PurePosixPath(value).parts)


def _path_to_posix(path: Path) -> str:
    return path.as_posix()
