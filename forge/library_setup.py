from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


_DAZ_DATA = Path("data/Daz 3D")
_G9_BASE = _DAZ_DATA / "Genesis 9/Base"
G9_GEOMETRY = _G9_BASE / "Genesis9.dsf"
G9_UV = _G9_BASE / "UV Sets/Daz 3D/Base/Base Multi UDIM.dsf"
G9_PBR_SHADER = Path("data/DAZ 3D/Built-in Content/Daz Iray PBRSkin/PBRSkin.dsf")
G9_LIBRARY_REQUIRED = "Add a library with Genesis 9 base geometry and Base Multi UDIM in Settings."


@dataclass(frozen=True)
class AssetSpec:
    label: str
    files: tuple[Path, ...]


@dataclass(frozen=True)
class AssetCheck:
    spec: AssetSpec
    found: tuple[tuple[Path, ...], ...]


def _figure(label: str, folder: str, mesh: str, uv: str) -> AssetSpec:
    root = _DAZ_DATA / "Genesis 8" / folder
    return AssetSpec(label, (root / mesh, root / "UV Sets/Daz 3D/Base" / uv))


G81F_BASE = _figure("Genesis 8.1 Female", "Female 8_1", "Genesis8_1Female.dsf", "Base 8.1 Female.dsf")

BASE_ASSETS = (
    _figure("Genesis 8 Female", "Female", "Genesis8Female.dsf", "Base Female.dsf"),
    _figure("Genesis 8 Male", "Male", "Genesis8Male.dsf", "Base Male.dsf"),
    G81F_BASE,
    _figure("Genesis 8.1 Male", "Male 8_1", "Genesis8_1Male.dsf", "Base 8.1 Male.dsf"),
    AssetSpec("Genesis 9", (G9_GEOMETRY, G9_UV)),
    AssetSpec("Genesis 9 PBRSkin shader (optional)", (G9_PBR_SHADER,)),
)

G9_CLONES = tuple(AssetSpec(f"Genesis 8 {gender} clone",
                          (_G9_BASE / "Morphs/Daz 3D/Clones" / f"CloneGenesis8{gender}.dsf",))
                  for gender in ("Female", "Male"))


def _anatomical(label: str, folder: str, mesh: str, uv: str = "default.dsf") -> AssetSpec:
    root = _DAZ_DATA / folder
    return AssetSpec(label, (root / mesh, root / "UV Sets/Daz 3D/Base" / uv))


ANATOMICAL_ASSETS = (
    _anatomical("Genesis 8 Female AE", "Genesis 8/Female Genitalia", "Genesis8FemaleGenitalia.dsf"),
    _anatomical("Genesis 8 Male AE", "Genesis 8/Male Genitalia", "G8MGenitalia.dsf"),
    _anatomical("Genesis 9 Female AE", "Genesis 9/Anatomical Elements Female",
                "Genesis9FemaleGenitalia.dsf", "Default UVs UDIM 1012.dsf"),
    _anatomical("Genesis 9 Male AE", "Genesis 9/Anatomical Elements Male",
                "Genesis9MaleGenitalia.dsf", "Default UVs UDIM 1011.dsf"),
)
G81_FEMALE_AE_FOR_MALE = _anatomical(
    "Genesis 8.1 Female AE for Male", "Genesis 8/Genesis 8 Female Genitalia for G8M", "Genesis8FemaleGenitalia.dsf",
)
G81_MALE_AE_FOR_FEMALE = _anatomical(
    "Genesis 8.1 Male AE for Female", "Genesis 8/Genesis 8 Male Genitalia For G8F", "G8MGenitalia.dsf",
)


def anatomical_transfer_assets(libraries, gender: str, *, female_on_male: bool = False,
                               male_on_female: bool = False) -> dict[str, Path]:
    """Return the matching stock grafts and UVs only when the pair is installed."""
    offset = ("Female", "Male").index(gender)
    roots = _roots(libraries)
    source, target = ANATOMICAL_ASSETS[offset], ANATOMICAL_ASSETS[offset + 2]
    if female_on_male:
        if gender != "Male" or male_on_female:
            raise ValueError("The female-for-male graft requires a Genesis 8.1 Male donor.")
        source, target = G81_FEMALE_AE_FOR_MALE, ANATOMICAL_ASSETS[2]
    if male_on_female:
        if gender != "Female":
            raise ValueError("The male-for-female graft requires a Genesis 8.1 Female donor.")
        source, target = G81_MALE_AE_FOR_FEMALE, ANATOMICAL_ASSETS[3]
    paths = {}
    for spec, prefix in ((source, "source"), (target, "target")):
        for name, relative in zip(("geometry", "uv"), spec.files, strict=True):
            found = next((root / relative for root in roots if _is_file(root / relative)), None)
            if found is None:
                return {}
            paths[f"{prefix}_{name}"] = found
    return paths


def _roots(libraries: Iterable[str | Path]) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(Path(root).expanduser() for root in libraries if str(root).strip()))


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def has_g9_base(root: Path) -> bool:
    return _is_file(root / G9_GEOMETRY) and _is_file(root / G9_UV)


def find_g9_library(libraries: Iterable[str | Path]) -> Path | None:
    return next((root for root in _roots(libraries) if has_g9_base(root)), None)


def _check_assets(roots: tuple[Path, ...], specs: tuple[AssetSpec, ...]) -> tuple[AssetCheck, ...]:
    return tuple(AssetCheck(spec, tuple(
        tuple(root / relative for root in roots if _is_file(root / relative))
        for relative in spec.files
    )) for spec in specs)


def check_setup(libraries: Iterable[str | Path]) -> str:
    roots = _roots(libraries)
    if not roots:
        return "No content libraries configured. Add the folders containing your DAZ content."
    g9_root = find_g9_library(roots)
    lines = [f"Genesis 9 skin library: {g9_root}" if g9_root else
             "Genesis 9 skin library: not found (base mesh and Base Multi UDIM must be in the same library)."]
    if g9_root and not _is_file(g9_root / G9_PBR_SHADER):
        lines.append("PBRSkin shader not found in the selected Genesis 9 skin library.")
    for heading, specs in (("Starter Essentials", BASE_ASSETS), ("Genesis 9 clones", G9_CLONES),
                           ("Anatomical Elements (optional)", (*ANATOMICAL_ASSETS, G81_FEMALE_AE_FOR_MALE,
                                                               G81_MALE_AE_FOR_FEMALE))):
        lines.extend(("", heading))
        for check in _check_assets(roots, specs):
            found = sum(bool(paths) for paths in check.found)
            status = "Found" if found == len(check.found) else "Partial" if found else "Not found"
            lines.append(f"{check.spec.label}: {status}")
            for relative, paths in zip(check.spec.files, check.found):
                if paths:
                    lines.extend(f"  {path}" for path in paths)
                else:
                    lines.append(f"  Missing: {relative.as_posix()}")
    return "\n".join(lines)
