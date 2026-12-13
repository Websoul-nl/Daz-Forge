"""Transfer product-owned deltas on the stock figure, never on a graft."""

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
from tempfile import TemporaryDirectory
from urllib.parse import unquote

import numpy as np

from forge.character_conversion.primary_morph import fit_primary_morph
from forge.character_conversion.shape_transfer import (
    BaseMesh,
    EdgeAnchors,
    _edges,
    _extend_motion,
    _triangles,
    measure_shape,
    write_morph_obj,
)
from forge.character_conversion.shape_fitting import _guard_with_guide
from forge.material_converter.pbr_presets import read_dson


_NAILS = {"Fingernails", "Toenails"}


@dataclass(frozen=True)
class StockMesh:
    asset: Path
    mesh: BaseMesh
    owners: frozenset[str]
    nails: dict[str, np.ndarray]


def stock_mesh(path: Path, relative: Path) -> StockMesh:
    doc = read_dson(path)
    (geometry,) = doc["geometry_library"]
    polygons = geometry["polylist"]["values"]
    faces = np.array([row[2:] + ([-1] if len(row) == 5 else []) for row in polygons])
    groups = geometry["polygon_material_groups"]["values"]
    faces_by_nail = {
        zone: faces[[groups[row[1]] == zone for row in polygons]] for zone in _NAILS
    }
    owners = {geometry["id"], "geometry"} | {
        node["id"] for node in doc["node_library"] if node.get("type") == "figure"
    }
    return StockMesh(
        relative,
        BaseMesh(geometry["vertices"]["values"], faces),
        frozenset(owner.casefold() for owner in owners),
        faces_by_nail,
    )


def _owner_matches(parent, source):
    path, marker, owner = unquote(parent or "").partition("#")
    return (
        marker
        and path.lstrip("/").casefold() == source.asset.as_posix().casefold()
        and owner.casefold() in source.owners
    )


def _delta_rows(morph, count):
    if morph.get("vertex_count", -1) not in {-1, count}:
        raise ValueError("The source delta count belongs to a different mesh.")
    delta = morph.get("deltas", {})
    values = delta.get("values", [])
    if not isinstance(values, list) or delta.get("count", len(values)) != len(values):
        raise ValueError("The source morph has an inconsistent delta count.")
    if not values:
        return None
    if not all(
        isinstance(row, list) and len(row) == 4 and type(row[0]) is int
        for row in values
    ):
        raise ValueError("Invalid sparse source vertex deltas.")
    ids = np.asarray([row[0] for row in values], dtype=np.int64)
    shifts = np.asarray([row[1:] for row in values], dtype=np.float64)
    if (
        np.any(ids < 0)
        or np.any(ids >= count)
        or len(np.unique(ids)) != len(ids)
        or not np.isfinite(shifts).all()
    ):
        raise ValueError("Source morph contains invalid or repeated vertex indices.")
    result = np.zeros((count, 3))
    result[ids] = shifts
    return result if np.any(result) else None


def product_morphs(product, source):
    """Yield every declared DSF morph, including an explicit disposition for skipped files."""
    root = (*source.asset.parent.as_posix().casefold().split("/"), "morphs")
    seen = set()
    for entry in product.declarations:
        rel = PurePosixPath(entry.path)
        parts = tuple(part.casefold() for part in rel.parts)
        if (
            rel.suffix.casefold() != ".dsf"
            or not parts
            or parts[0] != "data"
            or "morphs" not in parts
        ):
            continue
        record = {"source": entry.path}
        if parts[: len(root)] != root:
            yield (
                {
                    **record,
                    "status": "excluded",
                    "reason": "Not on the selected stock figure (graft or other attachment).",
                },
                None,
            )
            continue
        if entry.file is None:
            yield (
                {
                    **record,
                    "status": "review",
                    "reason": "Declared source morph not found in mapped libraries.",
                },
                None,
            )
            continue
        try:
            modifiers = read_dson(entry.file).get("modifier_library")
            if not isinstance(modifiers, list) or not modifiers:
                raise ValueError("No modifiers found in source DSF.")
        except (OSError, ValueError, AttributeError) as exc:
            yield {**record, "status": "review", "reason": str(exc)}, None
            continue
        for item in modifiers:
            try:
                name = item["id"]
                if not isinstance(name, str) or not name:
                    raise ValueError("Missing morph identifier.")
                row = {
                    **record,
                    "id": name,
                    "label": item.get("channel", {}).get("label") or name,
                }
                if not _owner_matches(item.get("parent"), source):
                    yield (
                        {
                            **row,
                            "status": "excluded",
                            "reason": "Modifier owner is not the selected stock figure.",
                        },
                        None,
                    )
                    continue
                if name.casefold() in seen:
                    yield (
                        {
                            **row,
                            "status": "review",
                            "reason": "Duplicate morph identifier in the product.",
                        },
                        None,
                    )
                    continue
                seen.add(name.casefold())
                morph = item.get("morph", {})
                formulas = len(item.get("formulas", ()))
                row.update(erc_formulas=formulas, has_hd=bool(morph.get("hd_url")))
                deltas = _delta_rows(morph, len(source.mesh.vertices))
                if deltas is None:
                    reason = (
                        "Controller: no base mesh deltas."
                        if formulas
                        else "HD detail only: no base mesh deltas."
                        if row["has_hd"]
                        else "No nonzero base mesh deltas."
                    )
                    yield {**row, "status": "review", "reason": reason}, None
                else:
                    yield row, deltas
            except (
                TypeError,
                ValueError,
                KeyError,
                AttributeError,
                OverflowError,
            ) as exc:
                yield {**record, "status": "review", "reason": str(exc)}, None


