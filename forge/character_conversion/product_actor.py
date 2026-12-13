"""Save a native G9 character preset and preserve its stock add-on loader."""

from copy import deepcopy
import json
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from uuid import uuid4

from forge.character_conversion.daz_environment import find_daz_studio, launch_external
from forge.character_conversion.product_rig import CAPTURE_RIG, install_joint_formulas
from forge.material_converter.naming import g9_character_name
from forge.material_converter.pbr_presets import read_dson
from forge.material_converter.preset_icons import write_preset_icons


_STOCK_ACTOR = Path("People/Genesis 9/Genesis 9.duf")
_LOADER = "data/daz 3d/genesis 9/base/tools/utilities/character addon loader.dse"
_PARTS = {"Eyelashes": "Lashes", "Tears": "Tear", "Eyes": "Eyes", "Mouth": "Mouth"}
_BAKED_BODY_DETAILS = {"body_bs_Navel_HD3", "head_bs_MouthRealism_HD3"}
_SAVE = """
(function () {
    if (!/^ForgeHeadWear_[a-f0-9]{32}$/.test(App.instanceName())) return;
    var report = {};
    function check(ok, error) { if (!ok) throw new Error(error); }
""" + CAPTURE_RIG + """
    try {
        var file = new DzFile(App.scriptArgs[0]);
        check(file.open(DzFile.ReadOnly), "Cannot read actor plan");
        var plan = JSON.parse(file.read());
        file.close();
        var mgr = App.getContentMgr();
        mgr.setContentDirectories([plan.root].concat(plan.libraries), false);
        check(mgr.openFile(plan.base, true), "Cannot load Genesis 9");
        var fig = Scene.findNodeByLabel("Genesis 9");
        check(fig && fig.getName() === "Genesis9", "Cannot find the Genesis 9 figure");
        var dial = fig.findProperty(plan.master), modifier = fig.getObject().findModifier(plan.master);
        if (!dial && modifier && modifier.getValueControl) dial = modifier.getValueControl();
        check(dial, "Cannot find the character master dial");
        dial.setValue(1);
        for (var j = 0; j < plan.bakedDetails.length; ++j) {
            var detail = fig.getObject().findModifier(plan.bakedDetails[j]);
            if (detail && detail.getValueControl) detail.getValueControl().setValue(0);
        }
        Scene.selectAllNodes(false);
        Scene.setPrimarySelection(fig);
        for (var i = 0; i < plan.materials.length; ++i) {
            check(mgr.openFile(plan.materials[i], true), "Cannot apply " + plan.materials[i]);
        }
        fig.setLabel(plan.title);
        var filter = new DzCharacterAssetFilter(), opts = new DzFileIOSettings();
        filter.getDefaultOptions(opts);
        opts.setStringValue("RunSilent", "yes");
        opts.setStringValue("RootLabel", plan.title);
        opts.setStringValue("BaseDataPath", plan.root);
        var code = filter.doSave(opts, plan.destination, "").valueOf();
        check(code === 0, "Character preset save failed: " + code);
        try {
            report.rig = captureRig(fig, mgr, plan.source);
        } catch (fitError) {
            report.rigError = String(fitError);
        }
    } catch (error) {
        report.error = String(error);
    }
    var out = new DzFile(App.scriptArgs[1]);
    if (out.open(DzFile.WriteOnly)) {
        out.write(JSON.stringify(report));
        out.close();
    }
    App.delayedExit(report.error ? 1 : 0);
}());
"""


def _relative(value):
    p = PurePosixPath(value)
    if (p.is_absolute() or not p.parts or ".." in p.parts
            or any(":" in s or "\\" in s for s in p.parts)):
        raise ValueError(f"Unsafe actor asset path: {value}")
    return p.as_posix()


def stock_post_load(stock, defaults, wearables):
    """Keep installed stock dependencies and only swap recognized add-on references."""
    entries = [row for row in stock["scene"].get("extra", ())
               if row.get("type") == "scene_post_load_script" and row.get("script", "").casefold() == _LOADER]
    if len(entries) != 1:
        raise ValueError("The installed G9 actor does not contain its stock add-on loader.")
    entry = deepcopy(entries[0])
    attrs = entry["settings"]
    attrs["FigureInstanceID"] = "#Genesis9"
    addons = attrs["PostLoadAddons"]["value"]
    for role, item in addons.items():
        slot = role.rsplit("/", 1)[-1]
        data = item["value"]
        if part := _PARTS.get(slot):
            if override := defaults.get(part):
                presets = data.setdefault("Presets", {"type": "settings", "value": {}})
                # Apply the native shader settings before the converted, channel-only overlay.
                key = "ForgeOverlay" if "Mat" in presets["value"] else "Mat"
                presets["value"][key] = {"type": "settings", "value": {
                    "PresetFile": _relative(override), "SelectAddon": False,
                }}
        elif slot == "Eyebrows" and len(wearables) == 1:
            path, target = wearables[0]
            data.update(AssetFile=_relative(path), AssetName=target)
            data.pop("Presets", None)
    return entry


def appearance_defaults(details):
    defaults = dict(details.get("appearance_defaults", {}))
    for part in _PARTS.values():
        if part not in defaults:
            suffix = f"/Accessories/{part} - Default.duf"
            for path in details["presets"]:
                if path.endswith(suffix):
                    defaults[part] = path
                    break
    return defaults


