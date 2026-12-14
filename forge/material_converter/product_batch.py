"""Group DSX materials and assemble independently converted skins into one content tree."""

from dataclasses import dataclass
from hashlib import file_digest
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import unquote

from forge.cancellation import no_cancel

from .pbr_presets import read_dson
from .product import CharacterProduct, SkinCandidate


@dataclass(frozen=True)
class MaterialGroup:
    folders: tuple[str, ...]
    texture_folder: str
    skin_label: str
    variants: tuple[Path, ...]


def _folder_name(value: str, fallback: str) -> str:
    name = re.sub(r'[\\/:*?"<>|%#\x00-\x1f]', "_", value)[:48].strip(" .")
    if not name or re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", name.partition(".")[0], re.IGNORECASE):
        return fallback
    return name


def _base_rank(candidate: SkinCandidate) -> int:
    name = candidate.path.stem.casefold()
    if name.endswith("base zero"):
        return 0
    if name.endswith(" base") or name.endswith("full body"):
        return 1
    return 3 if name.endswith("head only") else 2


def material_groups(product: CharacterProduct, ready: tuple[SkinCandidate, ...]) -> tuple[
    dict[Path, MaterialGroup], list[dict],
]:
    """Keep family variants on a reference full skin, never on a different family."""
    families: dict[str, list[SkinCandidate]] = {}
    for candidate in product.skins:
        family = PurePosixPath(candidate.label).parent.as_posix().casefold()
        families.setdefault(family, []).append(candidate)
    ready_paths = {candidate.path for candidate in ready}
    references = {
        family: min((item for item in candidates if item.path in ready_paths), key=_base_rank, default=None)
        for family, candidates in families.items()
    }
    shared = min(ready, key=_base_rank)
    ordered_families = sorted(families, key=len, reverse=True)
    labels = dict(product.variant_labels)
    variants: dict[Path, list[Path]] = {candidate.path: [] for candidate in ready}
    review = []
    for path in product.variants:
        label = labels.get(path, path.name)
        relative = PurePosixPath(label.casefold())
        family = next((name for name in ordered_families if relative.is_relative_to(name)), None)
        reference = shared if family is None else references[family]
        if reference is None:
            review.append({"route": "Product", "target": label, "reason": "No compatible full skin in this material family."})
        else:
            variants[reference.path].append(path)

    groups = {}
    used = set()
    names = set()
    indices = {candidate.path: index for index, candidate in enumerate(product.skins, 1)}
    for candidate in ready:
        index = indices[candidate.path]
        family = _folder_name(PurePosixPath(candidate.label).parent.name, "Skins")
        name = _folder_name(candidate.path.stem, f"Skin {index}")
        prefix = (family,) if len(families) > 1 else ()
        folders = (*prefix, name)
        while tuple(piece.casefold() for piece in folders) in used:
            folders = (*prefix, f"{folders[-1]} ({index})")
        used.add(tuple(piece.casefold() for piece in folders))
        family_label = re.sub(r"^\d+[ ._-]+", "", family)
        label = f"{family_label} {name}" if prefix and family_label.casefold() not in name.casefold() else name
        label = _folder_name(label, f"Skin {index}")
        while label.casefold() in names:
            label = f"{label} ({index})"
        names.add(label.casefold())
        groups[candidate.path] = MaterialGroup(folders, f"Skin {index:03d}", label, tuple(variants[candidate.path]))
    return groups, review


def _rewrite_texture_urls(value, aliases: dict[str, str]):
    if isinstance(value, str) and value.startswith("/"):
        return aliases.get(unquote(value), value)
    if isinstance(value, list):
        return [_rewrite_texture_urls(item, aliases) for item in value]
    if isinstance(value, dict):
        return {_rewrite_texture_urls(key, aliases): _rewrite_texture_urls(item, aliases) for key, item in value.items()}
    return value


def merge_material_content(source: Path, combined: Path, textures: dict, report: dict, *, check_cancel=no_cancel) -> tuple[dict, dict[str, str]]:
    """Reuse identical generated texture files and update generated DSON references."""
    files = sorted(path for path in source.rglob("*") if path.is_file())
    aliases = {}
    for path in files:
        check_cancel()
        relative = path.relative_to(source)
        if (combined / relative).exists():
            raise ValueError(f"Duplicate batch output: {relative.as_posix()}")
        if relative.parts[:3] == ("Runtime", "Textures", "DazForge"):
            with path.open("rb") as stream:
                digest = file_digest(stream, "sha256").digest()
            url = "/" + relative.as_posix()
            first = textures.setdefault((path.suffix.casefold(), digest), url)
            if first != url:
                aliases[url] = first
    for path in files:
        check_cancel()
        relative = path.relative_to(source)
        if "/" + relative.as_posix() in aliases:
            continue
        if aliases and path.suffix.casefold() == ".duf":
            document = _rewrite_texture_urls(read_dson(path), aliases)
            path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
        target = combined / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        path.rename(target)
    return _rewrite_texture_urls(report, aliases), aliases
