from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Callable

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QProgressBar, QPushButton, QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from forge import product_workflow
from forge.material_converter.character import UBER, UV_NAMES, PreparedTransfer, inspect_skin
from forge.analyzer.scan_progress import InspectionCancelled, ScanControl, ScanProgress
from forge.library_setup import find_g9_library
from forge.material_converter.pbr_presets import read_dson
from forge.pose_converter.converter import PoseConversionPreset
from forge.product_workflow import ProductExportResult, ProductInspection, TaskOption
from forge.settings import AppSettings
from forge.ui.theme import heading, set_status_tone


_TASK_KEYS = ("package", "shape", "skin", "poses", "wardrobe", "props", "shaders")
PRODUCT_SUFFIXES = frozenset({".dsx", ".zip"})


def dropped_product(event) -> Path | None:
    urls = event.mimeData().urls()
    if len(urls) != 1 or not urls[0].isLocalFile():
        return None
    path = Path(urls[0].toLocalFile())
    return path if path.suffix.casefold() in PRODUCT_SUFFIXES else None


def configured_path(value: str) -> Path | None:
    return Path(value.strip()).expanduser() if value.strip() else None


def _label(text: str = "", *, wrap: bool = False) -> QLabel:
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    return label


class ProductWorker(QObject):
    progress = Signal(str)
    scan_progress = Signal(object)
    finished = Signal(object)
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, work: Callable) -> None:
        super().__init__()
        self._work = work

    @Slot()
    def run(self) -> None:
        try:
            result = self._work(self.progress.emit, self.scan_progress.emit)
        except InspectionCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.finished.emit(result)


