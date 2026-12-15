import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from zipfile import ZipFile

import numpy as np
import pytest

from forge import product_workflow
from forge.analyzer.installed import Declaration
from forge.analyzer.support import SupportAssetHint, parse_support_metadata
from forge.character_conversion.figure_profiles import FIGURE_PROFILES
from forge.character_conversion.oral_fit import G9_MOUTH
from forge.character_conversion.preset_shape_export import integrate_preset_shapes, preset_state_key
from forge.character_conversion.preset_shape_plan import discover_shape_plan, file_digest
from forge.character_conversion.review_preset_shapes import save_reviewed_fit
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.pbr_presets import read_dson


FULL = "People/Artist/Add Pebble.duf"
SOFT = "People/Artist/Mixes/Around the Edges.duf"
RESET = "People/Artist/Start Over.duf"
WINGS = "People/Artist/Shape Wings.duf"


def write(path, doc):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path, monkeypatch):
    profile = replace(FIGURE_PROFILES["g81f"], vertex_count=4)
    monkeypatch.setitem(FIGURE_PROFILES, "g81f", profile)
    g8 = FIGURE_PROFILES["g8f"]
    library = tmp_path / "donor"
    target = tmp_path / "target"
    vertices = [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0]]

    def geometry(name):
        return {"node_library": [{"id": name, "type": "figure"}], "geometry_library": [{
            "id": "geom", "vertices": {"count": 4, "values": vertices},
            "polylist": {"values": [[0, 0, 0, 1, 2, 3]]},
            "polygon_material_groups": {"values": ["Face"]},
        }]}

    write(library / g8.geometry, geometry(g8.figure_name))
    write(library / profile.geometry, geometry(profile.figure_name))
    write(target / G9_GEOMETRY, geometry("Genesis9"))
    entries = []

    def declare(relative, doc, hint=None):
        path = write(library / relative, doc)
        entries.append(Declaration(relative, path, library, hint))

    parent = "/" + g8.geometry.as_posix() + "#geom"
    root = g8.geometry.parent / "Morphs/Indie Artist/A Work"
    path_a = (root / "a.dsf").as_posix()
    path_b = (root / "without conventional filename.dsf").as_posix()
    for path, key, label in ((path_a, "Big Pebble", "Brow Detail"), (path_b, "Lil Pebble", "Cheek Detail"),
                             ((root / "wing.dsf").as_posix(), "Wings", "Wing Size")):
        declare(path, {"modifier_library": [{"id": key, "channel": {"label": label},
                                             "parent": parent if key != "Wings" else "/data/Grafts/A.dsf#geom",
                                             "morph": {"vertex_count": 4, "deltas": {"values": [[0, 0, .1, 0]]}}}]})

    def controller(name, weights, stage="sum"):
        declare((root / (name + ".dsf")).as_posix(), {"modifier_library": [{
            "id": name, "parent": parent, "formulas": [{
                "output": f"{g8.figure_name}:/{path}#{key}?value", "stage": stage,
                "operations": [{"op": "push", "url": f"{g8.figure_name}:#{name}?value"},
                               {"op": "push", "val": amount}, {"op": "mult"}],
            } for path, key, amount in weights],
        }]})

    controller("Pebbles", [(path_a, "Big Pebble", .7), (path_b, "Lil Pebble", 1)])
    controller("Bad ERC", [(path_a, "Big Pebble", .7)], "mult")

    def preset(path, kind="preset_shaping", hint=None, **dials):
        declare(path, {"asset_info": {"type": kind}, "scene": {"animations": [
            {"url": f"name://@selection#{key}:?value/value", "keys": [[0, value]]} for key, value in dials.items()
        ]}}, hint)

    preset(FULL, Pebbles=1)
    preset(SOFT, "preset_properties", SupportAssetHint(SOFT, content_type="Preset/Morph"),
           **{"Big Pebble": .25, "Lil Pebble": .6, "StockNavel": 1})
    preset(RESET, Pebbles=0, **{"Big Pebble": 0, "Lil Pebble": 0})
    preset("People/Artist/Remove Brow Only.duf", **{"Big Pebble": 0})
    preset(WINGS, Wings=1, Pebbles=0)
    preset("People/Unsupported.duf", **{"Bad ERC": 1})
    installed = SimpleNamespace(roots=(library,), manifest_digest="a" * 64, declarations=entries,
                                metadata=SimpleNamespace(product_token="123"))
    return installed, profile, library, target


