"""Blender background entry point for base skin UV and tangent transfer."""
import json
import math
from pathlib import Path
import sys

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from forge.character_conversion.prepare import ATLAS_PROFILES, DEFAULT_PROFILE, MALE_GRAFT_MAPPING, PARTS, female_fit_vertices, read_dson
from forge.material_converter.normals import from_calibration
from forge.material_converter.regions import rasterize_regions


DONORS = {"Face": 1, "Torso": 2, "Arms": 3, "Legs": 4,
          "Lips": 5, "Ears": 5, "EyeSocket": 5, "Fingernails": 6, "Toenails": 7}
AXES = {"flat": (.5, .5, 1, 1), "x": (.8535534, .5, .8535534, 1),
        "y": (.5, .8535534, .8535534, 1)}


def _status(text):
    print(f"FORGE: {text}", flush=True)


def _mesh(name, geometry, uv, coords, mats):
    groups = geometry["polygon_material_groups"]["values"]
    faces = [(i, f, groups[f[1]]) for i, f in enumerate(geometry["polylist"]["values"])
             if groups[f[1]] in mats]
    data = bpy.data.meshes.new(name)
    data.from_pydata([(x * .01, -z * .01, y * .01) for x, y, z in coords], [],
                     [f[2:] for _, f, _ in faces])
    data.update()
    obj = bpy.data.objects.new(name, data)
    bpy.context.scene.collection.objects.link(obj)
    for mat in dict.fromkeys(mats.values()):
        data.materials.append(mat)
    overrides = {(p, v): k for p, v, k in uv["polygon_vertex_indices"]}
    uvs = uv["uvs"]["values"]
    layer = data.uv_layers.new(name="Native")
    for poly, (index, f, zone) in zip(data.polygons, faces):
        poly.material_index = data.materials.find(mats[zone].name)
        poly.use_smooth = True
        corners = [uvs[overrides.get((index, v), v)] for v in f[2:]]
        tx, ty = (math.floor(sum(c[axis] for c in corners) / len(corners)) for axis in (0, 1))
        for loop, (u, v) in zip(poly.loop_indices, corners):
            layer.uv[loop].vector = (u - tx, v - ty)
    mod = obj.modifiers.new("Smoothed fit", "SUBSURF")
    mod.levels = mod.render_levels = 1
    mod.uv_smooth = "NONE"
    return obj


def _stance(source, target):
    # Match the leg centerlines instead of embedding the private fitted mesh.
    # Fixed sampling heights describe this base profile, not vertex identities.
    heights = np.array([3, 10, 17, 26, 36, 45, 54, 63, 72, 81, 89])

    def center(points, height, side):
        band = points[(points[:, 0] * side > 0) & (np.abs(points[:, 1] - height) < 3)]
        if len(band) < 8:
            raise ValueError(f"Unable to align the stock leg at {height} cm.")
        values = band[:, (0, 2)]
        return (values.max(0) + values.min(0)) / 2

    fitted = target.copy()
    for side in (-1, 1):
        offsets = np.array([center(source, h, side) - center(target, h, side) for h in heights])
        offsets[1:-1] = (offsets[:-2] + 2 * offsets[1:-1] + offsets[2:]) / 4
        mask = (target[:, 0] * side > 0) & (target[:, 1] < 95)
        y = target[mask, 1]
        for axis, offset in zip((0, 2), offsets.T):
            fitted[mask, axis] += np.interp(y, np.append(heights, 95), np.append(offset, 0))
    return fitted


def _donor(slot, capacity):
    mat = bpy.data.materials.new(f"Source slot {slot}")
    mat.use_nodes = True
    tree = mat.node_tree
    uv = tree.nodes.new("ShaderNodeUVMap")
    uv.uv_map = "Native"
    separate = tree.nodes.new("ShaderNodeSeparateXYZ")
    color = tree.nodes.new("ShaderNodeCombineColor")
    emit = tree.nodes.new("ShaderNodeEmission")
    tree.links.new(uv.outputs["UV"], separate.inputs[0])
    tree.links.new(separate.outputs["X"], color.inputs["Red"])
    tree.links.new(separate.outputs["Y"], color.inputs["Green"])
    color.inputs["Blue"].default_value = (slot + .5) / capacity
    tree.links.new(color.outputs[0], emit.inputs[0])
    tree.links.new(emit.outputs[0], tree.nodes.get("Material Output").inputs["Surface"])
    return mat