class ProductPage(QWidget):
    busy_changed = Signal(bool)

    def __init__(
        self,
        *,
        settings: Callable[[], AppSettings] = AppSettings.defaults,
        prepared_transfer: Callable[[], PreparedTransfer] = lambda: None,
        token_registry_path: Path | None = None,
        path_opener: Callable[[Path], None] | None = None,
        workflow=None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._settings = settings
        self._prepared_transfer = prepared_transfer
        self._token_registry_path = token_registry_path
        self._open_path = path_opener or self._open_local_path
        self._workflow = workflow if workflow is not None else product_workflow
        self._source: Path | None = None
        self.inspection: ProductInspection | None = None
        self.result: ProductExportResult | None = None
        self._thread: QThread | None = None
        self._worker: ProductWorker | None = None
        self._operation = ""
        self._inspection_stop: Event | None = None
        self._suggested_name = ""
        self._task_options: tuple[TaskOption, ...] = ()
        self._task_choices: dict[str, set[str]] = {}
        self._skin_shaders: dict[tuple[Path, str], str] = {}
        self._retained = {}

        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(24, 18, 24, 14)
        content.setSpacing(10)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(body)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(scroll, 1)
        content.addWidget(heading("Product"))

        self.source_label = _label("Drop a product DSX or ZIP", wrap=True)
        self.source_label.setObjectName("productSourceDrop")
        self.source_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.source_label.setMinimumHeight(108)
        self.source_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.browse_button = QPushButton("Browse...")
        self.inspect_button = QPushButton("Inspect Again")
        self.inspect_button.hide()
        self.stop_button = QPushButton("Stop")
        self.stop_button.setAccessibleName("Stop inspection")
        self.stop_button.setToolTip("Stop inspecting this product")
        self.stop_button.hide()
        source_row = QHBoxLayout()
        source_row.addWidget(self.source_label, 1)
        source_row.addWidget(self.browse_button)
        source_row.addWidget(self.inspect_button)
        source_row.addWidget(self.stop_button)
        content.addLayout(source_row)
        self.scan_counter = _label(wrap=True)
        self.scan_counter.setProperty("forgeRole", "muted")
        self.scan_counter.hide()
        content.addWidget(self.scan_counter)

        self.editor = QWidget()
        editor_layout = QVBoxLayout(self.editor)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_layout.setSpacing(10)
        self.generation_label = _label()
        self.generation_label.setProperty("forgeRole", "muted")
        editor_layout.addWidget(self.generation_label)

        self.mode_combo = QComboBox()
        self.mode_combo.addItem("Repack as-is", "repack")
        self.mode_combo.addItem("Convert", "convert")
        self.identity_label = _label(wrap=True)
        self.identity_label.setProperty("forgeRole", "muted")
        self.name_edit = QLineEdit()
        self.vendor_edit = QLineEdit()
        self.store_edit = QLineEdit()
        self.artists_edit = QLineEdit()
        self.artists_edit.setToolTip("Separate artists with semicolons.")
        self.image_edit = QLineEdit()
        self.repack_token_edit = QLineEdit()
        self.install_preview = _label(wrap=True)
        self.image_edit.setPlaceholderText("Optional image file")
        self.image_edit.setAcceptDrops(False)
        self.browse_image_button = QPushButton("Browse...")
        image_row = QWidget()
        image_layout = QHBoxLayout(image_row)
        image_layout.setContentsMargins(0, 0, 0, 0)
        image_layout.addWidget(self.image_edit, 1)
        image_layout.addWidget(self.browse_image_button)
        self.metadata_toggle = QToolButton()
        self.metadata_toggle.setText("Product details")
        self.metadata_toggle.setCheckable(True)
        self.metadata_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.metadata_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.metadata_panel = QWidget()
        details = QFormLayout(self.metadata_panel)
        details.setContentsMargins(0, 0, 0, 0)
        details.addRow("&Vendor", self.vendor_edit)
        details.addRow("&Store", self.store_edit)
        details.addRow("&Artists", self.artists_edit)
        details.addRow("Product &image", image_row)
        details.addRow("Repack &token", self.repack_token_edit)
        details.addRow("Install IDs", self.install_preview)
        self._details_form = details
        details.labelForField(image_row).setBuddy(self.image_edit)
        self.metadata_panel.hide()

        self.pose_target = QComboBox()
        self.skin_combo = QComboBox()
        self.skin_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.skin_combo.setMinimumContentsLength(20)
        self.uv_combo = QComboBox()
        self.uv_combo.addItem("Choose source UV", None)
        for uv in UV_NAMES:
            self.uv_combo.addItem(uv, uv)
        self.include_pbr = QCheckBox("Also export PBRSkin")
        form = QFormLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(7)
        form.addRow("&Mode", self.mode_combo)
        form.addRow("", self.identity_label)
        form.addRow("Product &name", self.name_edit)
        form.addRow(self.metadata_toggle)
        form.addRow(self.metadata_panel)
        form.addRow("Pose &target", self.pose_target)
        form.addRow("S&kin preset", self.skin_combo)
        form.addRow("Source &UV", self.uv_combo)
        form.addRow(self.include_pbr)
        self._form = form
        editor_layout.addLayout(form)

        self.task_checks: dict[str, QCheckBox] = {}
        self.task_status: dict[str, QLabel] = {}
        self._task_rows: dict[str, tuple[QWidget, QLabel]] = {}
        task_section = QVBoxLayout()
        task_section.setSpacing(3)
        task_section.addWidget(heading("Export checklist", section=True))
        for index, key in enumerate(_TASK_KEYS):
            row = QWidget()
            if index % 2:
                row.setProperty("forgeSurface", "stripe")
            grid = QGridLayout(row)
            grid.setContentsMargins(7, 1, 7, 1)
            grid.setColumnMinimumWidth(0, 158)
            grid.setColumnMinimumWidth(1, 132)
            grid.setColumnStretch(2, 1)
            check = QCheckBox()
            status = _label()
            description = _label(wrap=True)
            description.setProperty("forgeRole", "muted")
            grid.addWidget(check, 0, 0)
            grid.addWidget(status, 0, 1)
            grid.addWidget(description, 0, 2)
            check.toggled.connect(lambda checked, task=key: self._task_toggled(task, checked))
            self.task_checks[key] = check
            self.task_status[key] = status
            self._task_rows[key] = row, description
            task_section.addWidget(row)
        editor_layout.addLayout(task_section)
        self.diagnostics = _label(wrap=True)
        self.diagnostics.setProperty("forgeRole", "muted")
        self.diagnostics.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.diagnostics.hide()
        self.diagnostics_toggle = QToolButton()
        self.diagnostics_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.diagnostics_toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.diagnostics_toggle.setCheckable(True)
        self.diagnostics_toggle.toggled.connect(self._show_diagnostics)
        self.diagnostics_toggle.hide()
        editor_layout.addWidget(self.diagnostics_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        editor_layout.addWidget(self.diagnostics)
        self.editor.hide()
        content.addWidget(self.editor)

        self.footer = QWidget()
        self.footer.setProperty("forgeSurface", "bar")
        footer_layout = QVBoxLayout(self.footer)
        footer_layout.setContentsMargins(24, 8, 24, 9)
        footer_layout.setSpacing(5)
        self.output_edit = QLineEdit(self._settings().default_output_folder)
        self.output_edit.setAcceptDrops(False)
        self.output_edit.setPlaceholderText("Default export folder")
        self.output_row = QWidget()
        self.output_row.setObjectName("productOutputRow")
        output_layout = QHBoxLayout(self.output_row)
        output_layout.setContentsMargins(0, 0, 0, 0)
        output_label = _label("&Output folder")
        output_label.setBuddy(self.output_edit)
        output_layout.addWidget(output_label)
        self.browse_output_button = QPushButton("Browse...")
        output_layout.addWidget(self.output_edit, 1)
        output_layout.addWidget(self.browse_output_button)
        self.export_button = QPushButton("Export Product")
        self.export_button.setObjectName("primaryProductExportButton")
        self.export_button.setEnabled(False)
        output_layout.addWidget(self.export_button)
        footer_layout.addWidget(self.output_row)
        self.output_row.hide()

        self.status = _label(wrap=True)
        self.status.setProperty("forgeRole", "muted")
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(6)
        self.progress.hide()
        footer_layout.addWidget(self.progress)
        footer_layout.addWidget(self.status)
        layout.addWidget(self.footer)
        self.footer.hide()

        self.result_panel = QWidget()
        result_layout = QVBoxLayout(self.result_panel)
        result_layout.setContentsMargins(0, 0, 0, 0)
        self.result_text = _label(wrap=True)
        self.result_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        result_layout.addWidget(self.result_text)
        result_actions = QHBoxLayout()
        self.open_output_button = QPushButton("Open Export Folder")
        self.open_report_button = QPushButton("Open Report")
        result_actions.addWidget(self.open_output_button)
        result_actions.addWidget(self.open_report_button)
        result_actions.addStretch(1)
        result_layout.addLayout(result_actions)
        self.result_panel.hide()
        content.addWidget(self.result_panel)
        content.addStretch(1)

        self.browse_button.clicked.connect(self._browse_source)
        self.inspect_button.clicked.connect(self.inspect_source)
        self.stop_button.clicked.connect(self.stop_inspection)
        self.metadata_toggle.toggled.connect(self._show_metadata)
        self.browse_image_button.clicked.connect(self._browse_image)
        self.mode_combo.currentIndexChanged.connect(self._mode_or_target_changed)
        self.pose_target.currentIndexChanged.connect(self._mode_or_target_changed)
        self.skin_combo.currentIndexChanged.connect(self._skin_changed)
        self.uv_combo.currentIndexChanged.connect(self._refresh_tasks)
        self.name_edit.textChanged.connect(self._update_export)
        self.store_edit.textChanged.connect(self._update_identity_preview)
        self.repack_token_edit.textChanged.connect(self._update_identity_preview)
        self.output_edit.textChanged.connect(self._update_export)
        self.browse_output_button.clicked.connect(self._browse_output)
        self.export_button.clicked.connect(self.export_product)
        self.open_output_button.clicked.connect(self._open_output)
        self.open_report_button.clicked.connect(self._open_report)

    def is_running(self) -> bool:
        return self._thread is not None

    def dragEnterEvent(self, event) -> None:
        if not self.is_running() and dropped_product(event) is not None:
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        path = dropped_product(event)
        if path is not None and self.set_source(path):
            event.acceptProposedAction()

    def set_source(self, path: Path) -> bool:
        if self.is_running() or path.suffix.casefold() not in PRODUCT_SUFFIXES:
            return False
        source = path.resolve()
        if source != self._source:
            self._retained = {}
            self.inspection = None
            self.output_edit.setText(self._settings().default_output_folder)
        self._source = source
        self.source_label.setText(self._source.name)
        self.source_label.setMinimumHeight(48)
        self.source_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.source_label.setToolTip(str(self._source))
        self.source_label.setAccessibleDescription(str(self._source))
        self.inspect_button.show()
        self.footer.show()
        self.inspect_source()
        return True

    def _browse_source(self) -> None:
        start = str(self._source.parent) if self._source else ""
        file_name, _ = QFileDialog.getOpenFileName(self, "Select Product", start, "DAZ products (*.dsx *.zip)")
        if file_name:
            self.set_source(Path(file_name))

    def _browse_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Export Folder", str(self._output_path() or ""))
        if folder:
            self.output_edit.setText(folder)

    def _browse_image(self) -> None:
        start = self.image_edit.text().strip() or (str(self._source.parent) if self._source else "")
        file_name, _ = QFileDialog.getOpenFileName(self, "Select Product Image", start, "Images (*.png *.jpg *.jpeg)")
        if file_name:
            self.image_edit.setText(file_name)

    def _output_path(self) -> Path | None:
        configured = configured_path(self.output_edit.text())
        if configured is not None or self._source is None:
            return configured
        parent = self._source.parent
        if parent.name.casefold() == "support" and parent.parent.name.casefold() == "runtime":
            parent = parent.parent.parent.parent
        return parent / "Daz Forge Exports"

    def _mode(self) -> str:
        return self.mode_combo.currentData()

    def _preset(self) -> PoseConversionPreset:
        return self.pose_target.currentData() or PoseConversionPreset.G8_TO_G9

    def _skin(self) -> Path | None:
        return self.skin_combo.currentData()

    def _show_metadata(self, expanded: bool) -> None:
        self.metadata_panel.setVisible(expanded)
        self.metadata_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self._update_identity_preview()

    def _show_diagnostics(self, expanded: bool) -> None:
        self.diagnostics.setVisible(expanded)
        self.diagnostics_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)

    def settings_changed(self, previous: AppSettings) -> None:
        settings = self._settings()
        if self.output_edit.text().strip() in ("", previous.default_output_folder):
            self.output_edit.setText(settings.default_output_folder)
        if (
            self.inspection is not None and not self.inspection.metadata.store_id
            and self.store_edit.text().strip() == previous.default_store.store_id
        ):
            self.store_edit.setText(settings.default_store.store_id)
        if self._source is not None and previous.effective_libraries != settings.effective_libraries:
            self._remember_edits()
            self._clear_inspection()
            self.status.setText("Content libraries changed. Inspect the product again.")
        else:
            self._refresh_tasks()

    def _clear_inspection(self) -> None:
        self.inspection = None
        self._task_options = ()
        self._task_choices.clear()
        self._skin_shaders.clear()
        self.editor.hide()
        self.output_row.hide()
        self.scan_counter.clear()
        self.scan_counter.hide()
        self.export_button.setEnabled(False)
        self._clear_result()

    def inspect_source(self) -> None:
        if self._source is None or self.is_running():
            return
        self._remember_edits()
        self._clear_inspection()
        source = self._source
        libraries = tuple(Path(root).expanduser() for root in self._settings().effective_libraries)
        self._inspection_stop = stop = Event()
        self._start(
            "Inspection", "Inspecting product...",
            lambda progress, notify: self._workflow.inspect_product(
                source, libraries=libraries, progress=progress,
                control=ScanControl(notify=notify, cancelled=stop.is_set),
            ),
        )

    @Slot()
    def stop_inspection(self) -> None:
        if self._inspection_stop is not None and self.is_running():
            self._inspection_stop.set()
            self.stop_button.setEnabled(False)
            self.status.setText("Stopping inspection...")

    def _remember_edits(self) -> None:
        if self.inspection is None:
            return
        original = self.inspection.metadata
        fields = (
            ("name", self.name_edit, self._suggested_name),
            ("vendor", self.vendor_edit, original.vendor),
            ("store", self.store_edit, original.store_id or self._settings().default_store.store_id),
            ("artists", self.artists_edit, "; ".join(original.artists)),
            ("image", self.image_edit, original.image),
            ("token", self.repack_token_edit, original.token),
        )
        self._retained = {key: edit.text() for key, edit, initial in fields if edit.text() != initial}
        self._retained.update(mode=self._mode(), preset=self._preset(),
                              choices={mode: set(keys) for mode, keys in self._task_choices.items()})

    def _apply_inspection(self, inspection: ProductInspection) -> None:
        self.inspection = inspection
        metadata = inspection.metadata
        edits, self._retained = self._retained, {}
        self._task_choices.update(edits.get("choices", {}))
        self.generation_label.setText(f"Source generation: {inspection.generation}" if inspection.generation else "")
        self.vendor_edit.setText(edits.get("vendor", metadata.vendor))
        self.store_edit.setText(edits.get("store", metadata.store_id or self._settings().default_store.store_id))
        self.artists_edit.setText(edits.get("artists", "; ".join(metadata.artists)))
        self.image_edit.setText(edits.get("image", metadata.image))
        self.repack_token_edit.setText(edits.get("token", metadata.token))
        self.metadata_toggle.setChecked(False)
        self.diagnostics.setText("\n".join(inspection.diagnostics))
        self.diagnostics_toggle.setText(f"Review notes ({len(inspection.diagnostics)})")
        self.diagnostics_toggle.setChecked(False)
        self.diagnostics_toggle.setVisible(bool(inspection.diagnostics))
        with QSignalBlocker(self.mode_combo), QSignalBlocker(self.pose_target), QSignalBlocker(self.skin_combo):
            self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(edits.get("mode"))))
            self.pose_target.clear()
            generation = inspection.generation.strip().casefold()
            presets = tuple(PoseConversionPreset)
            if generation in {"g9", "genesis 9"}:
                presets = presets[1:]
            elif generation.startswith(("g8", "genesis 8")) and "9" not in generation:
                presets = presets[:1]
            for preset in presets:
                self.pose_target.addItem(preset.label, preset)
            self.pose_target.setCurrentIndex(max(0, self.pose_target.findData(edits.get("preset"))))
            self.skin_combo.clear()
            if len(inspection.skin_choices) != 1:
                self.skin_combo.addItem("Choose a skin preset", None)
            for candidate in inspection.skin_choices:
                self.skin_combo.addItem(candidate.label, candidate.path)
                self.skin_combo.setItemData(self.skin_combo.count() - 1, str(candidate.path), Qt.ItemDataRole.ToolTipRole)
        self._suggested_name = self._workflow.suggest_output_name(inspection, self._mode(), self._preset())
        self.name_edit.setText(edits.get("name", self._suggested_name))
        with QSignalBlocker(self.uv_combo):
            self.uv_combo.setCurrentIndex(0)
        self.include_pbr.setChecked(False)
        self.editor.show()
        self.output_row.show()
        self.status.setText("Inspection complete")
        self._refresh_tasks()

    def _mode_or_target_changed(self) -> None:
        if self.inspection is not None:
            name = self._workflow.suggest_output_name(self.inspection, self._mode(), self._preset())
            if self.name_edit.text() == self._suggested_name:
                self.name_edit.setText(name)
            self._suggested_name = name
        self._refresh_tasks()

    def _skin_changed(self) -> None:
        with QSignalBlocker(self.uv_combo):
            self.uv_combo.setCurrentIndex(0)
        self.include_pbr.setChecked(False)
        self._refresh_tasks()

    def _refresh_tasks(self) -> None:
        if self.inspection is None:
            return
        mode = self._mode()
        self._details_form.setRowVisible(self.repack_token_edit, mode == "repack")
        source = self.inspection.generation
        generation = f"Source generation: {source}" if source else ""
        if mode == "convert":
            target = self._preset().label.split(" -> ", maxsplit=1)[-1]
            generation = f"{generation}  |  Target: {target}" if generation else f"Target: {target}"
        self.generation_label.setText(generation)
        self.identity_label.setText(
            "Repack keeps the source token and GUID when available." if mode == "repack"
            else "Converted packages get separate install identities."
        )
        skin = self._skin() if mode == "convert" else None
        uv = self.uv_combo.currentData() if skin is not None else None
        self._task_options = self._workflow.task_options(
            self.inspection, mode=mode, preset=self._preset(), skin=skin,
            g9_library=find_g9_library(self._settings().effective_libraries) if skin is not None else None, uv=uv,
            prepared_transfer=self._prepared_transfer() if skin is not None else None,
        )
        options = {option.key: option for option in self._task_options}
        excluded = self._task_choices.get(mode, set())
        for key, (row, description) in self._task_rows.items():
            option = options.get(key)
            row.setVisible(option is not None)
            if option is None:
                continue
            check = self.task_checks[key]
            label = option.label.replace("&", "&&")
            check.setText(f"{label} ({option.count})")
            check.setToolTip(option.description)
            check.setEnabled(option.ready)
            with QSignalBlocker(check):
                check.setChecked(option.ready and key not in excluded)
            self.task_status[key].setText(option.status)
            tone = ("ready" if option.ready else "handoff" if option.status in {"DAZ handoff", "Copy only"}
                    else "review" if option.status in {"Needs a choice", "Needs attention"} else "quiet")
            set_status_tone(self.task_status[key], tone)
            description.setText(option.description)

        poses = options.get("poses")
        self._form.setRowVisible(self.pose_target, bool(poses and poses.count and self.pose_target.count() > 1))
        self._form.setRowVisible(self.skin_combo, mode == "convert" and len(self.inspection.skin_choices) > 1)
        candidate = next((choice for choice in self.inspection.skin_choices if choice.path == skin), None)
        self._form.setRowVisible(self.uv_combo, candidate is not None and candidate.source is None)
        shader = candidate.source.shader if candidate is not None and candidate.source is not None else ""
        if not shader and skin is not None and uv:
            cache_key = skin, uv
            if cache_key not in self._skin_shaders:
                try:
                    self._skin_shaders[cache_key] = inspect_skin(read_dson(skin), uv).shader
                except (OSError, ValueError, KeyError):
                    self._skin_shaders[cache_key] = ""
            shader = self._skin_shaders[cache_key]
        self._form.setRowVisible(
            self.include_pbr, shader == UBER and "skin" in options and self.task_checks["skin"].isChecked()
        )
        self._update_export()

    def _task_toggled(self, key: str, checked: bool) -> None:
        excluded = self._task_choices.setdefault(self._mode(), set())
        if checked:
            excluded.discard(key)
        else:
            excluded.add(key)
        if key == "skin":
            self._refresh_tasks()
        else:
            self._update_export()

    def _selected_tasks(self) -> tuple[str, ...]:
        return tuple(
            option.key for option in self._task_options
            if option.ready and self.task_checks[option.key].isChecked()
        )

    def _update_export(self) -> None:
        self.export_button.setEnabled(
            not self.is_running() and self.inspection is not None and bool(self.name_edit.text().strip())
            and bool(self._selected_tasks()) and self._output_path() is not None
        )
        self.output_edit.setPlaceholderText(str(self._output_path() or "Default export folder"))
        self._update_identity_preview()

    def _request(self):
        tasks = self._selected_tasks()
        return self._workflow.ProductRequest(
            mode=self._mode(),
            metadata=replace(
                self.inspection.metadata, name=self.name_edit.text().strip(), vendor=self.vendor_edit.text().strip(),
                store_id=self.store_edit.text().strip(),
                artists=tuple(part.strip() for part in self.artists_edit.text().split(";") if part.strip()),
                image=self.image_edit.text().strip(),
                token=(self.repack_token_edit.text().strip() if self._mode() == "repack"
                       else self.inspection.metadata.token),
            ),
            tasks=tasks,
            preset=self._preset(),
            skin=self._skin() if "skin" in tasks else None,
            include_pbr="skin" in tasks and not self.include_pbr.isHidden() and self.include_pbr.isChecked(),
            uv=self.uv_combo.currentData() if "skin" in tasks else None,
        )

    def _update_identity_preview(self) -> None:
        if not self.metadata_toggle.isChecked() or self.inspection is None:
            return
        preview = getattr(self._workflow, "preview_install_identities", None)
        if preview is None:
            return
        if not self._selected_tasks() or not self.name_edit.text().strip():
            self.install_preview.clear()
            return
        try:
            items = preview(self.inspection, self._request(), self._token_registry_path)
        except (OSError, ValueError) as exc:
            self.install_preview.setText(str(exc))
            return
        self.install_preview.setText("\n".join(
            f'{item["product_name"]}: {item["store_id"]} / {item["product_token"]}'
            for item in items
        ))

    def export_product(self) -> None:
        if self.inspection is None or self.is_running():
            return
        self._refresh_tasks()
        if not self.export_button.isEnabled():
            return
        inspection = self.inspection
        request = self._request()
        output = self._output_path()
        g9_library = find_g9_library(self._settings().effective_libraries) if "skin" in request.tasks else None
        prepared_transfer = self._prepared_transfer() if "skin" in request.tasks else None
        self._clear_result()
        self._start(
            "Export", "Exporting product...",
            lambda progress, _: self._workflow.export_product(
                inspection, request, output_dir=output, g9_library=g9_library,
                token_registry_path=self._token_registry_path, progress=progress, prepared_transfer=prepared_transfer,
            ),
        )

    def _start(self, operation: str, message: str, work: Callable) -> None:
        self._operation = operation
        self._thread = thread = QThread(self)
        self._worker = worker = ProductWorker(work)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._progress_message)
        worker.scan_progress.connect(self._on_scan_progress)
        worker.finished.connect(self._finished)
        worker.failed.connect(self._failed)
        worker.cancelled.connect(self._inspection_cancelled)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.cancelled.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._thread_done)
        thread.finished.connect(thread.deleteLater)
        self.status.setText(message)
        self._set_running(True)
        thread.start()

    @Slot(object)
    def _finished(self, result) -> None:
        if self._operation == "Inspection":
            self.stop_button.setEnabled(False)
            if self._stop_requested():
                self._inspection_cancelled()
                return
            self._apply_inspection(result)
            self.scan_counter.setText(f"{len(result.scan.files):,} files in product")
            self.scan_counter.show()
        else:
            self.result = result
            labels = {option.key: option.label for option in self._task_options}
            outcomes = "\n".join(
                f"{labels.get(item.key, item.key)}: {item.status} - {item.message}" for item in result.outcomes
            )
            self.result_text.setText(f"{result.folder}\n{outcomes}".rstrip())
            self.result_panel.show()
            self.status.setText(
                "Export finished with items to review" if any(item.status == "Needs review" for item in result.outcomes)
                else "Export complete"
            )

    @Slot(str)
    def _failed(self, message: str) -> None:
        if self._stop_requested():
            self._inspection_cancelled()
        else:
            self.stop_button.setEnabled(False)
            self.status.setText(f"{self._operation} failed: {message}")

    def _stop_requested(self) -> bool:
        return self._inspection_stop is not None and self._inspection_stop.is_set()

    @Slot(str)
    def _progress_message(self, message: str) -> None:
        if not self._stop_requested():
            self.status.setText(message)

    @Slot(object)
    def _on_scan_progress(self, progress: ScanProgress) -> None:
        if not self._stop_requested():
            self.status.clear()
            self.scan_counter.setText(f"{progress.phase}: {progress.summary()}")
            self.scan_counter.show()

    @Slot()
    def _inspection_cancelled(self) -> None:
        self.status.setText("Inspection stopped. No partial result was kept.")

    @Slot()
    def _thread_done(self) -> None:
        self._thread = None
        self._worker = None
        self._inspection_stop = None
        self._set_running(False)

    def _set_running(self, running: bool) -> None:
        self.browse_button.setEnabled(not running)
        self.inspect_button.setEnabled(not running)
        scanning = running and self._operation == "Inspection"
        self.stop_button.setEnabled(scanning)
        self.stop_button.setVisible(scanning)
        self.editor.setEnabled(not running)
        self.progress.setVisible(running)
        self._update_export()
        self.busy_changed.emit(running)

    def _clear_result(self) -> None:
        self.result = None
        self.result_text.clear()
        self.result_panel.hide()

    def _open_output(self) -> None:
        if self.result is not None:
            self._open_path(self.result.folder)

    def _open_report(self) -> None:
        if self.result is not None:
            self._open_path(self.result.report)

    @staticmethod
    def _open_local_path(path: Path) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))