def attach_stock_setup(doc, stock, details):
    if doc.get("asset_info", {}).get("type") != "character":
        raise ValueError("DAZ did not save an Actor preset.")
    if not any(n.get("id") == "Genesis9" and n.get("url", "").endswith("#Genesis9")
               for n in doc["scene"]["nodes"]):
        raise ValueError("DAZ did not save a stock-based Genesis 9 actor.")
    brows = [(path, row["target"]) for path, row in details.get("wearables", {}).items()
             if row["role"] == "Eyebrows"]
    doc["scene"]["extra"] = [stock_post_load(stock, appearance_defaults(details), brows)]
    if details.get("whole_shape_fit", {}).get("status") == "preview":
        doc["scene"]["modifiers"] = [
            row for row in doc["scene"].get("modifiers", ())
            if row.get("url", "").rpartition("#")[2] not in _BAKED_BODY_DETAILS
        ]
    return doc


def integrate_actor(content, details, libraries, title, progress, *, studio=None, source_preset=None):
    master = details.get("master_morph")
    if not master:
        return
    title = g9_character_name(title)
    rel = PurePosixPath("People/Genesis 9/Characters/Daz Forge") / f"{title}.duf"
    destination = content / rel
    try:
        base = next((Path(p) / _STOCK_ACTOR for p in libraries if (Path(p) / _STOCK_ACTOR).is_file()), None)
        if base is None:
            raise ValueError("Genesis 9 Starter Essentials actor is not mapped.")
        stock = read_dson(base)
        materials = [p for p in details["presets"] if details["preset_metadata"][p]["category"] == "Skin"]
        if not materials:
            raise ValueError("No converted skin preset to apply to the actor.")
        materials = [materials[0], *(p for p in details["presets"] if p.endswith("MouthCavity - Default.duf"))]
        with TemporaryDirectory(prefix="ForgeActor-") as directory:
            work = Path(directory)
            native = work / "content" / rel
            native.parent.mkdir(parents=True)
            script, plan, answer = (work / name for name in ("Save.dsa", "Plan.json", "Answer.json"))
            script.write_text(_SAVE, encoding="ascii")
            plan.write_text(json.dumps({
                "root": content.resolve().as_posix(), "destination": native.as_posix(),
                "libraries": [Path(p).as_posix() for p in libraries], "base": base.as_posix(),
                "master": master["target_id"], "title": title,
                "source": source_preset.as_posix() if source_preset else None,
                "bakedDetails": sorted(_BAKED_BODY_DETAILS) if details.get("whole_shape_fit", {}).get("status") == "preview" else [],
                "materials": [(content / _relative(p)).as_posix() for p in materials],
            }), encoding="utf-8")
            studio = studio or find_daz_studio()
            progress(f"Saving the {title} Genesis 9 actor in DAZ Studio")
            command = [str(studio), "-instanceName", f"ForgeHeadWear_{uuid4().hex}",
                       "-headless", "-noPrompt", "-noDefaultScene", "-cleanOnExit", "1",
                       "-scriptArg", plan.as_posix(), "-scriptArg", answer.as_posix(), str(script)]
            with (work / "DAZ.log").open("wb") as stream, launch_external(command, stream) as process:
                try:
                    process.wait(timeout=180)
                except TimeoutExpired as exc:
                    process.kill()
                    process.wait()
                    raise ValueError("DAZ Studio actor save timed out.") from exc
            response = read_dson(answer) if answer.is_file() else {}
            if process.returncode or response.get("error"):
                raise ValueError(response.get("error", "DAZ Studio could not save the actor."))
            actor = attach_stock_setup(read_dson(native), stock, details)
            explicit = {row["target_id"] for row in details["primary_morphs"]}
            if master.get("proportions_id"):
                explicit.add(master["proportions_id"])
            explicit.update(master.get("stock_controls", ()))
            actor["scene"]["modifiers"] = [
                row for row in actor["scene"]["modifiers"]
                if row.get("url", "").rpartition("#")[2] not in explicit
            ]
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("x", encoding="utf-8") as file:
                json.dump(actor, file, indent=2)
            details["actor"] = rel.as_posix()
            try:
                if response.get("rigError") or "rig" not in response:
                    raise ValueError(response.get("rigError", "DAZ Studio did not return a rig fit."))
                res = install_joint_formulas(content, details, base.parents[2], response["rig"])
                details["actor_rigging"] = res
                if any(v != "source-matched" for v in res["face"].values()):
                    details["review"].append({"route": "Shape", "target": "Eye and jaw rigging",
                                              "reason": "Check the eye and jaw fit where only native rig fitting was available."})
            except (OSError, ValueError, TypeError, KeyError) as exc:
                details["actor_rigging"] = {"status": "not linked", "reason": str(exc)}
                details["review"].append({"route": "Shape", "target": "Character rigging", "reason": str(exc)})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        details["review"].append({"route": "Shape", "target": "Character actor",
                                  "reason": f"Not exported: {exc}"})
    if details.get("actor") == rel.as_posix():
        try:
            write_preset_icons(destination, title, "Character", accent="#73d9c0",
                               source_preset=source_preset)
        except (OSError, ValueError) as exc:
            details["review"].append({"route": "Shape", "target": "Character thumbnail", "reason": str(exc)})
