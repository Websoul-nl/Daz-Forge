"""Fit private head wearables with a separate DAZ process during Product export."""

from hashlib import file_digest, sha256
import json
from pathlib import Path, PurePosixPath
import shutil
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import quote, unquote
from uuid import uuid4

from forge.character_conversion.daz_environment import find_daz_studio, launch_external
from forge.cancellation import no_cancel
from forge.character_conversion.figure_profiles import figure_profile
from forge.material_converter.naming import g9_character_name
from forge.material_converter.package import _relative_path
from forge.material_converter.pbr_presets import read_dson
from forge.material_converter.preset_icons import write_preset_icons


_HELPER = Path(__file__).with_name("transfer_head_wearables.dsa")
_ROLES = {
    "Beard": ("Follower/Attachment/Head/Face", "/Default/Hair/Face"),
    "Eyebrows": ("Follower/Attachment/Head/Forehead/Eyebrows", "/Default/Anatomy/External"),
}
_FAILURES = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError)


def _write(path, document):
    path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")


def _find(libraries, relative):
    for library in libraries:
        path = (library / relative).resolve()
        if path.is_relative_to(library) and path.is_file():
            return path
    raise ValueError(f"Missing DAZ asset: {relative}")


def _asset(relative):
    return _relative_path(relative.partition("#")[0], uri=True)


def _reference_file(root, relative):
    return _find((root.resolve(),), _asset(relative))


def _stock_run(work, config, studio, check_cancel):
    studio = studio or find_daz_studio()
    instance = f"ForgeHeadWear_{uuid4().hex}"
    plan, report = work / "plan.json", work / "daz-report.json"
    _write(plan, config)
    command = [str(studio), "-instanceName", instance, "-noPrompt", "-headless", "-noDefaultScene",
               "-cleanOnExit", "1", "-scriptArg", plan.as_posix(), "-scriptArg", report.as_posix(), str(_HELPER)]
    with (work / "daz.log").open("wb") as stream, launch_external(command, stream) as process:
        try:
            deadline = monotonic() + 240
            while process.poll() is None:
                check_cancel()
                try:
                    process.wait(timeout=min(1, max(0, deadline - monotonic())))
                except TimeoutExpired:
                    if monotonic() >= deadline:
                        raise
        except TimeoutExpired as exc:
            raise ValueError("DAZ Studio timed out fitting the head attachments") from exc
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    if not report.is_file():
        raise ValueError("DAZ Studio did not return a wearable conversion result")
    answer = read_dson(report)
    if process.returncode or answer.get("error"):
        raise ValueError(answer.get("error", "DAZ Studio could not fit the head attachments"))
    return {entry["owner"]: entry for entry in answer["items"]}


def _plan(details, title, allowed):
    """Only retarget H-mats tied to the exact installed wearable that was inspected."""
    items = []
    for owner, entry in details.get("fitted_materials", {}).items():
        role = entry["role"]
        source = Path(entry["source"]).resolve()
        if role not in _ROLES or source not in allowed or not entry["presets"]:
            continue
        token, target = wearable_target(title, entry["label"], owner, role)
        item_name = f"{role} {token}"
        same_role = sum(item["role"] == role for item in items)
        label = f"{title} {role}" + (f" {same_role + 1}" if same_role else "")
        folder = PurePosixPath(f"People/Genesis 9/Anatomy/Daz Forge/{title}")
        items.append({"owner": owner, "source": source.as_posix(), "role": role, "itemName": item_name,
                      "target": target, "label": label,
                      "destination": (folder / f"{label}.duf").as_posix(),
                      "presets": tuple(entry["presets"]), "sourceLabel": entry["label"]})
    return items


def wearable_target(title, label, owner, role):
    token = sha256(f"{title}/{label}/{owner}".encode()).hexdigest()[:10]
    return token, f"ForgeG9{role}_{token}"


