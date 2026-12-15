"""Fit the exported G9 body, then verify the saved ERC on a clean figure."""

from itertools import combinations
import json
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import numpy as np

from forge.cancellation import no_cancel
from forge.character_conversion.daz_environment import find_daz_studio, launch_external
from forge.character_conversion.product_rig import CAPTURE_RIG
from forge.character_conversion.reviewed_body_rig import compile_body_rig, stock_body_bones
from forge.library_setup import G9_GEOMETRY
from forge.material_converter.pbr_presets import read_dson


_STOCK_ACTOR = Path("People/Genesis 9/Genesis 9.duf")
_SAMPLE = """
(function () {
    if (!/^ForgeHeadWear_[a-f0-9]{32}$/.test(App.instanceName())) return;
    var report = {states: {}}, phase = "loading plan";
    function check(ok, error) { if (!ok) throw new Error(error); }
""" + CAPTURE_RIG + """
    try {
        var input = new DzFile(App.scriptArgs[0]);
        check(input.open(DzFile.ReadOnly), "Cannot read body rig plan");
        var plan = JSON.parse(input.read());
        input.close();
        var mgr = App.getContentMgr();
        mgr.setContentDirectories(plan.libraries, false);
        var fig, obj;
        function dial(name) {
            var m = obj.findModifier(name);
            return m && m.getValueControl ? m.getValueControl() : fig.findProperty(name);
        }
        function refresh() {
            Scene.update();
            processEvents();
            fig.update(false);
            obj.forceCacheUpdate(fig, false);
        }
        function mesh() {
            var g = obj.getCachedGeom(), rows = [];
            check(g && g.getNumVertices() === 25182, "Expected base-resolution Genesis 9");
            for (var i = 0; i < g.getNumVertices(); ++i) rows.push(vector(g.getVertex(i)));
            return rows;
        }
        var bend = [["l_forearm", "Y", -50], ["r_forearm", "Y", 50],
                    ["l_thigh", "X", -30], ["l_shin", "X", 40], ["l_foot", "X", -10],
                    ["spine2", "X", 12]];
        plan.states.forEach(function (state) {
            phase = state.name;
            Scene.clear();
            check(mgr.openFile(plan.base, true), "Cannot load stock Genesis 9");
            fig = Scene.findNodeByLabel("Genesis 9");
            check(fig && fig.getName() === "Genesis9", "Missing native Genesis 9 figure");
            obj = fig.getObject();
            obj.getCurrentShape().getLODControl().setValue(0);
            plan.zero.forEach(function (key) {
                var p = dial(key);
                if (p) p.setValue(0);
            });
            (state.preset ? [state.preset] : []).forEach(function (file) {
                Scene.selectAllNodes(false);
                Scene.setPrimarySelection(fig);
                check(mgr.openFile(file, true), "Cannot apply converted shaping preset");
            });
            Object.keys(state.values).forEach(function (key) {
                var p = dial(key);
                check(p, "Missing shaping control " + key);
                p.setValue(state.values[key]);
                check(Math.abs(p.getValue() - state.values[key]) < .00001, "Unexpected dial strength " + key);
            });
            refresh();
            var row = {before: joints(fig)};
            if (state.mesh) row.rest = mesh();
            if (plan.fit && state.fit !== false) {
                var adjust = new DzShapeRiggingAdjuster();
                adjust.setFigure(fig);
                adjust.setAdjustCenterPoints(true);
                adjust.setAdjustEndPoints(true);
                adjust.setAdjustOrientation(false);
                adjust.setAdjustFollowTarget(false);
                adjust.setExcludedBones(fig.getAllBones().filter(function (b) {
                    return plan.body.indexOf(b.getName()) < 0;
                }).map(function (b) { return b.getName(); }));
                check(adjust.doAdjustments(), "DAZ could not fit the joint centers and endpoints");
                refresh();
            }
            row.fitted = joints(fig);
            if (state.mesh) {
                if (plan.fit) row.fittedRest = state.fit === false ? row.rest : mesh();
                row.rotations = bend.map(function (r) {
                    var p = fig.findBone(r[0])["get" + r[1] + "RotControl"]();
                    p.setValue(r[2]);
                    check(Math.abs(p.getValue()) > 1, "Could not bend " + r[0]);
                    return p.getValue();
                });
                refresh();
                row.posed = mesh();
            }
            report.states[state.name] = row;
        });
    } catch (e) { report.error = phase + ": " + String(e); }
    var out = new DzFile(App.scriptArgs[1]);
    if (out.open(DzFile.WriteOnly)) { out.write(JSON.stringify(report)); out.close(); }
    App.delayedExit(report.error ? 1 : 0);
}());
"""