def test_discovers_partial_weights_and_excludes_nonstock_and_non_linear_controls(project):
    product, profile, library, target = project
    no_exclusion = discover_shape_plan(product, profile, (library, target))
    assert "external" in no_exclusion.rejected[SOFT]
    plan = discover_shape_plan(product, profile, (library, target), ignored_controls=["StockNavel", "Wings"])
    assert plan.presets == {FULL: {"big pebble": .7, "lil pebble": 1},
                            SOFT: {"big pebble": .25, "lil pebble": .6}, RESET: {}}
    assert plan.source_values[FULL] == {"pebbles": 1}
    assert set(plan.rejected) == {WINGS, "People/Unsupported.duf", "People/Artist/Remove Brow Only.duf"}
    assert set(plan.dials.values()) == {"Brow Detail", "Cheek Detail"}


def test_alternate_owner_requires_identical_stock_geometry(project):
    product, profile, library, target = project
    alternate = library / FIGURE_PROFILES["g8f"].geometry
    doc = read_dson(alternate)
    doc["geometry_library"][0]["vertices"]["values"][0][1] = .01
    write(alternate, doc)
    plan = discover_shape_plan(product, profile, (library, target))
    assert not plan.presets
    assert "No controls belong" in plan.rejected[FULL]


def _record(project, tmp_path, *, refine=False):
    product, profile, library, target = project
    ignored = {"StockNavel": "Excluded after neutral fit review."}
    plan = discover_shape_plan(product, profile, (library, target), ignored_controls=ignored)
    foundation, one, two = (np.full((4, 3), value) for value in (.1, .2, .3))
    states = {"foundation": foundation, "dial.big pebble": one, "dial.lil pebble": two,
              preset_state_key(FULL): foundation + .7 * one + two,
              preset_state_key(SOFT): foundation + .25 * one + .6 * two}
    if refine:
        fit = np.full((4, 3), .05)
        states["foundation.dial.big pebble"] = fit
        states[preset_state_key(FULL)] += .7 * fit
        states[preset_state_key(SOFT)] += .25 * fit
    archive = tmp_path / "reviewed.npz"
    np.savez(archive, **states)
    metrics = {"native_error_mm": .0002, "new_contacts": 0, "bad_edges": 0, "bad_triangles": 0}
    validation = {key: metrics for key in {*states, "reset"} if not key.startswith("foundation")}
    root = tmp_path / "shape-calibration"
    review = {"target_sha256": file_digest(target / G9_GEOMETRY), "ignored_controls": ignored}
    recipe = save_reviewed_fit(root, product, profile, plan, review, archive, validation, target)
    return root, recipe


def test_compiles_reviewed_variants_and_reset_as_product_owned_assets(project, tmp_path):
    product, _, _, target = project
    root, _ = _record(project, tmp_path)
    content = tmp_path / "Content"
    details = {"review": []}
    source = SimpleNamespace(generation="G8.1", uv="Base 8.1 Female")
    assert integrate_preset_shapes(content, details, product, target, root, source, "Pebble", lambda _: None)
    assert {row["source"] for row in details["shape_presets"].values()} == {FULL, SOFT, RESET}
    for path in details["shape_presets"]:
        assert (content / path).with_suffix(".png").is_file()
        assert (content / path).with_suffix(".tip.png").is_file()
    native = [read_dson(path)["modifier_library"][0] for path in content.rglob("*.dsf")]
    master = next(item for item in native if item["channel"]["label"] == "Add Pebble" and "formulas" in item)
    half_master = next(item for item in native if item["channel"]["label"] == "Around the Edges"
                       and "formulas" in item)
    full_links = {link["output"]: link["operations"][1]["val"] for link in master["formulas"]}
    half_links = {link["output"]: link["operations"][1]["val"] for link in half_master["formulas"]}
    assert full_links.keys() == half_links.keys()
    assert sorted(full_links.values()) == [.7, 1, 1]
    assert sorted(half_links.values()) == [.25, .6, 1]
    assert not [item for item in native if item["channel"].get("visible") is False]
    assert any(item["channel"]["label"] == "Pebble Fit Base" for item in native)
    for label in ("Brow Detail", "Cheek Detail"):
        control, = (item for item in native if item["channel"]["label"] == label)
        assert control["channel"]["visible"] and not control.get("formulas")
    full = next(path for path, row in details["shape_presets"].items() if row["source"] == FULL)
    full_keys = {row["url"]: row["keys"] for row in read_dson(content / full)["scene"]["animations"]}
    assert len(full_keys) == len(native)
    assert full_keys[f"name://@selection#{master['id']}:?value/value"] == [[0, 1]]
    reset = next(path for path, row in details["shape_presets"].items() if row["kind"] == "reset")
    assert len(read_dson(content / reset)["scene"]["animations"]) == len(native)
    assert all(row["keys"] == [[0, 0]] for row in read_dson(content / reset)["scene"]["animations"])


