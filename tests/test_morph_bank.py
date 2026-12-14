import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from forge.analyzer.installed import Declaration
from forge.character_conversion.morph_bank import (
    MorphBank,
    StockMesh,
    product_morphs,
    write_morph_bank,
)
from forge.character_conversion.shape_transfer import BaseMesh


ASSET = Path("data/Daz 3D/Genesis 8/Female 8_1/Genesis8_1Female.dsf")
ROOT = ASSET.parent / "Morphs/Test/Product"
FOLLOWER = Path("data/Test/Wings/Morphs/Product/Wing.dsf")


def fixture(tmp_path):
    p = np.array(
        [[1, 0, 0], [2, 0, 0], [2, 1, 0], [1, 1, 0], [3, 0, 0], [3, 1, 0]], dtype=float
    )
    f = [[0, 1, 2, 3], [1, 4, 5, 2]]
    mesh = BaseMesh(p, f)
    nails = {"Fingernails": mesh.faces[:1], "Toenails": mesh.faces[:0]}
    stock = StockMesh(ASSET, mesh, frozenset({"geometry"}), nails)
    owned = ROOT / "NailShape.dsf"
    controller = ROOT / "All Shapes.dsf"
    spoofed = ROOT / "Not a stock dial.dsf"
    entries = []
    for rel, item in (
        (
            owned,
            {
                "id": "NailShape",
                "parent": "/" + ASSET.as_posix() + "#geometry",
                "morph": {
                    "vertex_count": -1,
                    "deltas": {"count": 1, "values": [[0, 0, 0, 0.08]]},
                    "hd_url": "/local-detail.dhd",
                },
                "formulas": [{}],
            },
        ),
        (
            controller,
            {
                "id": "All Shapes",
                "parent": "/" + ASSET.as_posix() + "#geometry",
                "formulas": [{}],
            },
        ),
        (
            spoofed,
            {
                "id": "Wings",
                "parent": "/data/Test/Wings/Wing.dsf#geometry",
                "morph": {"deltas": {"values": [[0, 0, 0, 0.2]]}},
            },
        ),
        (FOLLOWER, None),
    ):
        dest = tmp_path / rel.name
        if item is not None:
            dest.write_text(json.dumps({"modifier_library": [item]}))
        entries.append(Declaration(rel.as_posix(), dest if item else None, tmp_path))
    product = SimpleNamespace(roots=(tmp_path / "library",), declarations=entries)
    donors = np.tile([1, 4, 5], (6, 1))  # Deliberately wrong for the target nails.
    weights = np.tile([0, 1, 0], (6, 1))
    bank = MorphBank(stock, stock, p, donors, weights, np.ones(6, bool))
    return product, bank


def test_owned_nail_morph_uses_stock_nail_geometry_not_unrelated_nearest_surface(
    tmp_path,
):
    product, bank = fixture(tmp_path)
    (row, delta), *skipped = product_morphs(product, bank.source)
    assert row["has_hd"] and row["erc_formulas"] == 1
    result, zones = bank.project(delta)
    assert zones == ["Fingernails"]
    expected = bank.target.mesh.vertices.copy()
    expected[0, 2] += 0.08
    np.testing.assert_allclose(result.mesh.vertices, expected, atol=1e-8)
    assert not result.needs_review
    assert [item["status"] for item, _ in skipped] == ["review", "excluded", "excluded"]


def test_bank_outputs_one_neutral_topology_preview_and_report_for_every_declared_morph(
    tmp_path,
):
    product, bank = fixture(tmp_path)
    report = write_morph_bank(product, bank, tmp_path / "previews")
    rows = json.loads(report.read_text())["morphs"]
    assert [r["status"] for r in rows] == ["preview", "review", "excluded", "excluded"]
    assert len(list(report.parent.glob("*.obj"))) == 1
    assert (report.parent / rows[0]["file"]).read_text().splitlines()[-2:] == [
        "f 1 2 3 4",
        "f 2 5 6 3",
    ]