def _components(faces):
    neighbors = {}
    for a, b in _edges(faces):
        neighbors.setdefault(a, set()).add(b)
        neighbors.setdefault(b, set()).add(a)
    pending = set(neighbors)
    result = []
    while pending:
        seed = min(pending)
        work, found = [seed], {seed}
        while work:
            added = neighbors[work.pop()] - found
            work.extend(added)
            found.update(added)
        pending -= found
        result.append(np.array(sorted(found), dtype=np.int32))
    return result


def _closest_triangle(points, mesh, faces):
    """Choose the closest point on one of the source nail's triangles."""
    tri = mesh[faces]
    p = points[:, None] - tri[None, :, 0]
    u, v = tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]

    def dot(a, b):
        return np.einsum("...i,...i->...", a, b)

    uu, vv, uv = dot(u, u), dot(v, v), dot(u, v)
    det = uu * vv - uv * uv
    a = (dot(p, u) * vv - dot(p, v) * uv) / det.clip(1e-18)
    b = (dot(p, v) * uu - dot(p, u) * uv) / det.clip(1e-18)
    w = np.stack((1 - a - b, a, b), axis=-1)
    d = np.where(
        (w >= 0).all(axis=2) & (det > 1e-18),
        dot(
            p - a[..., None] * u - b[..., None] * v,
            p - a[..., None] * u - b[..., None] * v,
        ),
        np.inf,
    )
    for i, j in ((0, 1), (1, 2), (2, 0)):
        e, q = tri[:, j] - tri[:, i], points[:, None] - tri[None, :, i]
        t = np.clip(dot(q, e) / dot(e, e).clip(1e-18), 0, 1)
        residual = q - t[..., None] * e
        ds = dot(residual, residual)
        better = ds < d
        d[better] = ds[better]
        w[better] = 0
        w[..., i][better], w[..., j][better] = 1 - t[better], t[better]
    selected = np.argmin(d, axis=1)
    return faces[selected], w[np.arange(len(points)), selected]


def _nail_lookup(source, target, aligned, zone):
    sf, tf = source.nails[zone], target.nails[zone]
    if not len(sf) or not len(tf):
        raise ValueError(f"No stock {zone} surface.")
    src, dst = _components(sf), _components(tf)
    if len(src) != len(dst):
        raise ValueError(f"Unmatched stock {zone} components.")
    v = source.mesh.vertices
    a = np.array([v[ids].mean(axis=0) for ids in src])
    b = np.array([aligned[ids].mean(axis=0) for ids in dst])
    distance = np.linalg.norm(a[None] - b[:, None], axis=2)
    distance[np.sign(a[:, 0])[None] != np.sign(b[:, 0])[:, None]] = np.inf
    pairs = distance.argmin(axis=1)
    if (
        len(np.unique(pairs)) != len(src)
        or not np.isfinite(distance[np.arange(len(dst)), pairs]).all()
    ):
        raise ValueError(f"Ambiguous {zone} correspondence between stock figures.")
    ids, donor, weights = [], [], []
    for vertices, index in zip(dst, pairs, strict=True):
        triangles = _triangles(sf[np.isin(sf, np.r_[src[index], -1]).all(axis=1)])
        mapped, mix = _closest_triangle(aligned[vertices], v, triangles)
        ids.append(vertices)
        donor.append(mapped)
        weights.append(mix)
    return np.concatenate(ids), np.concatenate(donor), np.concatenate(weights)


