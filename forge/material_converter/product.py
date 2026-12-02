"""Discover character presets declared by one installed DAZ product."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from forge.analyzer.installed import InstalledProduct, load_installed_product
from forge.analyzer.scan_progress import ScanControl
from forge.analyzer.source import SourceScan
from .character import SkinSource, UV_NAMES, inspect_skin
from .pbr_presets import read_dson


_SKIN_PRESETS = {"preset_material", "preset_hierarchical_material"}
_VARIANT_PRESETS = _SKIN_PRESETS | {"preset_layered_image", "preset_shader", "preset_properties"}


@dataclass(frozen=True)
class SkinCandidate:
    path: Path
    label: str
    source: SkinSource | None


@dataclass(frozen=True)
class CharacterProduct:
    manifest: Path
    root: Path
    name: str
    skins: tuple[SkinCandidate, ...]
    variants: tuple[Path, ...]
    missing: tuple[str, ...]
    roots: tuple[Path, ...] = ()
    variant_labels: tuple[tuple[Path, str], ...] = ()


def load_character_product(path: Path, *, product: InstalledProduct | None = None,
                           scan: SourceScan | None = None, extra_libraries=(),
                           control: ScanControl | None = None) -> CharacterProduct:
    product = product or load_installed_product(path, extra_libraries, control=control)
    if Path(path).resolve() != product.manifest:
        raise ValueError("The inspected product does not match the selected DSX.")
    skins, variants, missing = [], [], []
    labels = []
    excluded = {item.content_path.casefold() for item in scan.gathered_files if item.status in {"base", "external"}} if scan else set()
    for checked, entry in enumerate(product.declarations):
        if control:
            control.report("Finding skin presets", checked, "declarations checked", total=len(product.declarations))
        rel = entry.path
        parts = PurePosixPath(rel).parts
        if (PurePosixPath(rel).suffix.casefold() != ".duf" or rel.casefold() in excluded
                or parts[0].casefold() not in {"people", "presets", "shaders", "shader presets"}):
            continue
        if entry.file is None:
            missing.append(rel)
            continue
        path = entry.file.resolve()
        labels.append((path, rel))
        try:
            document = read_dson(path)
            if not isinstance(document, dict) or not isinstance(document.get("asset_info", {}), dict):
                raise ValueError("Invalid DSON preset metadata.")
        except (ValueError, KeyError, OSError):
            hint = entry.hint.content_type.casefold() if entry.hint else ""
            if "material" in hint or "layered" in hint:
                variants.append(path)
            continue
        kind = document.get("asset_info", {}).get("type")
        if kind not in _VARIANT_PRESETS:
            continue
        if kind not in _SKIN_PRESETS:
            variants.append(path)
            continue
        try:
            source = inspect_skin(document)
        except (ValueError, KeyError):
            for uv in UV_NAMES:
                try:
                    inspect_skin(document, uv)
                except (ValueError, KeyError):
                    continue
                skins.append(SkinCandidate(path, rel, None))
                break
            else:
                variants.append(path)
        else:
            skins.append(SkinCandidate(path, rel, source))
    if control:
        control.report("Finding skin presets", len(product.declarations), "declarations checked",
                       total=len(product.declarations), force=True)
    return CharacterProduct(product.manifest, product.library, product.metadata.product_name or product.manifest.stem,
                            tuple(skins), tuple(variants), tuple(missing), product.roots, tuple(labels))
