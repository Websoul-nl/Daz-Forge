"""Blender worker for a digit-locked G8-to-G9 toe-skin projection."""

import json
from pathlib import Path
import re
import sys

import numpy as np

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from forge.character_conversion.bake_anatomy import _Sampler, _encode, _texels, _triangles
from forge.character_conversion.bake_g8f_uv import _stance
from forge.character_conversion.prepare import read_dson


_G9_DIGITS = ("bigtoe", "indextoe", "midtoe", "ringtoe", "pinkytoe")


def _toe_weights(document, *, g9):
    skin, = (item["skin"] for item in document["modifier_library"] if "skin" in item)
    weights = np.zeros((skin["vertex_count"], 10))
    for joint in skin["joints"]:
        name = joint["id"]
        pattern = r"([lr])_(bigtoe|indextoe|midtoe|ringtoe|pinkytoe)[12]" if g9 else r"([lr])(BigToe|SmallToe[1-4])(?:_2)?"
        match = re.fullmatch(pattern, name)
        if match is None:
            continue
        side, digit = match.groups()
        index = _G9_DIGITS.index(digit) if g9 else 0 if digit == "BigToe" else int(digit[-1])
        rows = np.asarray(joint["node_weights"]["values"])
        weights[rows[:, 0].astype(int), index + 5 * (side == "r")] += rows[:, 1]
    if np.min(np.count_nonzero(weights > .55, axis=0)) < 20:
        raise ValueError("The installed stock figures do not have matching individual toe weights.")
    return weights


def _bake(plan):
    paths = plan["assets"]
    source, target = (read_dson(Path(paths[name])) for name in ("source", "target"))
    src, dst = (doc["geometry_library"][0] for doc in (source, target))
    src_uv, dst_uv = (read_dson(Path(paths[name]))["uv_set_library"][0] for name in ("source_uv", "target_uv"))
    donor = np.asarray(src["vertices"]["values"])
    fitted = np.asarray(dst["vertices"]["values"])
    clone, = read_dson(Path(paths["clone"]))["modifier_library"]
    if clone["morph"]["vertex_count"] != len(fitted) or clone.get("formulas"):
        raise ValueError("The Genesis 8 clone does not match Genesis 9.")
    delta = np.asarray(clone["morph"]["deltas"]["values"])
    fitted[delta[:, 0].astype(int)] += delta[:, 1:] * paths["clone_value"]
    if plan["male"]:
        height = fitted[:, 1]
        fitted[:, 0] += np.sign(fitted[:, 0]) * np.maximum(100 - height, 0) * .092
    fitted = _stance(donor, fitted)

    sw, tw = _toe_weights(source, g9=False), _toe_weights(target, g9=True)
    triangles = list(_triangles(src, src_uv, {"Legs": 1}))
    patches = [[] for _ in range(10)]
    for row in triangles:
        confidence = sw[list(row[0])].mean(axis=0)
        if confidence.max() > .2:
            patches[confidence.argmax()].append(row)
    if min(map(len, patches)) < 8:
        raise ValueError("Some source toes do not have a usable skin surface.")
    samplers = [_Sampler(donor, rows) for rows in patches]
    # Fit each digit independently; a ray may never reach a neighboring digit.
    frames = []
    for toe in range(10):
        source_box, target_box = (
            np.percentile(points[weights[:, toe] > .55], (5, 95), axis=0)
            for points, weights in ((donor, sw), (fitted, tw))
        )
        span = np.maximum(target_box[1] - target_box[0], 1e-8)
        scale = np.clip((source_box[1] - source_box[0]) / span, .65, 1.55)
        frames.append((scale, source_box.mean(axis=0) - scale * target_box.mean(axis=0)))

    size = int(plan["size"])
    uv = np.zeros((size, size, 2), np.uint16)
    strength = np.zeros((size, size), np.uint8)
    for vertices, corners, _ in _triangles(dst, dst_uv, {"Legs": 1}):
        indices = list(vertices)
        influence = tw[indices]
        if influence.max() <= .30:
            continue
        samples = _texels(corners, size)
        if samples is None:
            continue
        y, x, bary = samples
        scores = bary @ influence
        selected = scores.argmax(axis=1)
        t = np.clip((scores.max(axis=1) - .30) / .40, 0, 1)
        amount = np.rint(255 * t**2 * (3 - 2*t)).astype(np.uint8)
        points = bary @ fitted[indices]
        for toe in np.unique(selected[amount > 0]):
            take = (selected == toe) & (amount > 0)
            scale, offset = frames[toe]
            mapped = [samplers[toe].sample(p)[0] for p in points[take] * scale + offset]
            uv[y[take], x[take]] = _encode(np.asarray(mapped))
            strength[y[take], x[take]] = amount[take]
    y, x = np.nonzero(strength)
    if not len(y):
        raise ValueError("No matching toe-skin samples were produced.")
    np.savez_compressed(plan["output"], y=y.astype(np.int32), x=x.astype(np.int32),
                        uv=uv[y, x], strength=strength[y, x], size=size)


if __name__ == "__main__":
    _bake(json.loads(Path(sys.argv[sys.argv.index("--") + 1]).read_bytes()))