def _capture(work, content, library, body, states, *, fit, zero, studio, check_cancel):
    work.mkdir()
    script, plan, answer = (work / name for name in ("FitBody.dsa", "Plan.json", "Answer.json"))
    base = work / "Genesis 9 Body Check.duf"
    actor = read_dson(library / _STOCK_ACTOR)
    if not any(row.get("url", "").endswith("Genesis9.dsf#Genesis9") for row in actor["scene"]["nodes"]):
        raise ValueError("The mapped Genesis 9 actor does not reference the stock body.")
    # Keep stock pose and morph defaults, but skip post-load add-ons in this disposable scene.
    actor["scene"].pop("extra", None)
    base.write_text(json.dumps(actor), encoding="utf-8")
    script.write_text(_SAMPLE, encoding="ascii")
    plan.write_text(json.dumps({
        "base": base.as_posix(),
        "libraries": [content.resolve().as_posix(), library.resolve().as_posix()],
        "body": list(body), "states": states, "fit": fit, "zero": zero,
    }), encoding="utf-8")
    check_cancel()
    command = [str(studio), "-instanceName", f"ForgeHeadWear_{uuid4().hex}",
               "-headless", "-noPrompt", "-noDefaultScene", "-cleanOnExit", "1",
               "-scriptArg", plan.as_posix(), "-scriptArg", answer.as_posix(), script.as_posix()]
    with (work / "DAZ.log").open("xb") as stream, launch_external(command, stream) as native:
        deadline = monotonic() + 240
        try:
            while native.poll() is None:
                check_cancel()
                try:
                    native.wait(timeout=min(1, max(0, deadline - monotonic())))
                except TimeoutExpired:
                    if monotonic() >= deadline:
                        raise ValueError("DAZ timed out fitting the body joints.") from None
        finally:
            if native.poll() is None:
                native.kill()
                native.wait()
    result = read_dson(answer) if answer.is_file() else {}
    if native.returncode or result.get("error") or "states" not in result:
        raise ValueError(result.get("error", "DAZ could not evaluate the body joints."))
    return result["states"]


def _state(name, values, *, mesh=True, fit=True, preset=None):
    return {"name": name, "values": values, "mesh": mesh, "fit": fit, "preset": preset}


def _terms(keys):
    return [part for size in range(1, len(keys) + 1) for part in combinations(keys, size)]


def _positions(row, names):
    return np.array([[row[name][field] for field in ("Origin", "End")] for name in names])


def _error(a, b):
    delta = np.asarray(a) - np.asarray(b)
    if not np.isfinite(delta).all():
        raise ValueError("Non-finite native rig measurement.")
    return float(np.linalg.norm(delta, axis=-1).max(initial=0) * 10)


def _verify(reference, baked, body, states):
    metrics = {}
    neutral = reference["neutral"]
    face = sorted(neutral["before"].keys() - body.keys())
    for spec in states:
        name = spec["name"]
        native, output = reference[name], baked[name]
        if native["rotations"] != output["rotations"]:
            raise ValueError(f"{name}: pose did not match the native rig check.")
        values = {
            "joint_error_mm": _error(_positions(native["fitted"], body), _positions(output["before"], body)),
            "posed_mesh_error_mm": _error(native["posed"], output["posed"]),
            "rest_mesh_error_mm": _error(native["fittedRest"], output["rest"]),
            "face_error_mm": _error(_positions(native["before"], face), _positions(output["before"], face)),
        }
        limit = .01 if name == "neutral" else .25
        for key, error in values.items():
            if error > (.01 if key == "face_error_mm" else limit):
                raise ValueError(f"{name}: {key.replace('_', ' ')} {error:.3f} exceeds tolerance.")
        # Native proportions can move the zero-rotation mesh during the native fit.
        values["native_rest_shift_mm"] = _error(native["rest"], native["fittedRest"])
        metrics[name] = values
    return metrics


