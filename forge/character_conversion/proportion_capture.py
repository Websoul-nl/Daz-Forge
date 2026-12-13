"""Measure local Genesis 9 morph coordinates with native proportions active."""

import json
from subprocess import TimeoutExpired
from uuid import uuid4

import numpy as np

from forge.character_conversion.daz_environment import find_daz_studio, launch_external


_CAPTURE = """
(function () {
    if (!/^ForgeHeadWear_[a-f0-9]{32}$/.test(App.instanceName())) return;
    var report = {}, phase = "loading stock Genesis 9";
    function check(ok, error) { if (!ok) throw new Error(error); }
    try {
        var file = new DzFile(App.scriptArgs[0]);
        check(file.open(DzFile.ReadOnly), "Cannot read proportions plan");
        var plan = JSON.parse(file.read());
        file.close();
        var mgr = App.getContentMgr();
        mgr.setContentDirectories(plan.libraries, false);
        check(mgr.openFile(plan.actor, true), "Cannot load calibration figure");
        var fig = Scene.findNodeByLabel("Genesis 9");
        check(fig && fig.getName() === "Genesis9", "Missing Genesis 9 calibration figure");
        var object = fig.getObject(), lod = object.getCurrentShape().findProperty("lodlevel");
        if (lod) lod.setValue(0);
        function dial(name) {
            var m = object.findModifier(name);
            return m && m.getValueControl ? m.getValueControl() : fig.findProperty(name);
        }
        function capture() {
            Scene.update();
            object.forceCacheUpdate(fig);
            var g = object.getCachedGeom(), rows = [];
            check(g && g.getNumVertices() === plan.count, "Unexpected G9 vertex count");
            for (var i = 0; i < plan.count; ++i) {
                var p = g.getVertex(i);
                rows.push([p.x, p.y, p.z]);
            }
            return rows;
        }
        var defaults = ["body_bs_Navel_HD3", "head_bs_MouthRealism_HD3"];
        for (var j = 0; j < defaults.length; ++j) {
            var extra = dial(defaults[j]);
            if (extra) extra.setValue(0);
        }
        phase = "measuring native proportions";
        var prop = dial(plan.proportions);
        check(prop, "Missing Proportions calibration dial");
        prop.setValue(1);
        var posed = capture(), probes = [];
        for (var key in plan.controls) {
            if (!Object.prototype.hasOwnProperty.call(plan.controls, key)) continue;
            var nativeControl = dial(key);
            check(nativeControl && Math.abs(nativeControl.getValue() - plan.controls[key]) < .00001,
                  "Unexpected native proportions setting: " + key);
        }
        for (var k = 0; k < plan.probes.length; ++k) {
            var probe = dial(plan.probes[k]);
            check(probe, "Could not load calibration probe");
            probe.setValue(1);
            probes.push(capture());
            probe.setValue(0);
        }
        report = {posed: posed, probes: probes};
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


def capture_proportions(work, calibration_library, g9_library, proportion_id, controls, probes,
                        count, *, studio=None):
    script, request, reply = (work / name for name in ("FitProportions.dsa", "FitProportionsPlan.json",
                                                        "FitProportions.json"))
    script.write_text(_CAPTURE, encoding="ascii")
    request.write_text(json.dumps({
        "libraries": [root.resolve().as_posix() for root in (calibration_library, g9_library)],
        "actor": (g9_library / "People/Genesis 9/Genesis 9.duf").resolve().as_posix(),
        "proportions": proportion_id, "controls": controls, "probes": probes, "count": count,
    }), encoding="utf-8")
    command = [str(studio or find_daz_studio()), "-instanceName", f"ForgeHeadWear_{uuid4().hex}",
               "-headless", "-noPrompt", "-noDefaultScene", "-cleanOnExit", "1",
               "-scriptArg", request.as_posix(), "-scriptArg", reply.as_posix(), str(script)]
    with (work / "FitProportions.log").open("xb") as stream, launch_external(command, stream) as native:
        try:
            native.wait(timeout=180)
        except TimeoutExpired as exc:
            native.kill()
            native.wait()
            raise ValueError("DAZ timed out evaluating stock proportions.") from exc
    result = json.loads(reply.read_bytes()) if reply.is_file() else {}
    if native.returncode or "posed" not in result:
        raise ValueError(result.get("error", "DAZ could not evaluate stock proportions."))
    return np.asarray(result["posed"]), np.asarray(result["probes"])
