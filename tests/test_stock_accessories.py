from pathlib import Path
from types import SimpleNamespace

import numpy as np
from PySide6.QtGui import QImage

from forge.material_converter import character
from forge.material_converter.pbr_presets import SurfaceMaterial
from forge.material_converter.stock_accessories import StockAccessories


def _texture(path, rgba, fmt):
    image = QImage(4, 4, QImage.Format.Format_RGBA8888)
    image.fill(rgba)
    assert image.save(str(path), fmt)


def _tear(path, strength=1):
    return SurfaceMaterial(channels={"Cutout Opacity": {"image_file": path, "value": strength}})


def test_stock_matches_same_pixels_even_when_encoded_differently(tmp_path):
    _texture(tmp_path / "source.png", 0xffc08040, "PNG")
    _texture(tmp_path / "stock.bmp", 0xffc08040, "BMP")
    source = SimpleNamespace(uv="Base 8.1 Female", generation="G8.1")
    compare = StockAccessories(source, (), lambda name: tmp_path / Path(name))
    compare.baselines = [("Stock Tear", {"Tear": _tear("stock.bmp")})]
    assert compare.match("Tear", {"Tear": _tear("source.png")}) == "Stock Tear"
    assert compare.match("Tear", {"Tear": _tear("source.png", strength=0.5)}) is None


def test_unknown_or_edited_maps_are_kept(tmp_path):
    _texture(tmp_path / "source.png", 0xffc08040, "PNG")
    _texture(tmp_path / "stock.png", 0xffc08140, "PNG")
    source = SimpleNamespace(uv="Base 8.1 Female", generation="G8.1")
    compare = StockAccessories(source, (), lambda path: tmp_path / path)
    assert compare.match("Tear", {"Tear": _tear("source.png")}) is None
    compare.baselines = [("Stock Tear", {"Tear": _tear("stock.png")})]
    assert compare.match("Tear", {"Tear": _tear("source.png")}) is None


def test_stock_mouth_interior_is_independent_of_custom_teeth(tmp_path):
    _texture(tmp_path / "stock.png", 0xffc08040, "PNG")
    _texture(tmp_path / "teeth.png", 0xffc08140, "PNG")
    source = SimpleNamespace(uv="Base Male", generation="G8")
    compare = StockAccessories(source, (), lambda path: tmp_path / path)
    stock = SurfaceMaterial(channels={"diffuse": {"image_file": "stock.png"}})
    custom = SurfaceMaterial(channels={"diffuse": {"image_file": "teeth.png"}})
    compare.baselines = [("Stock", {"Mouth": stock, "Teeth": stock})]
    assert compare.match("MouthInterior", {"Mouth": stock, "Teeth": custom}) == "Stock"
    assert compare.match("MouthInterior", {"Mouth": custom, "Teeth": stock}) is None
    assert compare.match("Mouth", {"Mouth": stock, "Teeth": custom}) is None


def test_missing_mouth_channel_does_not_discard_valid_teeth_labels(monkeypatch):
    labels = np.array([[0, 1], [1, 2]], dtype=np.uint8)
    authored = {}
    output = []
    exporter = character._Export.__new__(character._Export)
    exporter.bundle = SimpleNamespace(parts={"Mouth": {}}, load=lambda _part: (
            np.zeros((2, 2, 2)), labels, {1: "Mouth", 2: "Teeth"},
    ))
    exporter.source = SimpleNamespace(shader=character.UBER)
    exporter.asset = lambda name: name
    exporter.review = lambda *args: output.append(args)
    exporter.put = lambda _route, _zone, key, *_a, **_kw: key
    exporter.emit = lambda *_a, **_kw: None
    exporter._project_channel = lambda _route, _zone, key, *_a, **_kw: (
        (np.zeros((2, 2, 4)), 1, labels) if key == "diffuse" else (None, 1, None)
    )
    monkeypatch.setattr(character, "build_g9_material_preset",
                        lambda surfaces, *_a, **_kw: authored.update(surfaces))
    monkeypatch.setattr(character, "bind_g9_material_hierarchy", lambda *_a, **_kw: {})
    teeth = SurfaceMaterial(channels={"diffuse": {"value": [1, 1, 1]}})
    exporter.accessory("Mouth", {"Mouth": SurfaceMaterial(), "Teeth": teeth}, None, "Mouth.duf", 0)
    assert set(authored) == {"Teeth"}
    assert not output
