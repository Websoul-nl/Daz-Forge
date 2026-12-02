"""Preserve original DAZ preset art and render missing sidecars."""

from pathlib import Path
import shutil

from PySide6.QtCore import QRectF, Qt, QStandardPaths
from PySide6.QtGui import QColor, QFont, QFontDatabase, QFontMetricsF, QGuiApplication, QImage, QPainter


def _font_family() -> str | None:
    if not isinstance(QGuiApplication.instance(), QGuiApplication):
        return None
    families = QFontDatabase.families()
    if not families:
        # The Windows offscreen backend does not discover the installed fonts.
        for folder in QStandardPaths.standardLocations(QStandardPaths.StandardLocation.FontsLocation):
            font_file = Path(folder) / "segoeuib.ttf"
            if font_file.is_file():
                font_id = QFontDatabase.addApplicationFont(str(font_file))
                if font_id >= 0:
                    families = QFontDatabase.applicationFontFamilies(font_id)
                if families:
                    break
    if families:
        return "Segoe UI" if "Segoe UI" in families else families[0]
    return None


def _caption(painter: QPainter, rect: QRectF, text: str, size: int, color: QColor, family: str) -> None:
    font = QFont(family)
    font.setBold(True)
    minimum = min(14, size)
    while size >= minimum:
        font.setPixelSize(size)
        metrics = QFontMetricsF(font)
        if metrics.horizontalAdvance(text) <= rect.width():
            break
        size -= 1
    painter.setFont(font)
    painter.setPen(color)
    painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                     metrics.elidedText(text, Qt.TextElideMode.ElideRight, rect.width()))


def original_preset_icons(source_preset: Path | None) -> tuple[Path | None, Path | None]:
    if source_preset is None:
        return None, None
    if source_preset.suffix.casefold() != ".duf" or not source_preset.is_file():
        raise ValueError(f"Expected an original DUF preset: {source_preset}")
    icon = next((p for p in (source_preset.with_suffix(".png"), Path(f"{source_preset}.png"))
                 if p.is_file()), None)
    tip = next((p for p in (source_preset.with_suffix(".tip.png"), Path(f"{source_preset}.tip.png"))
                if p.is_file()), None)
    return icon, tip


def _resize_artwork(image: QImage, size: int) -> QImage:
    scaled = image.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    if (scaled.width(), scaled.height()) == (size, size):
        return scaled
    square = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    square.fill(Qt.GlobalColor.transparent)
    with QPainter(square) as painter:
        painter.drawImage((size - scaled.width()) // 2, (size - scaled.height()) // 2, scaled)
    return square


def write_preset_icons(
    preset: Path,
    title: str,
    category: str,
    *,
    accent: str,
    artwork: Path | None = None,
    symbol: str = "",
    source_preset: Path | None = None,
    description: str = "",
    conversion: str = "",
) -> tuple[Path, Path]:
    """Preserve source artwork, resizing a counterpart before generating new art."""
    if preset.suffix.casefold() != ".duf" or not preset.is_file():
        raise ValueError(f"Expected an existing DUF preset: {preset}")
    paths = preset.with_suffix(".png"), preset.with_suffix(".tip.png")
    if any(path.exists() for path in paths):
        raise FileExistsError(f"Preset artwork already exists for {preset}")
    originals = original_preset_icons(source_preset)
    sources = tuple(QImage(str(path)) if path else QImage() for path in originals)
    source_art = next((image for image in sources if not image.isNull()), None)
    family = None if source_art is not None else _font_family()
    photo = QImage()
    if source_art is None and artwork is not None:
        photo = QImage(str(artwork))
        if photo.isNull():
            raise ValueError(f"Cannot read preset artwork: {artwork}")

    color = QColor(accent)
    for path, original, source, size in zip(paths, originals, sources, (91, 256), strict=True):
        if original is not None and not source.isNull():
            shutil.copyfile(original, path)
            continue
        if source_art is not None:
            if not _resize_artwork(source_art, size).save(str(path), "PNG"):
                raise OSError(f"Could not resize source preset artwork: {path}")
            continue
        image = QImage(size, size, QImage.Format.Format_RGB32)
        image.fill(QColor("#263039"))
        with QPainter(image) as painter:
            painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.scale(size / 256, size / 256)
            if not photo.isNull():
                # Show a centered cover crop; both resolutions use the same framing.
                width = min(photo.width(), photo.height() * 256 / 186)
                height = width * 186 / 256
                painter.drawImage(
                    QRectF(0, 0, 256, 186), photo,
                    QRectF((photo.width()-width)/2, (photo.height()-height)/2, width, height),
                )
            else:
                painter.fillRect(QRectF(18, 30, 7, 126), color)
                if family:
                    _caption(painter, QRectF(36, 36, 201, 94), symbol or category, 63, color, family)
                    if description:
                        _caption(painter, QRectF(36, 132, 201, 26), description, 17, QColor("#cedbdf"), family)
                else:
                    painter.fillRect(QRectF(89, 49, 88, 88), color)
                    painter.fillRect(QRectF(108, 68, 50, 50), QColor("#263039"))
            painter.fillRect(QRectF(0, 186, 256, 70), QColor("#182027"))
            painter.fillRect(QRectF(0, 186, 256, 3), color)
            if family:
                _caption(painter, QRectF(12, 193, 142 if conversion else 231, 21), category.upper(),
                         16, color, family)
                if conversion:
                    _caption(painter, QRectF(169, 193, 74, 21), conversion, 13, QColor("#aebfc5"), family)
                _caption(painter, QRectF(12, 214, 231, 35), title, 30, QColor("#f5f7f8"), family)
        if not image.save(str(path), "PNG"):
            raise OSError(f"Could not write preset thumbnail: {path}")
    return paths
