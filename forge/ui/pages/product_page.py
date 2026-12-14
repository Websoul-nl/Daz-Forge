from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QSignalBlocker, Qt, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QProgressBar, QPushButton, QScrollArea, QToolButton, QVBoxLayout, QWidget,
)

from forge import product_workflow
from forge.material_converter.character import UV_NAMES, PreparedTransfer
from forge.analyzer.scan_progress import ScanControl, ScanProgress
from forge.cancellation import Cancellation, OperationCancelled
from forge.character_conversion.prepare import ATLAS_PROFILES
from forge.library_setup import find_g9_library
from forge.pose_converter.converter import PoseConversionPreset
from forge.product_workflow import ProductExportResult, ProductInspection, TaskOption
from forge.settings import AppSettings
from forge.ui.theme import heading
from forge.ui.widgets.product_inventory import ProductInventory
from forge.ui.widgets.workflow import ExportDestination, PRODUCT_SOURCE, SourcePicker, send_zips_to_dim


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
        except OperationCancelled:
            self.cancelled.emit()
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.finished.emit(result)


class ProductPage(QWidget):
    busy_changed = Signal(bool)
    source_folder_selected = Signal(str)

    def __init__(
        self,
        *,
        settings: Callable[[], AppSettings] = AppSettings.defaults,
        prepared_transfer: Callable[[], PreparedTransfer] = lambda: None,
        token_registry_path: Path | None = None,
        path_opener: Callable[[Path], None] | None = None,
        workflow=None,
        open_setup: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)
        self._settings = settings
        self._prepared_transfer = prepared_transfer
        self._token_registry_path = token_registry_path
        self._open_path = path_opener or self._open_local_path
        self._workflow = workflow if workflow is not None else product_workflow
        self._open_setup = open_setup
        self._source: Path | None = None
        self.inspection: ProductInspection | None = None
        self.result: ProductExportResult | None = None
        self._thread: QThread | None = None
        self._blocked = False
        self._worker: ProductWorker | None = None
        self._operation = ""
        self._stop: Cancellation | None = None
        self._suggested_name = ""
        self._task_options: tuple[TaskOption, ...] = ()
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
        content.addWidget(heading("Full Product"))

        self.source_picker = SourcePicker(
            PRODUCT_SOURCE, self.set_source, busy=self.is_running,
            initial_folder=lambda: self._settings().last_product_folder,
        )
        self.source_label = self.source_picker.label
        self.browse_button = self.source_picker.browse
        self.inspect_button = QPushButton("Inspect Again")
        self.inspect_button.hide()
        self.stop_button = QPushButton("Stop")
        self.stop_button.setAccessibleName("Stop inspection")
        self.stop_button.setToolTip("Stop inspecting this product")
        self.stop_button.hide()
        self.source_picker.add_action(self.inspect_button)
        self.source_picker.add_action(self.stop_button)
        content.addWidget(self.source_picker)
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
        self.uv_combo = QComboBox()
        self.uv_combo.addItem("Choose source UV", None)
        for uv in UV_NAMES:
            self.uv_combo.addItem(uv, uv)
        self.include_pbr = QCheckBox("Also export PBRSkin")
        self.max_texture_quality = QCheckBox("Max quality (lossless PNG)")
        self.max_texture_quality.setToolTip("Use 8-bit PNG instead of quality-90 JPEG for color maps. Resolution stays the same.")
        form = QFormLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(7)
        form.addRow("&Mode", self.mode_combo)
        form.addRow("", self.identity_label)
        form.addRow("Product &name", self.name_edit)
        form.addRow(self.metadata_toggle)
        form.addRow(self.metadata_panel)
        form.addRow("Pose &target", self.pose_target)
        form.addRow("Source &UV", self.uv_combo)
        form.addRow(self.include_pbr)
        form.addRow(self.max_texture_quality)
        self._form = form
        editor_layout.addLayout(form)

        self.inventory = ProductInventory()
        self.inventory.currentItemChanged.connect(self._show_task_detail)
        self.task_detail = _label(wrap=True)
        self.task_detail.setProperty("forgeRole", "muted")
        self.setup_button = QPushButton()
        self.setup_button.hide()
        self._setup_profile = ""
        self.setup_button.clicked.connect(self._recover_setup)
        editor_layout.addWidget(heading("Product contents", section=True))
        editor_layout.addWidget(self.inventory)
        editor_layout.addWidget(self.task_detail)
        editor_layout.addWidget(self.setup_button, alignment=Qt.AlignmentFlag.AlignLeft)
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
        self.destination = ExportDestination(self._settings)
        self.output_edit = self.destination.override
        self.output_row = QWidget()
        self.output_row.setObjectName("productOutputRow")
        output_layout = QHBoxLayout(self.output_row)
        output_layout.setContentsMargins(0, 0, 0, 0)
        output_layout.addWidget(self.destination, 1)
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
        status_row = QHBoxLayout()
        status_row.addWidget(self.status, 1)
        self.cancel_export_button = QPushButton("Cancel")
        self.cancel_export_button.setAccessibleName("Cancel product export")
        self.cancel_export_button.hide()
        status_row.addWidget(self.cancel_export_button)
        footer_layout.addLayout(status_row)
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
        self.send_to_dim_button = QPushButton("Send ZIP to DIM")
        result_actions.addWidget(self.open_output_button)
        result_actions.addWidget(self.open_report_button)
        result_actions.addWidget(self.send_to_dim_button)
        result_actions.addStretch(1)
        result_layout.addLayout(result_actions)
        self.result_panel.hide()
        content.addWidget(self.result_panel)
        content.addStretch(1)

        self.inspect_button.clicked.connect(self.inspect_source)
        self.stop_button.clicked.connect(self._request_cancel)
        self.cancel_export_button.clicked.connect(self._request_cancel)
        self.metadata_toggle.toggled.connect(self._show_metadata)
        self.browse_image_button.clicked.connect(self._browse_image)
        self.mode_combo.currentIndexChanged.connect(self._mode_or_target_changed)
        self.pose_target.currentIndexChanged.connect(self._mode_or_target_changed)
        self.uv_combo.currentIndexChanged.connect(self._refresh_tasks)
        self.name_edit.textChanged.connect(self._update_export)
        self.store_edit.textChanged.connect(self._update_identity_preview)
        self.repack_token_edit.textChanged.connect(self._update_identity_preview)
        self.output_edit.textChanged.connect(self._update_export)
        self.export_button.clicked.connect(self.export_product)
        self.open_output_button.clicked.connect(self._open_output)
        self.open_report_button.clicked.connect(self._open_report)
        self.send_to_dim_button.clicked.connect(self._send_to_dim)

    def is_running(self) -> bool:
        return self._thread is not None

    def dragEnterEvent(self, event) -> None:
        self.source_picker.dragEnterEvent(event)

    def dropEvent(self, event) -> None:
        self.source_picker.dropEvent(event)

    def set_source(self, path: Path) -> bool:
        if self.is_running() or self._blocked or not PRODUCT_SOURCE.accepts(path):
            return False
        source = path.resolve()
        if source != self._source:
            self._retained = {}
            self.inspection = None
        self._source = source
        self.destination.set_source(source)
        self.source_picker.show_source(source)
        self.inspect_button.show()
        self.footer.show()
        if source.is_file():
            self.source_folder_selected.emit(str(source.parent))
        self.inspect_source()
        return True

    def _browse_image(self) -> None:
        start = self.image_edit.text().strip() or (str(self._source.parent) if self._source else "")
        file_name, _ = QFileDialog.getOpenFileName(self, "Select Product Image", start, "Images (*.png *.jpg *.jpeg)")
        if file_name:
            self.image_edit.setText(file_name)

    def _output_path(self) -> Path | None:
        return self.destination.path()

    def _mode(self) -> str:
        return self.mode_combo.currentData()

    def _preset(self) -> PoseConversionPreset:
        return self.pose_target.currentData() or PoseConversionPreset.G8_TO_G9

    def _show_metadata(self, expanded: bool) -> None:
        self.metadata_panel.setVisible(expanded)
        self.metadata_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self._update_identity_preview()

    def _show_diagnostics(self, expanded: bool) -> None:
        self.diagnostics.setVisible(expanded)
        self.diagnostics_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)

    def settings_changed(self, previous: AppSettings) -> None:
        settings = self._settings()
        self.destination.refresh()
        self._update_dim_action()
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
        with QSignalBlocker(self.inventory):
            self.inventory.clear()
            self.inventory.categories.clear()
        self.editor.hide()
        self.output_row.hide()
        self.scan_counter.clear()
        self.scan_counter.hide()
        self.export_button.setEnabled(False)
        self._clear_result()

    def inspect_source(self) -> None:
        if self._source is None or self.is_running() or self._blocked:
            return
        self._remember_edits()
        self._clear_inspection()
        source = self._source
        settings = self._settings()
        libraries = tuple(Path(root).expanduser() for root in settings.effective_libraries)
        cloud = settings.daz_connection.cloud_content if settings.daz_connection else ""
        catalog = {"cloud_content": Path(cloud)} if cloud else {}
        stop = Cancellation()
        self._start(
            "Inspection", "Inspecting product...",
            lambda progress, notify: self._workflow.inspect_product(
                source, libraries=libraries, progress=progress,
                control=ScanControl(notify=notify, cancelled=stop.requested),
                **catalog,
            ),
            stop=stop,
        )

    @Slot()
    def _request_cancel(self) -> None:
        if self._stop is not None and self.is_running():
            self._stop.request()
            self.stop_button.setEnabled(False)
            self.cancel_export_button.setEnabled(False)
            self.status.setText("Stopping inspection..." if self._operation == "Inspection" else "Cancelling export...")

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
                              uv=self.uv_combo.currentData(), include_pbr=self.include_pbr.isChecked(),
                              max_texture_quality=self.max_texture_quality.isChecked())

    def _apply_inspection(self, inspection: ProductInspection) -> None:
        self.inspection = inspection
        metadata = inspection.metadata
        edits, self._retained = self._retained, {}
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
        with QSignalBlocker(self.mode_combo), QSignalBlocker(self.pose_target):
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
        self._suggested_name = self._workflow.suggest_output_name(inspection, self._mode(), self._preset())
        self.name_edit.setText(edits.get("name", self._suggested_name))
        with QSignalBlocker(self.uv_combo):
            self.uv_combo.setCurrentIndex(max(0, self.uv_combo.findData(edits.get("uv"))))
        self.include_pbr.setChecked(edits.get("include_pbr", False))
        self.max_texture_quality.setChecked(edits.get("max_texture_quality", False))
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
        skins = self.inspection.skin_choices if mode == "convert" and self._preset() is PoseConversionPreset.G8_TO_G9 else ()
        needs_uv = any(choice.source is None for choice in skins)
        uv = self.uv_combo.currentData() if needs_uv else None
        calibration = product_workflow.local_shape_calibration(self._token_registry_path)
        shape_options = {"shape_calibration": calibration} if calibration else {}
        self._task_options = self._workflow.task_options(
            self.inspection, mode=mode, preset=self._preset(), skin=None,
            g9_library=find_g9_library(self._settings().effective_libraries) if skins else None, uv=uv,
            prepared_transfer=self._prepared_transfer() if skins else None,
            **shape_options,
        )
        options = {option.key: option for option in self._task_options}
        skin_option = options.get("skin")
        self._setup_profile = getattr(skin_option, "setup_profile", "") or ""
        recovery = getattr(skin_option, "setup_action", "")
        self.setup_button.setVisible(bool(self._open_setup and recovery))
        profile = ATLAS_PROFILES.get(self._setup_profile)
        self.setup_button.setText(f"Prepare {profile.label}" if profile else "Open Setup")
        with QSignalBlocker(self.inventory):
            self.inventory.show_product(self.inspection, self._task_options)
        self._show_task_detail()

        poses = options.get("poses")
        self._form.setRowVisible(self.pose_target, bool(poses and poses.count and self.pose_target.count() > 1))
        self._form.setRowVisible(self.uv_combo, needs_uv)
        self.uv_combo.setItemText(0, "Choose UV for unlabelled presets" if len(skins) > 1 else "Choose source UV")
        self._form.setRowVisible(self.include_pbr, bool(skin_option and skin_option.can_export_pbr))
        self._form.setRowVisible(self.max_texture_quality, bool(mode == "convert" and skin_option and skin_option.count))
        self._update_export()

    def _show_task_detail(self) -> None:
        text = self.inventory.current_note()
        self.task_detail.setText(text)
        self.task_detail.setVisible(bool(text))

    def _ready_tasks(self) -> tuple[str, ...]:
        return tuple(option.key for option in self._task_options if option.ready)

    def _update_export(self) -> None:
        self.export_button.setText("Package as-is" if self._mode() == "repack" else "Export Product")
        self.export_button.setEnabled(
            not self.is_running() and not self._blocked and self.inspection is not None and bool(self.name_edit.text().strip())
            and bool(self._ready_tasks()) and not any(option.requires_setup for option in self._task_options)
            and self._output_path() is not None
        )
        self._update_identity_preview()

    def _recover_setup(self) -> None:
        if self._open_setup is not None:
            self._open_setup(self._setup_profile)

    def _request(self):
        tasks = self._ready_tasks()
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
            include_pbr="skin" in tasks and not self.include_pbr.isHidden() and self.include_pbr.isChecked(),
            uv=self.uv_combo.currentData() if "skin" in tasks and not self.uv_combo.isHidden() else None,
            max_texture_quality="skin" in tasks and self.max_texture_quality.isChecked(),
        )

    def _update_identity_preview(self) -> None:
        if not self.metadata_toggle.isChecked() or self.inspection is None:
            return
        preview = getattr(self._workflow, "preview_install_identities", None)
        if preview is None:
            return
        tasks = self._ready_tasks()
        if not tasks or not self.name_edit.text().strip():
            self.install_preview.clear()
            return
        try:
            items = preview(self.inspection, replace(self._request(), tasks=tasks), self._token_registry_path)
        except (OSError, ValueError) as exc:
            self.install_preview.setText(str(exc))
            return
        self.install_preview.setText("\n".join(
            f'{item["product_name"]}: {item["store_id"]} / {item["product_token"]}'
            for item in items
        ))

    def export_product(self) -> None:
        if self.inspection is None or self.is_running() or self._blocked:
            return
        self._refresh_tasks()
        if not self.export_button.isEnabled():
            return
        inspection = self.inspection
        request = self._request()
        output = self._output_path()
        settings = self._settings()
        g9_library = find_g9_library(settings.effective_libraries) if "skin" in request.tasks else None
        prepared_transfer = self._prepared_transfer() if "skin" in request.tasks else None
        studio_options = ({"studio": Path(settings.daz_connection.profile.executable)}
                          if "skin" in request.tasks and settings.daz_connection else {})
        self._clear_result()
        stop = Cancellation()
        self._start(
            "Export", "Exporting product...",
            lambda progress, _: self._workflow.export_product(
                inspection, request, output_dir=output, g9_library=g9_library,
                token_registry_path=self._token_registry_path, progress=progress, prepared_transfer=prepared_transfer,
                control=ScanControl(cancelled=stop.requested), **studio_options,
            ),
            stop=stop,
        )

    def _start(self, operation: str, message: str, work: Callable, *, stop: Cancellation | None = None) -> None:
        self._operation = operation
        self._stop = stop
        self._thread = thread = QThread(self)
        self._worker = worker = ProductWorker(work)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._progress_message)
        worker.scan_progress.connect(self._on_scan_progress)
        worker.finished.connect(self._finished)
        worker.failed.connect(self._failed)
        worker.cancelled.connect(self._operation_cancelled)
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
                self._operation_cancelled()
                return
            self._apply_inspection(result)
            self.scan_counter.setText(f"{len(result.scan.files):,} files in product")
            self.scan_counter.show()
        elif self._operation == "Send to DIM":
            self.status.setText(f"Sent {result} ZIP file(s) to DIM downloads.")
        else:
            self.result = result
            labels = {option.key: option.label for option in self._task_options}
            outcomes = "\n".join(
                f"{labels.get(item.key, item.key)}: {item.status} - {item.message}" for item in result.outcomes
            )
            self.result_text.setText(f"{result.folder}\n{outcomes}".rstrip())
            self.result_panel.show()
            self._update_dim_action()
            self.status.setText(
                "Export finished with items to review" if any(item.status == "Needs review" for item in result.outcomes)
                else "Export complete"
            )

    @Slot(str)
    def _failed(self, message: str) -> None:
        self.stop_button.setEnabled(False)
        self.cancel_export_button.setEnabled(False)
        self.status.setText(f"{self._operation} failed: {message}")

    def _stop_requested(self) -> bool:
        return self._stop is not None and self._stop.requested()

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
    def _operation_cancelled(self) -> None:
        message = ("Inspection stopped. No partial result was kept." if self._operation == "Inspection"
                   else "Export cancelled. No new files were published.")
        self.status.setText(message)

    @Slot()
    def _thread_done(self) -> None:
        self._thread = None
        self._worker = None
        self._stop = None
        self._set_running(False)

    def _set_running(self, running: bool) -> None:
        self.browse_button.setEnabled(not running)
        self.inspect_button.setEnabled(not running)
        scanning = running and self._operation == "Inspection"
        self.stop_button.setEnabled(scanning)
        self.stop_button.setVisible(scanning)
        cancellable_export = running and self._operation == "Export"
        self.cancel_export_button.setEnabled(cancellable_export)
        self.cancel_export_button.setVisible(cancellable_export)
        self.editor.setEnabled(not running)
        self.destination.setEnabled(not running)
        self._update_dim_action()
        self.progress.setVisible(running)
        self._update_export()
        self.busy_changed.emit(running)

    def set_blocked(self, blocked: bool) -> None:
        self._blocked = blocked
        editable = not blocked and not self.is_running()
        self.source_picker.setEnabled(not blocked)
        self.browse_button.setEnabled(editable)
        self.inspect_button.setEnabled(editable)
        self.destination.setEnabled(editable)
        self.setup_button.setEnabled(editable)
        self._update_export()
        self._update_dim_action()

    def _dim_zips(self) -> tuple[Path, ...]:
        return tuple(path for outcome in self.result.outcomes for path in outcome.files
                     if path.suffix.casefold() == ".zip") if self.result else ()

    def _update_dim_action(self) -> None:
        zips = self._dim_zips()
        self.send_to_dim_button.setVisible(bool(zips))
        self.send_to_dim_button.setText("Send ZIPs to DIM" if len(zips) > 1 else "Send ZIP to DIM")
        available = bool(self._settings().dim_downloads_folder.strip())
        self.send_to_dim_button.setEnabled(available and not self.is_running() and not self._blocked)
        self.send_to_dim_button.setToolTip("" if available else "Set the DIM downloads folder in Settings.")

    def _send_to_dim(self) -> None:
        folder = configured_path(self._settings().dim_downloads_folder)
        zips = self._dim_zips()
        if folder is None or not zips or self.is_running() or self._blocked:
            return

        self._start("Send to DIM", "Sending ZIPs to DIM downloads...",
                    lambda progress, _: send_zips_to_dim(zips, folder, progress))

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
