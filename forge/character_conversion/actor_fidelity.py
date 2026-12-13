"""Read back the converted actor and record local likeness, not just mesh integrity."""

import json
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from urllib.parse import unquote
from uuid import uuid4

from forge.character_conversion.daz_environment import find_daz_studio, launch_external
from forge.character_conversion.mesh_fidelity import compare_meshes
from forge.character_conversion.product_actor import appearance_defaults, _relative
from forge.material_converter.pbr_presets import read_dson


_CAPTURE = """
(function () {
    if (!/^ForgeHeadWear_[a-f0-9]{32}$/.test(App.instanceName())) return;
    var report = {}, phase = "plan";
    function check(ok, error) { if (!ok) throw new Error(error); }
    try {
        var input = new DzFile(App.scriptArgs[0]);
        check(input.open(DzFile.ReadOnly), "Cannot read comparison plan");
        var plan = JSON.parse(input.read());
        input.close();
        function capture(spec, slot) {
            phase = slot;
            var mgr = App.getContentMgr();
            mgr.setContentDirectories(spec.roots, false);
            var existing = Scene.getNodeList();
            Scene.selectAllNodes(false);
            check(mgr.openFile(spec.path, true), "Cannot open the character preset");
            var nodes = Scene.getNodeList(), matched = [];
            for (var i = 0; i < nodes.length; ++i) {
                var fig = nodes[i];
                if (!fig.inherits("DzFigure") || existing.indexOf(fig) !== -1 || fig.getFollowTarget()) continue;
                var obj = fig.getObject(), lod = obj.getCurrentShape().findProperty("lodlevel");
                if (lod) lod.setValue(0);
                Scene.update();
                obj.forceCacheUpdate(fig);
                var mesh = obj.getCachedGeom();
                if (mesh && mesh.getNumVertices() === spec.count) {
                    if (spec.master) {
                        var mod = obj.findModifier(spec.master);
                        var dial = mod && mod.getValueControl ? mod.getValueControl() : fig.findProperty(spec.master);
                        check(dial && Math.abs(dial.getValue() - 1) < 0.0001, "Actor master is not at 100%");
                        report.addon_maps = fittedMaps(fig, nodes);
                    }
                    var positions = [];
                    for (var j = 0; j < spec.count; ++j) {
                        var p = mesh.getVertex(j);
                        positions.push([p.x, p.y, p.z]);
                    }
                    matched.push(positions);
                }
            }
            check(matched.length === 1, "Expected exactly one newly loaded reference figure at base resolution");
            return matched[0];
        }
        function fittedMaps(parent, nodes) {
            var maps = {};
            function readMaps(node, names, channel, fallback) {
                var shape = node.getObject().getCurrentShape();
                for (var j = 0; j < shape.getNumMaterials(); ++j) {
                    var mat = shape.getMaterial(j);
                    if (names && names.indexOf(mat.getName()) === -1) continue;
                    var prop = mat.findProperty(channel);
                    if (!prop && fallback) prop = mat.findProperty(fallback);
                    if (prop && prop.isMapped()) maps[mat.getName()] = prop.getMapValue().getFilename();
                }
            }
            readMaps(parent, ["Mouth Cavity"], "Base Color", "Diffuse Color");
            for (var i = 0; i < nodes.length; ++i) {
                var node = nodes[i], name = node.getName();
                if (!node.inherits("DzFigure") || node.getFollowTarget() !== parent) continue;
                if (name === "Genesis9Eyes") readMaps(node, ["Eye Left", "Eye Right"], "Base Color", "Diffuse Color");
                if (name === "Genesis9Eyelashes") readMaps(node, null, "Cutout Opacity");
                if (name === "Genesis9Mouth") readMaps(node, ["Mouth", "Teeth"], "Base Color", "Diffuse Color");
            }
            return maps;
        }
        report.source = capture(plan.source, "source");
        report.target = capture(plan.target, "target");
    } catch (error) {
        report = {error: phase + ": " + error};
    }
    var out = new DzFile(App.scriptArgs[1]);
    if (out.open(DzFile.WriteOnly)) {
        out.write(JSON.stringify(report));
        out.close();
    }
    App.delayedExit(report.error ? 1 : 0);
}());
"""


def _reference(calibration, name):
    result = json.loads((calibration / name).read_bytes())
    return len(result["base"]), result["faces"]