def _local_rotation(aligned, base, edges):
    # Carry the displacement into G9's rest pose rather than applying a
    # fitted-arm or fitted-finger direction directly to a differently angled limb.
    i, j = np.concatenate((edges, edges[:, ::-1])).T
    aligned_edges, base_edges = (xyz[j] - xyz[i] for xyz in (aligned, base))
    la, lb = (np.linalg.norm(vec, axis=1) for vec in (aligned_edges, base_edges))
    cov = np.zeros((len(base), 3, 3))
    take = (la > 1e-8) & (lb > 1e-8)
    a = aligned_edges[take] / la[take, None]
    b = base_edges[take] / lb[take, None]
    np.add.at(cov, i[take], a[..., None] * b[:, None, :])
    u, s, vh = np.linalg.svd(cov)
    u[:, :, -1] *= np.linalg.det(u @ vh)[:, None]
    result = u @ vh
    result[s[:, 1] < 1e-8] = np.eye(3)
    return result


class MorphBank:
    def __init__(
        self,
        source,
        target,
        aligned,
        donors,
        weights,
        valid,
        *,
        eyes: EdgeAnchors | None = None,
    ):
        self.source, self.target = source, target
        self.aligned = BaseMesh(aligned, target.mesh.faces).vertices
        count = len(self.aligned)
        self.donor, self.mix, self.valid = (
            np.array(donors, copy=True),
            np.array(weights, copy=True),
            np.array(valid, copy=True),
        )
        if (
            count != len(target.mesh.vertices)
            or self.donor.shape != (count, 3)
            or self.mix.shape != (count, 3)
            or self.valid.shape != (count,)
            or self.valid.dtype != np.bool_
            or self.donor.dtype.kind not in "iu"
            or not self.valid.any()
            or not np.isfinite(self.mix[self.valid]).all()
            or np.any(self.mix[self.valid] < 0)
            or not np.allclose(self.mix[self.valid].sum(axis=1), 1, atol=1e-7, rtol=0)
        ):
            raise ValueError("Invalid stock morph calibration.")
        triangles = {tuple(t) for t in np.sort(_triangles(source.mesh.faces), axis=1)}
        if any(
            tuple(t) not in triangles for t in np.sort(self.donor[self.valid], axis=1)
        ):
            raise ValueError(
                "Morph lookup references a triangle outside the stock source figure."
            )
        self.nail_source = {}
        self.nail_target = {}
        self.nail_review = {}
        for zone in sorted(_NAILS):
            self.nail_source[zone] = np.unique(
                source.nails[zone][source.nails[zone] >= 0]
            )
            try:
                idx, donor, weights = _nail_lookup(source, target, self.aligned, zone)
            except ValueError as exc:
                self.nail_review[zone] = str(exc)
            else:
                self.nail_target[zone] = idx
                self.donor[idx], self.mix[idx], self.valid[idx] = donor, weights, True
        self.eyes = eyes
        if eyes is not None:
            source_edges = {tuple(e) for e in _edges(source.mesh.faces)}
            if (
                np.any(eyes.vertices < 0)
                or np.any(eyes.vertices >= count)
                or eyes.donors.shape != (len(eyes.vertices), 2)
                or eyes.weights.shape != eyes.donors.shape
                or not np.isfinite(eyes.weights).all()
                or np.any(eyes.weights < 0)
                or not np.allclose(eyes.weights.sum(axis=1), 1, atol=1e-7, rtol=0)
                or any(
                    tuple(e) not in source_edges for e in np.sort(eyes.donors, axis=1)
                )
            ):
                raise ValueError("Invalid stock eyelid calibration.")
        self.edges = _edges(target.mesh.faces)
        self.rotation = _local_rotation(self.aligned, target.mesh.vertices, self.edges)

    def _motion(self, delta):
        moved = np.flatnonzero(np.any(delta != 0, axis=1))
        nail_zones = [
            zone
            for zone, ids in self.nail_source.items()
            if np.intersect1d(ids, moved).size
        ]
        if any(zone in self.nail_review for zone in nail_zones):
            raise ValueError(
                "; ".join(
                    self.nail_review[zone]
                    for zone in nail_zones
                    if zone in self.nail_review
                )
            )
        motion = np.zeros_like(self.aligned)
        valid = self.valid.copy()
        motion[valid] = np.einsum(
            "nk,nki->ni", self.mix[valid], delta[self.donor[valid]]
        )
        if self.eyes is not None:
            eye = self.eyes
            motion[eye.vertices] = np.einsum(
                "nk,nki->ni", eye.weights, delta[eye.donors]
            )
            valid[eye.vertices] = True
        _extend_motion(motion, valid, self.aligned, self.edges)
        if (
            nail_zones
            and np.isin(
                moved, np.concatenate([self.nail_source[zone] for zone in nail_zones])
            ).all()
        ):
            mask = np.ones(len(motion), bool)
            mask[np.concatenate([self.nail_target[zone] for zone in nail_zones])] = (
                False
            )
            motion[mask] = 0
        if not np.max(np.abs(motion)) > 1e-7:
            raise ValueError(
                "No significant target motion was recovered from the source deltas."
            )
        return motion, nail_zones

    def project(self, delta):
        motion, nail_zones = self._motion(delta)
        transported = np.einsum("ni,nij->nj", motion, self.rotation)
        mesh = BaseMesh(self.target.mesh.vertices + transported, self.target.mesh.faces)
        return measure_shape(self.target.mesh, mesh), nail_zones

    def project_primary(self, delta, kind):
        motion, nail_zones = self._motion(delta)
        transfer, report = fit_primary_morph(self.target.mesh, motion, kind)
        return transfer, nail_zones, report