def _target(zone, size):
    mat = bpy.data.materials.new(zone)
    mat.use_nodes = True
    image = bpy.data.images.new(zone, size, size, alpha=True, float_buffer=True)
    image.colorspace_settings.name = "Non-Color"
    image.generated_color = (0, 0, 0, 0)
    node = mat.node_tree.nodes.new("ShaderNodeTexImage")
    node.image = image
    mat.node_tree.nodes.active = node
    return image, mat


def _pixels(image, size):
    raw = np.empty((size * size * 4,), np.float32)
    image.pixels.foreach_get(raw)
    return raw.reshape(size, size, 4)


def _write_lookup(path, rgba, size, capacity, slot_count):
    uv = np.empty((size, size, 2), np.uint16)
    ids = np.empty((size, size), np.uint8)
    for y in range(0, size, 64):
        sl = slice(y, y + 64)
        code = rgba[sl, :, 2] * capacity - .5
        donor = np.rint(code)
        ids[sl] = np.where((donor >= 1) & (donor <= slot_count) & (abs(donor - code) < .05), donor, 0)
        uv[sl] = np.rint(np.clip(rgba[sl, :, :2], 0, 1) * 65535)
        uv[sl][ids[sl] == 0] = 0
    np.savez_compressed(path, uv=uv, source_id=ids)


def _write_tangents(payload, zone, size, geometry, uv):
    prefix = zone.lower()
    with np.load(payload / f"{prefix}_uv.npz", allow_pickle=False) as lookup:
        mapped = lookup["source_id"] != 0
    channels = [np.load(payload / f"{zone}-{tag}.npy", mmap_mode="r") for tag in AXES]
    cs = np.empty((size, size, 2), np.float16)
    sign = np.empty((size, size), np.int8)
    valid = np.empty((size, size), bool)
    for y in range(0, size, 32):
        sl = slice(y, y + 32)
        cs[sl], sign[sl], valid[sl] = from_calibration(*(array[sl] for array in channels))
    del channels
    valid &= mapped
    for tag in AXES:
        (payload / f"{zone}-{tag}.npy").unlink()
    np.savez_compressed(payload / f"{prefix}_tangent.npz", cos_sin=cs, handedness=sign, valid=valid)
    surface = rasterize_regions(geometry, uv, {zone: 1}, size) != 0
    coverage = np.count_nonzero(surface & mapped) / max(np.count_nonzero(surface), 1)
    normal_coverage = np.count_nonzero(surface & valid) / max(np.count_nonzero(surface & mapped), 1)
    return {"coverage": coverage, "normal_coverage": normal_coverage}


def bake_male_on_female(path, size, src, src_uv, dst, dst_uv, fit, anatomy):
    from forge.character_conversion.bake_anatomy import bake_anatomy
    from forge.character_conversion.bake_welded_female import validate_stock_weld
    from forge.character_conversion.bake_welded_male import bake_male_maps
    from forge.material_converter.graft_joins import internal_layout

    validate_stock_weld(src, anatomy[0])
    rest = np.asarray(dst["vertices"]["values"])
    src_coords = np.asarray(src["vertices"]["values"])
    fitted = np.asarray(fit)
    refinements = bake_male_maps(size, src, src_uv, dst, dst_uv, rest, fitted, anatomy, "Body")
    refinements.update(internal_layout(*anatomy[2:], size))
    report = bake_anatomy(path, size, src_coords, dst, dst_uv, rest, fitted, anatomy, refinements=refinements)
    return {**report, "mapping": MALE_GRAFT_MAPPING}


