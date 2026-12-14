"""Capture source states and fit-suit guides in an isolated DAZ Studio instance."""

import json
from pathlib import Path
from subprocess import TimeoutExpired
from uuid import uuid4

import numpy as np

from forge.character_conversion.daz_environment import find_daz_studio, launch_external
from forge.character_conversion.morph_bank import stock_mesh
from forge.character_conversion.preset_shape_export import preset_state_key
from forge.library_setup import G9_GEOMETRY


def capture_preset_shapes(product, profile, plan, g9_library, scene, suit, output, *, studio=None):
    """Use an explicitly selected local scene. Never save or alter that scene or its libraries."""
    scene = scene.resolve(strict=True)
    if scene.suffix.casefold() != ".duf" or not scene.is_file() or not suit.strip():
        raise ValueError("Select a local fit-suit DUF scene and its fitted suit node label.")
    if not plan.dials:
        raise ValueError("No supported source shapes to capture.")
    roots = tuple(dict.fromkeys((*product.roots, g9_library)))
    output = output.resolve()
    if any(output.is_relative_to(root.resolve()) for root in roots):
        raise ValueError("Choose a capture folder outside the mapped DAZ libraries.")
    source_path = next((root / profile.geometry for root in roots if (root / profile.geometry).is_file()), None)
    if source_path is None:
        raise ValueError("The donor's stock figure is not mapped.")
    stock = stock_mesh(source_path, profile.geometry).mesh
    target = stock_mesh(g9_library / G9_GEOMETRY, G9_GEOMETRY).mesh
    states = [{"key": "foundation", "source": {}, "weights": {}}]
    for dial in plan.dials:
        states.append({"key": "dial." + dial, "source": {dial: 1}, "weights": {dial: 1}})
    for path, amounts in plan.presets.items():
        if amounts:
            states.append({"key": preset_state_key(path), "source": {
                key: value for key, value in plan.source_values[path].items() if key in plan.source_ids
            }, "weights": amounts})
    states.append({"key": "reset", "source": {}, "weights": {}})
    for index, state in enumerate(states):
        state["file"] = f"State {index:03d}.json"
    output.mkdir(exist_ok=False)
    request, reply = output / "Capture plan.json", output / "Captured shapes.json"
    request.write_text(json.dumps({
        "scene": scene.as_posix(), "suit": suit, "libraries": [root.resolve().as_posix() for root in roots],
        "source_count": len(stock.vertices), "target_count": len(target.vertices), "figures": plan.figure_names,
        "ids": plan.source_ids, "independent": list(plan.dials), "states": states,
    }, indent=2), encoding="utf-8")
    script = Path(__file__).with_name("capture_preset_shapes.dsa")
    command = [str(studio or find_daz_studio()), "-instanceName", f"ForgeHeadWear_{uuid4().hex}",
               "-headless", "-noPrompt", "-noDefaultScene", "-cleanOnExit", "1",
               "-scriptArg", request.as_posix(), "-scriptArg", reply.as_posix(), str(script)]
    with (output / "DAZ capture.log").open("xb") as stream, launch_external(command, stream) as process:
        try:
            process.wait(timeout=240)
        except TimeoutExpired as exc:
            process.kill()
            process.wait()
            raise ValueError("DAZ Studio timed out capturing shaping presets.") from exc
    response = json.loads(reply.read_bytes()) if reply.is_file() else {}
    if process.returncode or response.get("error"):
        raise ValueError(response.get("error", "DAZ Studio did not produce the shape captures."))
    captured = response["states"]
    neutral = captured["foundation"]
    if (not np.array_equal(neutral["source"]["faces"], stock.faces)
            or not np.array_equal(neutral["guide"]["faces"], target.faces)):
        raise ValueError("The DAZ source or fit suit is not in verified stock vertex order.")
    if not np.allclose(neutral["source"]["vertices"], stock.vertices, atol=.00005, rtol=0):
        raise ValueError("The donor in the fit scene must be unposed and neutral.")
    for key in ("source", "guide"):
        base = np.asarray(neutral[key]["vertices"])
        if not np.array_equal(base, captured["reset"][key]["vertices"]):
            raise ValueError(f"Reset did not reproduce the original {key} mesh.")
        for state in states[1:-1]:
            vertices = np.asarray(captured[state["key"]][key]["vertices"])
            if vertices.shape != base.shape or not np.isfinite(vertices).all():
                raise ValueError(f"Invalid {key} capture for {state['key']}.")
            if np.max(np.abs(vertices - base)) < .000001:
                raise ValueError(f"The {key} mesh did not respond for {state['key']}.")
    for state in states:
        key = state["key"]
        entry = captured[key]
        for role in ("source", "guide"):
            entry[role]["faces"] = neutral[role]["faces"]
        (output / state["file"]).write_text(json.dumps(entry), encoding="utf-8")
    return reply
