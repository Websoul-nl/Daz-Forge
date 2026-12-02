from pathlib import Path

import numpy as np
import pytest
from PySide6.QtGui import QColor, QColorSpace, QImage, QImageWriter

from forge.material_converter.texture_export import export_color_jpeg, write_texture_png


def source_image(path: Path, alpha: int = 255) -> bytes:
    image = QImage(32, 24, QImage.Format.Format_RGBA64)
    image.fill(QColor(160, 90, 60))
    image.setPixelColor(0, 0, QColor(160, 90, 60, alpha))
    assert image.save(str(path))
    return path.read_bytes()


def test_opaque_color_exports_at_full_dimensions_and_leaves_master_unchanged(tmp_path):
    source = tmp_path / "master.png"
    original = source_image(source)
    dest = tmp_path / "color.jpg"
    export_color_jpeg(source, dest)
    loaded = QImage(str(dest))
    assert (loaded.width(), loaded.height()) == (32, 24)
    assert not loaded.hasAlphaChannel()
    assert abs(loaded.pixelColor(10, 10).red() - 160) <= 3
    assert source.read_bytes() == original
    with pytest.raises(FileExistsError):
        export_color_jpeg(source, dest)


@pytest.mark.parametrize(("alpha", "allow"), [(0, False), (128, False), (128, True)])
def test_jpeg_rejects_alpha_without_explicit_binary_coverage(tmp_path, alpha, allow):
    source = tmp_path / "master.png"
    source_image(source, alpha)
    dest = tmp_path / "color.jpg"
    with pytest.raises(ValueError, match="alpha"):
        export_color_jpeg(source, dest, uv_coverage_alpha=allow)
    assert not dest.exists()


def test_jpeg_can_drop_explicit_binary_uv_coverage_alpha(tmp_path):
    source = tmp_path / "master.png"
    source_image(source, alpha=0)
    dest = tmp_path / "color.jpg"
    export_color_jpeg(source, dest, uv_coverage_alpha=True)
    assert not QImage(str(dest)).hasAlphaChannel()


@pytest.mark.parametrize(("gray", "opaque", "srgb", "color_type"), [
    (True, True, False, 0), (True, False, False, 4), (False, True, False, 2), (False, False, True, 6),
])
def test_compact_png_preserves_16_bit_rgb_and_alpha(tmp_path, gray, opaque, srgb, color_type):
    height, width = 131, 127
    rgba = np.empty((height, width, 4), dtype=np.uint16)
    rgba[..., :3] = np.arange(width, dtype=np.uint16)[None, :, None] * 171 + 7
    if not gray:
        rgba[..., 2] += 128
    rgba[..., 3] = 65535 if opaque else np.arange(height, dtype=np.uint16)[:, None] * 397
    legacy = tmp_path / "legacy.png"
    writer = QImageWriter(str(legacy), b"png")
    writer.setCompression(10)
    image = QImage(rgba.data, width, height, rgba.strides[0], QImage.Format.Format_RGBA64)
    assert writer.write(image)

    out = tmp_path / "compact.png"
    profile = QColorSpace(QColorSpace.NamedColorSpace.SRgb) if srgb else None
    write_texture_png(out, rgba, color_space=profile)
    with out.open("rb") as file:
        assert file.read(26)[24:26] == bytes((16, color_type))
    loaded = QImage(str(out))
    if srgb:
        assert loaded.colorSpace() == profile
    loaded = loaded.convertToFormat(QImage.Format.Format_RGBA64)
    values = np.frombuffer(loaded.constBits(), np.uint16).reshape(height, width, 4)
    np.testing.assert_array_equal(values, rgba)
    assert out.stat().st_size < legacy.stat().st_size / 4
