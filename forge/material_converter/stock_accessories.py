"""Compare accessory maps against installed Starter Essentials presets."""

from copy import deepcopy
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path
import re
from urllib.parse import unquote

from PySide6.QtGui import QImage, QImageReader

from .pbr_presets import extract_surfaces, read_dson


_MAP_ANCHORS = {
    "Eyes": {"Irises": "diffuse", "Pupils": "diffuse", "Sclera": "diffuse"},
    "Mouth": {"Mouth": "diffuse", "Teeth": "diffuse"},
    "MouthInterior": {"Mouth": "diffuse"},
    "MouthCavity": {"Mouth Cavity": "diffuse"},
    "Tear": {"Tear": "Cutout Opacity"},
}


class StockAccessories:
    """Keep unknown or changed maps; never identify stock by a texture basename."""

    def __init__(self, source, libraries, resolve_texture):
        sex = source.uv.rsplit(" ", 1)[-1]
        folder = Path(f"People/Genesis 8 {sex}/Materials/Base Materials/Iray")
        if source.generation == "G8.1":
            names = [f"Genesis 8.1 {sex} Base MAT All Maps {letter}.duf" for letter in "ABCD"]
            names.append(f"Genesis 8.1 {sex} Tear Base MAT.duf")
        else:
            names = ["Base MAT All Maps.duf"]
        self.baselines = []
        self.resolve_texture = resolve_texture
        self.byte_digest = lru_cache(maxsize=256)(self._byte_digest)
        self.pixels = lru_cache(maxsize=256)(self._pixels)
        for root in libraries:
            for name in names:
                path = root / folder / name
                if path.is_file():
                    self._load(path, sex, name.endswith("Tear Base MAT.duf"))

    def _load(self, path, sex, is_tear):
        try:
            doc = read_dson(path)
            nodes = doc.get("scene", {}).get("nodes", ())
            owners = [unquote(node["id"]) for node in nodes if node.get("geometries")]
            if is_tear:
                owner = next((name for name in owners if "tear" in name.casefold()), None)
            else:
                owner = next((name for name in owners
                              if re.fullmatch(rf"Genesis8(?:_1)?{sex}(?:-\d+)?", name, re.I)), None)
            self.baselines.append((path.name, extract_surfaces(doc, owner=owner)))
        except (OSError, KeyError, TypeError, ValueError):
            return

    @staticmethod
    def _byte_digest(path):
        with path.open("rb") as stream:
            return file_digest(stream, "sha256").digest()

    @staticmethod
    def _pixels(path):
        image = QImageReader(str(path)).read()
        if image.isNull():
            return None
        image = image.convertToFormat(QImage.Format.Format_RGBA8888)
        return image.width(), image.height(), sha256(image.constBits()).digest()

    def _same_file(self, left, right):
        a, b = self.resolve_texture(left), self.resolve_texture(right)
        if a == b or self.byte_digest(a) == self.byte_digest(b):
            return True
        decoded = self.pixels(a)
        return decoded is not None and decoded == self.pixels(b)

    @staticmethod
    def _binding(material, prop):
        row = material.channels.get(prop, {})
        if path := row.get("image_file"):
            return {"map": [{"url": path}], "map_gamma": row.get("default_image_gamma", 0)}
        if link := row.get("image"):
            return material.images[unquote(link.removeprefix("#"))]
        return None

    def _matches(self, left, right):
        for channel, prop in left.channels.items():
            source = self._binding(left, channel)
            if source is None:
                continue
            target = self._binding(right, channel)
            stock = right.channels.get(channel, {})
            if (target is None or prop.get("value", 1) != stock.get("value", 1)
                    or prop.get("image_modification", {}) != stock.get("image_modification", {})):
                return False
            source, target = deepcopy(source), deepcopy(target)
            for row in (source, target):
                row.pop("id", None)
                row.pop("name", None)
            layers, base_layers = source.pop("map"), target.pop("map")
            if source != target or len(layers) != len(base_layers):
                return False
            for a, b in zip(layers, base_layers, strict=True):
                a_file, b_file = a.pop("url", None), b.pop("url", None)
                if a != b or not a_file or not b_file or not self._same_file(a_file, b_file):
                    return False
        return True

    def match(self, part, materials):
        anchors = _MAP_ANCHORS.get(part)
        if not anchors:
            return None
        try:
            if not all(name in materials and self._binding(materials[name], channel)
                       for name, channel in anchors.items()):
                return None
            for label, baseline in self.baselines:
                if all(name in baseline and self._matches(materials[name], baseline[name]) for name in anchors):
                    return label
        except (OSError, KeyError, TypeError, ValueError):
            return None
        return None
