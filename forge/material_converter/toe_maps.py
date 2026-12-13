"""Targeted toe-skin remapping and UV coverage repair for stock G9."""

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import numpy as np

from forge.character_conversion.bake_anatomy import _texels, _triangles
from forge.character_conversion.daz_environment import launch_external
from forge.character_conversion.prepare import ATLAS_PROFILES, find_blender, scene_assets
from forge.library_setup import G9_GEOMETRY, G9_UV

from .atlas import read_pixels, sample, texel_centers
from .pbr_presets import read_dson


TOE_SURFACES = frozenset({"Legs", "Toenails"})


@lru_cache(maxsize=8)
def stock_toe_footprint(library, zone, size):
    """Rasterize the exact target UVs; the other parts of the tile are protected."""
    return _stock_footprint(library, zone, size, "toes")


@lru_cache(maxsize=6)
def stock_skin_footprint(library, zone, size):
    if zone not in {"Head", "Legs"}:
        raise ValueError(f"Unsupported gap-repair surface: {zone}")
    return _stock_footprint(library, zone, size, "eye area" if zone == "Head" else "upper foot")


def _stock_footprint(library, zone, size, region):
    geometry, = read_dson(library / G9_GEOMETRY)["geometry_library"]
    uv, = read_dson(library / G9_UV)["uv_set_library"]
    points = np.asarray(geometry["vertices"]["values"])
    if points.shape != (25182, 3) or uv["vertex_count"] != len(points):
        raise ValueError("The installed G9 toe repair requires matching stock mesh and UVs.")
    owned = np.zeros((size, size), dtype=bool)
    targets = np.zeros((size, size), dtype=np.uint8)
    materials = {zone: 1}
    if zone == "Toenails":
        materials["Fingernails"] = 2
    for vertices, corners, label in _triangles(geometry, uv, materials):
        area = _texels(corners, size)
        if area is None:
            continue
        y, x, bary = area
        owned[y, x] = True
        if label != 1:
            continue
        native = points[list(vertices)]
        if region == "toes" and zone == "Legs" and (native[:, 1].min() >= 9 or native[:, 2].max() <= 5):
            continue
        p = bary @ native
        if region == "toes":
            keep = (p[:, 1] < 9) & (p[:, 2] > 5)
        elif region == "upper foot":
            keep = (p[:, 1] < 12) & ((p[:, 1] >= 9) | (p[:, 2] <= 5))
        else:
            keep = (p[:, 1] > 151) & (p[:, 1] < 166) & (abs(p[:, 0]) < 8) & (p[:, 2] > 3)
        targets[y[keep], x[keep]] = np.where(p[keep, 0] > 0, 1, 2)
    pad = max(4, size // 256)
    boxes = []
    for side in (1, 2):
        rows, cols = np.nonzero(targets == side)
        if len(rows):
            bounds = tuple(slice(max(0, v.min()-pad), min(size, v.max()+pad+1)) for v in (rows, cols))
            boxes.append((bounds, targets[bounds] == side, owned[bounds].copy()))
    if len(boxes) != 2:
        raise ValueError(f"The installed G9 UVs do not identify both sides of the {region}.")
    return tuple(boxes)


def _extend(pixels, ids, seeds, allowed, steps):
    neighbors = [
        ((slice(1, None), slice(None)), (slice(None, -1), slice(None))),
        ((slice(None, -1), slice(None)), (slice(1, None), slice(None))),
        ((slice(None), slice(1, None)), (slice(None), slice(None, -1))),
        ((slice(None), slice(None, -1)), (slice(None), slice(1, None))),
    ]
    seeds = seeds.copy()
    for _ in range(steps):
        previous = seeds.copy()
        for dst, src in neighbors:
            take = allowed[dst] & ~seeds[dst] & previous[src]
            pixels[dst][take] = pixels[src][take]
            ids[dst][take] = ids[src][take]
            seeds[dst][take] = True
        if np.array_equal(seeds, previous):
            break
    return seeds


def repair_toe_coverage(pixels, ids, footprint):
    """Fill unlabeled holes and empty edge padding, keeping all authored samples."""
    ids = ids.copy()
    pad = max(4, len(ids) // 256)
    holes = padding = remaining = 0
    for bounds, toe, owned in footprint:
        local = ids[bounds]
        missing = toe & (local == 0)
        seeds = _extend(pixels[bounds], local, toe & ~missing, missing, pad * 2)
        holes += np.count_nonzero(missing & seeds)
        remaining += np.count_nonzero(toe & ~seeds)
        fringe = ~owned & (local == 0)
        padded = _extend(pixels[bounds], local, seeds, fringe, pad)
        padding += np.count_nonzero(padded & fringe)
    return ids, {"filled": int(holes), "padding": int(padding), "remaining": int(remaining)}


def repair_skin_gaps(pixels, ids, footprint):
    """Extend valid neighboring samples into unmapped skin, never repaint mapped texels."""
    filled = remaining = 0
    result = ids
    for bounds, target, owned in footprint:
        missing = target & (result[bounds] == 0)
        if not missing.any():
            continue
        if result is ids:
            result = ids.copy()
        local = result[bounds]
        recovered = _extend(pixels[bounds], local, (local > 0) & owned, missing, max(192, len(ids)//8))
        filled += np.count_nonzero(missing & recovered)
        remaining += np.count_nonzero(missing & ~recovered)
    return result, {"filled": int(filled), "remaining": int(remaining)}


@dataclass(frozen=True)
class ToeProjection:
    size: int
    y: np.ndarray
    x: np.ndarray
    uv: np.ndarray
    strength: np.ndarray

    def apply(self, pixels, ids, donor_slot, path, scale):
        size = len(ids)
        if size == self.size:
            y, x = self.y, self.x
            coords, weight = self.uv, self.strength
        else:
            # Use an indexed lookup when testing or exporting a different resolution.
            rows = np.zeros((self.size, self.size), np.int32)
            rows[self.y, self.x] = np.arange(1, len(self.y)+1)
            at = (texel_centers(self.size, size) + .5).astype(np.intp)
            lookup = rows[at[:, None], at]
            y, x = np.nonzero(lookup)
            match = lookup[y, x] - 1
            coords, weight = self.uv[match], self.strength[match]
        if not len(y):
            return ids
        values = sample(read_pixels(path, True), coords.astype(np.float32) / 65535)
        values[:, :3] *= scale
        amount = weight.astype(np.float32)[:, None] / 255
        missing = ids[y, x] == 0
        # A hole takes the full donor color, not a weighted mixture with black.
        amount[missing] = 1
        pixels[y, x] = pixels[y, x] * (1 - amount) + values * amount
        if missing.any():
            ids = ids.copy()
            ids[y[missing], x[missing]] = donor_slot
        return ids


@lru_cache(maxsize=4)
def toe_projection(libraries, generation, uv, size):
    """Build a process-cached lookup without modifying any prepared atlas."""
    profile, = (item for item in ATLAS_PROFILES.values() if (item.generation, item.source_uv) == (generation, uv))
    assets = scene_assets(libraries, profile.key)
    worker = Path(__file__).resolve().parents[1] / "character_conversion/bake_toe_projection.py"
    with TemporaryDirectory(prefix="ForgeToe-") as directory:
        folder = Path(directory)
        req, dst = folder / "request.json", folder / "projection.npz"
        req.write_text(json.dumps({
            "assets": {name: str(value) if isinstance(value, Path) else value for name, value in vars(assets).items()},
            "size": size, "male": profile.gender == "Male", "output": str(dst),
        }), encoding="utf-8")
        command = [str(find_blender()), "--background", "--factory-startup", "--disable-autoexec",
                   "--python-exit-code", "1", "--python", str(worker), "--", str(req)]
        log = folder / "projection.log"
        with log.open("wb") as stream, launch_external(command, stream) as native:
            try:
                native.wait(timeout=150)
            except subprocess.TimeoutExpired as exc:
                native.kill()
                native.wait()
                raise ValueError("Blender timed out preparing the toe-skin lookup.") from exc
        if native.returncode or not dst.is_file():
            lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
            errors = [line for line in lines if line.startswith(("ValueError:", "OSError:"))]
            raise ValueError(errors[-1] if errors else "Blender could not prepare the toe-skin lookup.")
        with np.load(dst, allow_pickle=False) as data:
            y, x, uv_map, strength = (data[key] for key in ("y", "x", "uv", "strength"))
            if (int(data["size"]) != size or y.ndim != 1 or y.shape != x.shape or strength.shape != y.shape
                    or uv_map.shape != (len(y), 2) or uv_map.dtype != np.uint16 or strength.dtype != np.uint8
                    or y.dtype != np.int32 or x.dtype != np.int32
                    or np.any((y < 0) | (y >= size) | (x < 0) | (x >= size))):
                raise ValueError("Invalid toe-skin lookup.")
        return ToeProjection(size, y, x, uv_map, strength)