def discover_head_wearables(product, libraries):
    """Find product-owned head followers with unchanged UVs and no graft welding."""
    wearables = []
    for path, label in product.variant_labels if product else ():
        hint = path.stem.casefold()
        role = "Eyebrows" if "brow" in hint else "Beard" if "beard" in hint else None
        if not role or "materials" in PurePosixPath(label.casefold()).parts[:-1]:
            continue
        try:
            doc = read_dson(path)
            if doc["asset_info"]["type"] != "wearable":
                continue
            nodes = [node for node in doc["scene"]["nodes"] if node.get("parent") == "name://@selection:"]
            node, = nodes
            if node.get("conform_target") != "name://@selection:" or not node.get("name"):
                continue
            geometry, = node["geometries"]
            asset = read_dson(_find(libraries, _asset(geometry["url"])))
            mesh, = asset["geometry_library"]
            if any(mesh.get("graft", {}).values()):
                continue
            surfaces = frozenset(mesh["polygon_material_groups"]["values"])
            if surfaces:
                wearables.append((node["name"], role, path, label, surfaces))
        except _FAILURES:
            continue
    return tuple(wearables)


def _rewrite_hmat(document, old, target):
    scene = document["scene"]
    if (document["asset_info"]["type"] != "preset_hierarchical_material" or len(scene["nodes"]) != 2
            or scene["nodes"][0]["id"] != "Genesis9" or scene["nodes"][1]["id"] != old):
        raise ValueError("Cannot identify the attachment in the hierarchical material")
    scene["nodes"][1].update(id=target, url=f"name://@selection/{target}:")
    for row in scene["animations"]:
        owner, marker, address = row["url"].partition("#materials/")
        if not marker or unquote(owner) != old:
            raise ValueError("The material changes an unexpected node")
        row["url"] = target + marker + address


def _validate_wearable(native, libraries, item):
    path = native / item["destination"]
    document = read_dson(path)
    node = document["scene"]["nodes"][0]
    original = next(row for row in read_dson(Path(item["source"]))["scene"]["nodes"]
                    if row.get("name") == item["owner"])
    if (document["asset_info"]["type"] != "wearable" or node.get("name") != item["target"]
            or node.get("parent") != "name://@selection:" or node.get("conform_target") != "name://@selection:"):
        raise ValueError("DAZ did not save a Genesis 9 wearable")
    g8 = read_dson(_find(libraries, _asset(original["geometries"][0]["url"])))
    g9 = read_dson(_reference_file(native, node["geometries"][0]["url"]))
    old, new = (d["geometry_library"][0] for d in (g8, g9))
    joint_names = {joint["id"] for joint in g9["node_library"]}
    if not {"head", "neck2"} <= joint_names or "neckUpper" in joint_names:
        raise ValueError("The saved attachment still uses a source rig")
    if ([row[2:] for row in old["polylist"]["values"]] != [row[2:] for row in new["polylist"]["values"]]
            or old["vertices"]["count"] != new["vertices"]["count"]
            or old["vertices"]["values"] == new["vertices"]["values"]):
        raise ValueError("The fitted mesh topology or shape did not pass verification")
    old_uv = read_dson(_find(libraries, _asset(old["default_uv_set"])))["uv_set_library"][0]
    new_uv = read_dson(_reference_file(native, new["default_uv_set"]))["uv_set_library"][0]
    if any(old_uv[key] != new_uv[key] for key in ("uvs", "polygon_vertex_indices")):
        raise ValueError("DAZ changed the attachment UVs")
    return document