def bake(inputs):
    paths = inputs["assets"]
    payload, size = Path(inputs["payload"]), inputs["size"]
    profile = ATLAS_PROFILES[inputs.get("profile", DEFAULT_PROFILE)]

    def asset(name, key):
        value, = read_dson(Path(paths[name]))[key]
        return value

    bpy.ops.wm.read_factory_settings(use_empty=True)
    _status("Aligning the stock figures...")
    src_geo, dst_geo = (asset(name, "geometry_library") for name in ("source", "target"))
    src_uv, dst_uv = (asset(name, "uv_set_library") for name in ("source_uv", "target_uv"))
    if paths.get("legacy_base"):
        legacy = asset("legacy_base", "geometry_library")
        if (legacy["vertices"] != src_geo["vertices"]
                or [row[2:] for row in legacy["polylist"]["values"]]
                != [row[2:] for row in src_geo["polylist"]["values"]]):
            raise ValueError("The installed G8 base geometry does not match the G8.1 legacy UV topology.")
    src_coords, dst_coords = (np.array(geo["vertices"]["values"]) for geo in (src_geo, dst_geo))
    dst_rest = dst_coords.copy()
    modifier = asset("clone", "modifier_library")
    morph = modifier["morph"]
    if morph["vertex_count"] != len(dst_coords) or modifier.get("formulas"):
        raise ValueError("This installed clone does not match the stock G9 base mesh.")
    delta = np.array(morph["deltas"]["values"])
    indices = delta[:, 0].astype(int)
    if not len(indices) or np.any(indices < 0) or np.any(indices >= len(dst_coords)):
        raise ValueError("The installed Genesis 8 clone contains invalid vertex indices.")
    dst_coords[indices] += delta[:, 1:] * paths["clone_value"]
    if profile.gender == "Male":
        # The stock male clone has narrower leg spacing than the G8 base.
        height = dst_coords[:, 1]
        dst_coords[:, 0] += np.sign(dst_coords[:, 0]) * np.maximum(100 - height, 0) * .092
    else:
        dst_coords = _stance(src_coords, dst_coords)
    if anatomy_paths := inputs.get("anatomy"):
        from forge.character_conversion.bake_anatomy import bake_anatomy

        _status("Calibrating Anatomical Elements...")
        try:
            anatomy = [read_dson(Path(anatomy_paths[f"{side}_{kind}"]))[key][0]
                       for side in ("source", "target")
                       for kind, key in (("geometry", "geometry_library"), ("uv", "uv_set_library"))]
            lookup = payload / "anatomy_uv.npz"
            if profile.gender == "Female":
                if not anatomy_paths.get("female_fit"):
                    raise ValueError("The automatic DAZ Studio female fit is missing.")
                from forge.character_conversion.bake_welded_female import bake_welded_female

                fit = female_fit_vertices(Path(anatomy_paths["female_fit"]), dst_geo)
                ae = bake_welded_female(lookup, size, src_geo, src_uv, dst_geo, dst_uv, fit, anatomy,
                                        "Torso" if profile.generation == "G8" else "Body")
            else:
                from forge.character_conversion.bake_welded_male import bake_male_maps
                from forge.material_converter.graft_joins import internal_layout

                body_slot = "Torso" if profile.generation == "G8" else "Body"
                refinements = bake_male_maps(size, src_geo, src_uv, dst_geo, dst_uv, dst_rest,
                                             dst_coords, anatomy, body_slot)
                refinements.update(internal_layout(*anatomy[2:], size))
                ae = bake_anatomy(lookup, size, src_coords, dst_geo, dst_uv, dst_rest, dst_coords, anatomy,
                                  refinements=refinements)
                ae["mapping"] = MALE_GRAFT_MAPPING
        except (ValueError, OSError, KeyError, RuntimeError, IndexError) as exc:
            ae = {"error": str(exc)}
            _status(f"Anatomical Elements not prepared: {exc}")
        (payload / "anatomy-report.json").write_text(json.dumps(ae), encoding="utf-8")
    if cross_paths := inputs.get("female_on_male"):
        from forge.character_conversion.bake_welded_female import bake_registered_female

        _status("Calibrating the Genesis 8.1 female graft for the male body...")
        try:
            grafts = [read_dson(Path(cross_paths[f"{side}_{kind}"]))[key][0]
                      for side in ("source", "target")
                      for kind, key in (("geometry", "geometry_library"), ("uv", "uv_set_library"))]
            reference = [read_dson(Path(cross_paths[f"reference_{kind}"]))[key][0]
                         for kind, key in (("geometry", "geometry_library"), ("uv", "uv_set_library"))]
            fit = female_fit_vertices(Path(cross_paths["female_fit"]), dst_geo)
            cross = bake_registered_female(payload / "female_on_male_uv.npz", size, src_geo, src_uv, dst_geo, dst_uv,
                                           fit, dst_coords, grafts, reference)
        except (ValueError, OSError, KeyError, RuntimeError, IndexError) as exc:
            cross = {"error": str(exc)}
            _status(f"Female graft for the male body not prepared: {exc}")
        (payload / "female-on-male-report.json").write_text(json.dumps(cross), encoding="utf-8")
    if cross_paths := inputs.get("male_on_female"):
        _status("Calibrating the Genesis 8.1 male graft for the female body...")
        try:
            grafts = [read_dson(Path(cross_paths[f"{side}_{kind}"]))[key][0]
                      for side in ("source", "target")
                      for kind, key in (("geometry", "geometry_library"), ("uv", "uv_set_library"))]
            fit = female_fit_vertices(Path(cross_paths["female_fit"]), dst_geo)
            cross = bake_male_on_female(payload / "male_on_female_uv.npz", size, src_geo, src_uv, dst_geo, dst_uv,
                                        fit, grafts)
        except (ValueError, OSError, KeyError, RuntimeError, IndexError) as exc:
            cross = {"error": str(exc)}
            _status(f"Male graft for the female body not prepared: {exc}")
        (payload / "male-on-female-report.json").write_text(json.dumps(cross), encoding="utf-8")
    slots = DONORS if profile.generation == "G8" else {zone: slot for slot, zone in profile.slots.items()}
    slot_count = max(slots.values())
    capacity = 8 if slot_count < 8 else 16
    donors = {slot: _donor(slot, capacity) for slot in sorted(set(slots.values()))}
    src = _mesh(profile.label, src_geo, src_uv, src_coords, {z: donors[s] for z, s in slots.items()})
    targets = {zone: _target(zone, size) for zone in PARTS}
    dst = _mesh("G9 fitted locally", dst_geo, dst_uv, dst_coords,
                {z: mat for z, (_, mat) in targets.items()})
    src.select_set(True)
    dst.select_set(True)
    bpy.context.view_layer.objects.active = dst
    scene = bpy.context.scene
    scene.render.engine = "CYCLES"
    scene.cycles.device = "CPU"
    scene.cycles.samples = 1
    b = scene.render.bake
    b.use_selected_to_active = True
    b.use_cage = False
    b.cage_extrusion = .012
    b.max_ray_distance = .04
    b.margin = round(12 * size / 2048)
    b.margin_type = "EXTEND"
    b.use_clear = True
    b.target = "IMAGE_TEXTURES"
    _status("Baking head, body, arms and legs...")
    bpy.ops.object.bake(type="EMIT")
    for zone, (image, _) in targets.items():
        _status(f"Saving {zone.lower()} UV lookup...")
        _write_lookup(payload / f"{zone.lower()}_uv.npz", _pixels(image, size), size, capacity, slot_count)

    normals = []
    for mat in donors.values():
        tree = mat.node_tree
        node = tree.nodes.new("ShaderNodeNormalMap")
        node.uv_map = "Native"
        shader = tree.nodes.get("Principled BSDF")
        tree.links.new(node.outputs[0], shader.inputs["Normal"])
        tree.links.new(shader.outputs[0], tree.nodes.get("Material Output").inputs["Surface"])
        normals.append(node)
    b.normal_space = "TANGENT"
    for tag, encoded in AXES.items():
        _status(f"Baking tangent calibration ({tag})...")
        for node in normals:
            node.inputs["Color"].default_value = encoded
        bpy.ops.object.bake(type="NORMAL")
        for zone, (image, _) in targets.items():
            path = payload / f"{zone}-{tag}.npy"
            rgb = np.lib.format.open_memmap(path, mode="w+", dtype=np.float16, shape=(size, size, 3))
            rgba = _pixels(image, size)
            for y in range(0, size, 128):
                rgb[y:y+128] = rgba[y:y+128, :, :3]
            del rgb, rgba
    report = {}
    for zone in PARTS:
        _status(f"Verifying {zone.lower()} coverage...")
        row = _write_tangents(payload, zone, size, dst_geo, dst_uv)
        _status(f"{zone}: {row['coverage']:.2%} UV / {row['normal_coverage']:.2%} normals")
        report[zone] = row
    (payload / "bake-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    bake(json.loads(Path(sys.argv[sys.argv.index("--") + 1]).read_text(encoding="utf-8")))