def fit_body_rig(content, library, title, gender, identifier, dials, samples, checks, *,
                 studio=None, check_cancel=no_cancel, zero=()):
    """Samples are ordered (driver ID tuple, measured state) pairs, lower-order terms first."""
    stock = read_dson(library / G9_GEOMETRY)
    body = stock_body_bones(stock)
    studio = studio or find_daz_studio()
    with TemporaryDirectory(prefix="ForgeBodyRig-") as directory:
        work = Path(directory)
        reference = _capture(work / "native", content, library, body,
                             [*checks, *(state for _, state in samples)], fit=True,
                             zero=zero, studio=studio, check_cancel=check_cancel)
        terms = {}
        for term, state in samples:
            row = reference[state["name"]]
            if any(row[stage][name]["asset"] != asset for name, asset in body.items()
                   for stage in ("before", "fitted")):
                raise ValueError("DAZ reported a different body joint hierarchy.")
            change = _positions(row["fitted"], body) - _positions(row["before"], body)
            for subterm, measured in terms.items():
                if set(subterm) < set(term):
                    change -= measured
            terms[term] = change
        links = [(tuple(dials[dial] for dial in term), dict(zip(body, change.tolist(), strict=True)))
                 for term, change in terms.items()]
        relative, document, touched = compile_body_rig(stock, identifier, title, gender, links)
        candidate = content / relative
        written = False
        try:
            if touched:
                with candidate.open("x", encoding="utf-8") as file:
                    written = True
                    json.dump(document, file, indent=2)
            baked = _capture(work / "baked", content, library, body, checks, fit=False, zero=zero,
                             studio=studio, check_cancel=check_cancel)
            metrics = _verify(reference, baked, body, checks)
            check_cancel()
        except BaseException:
            if written:
                candidate.unlink()
            raise
    return {"status": "linked" if touched else "no adjustment needed", "bones": len(touched),
            "asset": relative if touched else None, "measurements": metrics, "character_jcms_transferred": False}


def integrate_primary_body_rig(content, details, library, gender, progress, *, studio=None, check_cancel=no_cancel):
    primary = {row["region"]: (row["target_id"], row["file"]) for row in details.get("primary_morphs", ())}
    if primary.keys() != {"Head", "Body"}:
        return
    morph_dir = PurePosixPath(primary["Body"][1]).parent
    title = morph_dir.name
    master = details.get("master_morph", {})
    token = primary["Body"][0].removesuffix("Body")
    if proportion := master.get("proportions_id"):
        primary["Proportions"] = (proportion, (morph_dir / (proportion + ".dsf")).as_posix())
    dials = {value[0]: value for value in primary.values()}
    controls = tuple(dials)
    samples = [(part, _state("sample." + ".".join(part), dict.fromkeys(part, 1), mesh=False))
               for part in _terms(controls)]
    checks = [_state("neutral", {}, fit=False)]
    for label, (dial, _) in primary.items():
        for amount in (.5, 1):
            checks.append(_state(f"{label} {amount:.0%}", {dial: amount}))
    for amount in (.5, 1):
        values = {master["target_id"]: amount} if master else dict.fromkeys(controls, amount)
        checks.append(_state(f"Character {amount:.0%}", values))
    zero = ("body_bs_Navel_HD3", "head_bs_MouthRealism_HD3") if details.get("whole_shape_fit") else ()
    _integrate(content, details, library, title, gender, token + "BodyRig", dials, samples, checks, progress,
               studio=studio, check_cancel=check_cancel, zero=zero)


def integrate_preset_body_rig(content, details, library, title, gender, morphs, progress, *,
                              studio=None, check_cancel=no_cancel):
    shapes = details["shape_presets"]
    drivers = {identifier: (identifier, path) for key, (identifier, path) in morphs.items()
               if key == "foundation" or key.startswith("dial.")}
    if not drivers or not any(row["kind"] == "apply" for row in shapes.values()):
        return
    if len(drivers) > 12 or len(shapes) > 16:
        details["review"].append({"route": "Shape", "target": "Genesis 9 body rig",
                                  "reason": "This shaping set needs a separately reviewed body rig."})
        return
    parts = [(dial,) for dial in drivers]
    if foundation := morphs.get("foundation"):
        parts.extend((foundation[0], dial) for dial in drivers if dial != foundation[0])
    samples = [(part, _state("sample." + ".".join(part), dict.fromkeys(part, 1), mesh=False)) for part in parts]
    checks = [_state("neutral", {}, fit=False)]
    checks.extend(_state(path, {}, fit=row["kind"] == "apply", preset=(content / path).resolve().as_posix())
                  for path, row in shapes.items())
    checks.extend(_state(f"{dial} 50%", {dial: .5}) for dial in drivers)
    namespace = next(iter(morphs.values()))[0][:-20]
    _integrate(content, details, library, title, gender, namespace + "BodyRig", drivers, samples, checks, progress,
               studio=studio, check_cancel=check_cancel)


def _integrate(content, details, library, title, gender, identifier, dials, samples, checks, progress, *,
               studio, check_cancel, zero=()):
    progress("Fitting and checking Genesis 9 body joints in DAZ Studio")
    try:
        details["body_rig"] = fit_body_rig(content, library, title, gender, identifier, dials, samples, checks,
                                          studio=studio, check_cancel=check_cancel, zero=zero)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        details["review"].append({"route": "Shape", "target": "Genesis 9 body rig",
                                  "reason": f"Automatic fit not included: {exc}"})
