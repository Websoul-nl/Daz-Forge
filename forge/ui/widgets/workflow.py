from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QSizePolicy, QWidget

from forge.settings import AppSettings


@dataclass(frozen=True)
class SourceFormat:
    prompt: str
    suffixes: tuple[str, ...]
    folders: bool = False

    def accepts(self, path: Path) -> bool:
        return (self.folders and path.is_dir()) or (path.is_file() and path.suffix.casefold() in self.suffixes)

    def dropped(self, event) -> Path | None:
        urls = event.mimeData().urls()
        if len(urls) != 1 or not urls[0].isLocalFile():
            return None
        path = Path(urls[0].toLocalFile())
        return path if self.accepts(path) else None


PRODUCT_SOURCE = SourceFormat("Drop a product DSX or ZIP", (".dsx", ".zip"))
DIM_SOURCE = SourceFormat("Drop a product folder, DSX or ZIP", (".dsx", ".zip"), folders=True)
POSE_SOURCE = SourceFormat("Drop a pose product folder, DSX or ZIP", (".dsx", ".zip"), folders=True)
CHARACTER_SOURCE = SourceFormat("Drop a skin preset (DUF) or product DSX", (".duf", ".dsx"))


class SourcePicker(QWidget):
    def __init__(self, source_format, select, *, busy=lambda: False, selection=None, initial_folder=lambda: ""):
        super().__init__()
        self.source_format = source_format
        self._select = select
        self._busy = busy
        self._initial_folder = initial_folder
        self.setAcceptDrops(True)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.label = QLabel()
        self.label.setObjectName("productSourceDrop")
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.label.setWordWrap(True)
        layout.addWidget(self.label, 1)
        self.browse = QPushButton("Browse...")
        self.browse.setAccessibleName("Browse for source")
        self.browse.setAccessibleDescription(source_format.prompt)
        layout.addWidget(self.browse)
        self._path: Path | None = None
        if selection is not None:
            selection.setParent(self)
            selection.hide()
            selection.textChanged.connect(lambda value: self.show_source(Path(value.strip()) if value.strip() else None))
        if source_format.folders:
            menu = QMenu(self.browse)
            menu.addAction("Choose file...", self._browse_file)
            menu.addAction("Choose folder...", self._browse_folder)
            self.browse.setMenu(menu)
        else:
            self.browse.clicked.connect(self._browse_file)
        self.show_source(None)

    def add_action(self, button: QPushButton) -> None:
        self.layout().addWidget(button)

    def show_source(self, path: Path | None) -> None:
        self._path = path
        self.label.setText(path.name if path else self.source_format.prompt)
        self.label.setMinimumHeight(48 if path else 108)
        self.label.setAlignment(Qt.AlignmentFlag.AlignVCenter |
                                (Qt.AlignmentFlag.AlignLeft if path else Qt.AlignmentFlag.AlignHCenter))
        self.label.setToolTip(str(path) if path else "")
        self.label.setAccessibleDescription(str(path) if path else "")

    def dragEnterEvent(self, event) -> None:
        if self.isEnabled() and not self._busy() and self.source_format.dropped(event) is not None:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event) -> None:
        path = self.source_format.dropped(event)
        if path is not None and self.isEnabled() and not self._busy():
            self._select(path)
            event.acceptProposedAction()
        else:
            event.ignore()

    def _start_folder(self) -> str:
        if self._path is None:
            folder = self._initial_folder()
            return folder if folder and Path(folder).is_dir() else ""
        return str(self._path if self._path.is_dir() else self._path.parent)

    def _browse_file(self) -> None:
        patterns = " ".join(f"*{suffix}" for suffix in self.source_format.suffixes)
        name, _ = QFileDialog.getOpenFileName(self, "Select Source", self._start_folder(), f"DAZ files ({patterns})")
        if name and not self._busy() and self.source_format.accepts(Path(name)):
            self._select(Path(name))

    def _browse_folder(self) -> None:
        name = QFileDialog.getExistingDirectory(self, "Select Product Folder", self._start_folder())
        if name and not self._busy() and self.source_format.accepts(Path(name)):
            self._select(Path(name))


def export_folder(settings: AppSettings, source: Path | None) -> Path | None:
    if settings.default_output_folder.strip():
        return Path(settings.default_output_folder.strip()).expanduser()
    if source is None:
        return None
    source = source.resolve()
    parent = source.parent
    containing = [root for value in settings.effective_libraries if source.is_relative_to(
        root := Path(value).expanduser().resolve()
    )]
    if containing:
        parent = min(containing, key=lambda root: len(root.parts)).parent
    elif (source.suffix.casefold() == ".dsx" and parent.name.casefold() == "support"
          and parent.parent.name.casefold() == "runtime"):
        parent = parent.parent.parent.parent
    return parent / "Daz Forge Exports"


def send_zips_to_dim(zips, folder: Path, progress) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    if len({path.name.casefold() for path in zips}) != len(zips):
        raise ValueError("Multiple exports have the same ZIP filename.")
    for path in zips:
        if (folder / path.name).exists():
            raise FileExistsError(f"A ZIP with this name is already in DIM downloads: {path.name}")
    with TemporaryDirectory(prefix=".forge-dim-", dir=folder) as temp:
        for path in zips:
            progress(f"Sending {path.name} to DIM downloads...")
            copyfile(path, Path(temp) / path.name)
        for path in zips:
            staged = Path(temp) / path.name
            if os.name == "nt":
                staged.rename(folder / path.name)
            else:
                (folder / path.name).hardlink_to(staged)
    return len(zips)


class _DestinationLabel(QLabel):
    def __init__(self) -> None:
        super().__init__()
        self._summary = ""
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setProperty("forgeRole", "muted")

    def show_summary(self, summary: str) -> None:
        self._summary = summary
        self.setToolTip(summary)
        self.setAccessibleName(summary)
        self._elide()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide()

    def _elide(self) -> None:
        self.setText(self.fontMetrics().elidedText(self._summary, Qt.TextElideMode.ElideMiddle,
                                                  self.contentsRect().width()))


class ExportDestination(QWidget):
    def __init__(self, settings, *, override=None):
        super().__init__()
        self._settings = settings
        self.source: Path | None = None
        self.override = override if override is not None else QLineEdit()
        self.override.setParent(self)
        self.override.hide()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.label = _DestinationLabel()
        layout.addWidget(self.label, 1)
        self.change = QPushButton("Change...")
        self.change.setAccessibleName("Change export destination")
        menu = QMenu(self.change)
        menu.addAction("Choose folder for this export...", self._browse)
        self.reset_action = menu.addAction("Use default export folder", self.reset)
        self.change.setMenu(menu)
        layout.addWidget(self.change)
        self.override.textChanged.connect(self.refresh)
        self.refresh()

    def path(self) -> Path | None:
        settings = self._settings()
        if value := self.override.text().strip():
            return Path(value).expanduser()
        return export_folder(settings, self.source)

    def set_source(self, source: Path | None) -> None:
        if source != self.source:
            self.source = source
            self.reset()

    def refresh(self) -> None:
        self.reset_action.setEnabled(bool(self.override.text().strip()))
        folder = self.path()
        text = f"Saving to {folder}" if folder else "No export folder selected"
        self.label.show_summary(text)

    def reset(self) -> None:
        self.override.clear()
        self.refresh()

    def _browse(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Export Folder", str(self.path() or ""))
        if folder:
            self.override.setText(folder)
            self.refresh()