def capture_fidelity(source, target, source_roots, target_roots, calibration, master, *, studio=None,
                     readback=None):
    source_count, source_faces = _reference(calibration, "source.json")
    target_count, target_faces = _reference(calibration, "guide.json")

    def spec(file, roots, count):
        return {"path": file.resolve().as_posix(), "roots": [Path(root).resolve().as_posix() for root in roots],
                "count": count}

    plan = {"source": spec(source, source_roots, source_count),
            "target": {**spec(target, target_roots, target_count), "master": master}}
    with TemporaryDirectory(prefix="ForgeFidelity-") as directory:
        work = Path(directory)
        script, request, answer = (work / name for name in ("Capture.dsa", "Plan.json", "Answer.json"))
        script.write_text(_CAPTURE, encoding="ascii")
        request.write_text(json.dumps(plan), encoding="utf-8")
        executable = studio or find_daz_studio()
        command = [str(executable), "-instanceName", f"ForgeHeadWear_{uuid4().hex}", "-headless", "-noPrompt",
                   "-noDefaultScene", "-cleanOnExit", "1", "-scriptArg", request.as_posix(),
                   "-scriptArg", answer.as_posix(), str(script)]
        with (work / "DAZ.log").open("wb") as stream, launch_external(command, stream) as process:
            try:
                process.wait(timeout=180)
            except TimeoutExpired as exc:
                process.kill()
                process.wait()
                raise ValueError("DAZ mesh evaluation timed out.") from exc
        captured = json.loads(answer.read_bytes()) if answer.is_file() else {}
        if process.returncode or captured.get("error"):
            raise ValueError(captured.get("error", "DAZ could not capture the evaluated meshes."))
    if readback is not None:
        readback.update(captured.get("addon_maps", {}))
    return compare_meshes(captured["source"], source_faces, captured["target"], target_faces)


def _source_actor(installed):
    candidates = {entry.file for entry in installed.declarations
                  if entry.file and entry.file.suffix.casefold() == ".duf"
                  and entry.hint and entry.hint.content_type.casefold() == "actor/character"}
    if len(candidates) != 1:
        raise ValueError("The product needs one unambiguous original character preset for comparison.")
    return next(iter(candidates))


def check_addon_maps(content, details, readback):
    checks = {}
    defaults = appearance_defaults(details)
    cavity = next((p for p in details["presets"] if p.endswith("/Accessories/MouthCavity - Default.duf")), None)
    for role, surfaces in (("Eyes", ("Eye Left", "Eye Right")),
                           ("Lashes", ("Eyelashes Upper", "Eyelashes Lower")),
                           ("Mouth", ("Mouth", "Teeth")), ("MouthCavity", ("Mouth Cavity",))):
        preset = cavity if role == "MouthCavity" else defaults.get(role)
        if not preset:
            continue
        authored = read_dson(content / _relative(preset))
        expected = {(content / unquote(layer["url"]).lstrip("/")).resolve()
                    for image in authored.get("image_library", ()) for layer in image.get("map", ())
                    if layer.get("url", "").casefold().startswith("/runtime/textures/")}
        for surface in surfaces:
            file = Path(readback[surface]).resolve() if readback.get(surface) else None
            if role == "Mouth" and surface == "Teeth" and not any("_Teeth_diffuse" in p.name for p in expected):
                continue  # The oral lookup can leave teeth on the stock G9 material.
            checks[surface] = {"map": file.name if file else None, "matches_packaged_preset": bool(
                file in expected and file.is_file()
            )}
    return checks


def integrate_actor_fidelity(content, details, installed, libraries, calibration, progress, *, studio=None):
    if not details.get("actor") or not details.get("master_morph"):
        return
    try:
        source = _source_actor(installed)
        progress("Comparing the evaluated source and Genesis 9 actor surfaces")
        readback = {}
        details["mesh_fidelity"] = capture_fidelity(
            source, content / details["actor"], libraries, (content, *libraries), calibration,
            details["master_morph"]["target_id"], studio=studio, readback=readback,
        )
        details["actor_addon_materials"] = check_addon_maps(content, details, readback)
        not_loaded = [name for name, result in details["actor_addon_materials"].items()
                      if not result["matches_packaged_preset"]]
        if not_loaded:
            details["review"].append({"route": "Shape", "target": "Character actor",
                                      "reason": "Packaged maps did not load on: " + ", ".join(not_loaded)})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        details["review"].append({"route": "Shape", "target": "Evaluated mesh likeness",
                                  "reason": f"Not measured: {exc}"})