def test_refinement_is_driven_by_foundation_and_the_live_dial_not_a_preset(project, tmp_path):
    product, _, _, target = project
    root, _ = _record(project, tmp_path, refine=True)
    content = tmp_path / "Content"
    details = {"review": []}
    source = SimpleNamespace(generation="G8.1", uv="Base 8.1 Female")
    assert integrate_preset_shapes(content, details, product, target, root, source, "Pebble", lambda _: None)
    assert len(details["shape_presets"]) == 3
    controls = {item["channel"]["label"]: item for path in content.rglob("*.dsf")
                for item in read_dson(path)["modifier_library"]}
    refinement = controls["Brow Detail on Foundation"]
    assert refinement["channel"]["visible"] is False
    sum_link, gate = refinement["formulas"]
    assert sum_link["output"] == gate["output"] == f"Genesis9:#{refinement['id']}?value"
    assert sum_link["operations"][0]["url"].endswith(f"#{controls['Brow Detail']['id']}?value")
    assert gate["stage"] == "mult"
    assert gate["operations"][0]["url"].endswith(f"#{controls['Pebble Fit Base']['id']}?value")
    for label in ("Add Pebble", "Around the Edges"):
        assert all(refinement["id"] not in link["output"] for link in controls[label]["formulas"])


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("bad_rig", [False, True])
def test_optional_fits_are_independent_and_leave_presets_unchanged(project, tmp_path, stale, bad_rig):
    from test_oral_fit import approved_review
    from test_reviewed_body_rig import _fit as approved_rig, _stock as stock_rig

    product, _, _, target = project
    target_doc = read_dson(target / G9_GEOMETRY)
    target_doc["node_library"] = stock_rig()["node_library"]
    write(target / G9_GEOMETRY, target_doc)
    root, recipe_path = _record(project, tmp_path, refine=True)
    mouth = write(target / G9_MOUTH, {"geometry_library": [{"id": "Mouth", "vertices": {"count": 3}}]})
    recipe = read_dson(recipe_path)
    fit = approved_review(preset_state_key(FULL), preset_state_key(SOFT))
    fit.update(mouth_sha256="stale" if stale else file_digest(mouth), setback_cm=-.22,
               lower_jaw={"foundation": [[0, 1, 0], [0, 1, 0]]})
    recipe["mouth_fit"] = fit
    rig = approved_rig()
    poses = rig["metrics"]["poses"]
    poses.update({preset_state_key(path): poses["preset.full"].copy() for path in (FULL, SOFT)})
    if bad_rig:
        rig["drivers"]["foundation"]["lowerjaw"] = [[0, 1, 0], [0, 1, 0]]
    recipe["body_rig"] = rig
    write(recipe_path, recipe)
    content = tmp_path / "Content"
    details = {"review": []}
    source = SimpleNamespace(generation="G8.1", uv="Base 8.1 Female")
    assert integrate_preset_shapes(content, details, product, target, root, source, "Pebble", lambda _: None)
    assert len(details["shape_presets"]) == 3
    rig_assets = list(content.rglob("*BodyRig.dsf"))
    if bad_rig:
        assert not rig_assets and "body_rig" not in details
        assert any("must not target facial" in item["reason"] for item in details["review"])
    else:
        rig_asset, = rig_assets
        control, = read_dson(rig_asset)["modifier_library"]
        assert details["body_rig"]["status"] == "linked"
        assert all(control["id"] not in (content / path).read_text() for path in details["shape_presets"])
    assets = [read_dson(path)["modifier_library"][0] for path in content.rglob("*MouthClearance.dsf")]
    if stale:
        assert not assets and "mouth_fit" not in details
        assert any("changed since review" in item["reason"] for item in details["review"])
        return
    driver, = (item for item in assets if "morph" not in item)
    follower, = (item for item in assets if "morph" in item)
    assert driver["id"] == follower["id"]
    assert follower["parent"].endswith("Genesis9Mouth.dsf#Mouth")
    assert follower["morph"]["deltas"]["values"] == [[i, 0, 0, -.22] for i in range(3)]
    assert all(row["channel"]["visible"] is False and row["channel"]["auto_follow"] for row in assets)
    assert len(driver["formulas"]) == 3
    assert all(driver["id"] not in (content / path).read_text() for path in details["shape_presets"])
    assert details["mouth_fit"].startswith("Included:")


