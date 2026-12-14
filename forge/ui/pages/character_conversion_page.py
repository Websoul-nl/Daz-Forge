from __future__ import annotations

import json
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QPushButton, QPlainTextEdit, QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from forge.analyzer.gather import gather_dsx
from forge.analyzer.installed import load_installed_product
from forge.analyzer.source import source_snapshot
from forge.cancellation import Cancellation, OperationCancelled
from forge.character_conversion.prepare import ATLAS_PROFILES
from forge.character_conversion.rigging import export_rigging_script
from forge.library_setup import G9_LIBRARY_REQUIRED, find_g9_library
from forge.material_converter.character import (
    BUNDLED_TRANSFERS, PBR, UBER, UV_NAMES, compatible_prepared_transfer, convert_character,
    has_bundled_transfers, inspect_skin, transfer_bundle_name,
)
from forge.material_converter.pbr_presets import read_dson
from forge.material_converter.product import load_character_product
from forge.ui.theme import heading
from forge.settings import AppSettings
from forge.ui.widgets.workflow import CHARACTER_SOURCE, ExportDestination, SourcePicker


class CharacterWorker(QObject):
    progress = Signal(str)
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, args, settings):
        super().__init__()
        self.args, self.settings = args, settings

    @Slot()
    def run(self):
        try:
            result = convert_character(*self.args, **self.settings, progress=self.progress.emit)
        except OperationCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.finished.emit(result)


