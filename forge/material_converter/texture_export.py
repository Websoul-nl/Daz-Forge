"""Compact delivery encoding for color and data maps."""

from pathlib import Path
import struct
import zlib

import numpy as np
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColorSpace, QImage, QImageReader, QImageWriter


def _write_gray_png(path: Path, rgba: np.ndarray, *, with_alpha: bool) -> None:
    """Write compact grayscale PNGs, including grayscale with alpha."""
    height, width = rgba.shape[:2]
    depth = rgba.itemsize * 8
    bytes_per_pixel = rgba.itemsize * (2 if with_alpha else 1)
    sample_dtype = ">u2" if depth == 16 else np.uint8
    pack = struct.Struct(">I").pack

    def chunk(file, kind, data):
        if data or kind == b"IEND":
            file.write(pack(len(data)) + kind)
            file.write(data)
            file.write(pack(zlib.crc32(data, zlib.crc32(kind))))

    compressor = zlib.compressobj(level=6)
    with path.open("wb") as file:
        file.write(b"\x89PNG\r\n\x1a\n")
        chunk(file, b"IHDR", struct.pack(">IIBBBBB", width, height, depth, 4 if with_alpha else 0, 0, 0, 0))
        for start in range(0, height, 64):
            rows = rgba[start:start + 64]
            samples = rows[..., ::3] if with_alpha else rows[..., :1]
            raw = np.ascontiguousarray(samples, dtype=sample_dtype).view(np.uint8).reshape(-1, width, bytes_per_pixel)
            filtered = np.empty((len(raw), 1 + width * bytes_per_pixel), dtype=np.uint8)
            filtered[:, 0] = 1  # PNG Sub filter, applied bytewise.
            residual = filtered[:, 1:].reshape(raw.shape)
            residual[:, 0] = raw[:, 0]
            np.subtract(raw[:, 1:], raw[:, :-1], out=residual[:, 1:])
            chunk(file, b"IDAT", compressor.compress(filtered.tobytes()))
        chunk(file, b"IDAT", compressor.flush())
        chunk(file, b"IEND", b"")


def write_texture_png(path: Path, rgba: np.ndarray, *, color_space: QColorSpace | None = None) -> None:
    """Store top-down 8- or 16-bit pixels without discarding any meaningful channel."""
    if rgba.dtype not in (np.uint8, np.uint16) or rgba.ndim != 3 or rgba.shape[2] != 4 or not all(rgba.shape[:2]):
        raise ValueError("Expected a nonempty image with four 8- or 16-bit channels.")
    opaque = bool(np.all(rgba[..., 3] == np.iinfo(rgba.dtype).max))
    if (color_space is None and np.array_equal(rgba[..., 0], rgba[..., 1])
            and np.array_equal(rgba[..., 0], rgba[..., 2])):
        _write_gray_png(path, rgba, with_alpha=not opaque)
        return
    rgba = np.ascontiguousarray(rgba)
    if rgba.dtype == np.uint8:
        kind = QImage.Format.Format_RGBX8888 if opaque else QImage.Format.Format_RGBA8888
    else:
        kind = QImage.Format.Format_RGBX64 if opaque else QImage.Format.Format_RGBA64
    image = QImage(rgba.data, rgba.shape[1], rgba.shape[0], rgba.strides[0], kind)
    if color_space is not None:
        image.setColorSpace(color_space)
    writer = QImageWriter(str(path), b"png")
    writer.setCompression(65)  # Qt maps a 0-100 setting to the PNG compression level.
    if not writer.write(image):
        raise OSError(f"{path.name}: {writer.errorString()}")


def _write_color_jpeg_image(destination: Path, image: QImage, quality: int) -> None:
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    writer = QImageWriter(buffer, b"jpeg")
    writer.setQuality(quality)
    if not writer.write(image):
        raise OSError(f"{destination.name}: {writer.errorString()}")
    with destination.open("xb") as stream:
        stream.write(bytes(buffer.data()))


def write_texture_jpeg(path: Path, rgb: np.ndarray) -> None:
    """Store validated top-down sRGB color samples as a quality-90 JPEG."""
    rgb = np.ascontiguousarray(rgb)
    image = QImage(rgb.data, rgb.shape[1], rgb.shape[0], rgb.strides[0], QImage.Format.Format_RGB888)
    image.setColorSpace(QColorSpace(QColorSpace.NamedColorSpace.SRgb))
    _write_color_jpeg_image(path, image, 90)


def export_color_jpeg(
    source: Path,
    destination: Path,
    *,
    quality: int = 90,
    uv_coverage_alpha: bool = False,
) -> None:
    """Encode an sRGB color-only map. Never infer that binary alpha is disposable."""
    if not isinstance(quality, int) or not 1 <= quality <= 100:
        raise ValueError("JPEG quality must be between 1 and 100.")
    if destination.suffix.casefold() not in {".jpg", ".jpeg"}:
        raise ValueError("Use a .jpg or .jpeg destination.")
    reader = QImageReader(str(source))
    image = reader.read()
    if image.isNull():
        raise ValueError(f"Cannot read color map: {reader.errorString()}")
    if image.hasAlphaChannel():
        rgba = image.convertToFormat(QImage.Format.Format_RGBA64)
        stride = rgba.bytesPerLine() // 2
        pixels = np.frombuffer(rgba.constBits(), dtype=np.uint16).reshape(rgba.height(), stride)
        alpha = pixels[:, 3:rgba.width() * 4:4]
        opaque = alpha == 65535
        if not opaque.all() and not (
            uv_coverage_alpha and opaque.any() and np.all(opaque | (alpha == 0))
        ):
            raise ValueError("JPEG would discard meaningful alpha from this color map.")

    srgb = QColorSpace(QColorSpace.NamedColorSpace.SRgb)
    if image.colorSpace().isValid() and image.colorSpace() != srgb:
        image = image.convertedToColorSpace(srgb)
    image = image.convertToFormat(QImage.Format.Format_RGB888)
    image.setColorSpace(srgb)
    _write_color_jpeg_image(destination, image, quality)