def _stage_item(item, native, staged, content, libraries, title, group):
    wearable = _validate_wearable(native, libraries, item)
    texture_files = {}

    def rewrite(value):
        if isinstance(value, dict):
            return {k: rewrite(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rewrite(v) for v in value]
        if not isinstance(value, str) or not unquote(value).casefold().startswith("/runtime/textures/"):
            return value
        relative = _asset(value)
        if relative not in texture_files:
            source = _find(libraries, relative)
            with source.open("rb") as stream:
                token = file_digest(stream, "sha256").hexdigest()[:24]
            relative_target = f"Runtime/Textures/DazForge/{title}/Fitted Attachments/{token}{source.suffix.lower()}"
            texture_files[relative] = (relative_target, source)
        return quote("/" + texture_files[relative][0], safe="/")

    relative = item["destination"]
    path = staged / relative
    path.parent.mkdir(parents=True)
    _write(path, rewrite(wearable))
    write_preset_icons(path, item["label"], item["role"], accent="#a9d8d1", source_preset=Path(item["source"]),
                       conversion="G8 TO G9")
    support = f"data/Daz Forge/{group}/{item['itemName']}"
    shutil.copytree(native / support, staged / support)
    for relative, source in texture_files.values():
        if not (content / relative).is_file():
            path = staged / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, path)

    patches = []
    for relative in item["presets"]:
        path = _reference_file(content, relative)
        document = read_dson(path)
        nodes = document["scene"].get("nodes", ())
        owner = item["owner"] if any(node.get("id") == item["owner"] for node in nodes) else item["target"]
        _rewrite_hmat(document, owner, item["target"])
        patches.append((path, document))
    return patches


def supports_head_wearables(source):
    return figure_profile(source) is not None


def integrate_head_wearables(content, details, product, source, g9_library, name, progress, *,
                            studio=None, check_cancel=no_cancel):
    """Ship the fitted meshes and their H-mats together; leave a materials-only fallback on failure."""
    profile = figure_profile(source)
    if not product or profile is None:
        return
    title = g9_character_name(name)
    items = _plan(details, title, {path.resolve() for path, _ in product.variant_labels})
    if not items:
        return
    libraries = tuple(dict.fromkeys(Path(p).resolve() for p in (product.root, *product.roots, g9_library)))
    group = "Head " + sha256(title.encode()).hexdigest()[:12]

    def skipped(item, reason):
        details["review"].append({"route": "Wearables", "target": item["sourceLabel"],
                                  "reason": f"Not exported: {reason}. Original fitted attachment materials are retained."})

    # Keep both the headless save and its support assets outside the destination
    # until the fitted topology and each material binding have passed validation.
    with TemporaryDirectory(prefix="ForgeWear-") as work:
        work = Path(work)
        native = work / "native"
        for item in items:
            (native / item["destination"]).parent.mkdir(parents=True, exist_ok=True)
        try:
            progress("Fitting beard and brow wearables in a separate DAZ Studio session")
            answer = _stock_run(work, {
                "output": native.as_posix(), "assetGroup": group,
                "sourceFigure": _find(libraries, profile.actor).as_posix(),
                "sourceFigureName": profile.figure_name, "clone": profile.clone,
                "targetFigure": _find(libraries, "People/Genesis 9/Genesis 9.duf").as_posix(),
                "libraries": [path.as_posix() for path in libraries], "items": items,
            }, studio, check_cancel)
        except _FAILURES as exc:
            for item in items:
                skipped(item, exc)
            return
        for index, item in enumerate(items):
            check_cancel()
            entry = answer.get(item["owner"], {})
            if not entry.get("saved"):
                skipped(item, entry.get("error", "DAZ did not save the wearable"))
                continue
            staged = work / f"item-{index}"
            try:
                patches = _stage_item(item, native, staged, content, libraries, title, group)
            except (*_FAILURES, StopIteration) as exc:
                skipped(item, exc)
                continue
            for file in staged.rglob("*"):
                if file.is_file():
                    destination = content / file.relative_to(staged)
                    if destination.exists():
                        raise ValueError(f"Unexpected wearable file collision: {destination.name}")
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, destination)
            for path, document in patches:
                _write(path, document)

            role = item["role"]
            content_type, category = _ROLES[role]
            details.setdefault("wearables", {})[item["destination"]] = {
                "source_label": item["sourceLabel"], "role": role, "target": item["target"],
                "content_type": content_type, "category": category,
            }
            progress(f"Prepared {item['label']} and its Genesis 9 H-mats")