class CharacterConversionPage(QWidget):
    busy_changed = Signal(bool)

    def __init__(self, *, settings=AppSettings.defaults, libraries=lambda: (), prepared_transfer=lambda: None,
                 open_setup=None, parent=None):
        super().__init__(parent)
        self.thread = None
        self._running = False
        self._stop: Cancellation | None = None
        self._blocked = False
        self._conversion_ready = False
        self.worker = None
        self.source = None
        self.product = None
        self._libraries = libraries
        self._prepared_transfer = prepared_transfer
        self._open_setup = open_setup
        self._setup_profile = ""
        self._product_scan = None
        self._product_stamp = None
        self._skin_stamp = None
        self.skin_path = None
        self.has_bundled_transfer = False
        self.prepared_manifest = None
        self.report_path = None
        self.preset = QLineEdit()
        self.preset.setAcceptDrops(False)
        self.name = QLineEdit()
        self.custom_transfer = QCheckBox("Use a custom UV bundle")
        self.transfer = QLineEdit()
        self.transfer.setPlaceholderText("Select a UV bundle folder")
        self.variants = QLineEdit()
        self.destination = ExportDestination(settings)
        self.output = self.destination.override
        self.uv = QComboBox()
        self.uv.addItems(("Detect from preset", *UV_NAMES))
        self.route = QLabel("No skin inspected")
        self.include_pbr = QCheckBox("Also export PBRSkin")
        self.include_pbr.hide()
        self.max_texture_quality = QCheckBox("Max quality (lossless PNG)")
        self.max_texture_quality.setToolTip("Use 8-bit PNG instead of quality-90 JPEG for color maps. Resolution stays the same.")
        self.skin_only = QCheckBox("Skin only")
        self.skin_only.setToolTip("Skip separate makeup, accessory and anatomy presets.")
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.review = QPlainTextEdit()
        self.review.setReadOnly(True)
        self.review.setAcceptDrops(False)
        self.review.setPlaceholderText("No export to review")
        self.review.hide()
        self.skin_choices = QComboBox()
        self.skin_choices.hide()
        self.inspect_button = QPushButton("Inspect Again")
        self.inspect_button.hide()
        self.convert_button = QPushButton("Export Materials")
        self.convert_button.setProperty("forgeAction", "primary")
        self.convert_button.setEnabled(False)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setAccessibleName("Cancel character export")
        self.cancel_button.hide()
        self.rigging_button = QPushButton("Export Rigging Script")
        self.open_button = QPushButton("Open Export Folder")
        self.open_button.hide()
        self.setup_button = QPushButton("Open Setup")
        self.setup_button.hide()
        self._rows = []

        self.source_picker = SourcePicker(CHARACTER_SOURCE, self.set_source, busy=self.is_running, selection=self.preset)
        self.source_picker.add_action(self.inspect_button)
        self.details = QWidget()
        details = QFormLayout(self.details)
        details.setContentsMargins(0, 0, 0, 0)
        details.addRow("&Skin preset", self.skin_choices)
        details.addRow("Character &name", self.name)
        details.addRow("Export shader", self.route)
        details.addRow("", self.skin_only)
        self.details_form = details
        self.details.hide()

        self.advanced = QToolButton()
        self.advanced.setText("Advanced")
        self.advanced.setCheckable(True)
        self.advanced.setArrowType(Qt.ArrowType.RightArrow)
        self.advanced.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        advanced_panel = QWidget()
        advanced_panel.hide()
        self.advanced.toggled.connect(advanced_panel.setVisible)
        self.advanced.toggled.connect(lambda expanded: self.advanced.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        ))
        form = QFormLayout(advanced_panel)
        form.setContentsMargins(0, 0, 0, 0)
        form.addRow("Source &UV", self.uv)
        form.addRow(self.custom_transfer)
        self.transfer_row = self._path_row(self.transfer)
        form.addRow("UV transfer override", self.transfer_row)
        self.variant_row = self._path_row(self.variants)
        form.addRow("Variant folder (optional)", self.variant_row)
        self.form = form
        form.addRow("", self.include_pbr)
        form.addRow("", self.max_texture_quality)
        form.addRow(heading("Rigging utility", section=True))
        form.addRow(self.rigging_button)
        self._sync_transfer_rows()
        self.actions = QWidget()
        actions = QHBoxLayout(self.actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addWidget(self.destination, 1)
        actions.addWidget(self.convert_button)
        self.actions.hide()
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(24, 18, 24, 14)
        layout.addWidget(heading("Character"))
        layout.addWidget(self.source_picker)
        layout.addWidget(self.details)
        layout.addWidget(self.advanced, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(advanced_panel)
        layout.addWidget(self.actions)
        status_row = QHBoxLayout()
        status_row.addWidget(self.status, 1)
        status_row.addWidget(self.cancel_button)
        layout.addLayout(status_row)
        layout.addWidget(self.setup_button, alignment=Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.open_button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.review_heading = heading("Review", section=True)
        self.review_heading.hide()
        layout.addWidget(self.review_heading)
        layout.addWidget(self.review)
        layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(body)
        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.addWidget(scroll)

        self.preset.textChanged.connect(self._source_changed)
        self.uv.currentIndexChanged.connect(self._inspect_skin)
        self.skin_choices.currentIndexChanged.connect(self._inspect_skin)
        self.custom_transfer.toggled.connect(self._sync_transfer_rows)
        self.inspect_button.clicked.connect(self.inspect)
        self.preset.returnPressed.connect(self.inspect)
        self.convert_button.clicked.connect(self._convert)
        self.cancel_button.clicked.connect(self._request_cancel)
        self.skin_only.toggled.connect(self._scope_changed)
        self.rigging_button.clicked.connect(self._export_rigging)
        self.open_button.clicked.connect(self._open)
        self.setup_button.clicked.connect(self._recover_setup)
        self.name.textChanged.connect(self._update_readiness)
        self.transfer.textChanged.connect(self._update_readiness)
        self.custom_transfer.toggled.connect(self._update_readiness)

    def _path_row(self, edit):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        browse = QPushButton("Browse")
        browse.clicked.connect(lambda: self._browse(edit))
        layout.addWidget(edit, 1)
        layout.addWidget(browse)
        self._rows.append(row)
        return row

    def _browse(self, edit):
        path = QFileDialog.getExistingDirectory(self, "Select Folder", edit.text())
        if path:
            edit.setText(path)

    def set_source(self, path: Path):
        if not self.is_running() and not self._blocked and CHARACTER_SOURCE.accepts(path):
            self.preset.setText(str(path))
            self.inspect()

    def _source_changed(self):
        path = self.preset.text().strip()
        self.destination.set_source(Path(path).resolve() if path else None)
        self.inspect_button.setVisible(bool(path))
        self.name.clear()
        self.variants.clear()
        self.transfer.clear()
        self.uv.blockSignals(True)
        self.uv.setCurrentIndex(0)
        self.uv.blockSignals(False)
        self._reset()

    def _reset(self):
        self.product = None
        self._product_scan = None
        self._product_stamp = None
        self.skin_path = None
        self.skin_choices.blockSignals(True)
        self.skin_choices.clear()
        self.skin_choices.blockSignals(False)
        self.details_form.setRowVisible(self.skin_choices, False)
        self._reset_skin()

    def _reset_skin(self):
        self._skin_stamp = None
        self.report_path = None
        self.open_button.hide()
        self.review.hide()
        self.review_heading.hide()
        self.review.clear()
        self.source = None
        self.has_bundled_transfer = False
        self.prepared_manifest = None
        self.custom_transfer.setChecked(False)
        self._sync_transfer_rows()
        self.route.setText("No skin inspected")
        self.status.clear()
        self.details.hide()
        self.actions.hide()
        self.setup_button.hide()
        self._conversion_ready = False
        self.include_pbr.setChecked(False)
        self.include_pbr.hide()
        self.convert_button.setEnabled(False)

    def _confirmed_uv(self):
        return self.uv.currentText() if self.uv.currentIndex() else None

    @Slot()
    def _sync_transfer_rows(self):
        self.form.setRowVisible(self.custom_transfer, self.source is not None and self.has_bundled_transfer)
        has_selection = bool(self.preset.text().strip())
        self.form.setRowVisible(self.uv, has_selection)
        self.form.setRowVisible(self.variant_row, has_selection and self.product is None and not self.skin_only.isChecked())
        if self.source is None:
            show_picker = has_selection and not has_bundled_transfers(BUNDLED_TRANSFERS)
        else:
            show_picker = not self.has_bundled_transfer or self.custom_transfer.isChecked()
        self.form.setRowVisible(self.transfer_row, show_picker)

    @Slot()
    def _scope_changed(self):
        self.convert_button.setText("Export Skin" if self.skin_only.isChecked() else "Export Materials")
        self._sync_transfer_rows()

    def refresh_transfer(self):
        if self.source is not None:
            self.prepared_manifest = compatible_prepared_transfer(self._prepared_transfer(), self.source)
            self.has_bundled_transfer = self.prepared_manifest is not None or has_bundled_transfers(
                BUNDLED_TRANSFERS, self.source,
            )
        self._sync_transfer_rows()
        self.destination.refresh()
        self._update_readiness()

    @Slot()
    def inspect(self):
        if self.is_running() or self._blocked or not self.preset.text().strip():
            return
        self._reset()
        path = Path(self.preset.text().strip())
        if path.suffix.casefold() == ".dsx":
            try:
                installed = load_installed_product(path, self._libraries())
                self._product_scan = gather_dsx(path, product=installed)
                self._product_stamp = source_snapshot(self._product_scan)
                self.product = load_character_product(path, product=installed, scan=self._product_scan)
            except (OSError, ValueError, KeyError) as exc:
                self.status.setText(str(exc))
                return
            self.form.setRowVisible(self.variant_row, False)
            if not self.name.text().strip():
                self.name.setText(self.product.name)
            if not self.product.skins:
                self.status.setText("The product has no supported, installed full-skin presets.")
                return
            self.skin_choices.blockSignals(True)
            for candidate in self.product.skins:
                self.skin_choices.addItem(candidate.label, candidate.path)
            if len(self.product.skins) > 1:
                self.skin_choices.setPlaceholderText("Choose a full-skin preset")
                self.skin_choices.setCurrentIndex(-1)
            self.skin_choices.blockSignals(False)
            self.details_form.setRowVisible(self.skin_choices, len(self.product.skins) > 1)
        elif not self.name.text().strip():
            self.name.setText(path.stem)
        self._inspect_skin()

    @Slot()
    def _inspect_skin(self):
        self._reset_skin()
        path = self.skin_choices.currentData() if self.product else (
            Path(self.preset.text().strip()) if self.preset.text().strip() else None
        )
        if path is None:
            if self.product and self.product.skins:
                self.details.show()
                self.details_form.setRowVisible(self.route, False)
                self.details_form.setRowVisible(self.skin_only, False)
                self.status.setText("Choose which full skin to convert.")
            return
        if path.suffix.casefold() != ".duf":
            return
        self.skin_path = path
        try:
            stamp = path.stat()
            self.source = inspect_skin(read_dson(path), self._confirmed_uv())
            self._skin_stamp = (stamp.st_size, stamp.st_mtime_ns, stamp.st_ino)
        except (OSError, ValueError, KeyError) as exc:
            self.source = None
            self.status.setText(str(exc))
            if self.uv.currentIndex() == 0:
                self.advanced.setChecked(True)
            return
        self.refresh_transfer()
        self.route.setText(self.source.routes[0])
        self.include_pbr.setVisible(self.source.shader == UBER)
        self.details_form.setRowVisible(self.route, True)
        self.details_form.setRowVisible(self.skin_only, True)
        self.details.show()
        self.actions.show()
        self._update_readiness()

    def _update_readiness(self):
        if self.source is None or self.is_running():
            return
        target = find_g9_library(self._libraries())
        needs_transfer = not self.has_bundled_transfer or self.custom_transfer.isChecked()
        message = f"{self.source.generation} | {self.source.uv} | {self.source.shader}"
        self._setup_profile = ""
        setup = False
        if target is None:
            message = "Add the library containing Genesis 9 Starter Essentials."
            setup = True
        elif needs_transfer and not self.transfer.text().strip():
            if self.custom_transfer.isChecked():
                message = "Choose a UV bundle under Advanced."
            else:
                message = "Prepare this Genesis base or choose a UV bundle under Advanced."
                folder = transfer_bundle_name(self.source.generation, self.source.uv)
                self._setup_profile = next((key for key, profile in ATLAS_PROFILES.items() if profile.folder == folder), "")
                setup = True
        profile = ATLAS_PROFILES.get(self._setup_profile)
        self.setup_button.setText(f"Prepare {profile.label}" if profile else "Open Setup")
        self.setup_button.setVisible(setup and self._open_setup is not None)
        ready = bool(target and (not needs_transfer or self.transfer.text().strip()))
        self._conversion_ready = ready and bool(self.name.text().strip())
        self.convert_button.setEnabled(self._conversion_ready and not self._blocked)
        self.status.setText(message)

    def _recover_setup(self):
        if self._open_setup:
            self._open_setup(self._setup_profile)

    def is_running(self):
        return self._running

    def _set_running(self, running):
        self._running = running
        for widget in (*self._rows, self.name, self.uv, self.skin_choices,
                       self.custom_transfer, self.include_pbr, self.max_texture_quality, self.skin_only, self.inspect_button,
                       self.destination, self.source_picker, self.setup_button):
            widget.setEnabled(not running)
        self.convert_button.setEnabled(not running and self._conversion_ready and not self._blocked)
        self.rigging_button.setEnabled(not running)
        self.open_button.setEnabled(not running and self.report_path is not None)
        self.cancel_button.setVisible(running)
        self.cancel_button.setEnabled(running)
        self.busy_changed.emit(running)

    def set_blocked(self, blocked):
        self._blocked = blocked
        editable = not blocked and not self.is_running()
        self.source_picker.setEnabled(editable)
        self.destination.setEnabled(editable)
        self.setup_button.setEnabled(editable)
        self.rigging_button.setEnabled(editable)
        self.convert_button.setEnabled(editable and self._conversion_ready)

    @Slot()
    def _export_rigging(self):
        if self.is_running() or self._blocked:
            return
        morph, accepted = QInputDialog.getText(
            self, "Export Rigging Script", "Converted G9 morph name or unique dial label:",
        )
        if not accepted or not morph.strip():
            return
        start = (self.destination.path() or Path.home()) / "Fit G9 Shape Rig.dsa"
        path, _ = QFileDialog.getSaveFileName(
            self, "Export Rigging Script", str(start), "Daz Studio Script (*.dsa)",
            options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not path:
            return
        destination = Path(path)
        if not destination.suffix:
            destination = destination.with_suffix(".dsa")
        try:
            script = export_rigging_script(destination, morph)
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))
        else:
            self.status.setText(f"Rigging script exported: {script}")

    @Slot()
    def _convert(self):
        if self.is_running() or self._blocked or not self.source:
            return
        try:
            stamp = self.skin_path.stat()
            unchanged = self._skin_stamp == (stamp.st_size, stamp.st_mtime_ns, stamp.st_ino)
            if self._product_scan is not None:
                unchanged = unchanged and source_snapshot(self._product_scan) == self._product_stamp
        except OSError:
            unchanged = False
        if not unchanged:
            self.convert_button.setEnabled(False)
            self.status.setText("The product changed after inspection. Inspect Source again before exporting.")
            return
        output = self.destination.path()
        if output is None or not self.name.text().strip():
            self.status.setText("Select the export folder and enter the character name.")
            return
        library = find_g9_library(self._libraries())
        if library is None:
            self.status.setText(G9_LIBRARY_REQUIRED)
            return
        self.refresh_transfer()
        override = self.prepared_manifest
        if not self.has_bundled_transfer or self.custom_transfer.isChecked():
            if not self.transfer.text().strip():
                self.status.setText("Select a UV transfer folder for this source layout.")
                return
            override = Path(self.transfer.text().strip())
        self.report_path = None
        self.review.clear()
        self.review.hide()
        self.review_heading.hide()
        self.open_button.hide()
        self._stop = Cancellation()
        self._set_running(True)
        self.status.setText("Exporting skin..." if self.skin_only.isChecked() else "Exporting materials...")
        args = self.skin_path, library, override, output
        variant_path = self.variants.text().strip()
        if self.product or self.skin_only.isChecked():
            variant_path = ""
        options = {
            "character_name": self.name.text().strip(), "confirmed_uv": self._confirmed_uv(),
            "include_pbr": self.source.shader != PBR and self.include_pbr.isChecked(),
            "max_texture_quality": self.max_texture_quality.isChecked(),
            "include_attachment_materials": False,
            "variants_folder": Path(variant_path) if variant_path else None,
            "character_product": self.product,
            "alternate_transfers": self._prepared_transfer(),
            "skin_only": self.skin_only.isChecked(), "check_cancel": self._stop.check,
        }
        self.thread = QThread(self)
        self.worker = CharacterWorker(args, options)
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.run)
        self.worker.progress.connect(self._progress_message)
        self.worker.finished.connect(self._finish)
        self.worker.failed.connect(self._fail)
        self.worker.cancelled.connect(self._cancelled)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.finished.connect(self.thread.deleteLater)
        self.thread.finished.connect(self._thread_done)
        self.thread.start()

    @Slot()
    def _request_cancel(self):
        if self._stop is not None and self.is_running():
            self._stop.request()
            self.cancel_button.setEnabled(False)
            self.status.setText("Cancelling export...")

    @Slot(str)
    def _progress_message(self, message):
        if self._stop is not None and not self._stop.requested():
            self.status.setText(message)

    @Slot()
    def _cancelled(self):
        self.status.setText("Export cancelled. No new files were published.")
        self.thread.quit()

    @Slot(object)
    def _finish(self, result):
        self.report_path = result.report
        try:
            data = json.loads(result.report.read_text(encoding="utf-8"))
            grouped = {}
            for entry in data["review"]:
                key = entry["route"], entry.get("channel"), entry["reason"]
                grouped.setdefault(key, []).append(entry["target"])
            entries = [
                f"{route} / {', '.join(targets)}{' / ' + channel if channel else ''}: {reason}"
                for (route, channel, reason), targets in grouped.items()
            ]
            self.review.setPlainText("\n".join(entries) if entries else "No manual review items.")
            self.review_heading.show()
            self.review.show()
            self.status.setText(f"Exported {len(result.presets)} preset(s). {result.review_count} review item(s).")
        except (OSError, ValueError, KeyError) as exc:
            self.status.setText(f"Export succeeded, but the review could not be displayed: {exc}")
        finally:
            self.open_button.show()
            self.thread.quit()

    @Slot(str)
    def _fail(self, message):
        self.status.setText("Export failed: " + message)
        self.thread.quit()

    @Slot()
    def _thread_done(self):
        self.thread = self.worker = None
        self._stop = None
        self._set_running(False)

    @Slot()
    def _open(self):
        if self.report_path is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.report_path.parent)))
