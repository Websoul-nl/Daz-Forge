import os
import subprocess
import sys
from zipfile import ZipFile

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from forge.material_converter.package import build_material_package
from forge.material_converter.preset_icons import write_preset_icons


@pytest.fixture(scope="module")
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    return QApplication.instance() or QApplication([])


def _source_image(path, width, height, color):
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(color)
    image.setPixel(width // 2, height // 2, 0xffbb9977)
    assert image.save(str(path), "PNG")
    return image


def test_icons_follow_duf_name_and_ship_in_package(qt_app, tmp_path):
    root = tmp_path / "Content"
    product = "People/Genesis 9/Materials/Example"
    preset = root / product / "Native Detail.duf"
    preset.parent.mkdir(parents=True)
    preset.write_text('{"asset_info": {"type": "preset_material"}, "scene": {}}', encoding="utf-8")
    artwork = tmp_path / "art.png"
    photo = QImage(256, 256, QImage.Format.Format_RGB32)
    photo.fill(0xff9a6145)
    assert photo.save(str(artwork))

    icon, tip = write_preset_icons(
        preset, "G9 Native", "Normals", accent="#80c7c7", artwork=artwork,
    )
    assert (icon.name, tip.name) == ("Native Detail.png", "Native Detail.tip.png")
    for path, size in ((icon, 91), (tip, 256)):
        image = QImage(str(path))
        assert image.size().width() == image.size().height() == size
        assert image.pixelColor(size//2, size//3) == photo.pixelColor(0, 0)
        assert sum(
            image.pixelColor(x, y).value() > 150
            for y in range(int(size*.84), int(size*.96)) for x in range(size)
        ) > size
    original = icon.read_bytes()
    with pytest.raises(FileExistsError):
        write_preset_icons(preset, "Different", "Normals", accent="#ffffff")
    assert icon.read_bytes() == original

    archive_path = tmp_path / "example.zip"
    build_material_package(root, product, archive_path, product_name="Example")
    with ZipFile(archive_path) as archive:
        for path in (icon, tip):
            assert archive.read(f"Content/{product}/{path.name}") == path.read_bytes()


@pytest.mark.parametrize("extension", [".png", ".duf.png"])
def test_copies_original_pair_to_converted_name_without_rendering(tmp_path, extension):
    source = tmp_path / "Original.duf"
    target = tmp_path / "Converted.duf"
    source.touch()
    target.touch()
    original_icon = tmp_path / f"Original{extension}"
    original_tip = source.with_suffix(".tip.png")
    _source_image(original_icon, 91, 91, 0xff476282)
    _source_image(original_tip, 256, 256, 0xff19384a)
    icon, tip = write_preset_icons(target, "", "", accent="", source_preset=source)
    assert icon.read_bytes() == original_icon.read_bytes()
    assert tip.read_bytes() == original_tip.read_bytes()


def test_missing_tip_uses_the_91_pixel_source_art(tmp_path):
    source = tmp_path / "Original.duf"
    target = tmp_path / "Converted.duf"
    source.touch()
    target.touch()
    original = source.with_suffix(".png")
    _source_image(original, 91, 91, 0xff476282)
    icon, tip = write_preset_icons(target, "Converted", "Option", accent="#80c7c7", source_preset=source,
                                   artwork=tmp_path / "Do not use this artwork.png")
    assert icon.read_bytes() == original.read_bytes()
    expected = QImage(str(original)).scaled(256, 256, Qt.AspectRatioMode.KeepAspectRatio,
                                            Qt.TransformationMode.SmoothTransformation)
    assert QImage(str(tip)) == expected


def test_missing_icon_uses_tip_without_stretching_it(tmp_path):
    source = tmp_path / "Original.duf"
    target = tmp_path / "Converted.duf"
    source.touch()
    target.touch()
    original = tmp_path / "Original.duf.tip.png"
    _source_image(original, 256, 128, 0xff476282)
    icon, tip = write_preset_icons(target, "Converted", "Option", accent="#80c7c7", source_preset=source)
    assert tip.read_bytes() == original.read_bytes()
    installed = QImage(str(icon))
    assert (installed.width(), installed.height()) == (91, 91)
    assert installed.pixelColor(45, 0).alpha() == 0
    assert installed.pixelColor(10, 45).name() == "#476282"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows offscreen uses system font fallback")
def test_generated_icon_has_labels_in_a_fresh_offscreen_process(tmp_path):
    code = """
import sys
from pathlib import Path
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from forge.material_converter.preset_icons import write_preset_icons

app = QApplication([])
preset = Path(sys.argv[1]) / "MouthCavity - Default.duf"
preset.touch()
_, tip = write_preset_icons(preset, "Mouth Cavity - Default", "Mouth Cavity", symbol="CAVITY",
                            description="Material preset", conversion="G8 TO G9", accent="#a9d8d1")
image = QImage(str(tip))
for x0, x1, y0, y1 in [(37, 238, 55, 115), (37, 238, 135, 157),
                       (12, 154, 194, 212), (169, 243, 194, 212), (12, 243, 217, 246)]:
    assert sum(image.pixelColor(x, y).value() > 120
               for x in range(x0, x1) for y in range(y0, y1)) > 20, (x0, y0)
"""
    run = subprocess.run([sys.executable, "-c", code, str(tmp_path)],
                         env={**os.environ, "QT_QPA_PLATFORM": "offscreen"}, check=False, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