@pytest.mark.parametrize("changed", ["source", "geometry", "archive", "validation", "combination", "legacy"])
def test_stale_or_failed_review_keeps_material_export_intact(project, tmp_path, changed):
    product, _, library, target = project
    root, recipe = _record(project, tmp_path)
    if changed == "validation":
        doc = read_dson(recipe)
        doc["validated_states"][preset_state_key(FULL)]["new_contacts"] = 1
        write(recipe, doc)
    elif changed == "legacy":
        doc = read_dson(recipe)
        doc["schema"] = "daz-forge-reviewed-preset-shapes/1"
        write(recipe, doc)
    elif changed == "combination":
        archive = recipe.with_name("fit.npz")
        with np.load(archive) as fit:
            states = dict(fit)
        states[preset_state_key(FULL)] += .001
        np.savez(archive, **states)
        doc = read_dson(recipe)
        doc["fit_sha256"] = file_digest(archive)
        write(recipe, doc)
    else:
        path = {"source": library / FULL, "geometry": target / G9_GEOMETRY,
                "archive": recipe.with_name("fit.npz")}[changed]
        with path.open("ab") as stream:
            stream.write(b" ")
    content = tmp_path / "Content"
    material = write(content / "People/Skin.duf", {})
    details = {"review": []}
    source = SimpleNamespace(generation="G8.1", uv="Base 8.1 Female")
    assert integrate_preset_shapes(content, details, product, target, root, source, "Pebble", lambda _: None)
    assert "Not exported:" in details["review"][-1]["reason"]
    assert "shape_presets" not in details
    assert list(content.rglob("*.duf")) == [material]


def test_full_product_packages_reviewed_shapes_with_multiple_skins(project, tmp_path, monkeypatch):
    product, _, _, target = project
    root, _ = _record(project, tmp_path)
    source = SimpleNamespace(generation="G8.1", uv="Base 8.1 Female", shader=product_workflow.UBER)
    plans = tuple(SimpleNamespace(ready=True, source=source, candidate=SimpleNamespace(label=f"Skin {i}"), reason="")
                  for i in range(2))
    inspection = SimpleNamespace(installed=product, assets=[product_workflow.ProductAsset(FULL, "shape", group="Shaping presets")],
                                 character=None, skin_choices=plans, scan=SimpleNamespace(declared_hints=(),
                                                                                        source_kind="dsx"))

    def stage_skins(plans, character, request, library, staging, content, progress, check_cancel):
        paths = [f"People/Genesis 9/Materials/{name}.duf" for name in ("Pebble", "Pebble Glow")]
        for path in paths:
            write(content / path, {"asset_info": {"type": "preset_material"}, "scene": {"materials": []}})
        return {"presets": paths, "review": []}, {}

    monkeypatch.setattr(product_workflow, "_skin_plans", lambda *_: plans)
    monkeypatch.setattr(product_workflow, "_convert_material_batch", stage_skins)
    request = product_workflow.ProductRequest("convert", product_workflow.ProductMetadata("Pebble G9"), ("skin",))
    options = product_workflow.task_options(inspection, mode=request.mode, preset=request.preset, skin=None,
                                            g9_library=target, shape_calibration=root)
    shape_option = next(option for option in options if option.key == "shape")
    assert shape_option.status == "Included with Skin & makeup"
    assert shape_option.included_paths == (FULL,)
    metadata = dict(product_name="Pebble G9", product_token="12345", global_id=str(uuid4()),
                    store_id="DAZ 3D", store_prefix="IM")
    package, details = product_workflow._build_material_dim(
        inspection, request, metadata, tmp_path / "DIM", target, lambda _: None, None, tmp_path / "staging", None,
        shape_calibration=root,
    )
    with ZipFile(package.zip_path) as archive:
        support, = (name for name in archive.namelist()
                    if name.startswith("Content/Runtime/Support/") and name.endswith(".dsx"))
        assets = parse_support_metadata(archive.read(support)).assets
    shapes = {row.path.lstrip("/"): row for row in assets if row.content_type.startswith("Preset/Morph/")}
    assert shapes.keys() == details["shape_presets"].keys()
    for path, row in shapes.items():
        info = details["shape_presets"][path]
        category = f"{info['kind'].replace('reset', 'remove').title()}/{info['region']}"
        assert row.content_type == f"Preset/Morph/{category}"
        assert row.categories == (f"/Default/Shaping/{category}",)
    assert {row.path.lstrip("/") for row in assets if row.content_type == "Preset/Materials"} == set(details["presets"])


def test_inclusion_notes_match_only_reviewed_figure_dials_and_presets(project, tmp_path):
    product, _, _, _ = project
    _, recipe = _record(project, tmp_path)
    found = tuple(asset for entry in product.declarations if
                  (asset := product_workflow._describe_asset(
                      entry.path, read_dson(entry.file), entry.hint.content_type.casefold() if entry.hint else ""
                  )))
    included = product_workflow._reviewed_shape_inclusions(recipe, found)
    assert {path for path in included if path.endswith(".duf")} == {FULL, SOFT, RESET}
    assert {Path(path).name for path in included if path.endswith(".dsf")} == {"a.dsf", "without conventional filename.dsf"}
    assert WINGS not in included