def _primary_role(product_name, row):
    def normalized(name):
        return re.sub(r"[^a-z0-9]", "", name.casefold())

    stem = normalized(product_name)
    if not stem or row.get("status") == "excluded":
        return None
    for prefix, region in (("fhm", "Head"), ("fbm", "Body")):
        if (row.get("id", "").casefold().startswith(prefix)
                and normalized(row["label"]) == stem + region.casefold()):
            return region
    return None


def write_morph_bank(product, calibration, output, *, primary_only=False):
    """Write independent neutral-G9 OBJ previews and an outcome for each declaration."""
    output = output.resolve()
    if any(output.is_relative_to(root) for root in product.roots):
        raise ValueError(
            "Choose a new morph output folder outside the installed DAZ libraries."
        )
    if output.exists():
        raise FileExistsError(output)
    with TemporaryDirectory(prefix=".forge-morphs-", dir=output.parent) as temp:
        stage = Path(temp) / "preview"
        stage.mkdir()
        rows = []
        for row, delta in product_morphs(product, calibration.source):
            if primary_only:
                region = _primary_role(product.metadata.product_name, row)
                if region is None:
                    continue
                row["region"] = region
            rows.append(row)
            if delta is None:
                continue
            try:
                transfer, nail_zones = calibration.project(delta)
                row.update(
                    nails=nail_zones,
                    suspect_edges=transfer.suspect_edges,
                    suspect_triangles=transfer.suspect_triangles,
                )
                stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", row["id"]).strip("._-")[:70]
                token = sha256(f"{row['source']}#{row['id']}".encode()).hexdigest()[:10]
                prefix = row["id"][:3].casefold()
                if (
                    transfer.needs_review
                    and prefix in {"fbm", "fhm"}
                    and np.count_nonzero(np.any(delta != 0, axis=1)) >= 1000
                ):
                    kind = "body" if prefix == "fbm" else "head"
                    transfer, nail_zones, notes = calibration.project_primary(
                        delta, kind
                    )
                    row.update(nails=nail_zones, primary_fit=notes)
                elif transfer.needs_review:
                    hits = transfer.suspect_edges + transfer.suspect_triangles
                    if hits > 64:
                        raise ValueError(
                            "Target distortion exceeds the preview limits."
                        )
                    limited, notes = _guard_with_guide(
                        transfer.mesh,
                        calibration.target.mesh,
                        contacts=None,
                        retention_floor=0.95,
                    )
                    row["local_limit"] = notes
                    if limited is None:
                        raise ValueError(
                            "Target distortion exceeds the preview limits."
                        )
                    transfer = measure_shape(calibration.target.mesh, limited)
                    if transfer.needs_review:
                        raise ValueError(
                            "Target distortion exceeds the preview limits."
                        )
                output_path = write_morph_obj(
                    stage / f"Morph - {stem or 'Dial'} - {token}.obj", transfer
                )
                row.update(
                    status="preview",
                    file=output_path.name,
                    preview_suspect_edges=transfer.suspect_edges,
                    preview_suspect_triangles=transfer.suspect_triangles,
                )
            except ValueError as exc:
                row.update(status="review", reason=str(exc))
        report = {
            "schema": "daz-forge-morph-bank-review/1",
            "morphs": rows,
            "not_transferred": [
                "ERC and rig links",
                "HD subd detail",
                "graft and attachment morphs",
            ],
        }
        (stage / "Morph Review.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8"
        )
        stage.rename(output)
    return output / "Morph Review.json"
