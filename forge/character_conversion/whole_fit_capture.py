"""Evaluate a local, reference-only G9 fit-suit scene in an isolated DAZ process."""

import json
from pathlib import Path
from subprocess import TimeoutExpired
from uuid import uuid4

from forge.character_conversion.actor_fidelity import _source_actor
from forge.character_conversion.daz_environment import find_daz_studio, launch_external
from forge.character_conversion.figure_profiles import FIGURE_PROFILES


_CAPTURE_FIT = """
(function () {
    if (!/^ForgeHeadWear_[a-f0-9]{32}$/.test(App.instanceName())) return;
    var report = {}, phase = "loading the fit suit";
    function check(ok, error) { if (!ok) throw new Error(error); }
    function geometry(node) {
        var object = node.getObject();
        if (!object) return null;
        var lod = object.getCurrentShape().findProperty("lodlevel");
        if (lod) lod.setValue(0);
        Scene.update();
        object.forceCacheUpdate(node);
        return object.getCachedGeom();
    }
    function capture(mesh, expected) {
        check(mesh && mesh.getNumVertices() === expected, "Unexpected base vertex count");
        var vertices = [], faces = [];
        for (var i = 0; i < expected; ++i) {
            var p = mesh.getVertex(i);
            vertices.push([p.x, p.y, p.z]);
        }
        for (var j = 0; j < mesh.getNumFacets(); ++j) {
            var f = mesh.getFacet(j);
            faces.push([f.vertIdx1, f.vertIdx2, f.vertIdx3, f.vertIdx4 >= 0 ? f.vertIdx4 : -1]);
        }
        return {vertices: vertices, faces: faces};
    }
    try {
        var input = new DzFile(App.scriptArgs[0]);
        check(input.open(DzFile.ReadOnly), "Cannot read fit capture plan");
        var plan = JSON.parse(input.read());
        input.close();
        var mgr = App.getContentMgr();
        mgr.setContentDirectories(plan.libraries, false);
        check(mgr.openFile(plan.scene, true), "Cannot open the local calibration scene");
        var suit = Scene.findNodeByLabel(plan.suit);
        var fitted = suit && suit.getFollowTarget();
        check(suit && suit.inherits("DzFigure") && fitted && plan.fit_bases.indexOf(fitted.getName()) !== -1,
              "The fit suit is not conformed to a compatible stock " + plan.source_label + " figure");
        var neutral = capture(geometry(suit), plan.target_count);
        phase = "finding the original evaluated character";
        var existing = Scene.getNodeList();
        Scene.selectAllNodes(false);
        check(mgr.openFile(plan.actor, true), "Cannot open the original character");
        var nodes = Scene.getNodeList(), matches = [];
        for (var i = 0; i < nodes.length; ++i) {
            var node = nodes[i];
            if (!node.inherits("DzFigure") || node.getFollowTarget() || existing.indexOf(node) !== -1) continue;
            var mesh = geometry(node);
            if (mesh && mesh.getNumVertices() === plan.source_count) matches.push(node);
        }
        check(matches.length === 1, "Expected exactly one loaded " + plan.source_label + " source");
        var source = matches[0];
        var shaped = capture(geometry(source), plan.source_count);
        phase = "fitting the suit to the source";
        suit.setFollowTarget(source);
        check(suit.getFollowTarget() === source, "The suit did not fit to the original character");
        var guide = capture(geometry(suit), plan.target_count), movement = 0;
        for (var j = 0; j < plan.target_count; ++j) {
            var a = guide.vertices[j], b = neutral.vertices[j];
            movement = Math.max(movement, Math.abs(a[0]-b[0]), Math.abs(a[1]-b[1]), Math.abs(a[2]-b[2]));
        }
        check(movement > .05, "The fit suit did not respond to the source shape");
        report = {source: shaped, guide: guide, guide_motion_max_cm: movement};
    } catch (error) {
        report = {error: phase + ": " + error};
    }
    var output = new DzFile(App.scriptArgs[1]);
    if (output.open(DzFile.WriteOnly)) {
        output.write(JSON.stringify(report));
        output.close();
    }
    App.delayedExit(report.error ? 1 : 0);
}());
"""


def capture_whole_fit(work, installed, calibration, libraries, source, *, studio=None):
    profile = json.loads((calibration / "whole-fit.json").read_bytes())
    scene = (calibration / profile["scene"]).resolve(strict=True)
    if scene.suffix.casefold() != ".duf" or not scene.is_file():
        raise ValueError("The local whole-fit scene must be a DAZ scene file.")
    suit = profile["suit"]
    if not isinstance(suit, str) or not suit.strip():
        raise ValueError("The local whole-fit profile must name the fitted G9 suit.")
    original = _source_actor(installed)
    script, plan, answer = (work / name for name in ("FitCapture.dsa", "FitCapturePlan.json", "FitCapture.json"))
    script.write_text(_CAPTURE_FIT, encoding="ascii")
    plan.write_text(json.dumps({
        "scene": scene.as_posix(), "suit": suit, "actor": original.as_posix(),
        "libraries": [Path(root).resolve().as_posix() for root in libraries],
        "source_count": source.vertex_count, "target_count": 25182,
        "source_label": f"{source.generation} {source.gender}",
        "fit_bases": [p.figure_name for p in FIGURE_PROFILES.values() if p.gender == source.gender],
    }), encoding="utf-8")
    command = [str(studio or find_daz_studio()), "-instanceName", f"ForgeHeadWear_{uuid4().hex}",
               "-headless", "-noPrompt", "-noDefaultScene", "-cleanOnExit", "1",
               "-scriptArg", plan.as_posix(), "-scriptArg", answer.as_posix(), str(script)]
    with (work / "DAZ.log").open("xb") as stream, launch_external(command, stream) as process:
        try:
            process.wait(timeout=180)
        except TimeoutExpired as exc:
            process.kill()
            process.wait()
            raise ValueError("DAZ timed out evaluating the full original character.") from exc
    captured = json.loads(answer.read_bytes()) if answer.is_file() else {}
    if process.returncode or captured.get("error"):
        raise ValueError(captured.get("error", "DAZ could not evaluate the whole fit."))
    return answer
