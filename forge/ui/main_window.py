from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, replace
import json
from pathlib import Path
import re
from threading import Event
from typing import Any, Callable
from uuid import uuid4

from PySide6.QtCore import QObject, QSize, Qt, QThread, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QKeySequence, QPainter, QPixmap, QShortcut, QTextCharFormat, QTextCursor
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from forge.analyzer.inference import infer_metadata
from forge.analyzer.inference import InferenceResult
from forge.analyzer.inventory import classify_inventory
from forge.analyzer.inventory import InventoryResult
from forge.analyzer.model_provider import (
    LMStudioProvider,
    MetadataSuggestionProvider,
    ModelSuggestionResult,
    OllamaProvider,
    build_model_packet,
    request_model_suggestions,
)
from forge.analyzer.review_contract import build_review_contract, contract_to_dict
from forge.analyzer.source import SourceScan, read_source_file, scan_source, source_snapshot
from forge.analyzer.support import SupportParseError, parse_support_metadata
from forge.character_conversion.daz_environment import (
    custom_daz_profile, daz_profiles, is_temporary_forge_profile, merge_libraries, probe_daz_environment,
)
from forge.character_conversion.prepare import (
    ANATOMY_JOIN_RECIPE, FEMALE_ANATOMY_JOIN_RECIPE, ATLAS_PROFILES, SIZES, PrepareCancelled, active_transfer,
    prepare_transfer, prepared_transfers, resolution_cache,
)
from forge.library_setup import check_setup
from forge.packager.dim import build_dim_package
from forge.pose_converter.converter import PoseConversionPreset
from forge.pose_converter.product import build_converted_pose_dim_package
from forge.product_tokens import (
    ProductTokenRegistryError,
    load_product_token_registry,
    record_product_token_build,
    resolve_product_token,
    source_identity_from_path,
)
from forge.settings import AppSettings, StoreSettings, load_store_catalog, save_settings, upsert_store
from forge.ui.delegates import CONTENT_TYPE_OPTIONS, CompactLineEditDelegate, SearchableComboDelegate
from forge.ui.pages.dim_packager_page import DimPackagerPage
from forge.ui.pages.character_conversion_page import CharacterConversionPage
from forge.ui.pages.pose_converter_page import PoseConverterPage
from forge.ui.pages.product_page import ProductPage, ProductWorker
from forge.ui.setup_wizard import DazSetupWorker, SetupWizard
from forge.ui.tool_help import open_tool_help
from forge.ui.review_model import ReviewTableModel
from forge.ui.theme import apply_native_frame, heading, set_status_tone, stylesheet
from forge.ui.widgets.workflow import DIM_SOURCE, POSE_SOURCE, send_zips_to_dim


class AnalysisWorker(QObject):
    progress = Signal(str)
    deterministic_finished = Signal(dict)
    finished = Signal(dict)
    failed = Signal(str)

    def __init__(
        self, source: Path, provider: MetadataSuggestionProvider | None = None,
        extra_libraries: tuple[Path, ...] = (),
    ) -> None:
        super().__init__()
        self.source = source
        self.provider = provider
        self.extra_libraries = extra_libraries

    @Slot()
    def run(self) -> None:
        try:
            context = _analyze_source_context(self.source, progress=self.progress.emit, extra_libraries=self.extra_libraries)
            if self.provider is None:
                self.finished.emit(_build_analysis_payload(context, progress=self.progress.emit))
                return
            self.deterministic_finished.emit(_build_analysis_payload(context, progress=self.progress.emit))
            model_result = _request_model_result(self.provider, context, progress=self.progress.emit)
            self.finished.emit(_build_analysis_payload(context, model_result, progress=self.progress.emit))
        except Exception as exc:
            self.failed.emit(str(exc))


@dataclass(frozen=True)
class AnalysisContext:
    scan: SourceScan
    inventory: InventoryResult
    inference: InferenceResult
    source_selection: str
    source_snapshot: str


class ModelSuggestionDialog(QDialog):
    def __init__(self, diffs: list[dict[str, Any]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Model Suggestions")
        self.resize(720, 420)
        self.diff_list = QListWidget()
        for diff in diffs:
            item = QListWidgetItem(_model_diff_label(diff))
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            if _is_blocked_model_diff(diff):
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                item.setToolTip("; ".join(diff.get("risk_reasons", [])))
            item.setData(Qt.ItemDataRole.UserRole, diff)
            self.diff_list.addItem(item)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText("Apply Checked")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Choose which model suggestions to copy into the grid."))
        layout.addWidget(self.diff_list, 1)
        layout.addWidget(buttons)

    def selected_diffs(self) -> list[dict[str, Any]]:
        selected = []
        for index in range(self.diff_list.count()):
            item = self.diff_list.item(index)
            if item.checkState() == Qt.CheckState.Checked:
                selected.append(deepcopy(item.data(Qt.ItemDataRole.UserRole)))
        return selected


_ALL_ATLAS_PROFILES = "all"


@dataclass(frozen=True)
class AtlasPreparationResult:
    size: int
    requested: tuple[str, ...]
    completed: dict[str, Path]
    errors: dict[str, str]
    stopped: bool


class PrepareWorker(QObject):
    progress = Signal(str)
    finished = Signal(object)

    def __init__(self, libraries, settings_file, size, stop, profile, studio=None):
        super().__init__()
        self.args = libraries, settings_file, size, stop
        self.profiles = tuple(ATLAS_PROFILES) if profile == _ALL_ATLAS_PROFILES else (profile,)
        self.studio = studio

    @Slot()
    def run(self):
        _, _, size, stop = self.args
        completed, errors = {}, {}
        stopped = False
        total = len(self.profiles)
        for index, profile in enumerate(self.profiles, 1):
            if index > 1 and stop.is_set():
                stopped = True
                break
            spec = ATLAS_PROFILES[profile]
            prefix = f"{index}/{total} | {spec.label}: " if total > 1 else ""
            self.progress.emit(f"{prefix}Preparing {size // 1024}K atlas...")
            options = {"studio": self.studio} if self.studio and spec.gender == "Female" else {}
            try:
                completed[profile] = prepare_transfer(
                    *self.args, progress=lambda message: self.progress.emit(prefix + message), profile=profile, **options,
                )
            except PrepareCancelled:
                stopped = True
                break
            except Exception as exc:
                errors[profile] = str(exc)
        self.finished.emit(AtlasPreparationResult(size, self.profiles, completed, errors, stopped))


class SettingsPage(QWidget):
    busy_changed = Signal(bool)
    prepared = Signal()
    daz_connected = Signal(object)

    def __init__(
        self,
        settings: AppSettings,
        stores: list[StoreSettings],
        settings_file: Path,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._stores = stores
        self._settings_file = settings_file
        self._thread = None
        self._blocked = False
        self._worker = None
        self._stop = None
        self._prep_errors = {}
        self._setup_thread = self._setup_worker = None
        self._connection = settings.daz_connection
        self._settings = settings
        self._reported_busy = False
        self.setup_wizard_completed = settings.setup_wizard_completed
        self.suppress_wizard = QCheckBox("Don't show the setup wizard at startup")
        self.suppress_wizard.setChecked(settings.suppress_setup_wizard)
        self.run_wizard_button = QPushButton("Run Setup Wizard")

        self.content_libraries_list = QListWidget()
        self.content_libraries_list.addItems(settings.content_libraries)
        self.content_libraries_list.setMinimumHeight(88)
        self.content_libraries_list.setMaximumHeight(112)
        self.add_content_library_button = QPushButton("Add...")
        self.remove_content_library_button = QPushButton("Remove")
        self.remove_content_library_button.setEnabled(False)
        self.add_content_library_button.clicked.connect(self._add_content_library)
        self.remove_content_library_button.clicked.connect(self._remove_content_library)
        self.content_libraries_list.currentRowChanged.connect(
            lambda row: self.remove_content_library_button.setEnabled(row >= 0)
        )
        self.check_setup_button = QPushButton("Check Setup")
        self.check_setup_button.clicked.connect(self._show_setup_report)
        self.daz_profile = QComboBox()
        self.daz_profile.setAccessibleName("DAZ Studio instance")
        self.daz_profile.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.daz_profile.setMinimumContentsLength(20)
        profiles = list(daz_profiles())
        saved_profile = self._connection.profile if self._connection else None
        if saved_profile and is_temporary_forge_profile(saved_profile.settings_source):
            saved_profile = None
        self._custom_daz_executable = saved_profile.executable if saved_profile and saved_profile.custom else ""
        if saved_profile and not saved_profile.custom and saved_profile not in profiles:
            profiles.append(saved_profile)
        for profile in profiles:
            self.daz_profile.addItem(profile.label, profile)
        self._custom_daz_index = self.daz_profile.count()
        self.daz_profile.addItem("Custom executable")
        self.daz_profile.addItem("Manual libraries", None)
        if saved_profile:
            self.daz_profile.setCurrentIndex(self._custom_daz_index if saved_profile.custom
                                             else profiles.index(saved_profile))
        elif settings.content_libraries:
            self.daz_profile.setCurrentIndex(self.daz_profile.count() - 1)
        self.daz_executable = QLineEdit()
        self.daz_executable.setAccessibleName("DAZ Studio executable")
        self.daz_executable.setPlaceholderText("Path to the DAZ Studio executable")
        self.daz_executable.textEdited.connect(self._set_custom_daz_executable)
        self.daz_executable_browse = QPushButton("Browse...")
        self.daz_executable_browse.setAccessibleName("Browse for DAZ Studio executable")
        self.daz_executable_browse.clicked.connect(self._browse_daz_executable)
        self.daz_status = QLabel()
        self.daz_status.setWordWrap(True)
        self.daz_status.setProperty("forgeRole", "muted")
        self.daz_profile.currentIndexChanged.connect(self._daz_selection_changed)
        self._daz_selection_changed()
        self.library_info = QLabel(
            "<p><b>What to add:</b> DAZ content library roots, the folders that contain "
            "<code>data</code>, <code>People</code>, or <code>Runtime</code>. Add each root once, "
            "even if it holds several generations.</p>"
            "<p><b>Installed products:</b> Forge uses these folders to find the presets, textures, "
            "and other files referenced by a product DSX.</p>"
            "<p><b>Starter Essentials:</b> Add the library with Genesis 8 or 8.1 for the source "
            "figures you work with, and Genesis 9 for G9 skin conversion. "
            "<b>Prepare Forge</b> uses the selected base meshes and UV sets, plus the matching "
            "stock Genesis 8 clone for G9. The Genesis 8.1 legacy options also need the "
            "matching Genesis 8 mesh and UV set.</p>"
            "<p><b>Optional:</b> Anatomical Elements can be in any listed library. "
            "<b>Check Setup</b> reports what it finds. Prepare Forge includes the matching "
            "graft lookup when both source and Genesis 9 assets are installed.</p>"
        )
        self.library_info.setTextFormat(Qt.TextFormat.RichText)
        self.library_info.setWordWrap(True)
        self.library_info.setFixedWidth(460)
        self.library_info.setContentsMargins(14, 8, 14, 8)
        self.library_info_button = QToolButton()
        self.library_info_button.setAccessibleName("Library requirements")
        self.library_info_button.setToolTip("Which libraries Forge needs")
        self.library_info_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.library_info_button.setIconSize(QSize(16, 16))
        info_icon = _library_info_icon()
        self.library_info_button.setIcon(info_icon)
        if info_icon.isNull():
            self.library_info_button.setText("Info")
        self.library_info_popup = QMenu(self.library_info_button)
        help_item = QWidgetAction(self.library_info_popup)
        help_item.setDefaultWidget(self.library_info)
        self.library_info_popup.addAction(help_item)
        self.library_info_button.clicked.connect(self._show_library_info)
        self.setup_dialog = QDialog(self)
        self.setup_dialog.setWindowTitle("Setup results")
        self.setup_dialog.setWindowModality(Qt.WindowModality.WindowModal)
        self.setup_dialog.resize(780, 560)
        self.setup_report = QTextEdit()
        self.setup_report.setReadOnly(True)
        self.setup_report.setAccessibleName("Detected DAZ assets")
        report_layout = QVBoxLayout(self.setup_dialog)
        report_layout.setContentsMargins(18, 16, 18, 16)
        report_layout.addWidget(heading("Setup results"))
        report_layout.addWidget(self.setup_report, 1)
        report_buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        copy_report = report_buttons.addButton("Copy Report", QDialogButtonBox.ButtonRole.ActionRole)
        copy_report.clicked.connect(lambda: QApplication.clipboard().setText(self.setup_report.toPlainText()))
        report_buttons.rejected.connect(self.setup_dialog.reject)
        self.setup_dialog.finished.connect(lambda _: self.check_setup_button.setFocus())
        report_layout.addWidget(report_buttons)
        self.prepare_profile = QComboBox()
        self.prepare_profile.setAccessibleName("Atlas base figure and UV layout")
        for key, profile in ATLAS_PROFILES.items():
            self.prepare_profile.addItem(profile.label, key)
        self.prepare_profile.addItem("All profiles", _ALL_ATLAS_PROFILES)
        self.prepare_profile.setToolTip("All profiles prepares every figure and UV layout at the selected resolution.")
        self.prepare_size = QComboBox()
        self.prepare_size.setAccessibleName("Atlas resolution")
        self.prepare_size.setToolTip("One resolution per profile is enough. The other size is used when this one is unavailable.")
        for size in SIZES:
            self.prepare_size.addItem(f"{size // 1024}K", size)
        self.prepare_size.setCurrentIndex(self.prepare_size.findData(settings.prepared_uv_size))
        self.prepare_button = QPushButton("Prepare Forge")
        self.stop_prepare_button = QPushButton("Stop")
        self.stop_prepare_button.hide()
        self.stop_prepare_button.clicked.connect(self.stop_prepare)
        self.prepare_status = QLabel()
        self.prepare_status.setTextFormat(Qt.TextFormat.PlainText)
        self.prepare_status.setWordWrap(True)
        self.atlas_status = QLabel()
        self.atlas_status.setAccessibleName("Atlas preparation status")
        self.atlas_status.setWordWrap(True)
        self.check_prep_button = QPushButton("Check Prep")
        self.check_prep_button.setToolTip("Show prepared atlases and optional graft status for every profile.")
        self.check_prep_button.clicked.connect(self._show_atlas_report)
        self.atlas_info_button = QToolButton()
        self.atlas_info_button.setAccessibleName("Atlas backup locations")
        self.atlas_info_button.setToolTip("Atlas and backup locations")
        self.atlas_info_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.atlas_info_button.setIcon(info_icon)
        self.atlas_info_button.setIconSize(QSize(16, 16))
        if info_icon.isNull():
            self.atlas_info_button.setText("Info")
        self.atlas_info_button.clicked.connect(self._show_atlas_locations)
        self.prepare_profile.currentIndexChanged.connect(self._prepare_selection_changed)
        self.prepare_size.currentIndexChanged.connect(self._prepare_selection_changed)
        self.save_status = QLabel()
        self.save_status.setTextFormat(Qt.TextFormat.PlainText)
        self.save_status.setWordWrap(True)
        self._show_prepared_status()
        self.dim_downloads_folder_edit = QLineEdit(settings.dim_downloads_folder)
        self.default_output_folder_edit = QLineEdit(settings.default_output_folder)
        self.default_store_combo = QComboBox()
        self.default_store_combo.setEditable(True)
        self.default_store_combo.addItems([store.display_name for store in stores])
        self.default_store_combo.setCurrentText(settings.default_store.display_name)
        self.default_store_prefix_edit = QLineEdit(settings.default_store.dim_prefix)
        self.next_product_number_edit = QLineEdit(str(settings.next_product_number))
        self.lm_studio_base_url_edit = QLineEdit(settings.lm_studio_base_url)
        self.ollama_base_url_edit = QLineEdit(settings.ollama_base_url)

        self.default_store_combo.currentTextChanged.connect(self._default_store_changed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        body = QWidget()
        content = QVBoxLayout(body)
        content.setContentsMargins(24, 18, 24, 18)
        content.setSpacing(11)
        scroll.setWidget(body)
        layout.addWidget(scroll)
        content.addWidget(heading("Settings"))
        setup_row = QHBoxLayout()
        setup_row.addWidget(heading("Setup & libraries", section=True), 1)
        setup_row.addWidget(self.run_wizard_button)
        content.addLayout(setup_row)
        content.addWidget(self.suppress_wizard)
        connection_row = QHBoxLayout()
        connection_row.addWidget(self.daz_profile, 1)
        connection_row.addWidget(self.check_setup_button)
        content.addLayout(connection_row)
        executable_row = QHBoxLayout()
        executable_label = QLabel("Executable")
        executable_label.setBuddy(self.daz_executable)
        executable_row.addWidget(executable_label)
        executable_row.addWidget(self.daz_executable, 1)
        executable_row.addWidget(self.daz_executable_browse)
        content.addLayout(executable_row)
        content.addWidget(self.daz_status)
        content.addSpacing(4)
        prep_heading = QHBoxLayout()
        prep_heading.addWidget(heading("Genesis 9 atlas preparation", section=True))
        prep_heading.addStretch(1)
        prep_heading.addWidget(self.check_prep_button)
        self.preparation_section = QWidget()
        prep_layout = QVBoxLayout(self.preparation_section)
        prep_layout.setContentsMargins(0, 0, 0, 0)
        prep_layout.addLayout(prep_heading)
        prepare = QHBoxLayout()
        prepare.addWidget(self.prepare_profile)
        prepare.addWidget(self.prepare_size)
        prepare.addWidget(self.prepare_button)
        prepare.addWidget(self.stop_prepare_button)
        self.prepare_status.setProperty("forgeRole", "muted")
        prepare.addStretch()
        prep_layout.addLayout(prepare)
        readiness = QHBoxLayout()
        readiness.addWidget(self.atlas_status, 1)
        readiness.addWidget(self.atlas_info_button)
        prep_layout.addLayout(readiness)
        prep_layout.addWidget(self.prepare_status)
        content.addWidget(self.preparation_section)
        self.scroll = scroll
        content.addSpacing(4)
        content.addWidget(heading("Exports", section=True))
        form = QFormLayout()
        form.setHorizontalSpacing(12)
        form.addRow("Export folder", self._path_row(self.default_output_folder_edit, "Select Default Export Folder"))
        self._set_field_help(form, self.default_output_folder_edit, "Default destination for new Forge exports.")
        form.addRow("DIM downloads", self._path_row(self.dim_downloads_folder_edit, "Select DIM Downloads Folder"))
        self._set_field_help(form, self.dim_downloads_folder_edit,
                             "Use DIM's existing Downloads folder. Forge only uses it for Send ZIP to DIM.")
        content.addLayout(form)
        advanced_button = self.advanced_button = QToolButton()
        advanced_button.setText("Advanced settings")
        advanced_button.setCheckable(True)
        advanced_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        advanced_button.setArrowType(Qt.ArrowType.RightArrow)
        advanced_panel = QWidget()
        advanced_panel.hide()
        advanced = QFormLayout(advanced_panel)
        advanced.setContentsMargins(0, 0, 0, 0)
        advanced.setHorizontalSpacing(12)
        advanced.setVerticalSpacing(8)
        advanced_button.toggled.connect(advanced_panel.setVisible)
        advanced_button.toggled.connect(
            lambda open_: advanced_button.setArrowType(Qt.ArrowType.DownArrow if open_ else Qt.ArrowType.RightArrow)
        )
        manual_heading = QWidget()
        manual_row = QHBoxLayout(manual_heading)
        manual_row.setContentsMargins(0, 0, 0, 0)
        manual_row.addWidget(heading("Manual libraries", section=True))
        manual_row.addWidget(self.library_info_button)
        manual_row.addStretch(1)
        advanced.addRow(manual_heading)
        advanced.addRow(self._content_libraries_row())
        advanced.addRow(heading("Packaging", section=True))
        advanced.addRow("Default store", self.default_store_combo)
        self._set_field_help(advanced, self.default_store_combo, "Store used when a new package has no original store.")
        advanced.addRow("DIM prefix", self.default_store_prefix_edit)
        self._set_field_help(advanced, self.default_store_prefix_edit, "Prefix used in DIM package filenames.")
        advanced.addRow("Next product number", self.next_product_number_edit)
        self._set_field_help(advanced, self.next_product_number_edit, "Starting number for locally assigned product IDs.")
        advanced.addRow(heading("Model providers", section=True))
        advanced.addRow("LM Studio URL", self.lm_studio_base_url_edit)
        self._set_field_help(advanced, self.lm_studio_base_url_edit, "Server address for optional LM Studio suggestions.")
        advanced.addRow("Ollama URL", self.ollama_base_url_edit)
        self._set_field_help(advanced, self.ollama_base_url_edit, "Server address for optional Ollama suggestions.")
        content.addWidget(advanced_button, alignment=Qt.AlignmentFlag.AlignLeft)
        content.addWidget(advanced_panel)
        content.addStretch()
        footer = QWidget()
        footer.setProperty("forgeSurface", "bar")
        actions = QHBoxLayout(footer)
        actions.setContentsMargins(24, 9, 24, 9)
        actions.addWidget(self.save_status, 1)
        self.revert_button = QPushButton("Revert")
        self.save_button = QPushButton("Save")
        self.save_button.setProperty("forgeAction", "primary")
        actions.addWidget(self.revert_button)
        actions.addWidget(self.save_button)
        layout.addWidget(footer)

    def to_settings(self) -> AppSettings:
        store_name = self.default_store_combo.currentText().strip()
        matching_store = self._matching_store(store_name)
        return replace(
            self._settings,
            default_store=StoreSettings(
                display_name=store_name,
                store_id=matching_store.store_id if matching_store is not None else store_name,
                dim_prefix=self.default_store_prefix_edit.text().strip(),
            ),
            next_product_number=int(self.next_product_number_edit.text().strip()),
            lm_studio_base_url=self.lm_studio_base_url_edit.text().strip(),
            ollama_base_url=self.ollama_base_url_edit.text().strip(),
            default_output_folder=self.default_output_folder_edit.text().strip(),
            dim_downloads_folder=self.dim_downloads_folder_edit.text().strip(),
            content_libraries=self._content_library_paths(),
            daz_connection=self._active_daz_connection(),
            prepared_uv_size=self.prepare_size.currentData(),
            setup_wizard_completed=self.setup_wizard_completed,
            suppress_setup_wizard=self.suppress_wizard.isChecked(),
        )

    def _content_library_paths(self) -> tuple[str, ...]:
        return tuple(self.content_libraries_list.item(index).text()
                     for index in range(self.content_libraries_list.count()))

    def apply_connection(self, connection) -> None:
        self._connection = connection
        if connection is None:
            self.daz_profile.setCurrentIndex(self.daz_profile.count() - 1)
        elif connection.profile.custom:
            self._custom_daz_executable = connection.profile.executable
            self.daz_profile.setCurrentIndex(self._custom_daz_index)
        else:
            index = self.daz_profile.findData(connection.profile)
            if index < 0:
                index = self._custom_daz_index
                self.daz_profile.insertItem(index, connection.profile.label, connection.profile)
                self._custom_daz_index += 1
            self.daz_profile.setCurrentIndex(index)
        self._daz_selection_changed()

    def _active_daz_connection(self):
        return self._connection if self._using_custom_daz() or self.daz_profile.currentData() is not None else None

    def _using_custom_daz(self) -> bool:
        return self.daz_profile.currentIndex() == self._custom_daz_index

    def _daz_selection_changed(self) -> None:
        profile = self.daz_profile.currentData()
        if self._using_custom_daz():
            path = self._custom_daz_executable
        else:
            path = profile.executable if profile else ""
        if self.daz_executable.text() != path:
            self.daz_executable.setText(path)
        self._update_daz_status()

    def _set_custom_daz_executable(self, path: str) -> None:
        self._custom_daz_executable = path
        if not self._using_custom_daz():
            self.daz_profile.setCurrentIndex(self._custom_daz_index)
        else:
            self._update_daz_status()

    def _browse_daz_executable(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Locate DAZ Studio", self.daz_executable.text().strip().strip('"'),
            "DAZ Studio executable (DAZStudio.exe DAZStudio)",
        )
        if path:
            self.daz_executable.setText(path)
            self._set_custom_daz_executable(path)

    def _custom_daz_linked(self) -> bool:
        profile = self._connection.profile if self._connection else None
        return bool(profile and profile.custom
                    and profile.executable == self._custom_daz_executable.strip().strip('"'))

    def _update_daz_status(self) -> None:
        profile = self.daz_profile.currentData()
        custom = self._using_custom_daz()
        linked = self._custom_daz_linked() if custom else self._connection is not None and self._connection.profile == profile
        manual = not custom and profile is None
        self.check_setup_button.setText("Check Setup" if linked or manual else "Connect")
        if linked:
            self.daz_status.setText(f"Connected | {len(self._connection.libraries)} mapped libraries")
        elif manual:
            self.daz_status.setText("Manual libraries")
        else:
            self.daz_status.setText("Not connected")

    @staticmethod
    def _set_field_help(form: QFormLayout, widget: QWidget, text: str) -> None:
        widget.setToolTip(text)
        widget.setAccessibleDescription(text)
        field = widget if form.labelForField(widget) is not None else widget.parentWidget()
        label = form.labelForField(field)
        if label is not None:
            label.setToolTip(text)
            label.setAccessibleDescription(text)
            label.setBuddy(widget)

    def _show_library_info(self) -> None:
        button = self.library_info_button
        self.library_info_popup.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def _show_setup_report(self) -> None:
        if self._setup_thread is not None or self._thread is not None:
            return
        profile = self.daz_profile.currentData()
        if self._using_custom_daz():
            try:
                profile = custom_daz_profile(self._custom_daz_executable)
            except (OSError, RuntimeError, ValueError) as exc:
                self.daz_status.setText(str(exc))
                self.daz_executable.setFocus()
                return
        if profile is None:
            self._format_setup_report(check_setup(self._content_library_paths()))
        else:
            self._format_setup_report("Checking DAZ Studio...")
            self._setup_thread = thread = QThread(self)
            self._setup_worker = worker = DazSetupWorker(profile, probe_daz_environment)
            worker.moveToThread(thread)
            thread.started.connect(worker.run)
            worker.finished.connect(self._setup_finished)
            worker.finished.connect(thread.quit)
            thread.finished.connect(worker.deleteLater)
            thread.finished.connect(self._setup_thread_done)
            thread.finished.connect(thread.deleteLater)
            self._update_prepare_controls()
            thread.start()
        self.setup_dialog.open()
        apply_native_frame(self.setup_dialog)

    @Slot(object, str)
    def _setup_finished(self, result, error: str) -> None:
        if result is None:
            self._format_setup_report("DAZ Studio check failed:\n" + error)
            self.daz_status.setText("Check failed | Previous settings kept" if self._connection else "Check failed")
            return
        self._connection = result.connection
        if self._connection.profile.custom:
            self._custom_daz_executable = self._connection.profile.executable
            self.daz_executable.setText(self._custom_daz_executable)
        self._format_setup_report(result.report)
        self._update_daz_status()
        self.daz_connected.emit(result.connection)

    @Slot()
    def _setup_thread_done(self) -> None:
        self._setup_thread = self._setup_worker = None
        self._update_prepare_controls()

    def _format_setup_report(self, report: str) -> None:
        self.setup_report.setPlainText(report)
        colors = {"found": "#73d6a0", "not found": "#ff8b89", "partial": "#eac56c"}
        document = self.setup_report.document()
        cursor = QTextCursor(document)
        block = document.begin()
        while block.isValid():
            label, separator, value = block.text().partition(": ")
            status = value.partition(" (")[0]
            if not label.startswith(" ") and (color := colors.get(status.casefold())):
                start = block.position() + len(label) + len(separator)
                cursor.setPosition(start)
                cursor.setPosition(start + len(status), QTextCursor.MoveMode.KeepAnchor)
                style = QTextCharFormat()
                style.setForeground(QColor(color))
                cursor.mergeCharFormat(style)
            block = block.next()
        self.setup_report.moveCursor(QTextCursor.MoveOperation.Start)

    def _show_prepared_status(self) -> None:
        profile = self.prepare_profile.currentData()
        if profile == _ALL_ATLAS_PROFILES:
            count = sum(any(active_transfer(self._settings_file, size, key) for size in SIZES)
                        for key in ATLAS_PROFILES)
            total = len(ATLAS_PROFILES)
            text = f"{count} of {total} profiles ready"
            tone = "ready" if count == total else "review" if count else "missing"
        else:
            sizes = [size for size in SIZES if active_transfer(self._settings_file, size, profile)]
            if not sizes:
                text, tone = "No atlas prepared for this profile", "missing"
            else:
                text = "Ready at " + " and ".join(f"{size // 1024}K" for size in sizes)
                preferred = self.prepare_size.currentData()
                if preferred not in sizes:
                    text += f" (used instead of {preferred // 1024}K)"
                tone = "ready"
        self.atlas_status.setText(text)
        set_status_tone(self.atlas_status, tone)

    def _show_atlas_report(self) -> None:
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("Atlas preparation status")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.resize(740, 395 if not self._prep_errors else 490)
        layout = QVBoxLayout(dialog)
        layout.addWidget(heading("Atlas preparation status"))
        note = QLabel("One resolution per profile is enough. Forge uses the other size if the selected one isn't ready.")
        note.setWordWrap(True)
        layout.addWidget(note)
        table = QTableWidget(len(ATLAS_PROFILES), 3)
        table.setAccessibleName("Atlas status by profile and resolution")
        table.setHorizontalHeaderLabels(("Source profile", "2K", "4K"))
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(table, 1)
        for row, (profile, spec) in enumerate(ATLAS_PROFILES.items()):
            name = QTableWidgetItem(spec.label)
            name.setFlags(name.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(row, 0, name)
            manifests = [active_transfer(self._settings_file, size, profile) for size in SIZES]
            for column, (size, manifest) in enumerate(zip(SIZES, manifests, strict=True), 1):
                error = self._prep_errors.get((profile, size), "")
                label, color, detail = self._atlas_cell(spec, manifest, any(manifests), error)
                item = QTableWidgetItem(label)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setForeground(QColor(color))
                item.setToolTip(detail)
                table.setItem(row, column, item)
        if self._prep_errors:
            errors = QTextEdit()
            errors.setReadOnly(True)
            errors.setAccessibleName("Preparation failures")
            errors.setMaximumHeight(128)
            errors.setPlainText("\n\n".join(f"{ATLAS_PROFILES[key].label}, {size // 1024}K: {error}"
                                            for (key, size), error in self._prep_errors.items()))
            layout.addWidget(errors)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        dialog.finished.connect(lambda _: self.check_prep_button.setFocus())
        layout.addWidget(buttons)
        dialog.open()
        apply_native_frame(dialog)

    @staticmethod
    def _atlas_cell(spec, manifest, other_ready, error):
        if manifest is None:
            if error:
                return "Not prepared", "#efc87d" if other_ready else "#ff8b89", error
            if other_ready:
                return "Optional", "#aeb8c5", "Not prepared, but the other resolution is ready."
            return "Not prepared", "#ff8b89", "Prepare either resolution to use this profile."
        detail = str(manifest.parent)
        if error:
            detail += "\nMost recent prep failed; this previous atlas is still available. " + error
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "Ready", "#76ddba", detail
        parts = data.get("parts")
        anatomy = parts.get("Anatomy") if isinstance(parts, dict) else None
        if not isinstance(anatomy, dict):
            report = data.get("anatomy")
            note = report.get("error") if isinstance(report, dict) else None
            note = note or "No optional Anatomical Elements lookup in this atlas."
            return "Ready · Skin only", "#76ddba", f"{detail}\n{note}"
        expected = FEMALE_ANATOMY_JOIN_RECIPE if spec.gender == "Female" else ANATOMY_JOIN_RECIPE
        file = anatomy.get("file")
        if (anatomy.get("join_recipe") != expected or not isinstance(file, str) or not file
                or not (manifest.parent / file).is_file()):
            return "Ready · AE needs refresh", "#efc87d", f"{detail}\nSkin can be used. Reprepare for the current graft lookup."
        return "Ready · Skin + AE", "#76ddba", detail

    def _prepare_selection_changed(self) -> None:
        self.prepare_status.clear()
        self._show_prepared_status()

    def _show_atlas_locations(self) -> None:
        profile = self.prepare_profile.currentData()
        root = resolution_cache(self._settings_file, SIZES[0]).parent.resolve()
        dialog = QDialog(self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle("Atlas backup locations")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.resize(720, 330)
        layout = QVBoxLayout(dialog)
        layout.addWidget(heading("Atlas backup locations"))
        info = QTextEdit()
        info.setReadOnly(True)
        info.setAccessibleName("Atlas cache and prepared map paths")
        lines = ["Back up the entire cache folder, not just an individual atlas:", str(root)]
        profiles = ATLAS_PROFILES if profile == _ALL_ATLAS_PROFILES else (profile,)
        for key in profiles:
            lines.extend(("", ATLAS_PROFILES[key].label))
            for size in SIZES:
                manifest = active_transfer(self._settings_file, size, key)
                lines.append(f"{size // 1024}K: {manifest.resolve().parent if manifest else 'Not prepared'}")
        info.setPlainText("\n".join(lines))
        layout.addWidget(info, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        copy_folder = buttons.addButton("Copy Cache Path", QDialogButtonBox.ButtonRole.ActionRole)
        copy_folder.clicked.connect(lambda: QApplication.clipboard().setText(str(root)))
        open_folder = buttons.addButton("Open Cache Folder", QDialogButtonBox.ButtonRole.ActionRole)
        open_folder.setEnabled(root.is_dir())
        open_folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(root))))
        buttons.rejected.connect(dialog.reject)
        dialog.finished.connect(lambda _: self.atlas_info_button.setFocus())
        layout.addWidget(buttons)
        dialog.open()
        apply_native_frame(dialog)

    def is_running(self) -> bool:
        return self._thread is not None or self._setup_thread is not None

    def set_blocked(self, value: bool) -> None:
        self._blocked = value
        self._update_prepare_controls()

    def _update_prepare_controls(self) -> None:
        running = self.is_running()
        enabled = not self._blocked and not running
        for control in (self.prepare_profile, self.prepare_size, self.prepare_button,
                        self.daz_profile, self.daz_executable, self.daz_executable_browse, self.check_setup_button,
                        self.save_button, self.revert_button, self.run_wizard_button):
            control.setEnabled(enabled)
        self.stop_prepare_button.setVisible(self._thread is not None)
        if running != self._reported_busy:
            self._reported_busy = running
            self.busy_changed.emit(running)

    def start_prepare(self) -> None:
        if self.is_running() or self._blocked:
            return
        if self._using_custom_daz() and self._custom_daz_executable.strip() and not self._custom_daz_linked():
            self.prepare_status.setText("Connect the selected DAZ Studio executable before preparing atlases.")
            return
        self._stop = Event()
        self._thread = thread = QThread(self)
        profile = self.prepare_profile.currentData()
        size = self.prepare_size.currentData()
        connection = self._active_daz_connection()
        libraries = merge_libraries(connection.libraries if connection else (), self._content_library_paths())
        studio = Path(connection.profile.executable) if connection else None
        self._worker = worker = PrepareWorker(
            libraries, self._settings_file, size, self._stop, profile, studio,
        )
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self.prepare_status.setText)
        worker.finished.connect(self._prepared)
        worker.finished.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._prepare_thread_done)
        self.stop_prepare_button.setEnabled(True)
        self.prepare_status.setText("Preparing atlas...")
        self._update_prepare_controls()
        thread.start()

    def stop_prepare(self) -> None:
        if self._stop is not None:
            self._stop.set()
            self.stop_prepare_button.setEnabled(False)
            self.prepare_status.setText("Stopping...")

    @Slot(object)
    def _prepared(self, result: AtlasPreparationResult) -> None:
        for profile in result.completed:
            self._prep_errors.pop((profile, result.size), None)
        self._prep_errors.update({(profile, result.size): error for profile, error in result.errors.items()})
        self._show_prepared_status()
        count, total = len(result.completed), len(result.requested)
        if result.stopped:
            message = "Preparation stopped. Previous atlases were kept."
            if count:
                message = f"Preparation stopped after {count} of {total} profiles. Completed and previous atlases were kept."
        elif total > 1:
            message = f"{count} of {total} profiles prepared at {result.size // 1024}K."
            if result.errors:
                message += f" {len(result.errors)} could not be prepared. See Check Prep."
        elif result.errors:
            message = next(iter(result.errors.values()))
        else:
            path = next(iter(result.completed.values()))
            data = json.loads(path.read_text(encoding="utf-8"))
            if "Anatomy" in data["parts"]:
                message = "Base skin, normals and Anatomical Elements are ready."
            else:
                message = "Base skin and normals are ready. " + data.get("anatomy", {}).get(
                    "error", "Matching stock Anatomical Elements were not found.")
        self.prepare_status.setText(message)
        if result.completed:
            self.prepared.emit()

    @Slot()
    def _prepare_thread_done(self) -> None:
        self._stop = self._thread = self._worker = None
        self._update_prepare_controls()

    def _content_libraries_row(self) -> QWidget:
        row = QWidget()
        layout = QVBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        buttons = QHBoxLayout()
        buttons.addWidget(self.add_content_library_button)
        buttons.addWidget(self.remove_content_library_button)
        buttons.addStretch(1)
        layout.addWidget(self.content_libraries_list)
        layout.addLayout(buttons)
        return row

    def _add_content_library(self) -> None:
        current = self.content_libraries_list.currentItem()
        folder = QFileDialog.getExistingDirectory(self, "Select Content Library", current.text() if current else "")
        if not folder:
            return
        root = str(Path(folder).resolve())
        for index in range(self.content_libraries_list.count()):
            if Path(self.content_libraries_list.item(index).text()).expanduser().resolve() == Path(root):
                self.content_libraries_list.setCurrentRow(index)
                return
        self.content_libraries_list.addItem(root)
        self.content_libraries_list.setCurrentRow(self.content_libraries_list.count() - 1)

    def _remove_content_library(self) -> None:
        row = self.content_libraries_list.currentRow()
        if row >= 0:
            self.content_libraries_list.takeItem(row)

    def _path_row(self, edit: QLineEdit, title: str) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        browse_button = QPushButton("Browse")
        browse_button.clicked.connect(lambda: self._browse_folder(edit, title))
        layout.addWidget(edit, 1)
        layout.addWidget(browse_button)
        return row

    def _browse_folder(self, edit: QLineEdit, title: str) -> None:
        folder = QFileDialog.getExistingDirectory(self, title, edit.text().strip())
        if folder:
            edit.setText(folder)

    def _default_store_changed(self, store_name: str) -> None:
        store = self._matching_store(store_name)
        if store is None:
            return
        self.default_store_prefix_edit.setText(store.dim_prefix)

    def _matching_store(self, value: str) -> StoreSettings | None:
        key = value.strip().lower()
        for store in self._stores:
            if store.display_name.strip().lower() == key or store.store_id.strip().lower() == key:
                return store
        return None


class MainWindow(QMainWindow):
    def __init__(
        self,
        model_provider_factory: Callable[[str, str], MetadataSuggestionProvider] | None = None,
        available_model_providers: tuple[str, ...] | None = None,
        app_settings: AppSettings | None = None,
        settings_path: Path | None = None,
        store_catalog_path: Path | None = None,
        token_registry_path: Path | None = None,
        run_analysis_synchronously: bool = False,
        output_folder_opener: Callable[[Path], None] | None = None,
        pose_package_builder: Callable[..., Any] | None = None,
        product_workflow=None,
    ) -> None:
        super().__init__()
        self.setWindowTitle("Daz Forge")
        self.setWindowIcon(QIcon(str(Path(__file__).with_name("assets") / "daz-forge.ico")))
        self.resize(1320, 780)
        self.setAcceptDrops(True)

        self._analyzing = False
        self._package_thread = self._package_worker = None
        self._package_success = self._package_failure = None
        self._dim_zips = self._pose_zips = ()
        self._active_analysis_source = ""
        self.analysis_thread: QThread | None = None
        self.analysis_worker: AnalysisWorker | None = None
        self.run_analysis_synchronously = run_analysis_synchronously
        self.app_settings = app_settings or AppSettings.defaults()
        self.settings_path = settings_path or _default_settings_path()
        self.store_catalog_path = store_catalog_path or _default_store_catalog_path()
        self.token_registry_path = token_registry_path or _default_token_registry_path()
        self.store_catalog = list(load_store_catalog(self.store_catalog_path))
        self._syncing_product_fields = False
        self._selected_review_source = ""
        self._pose_name_source: Path | None = None
        self._pose_auto_name = ""
        self.current_contract: dict[str, Any] = {"rows": [], "warnings": [], "hard_blockers": []}
        self.table_model = ReviewTableModel(self.current_contract)
        self.model_provider_factory = model_provider_factory or self._default_model_provider_factory
        self.output_folder_opener = output_folder_opener or _open_folder_with_desktop
        self.pose_package_builder = pose_package_builder or build_converted_pose_dim_package
        self.available_model_providers = (
            available_model_providers
            if available_model_providers is not None
            else self._detect_available_model_providers()
        )

        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText("Select a product folder, ZIP or Runtime/Support DSX")
        self.analyze_button = QPushButton("Analyze")
        self.gather_button = QPushButton("Gather")
        self.gather_button.setVisible(False)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter rows")
        self.warnings_only_checkbox = QCheckBox("Warnings only")
        self.product_name_edit = QLineEdit()
        self.product_name_edit.setPlaceholderText("Product name")
        self.store_combo = QComboBox()
        self.store_combo.setEditable(True)
        self.store_combo.addItems([store.display_name for store in self.store_catalog])
        self.store_prefix_edit = QLineEdit()
        self.store_prefix_edit.setPlaceholderText("Prefix")
        self.store_code_edit = QLineEdit()
        self.store_code_edit.setPlaceholderText("Code")
        self.token_edit = QLineEdit()
        self.token_edit.setPlaceholderText("Token")
        self.guid_edit = QLineEdit()
        self.guid_edit.setPlaceholderText("GUID")
        self.generate_guid_button = QPushButton("Generate")
        self.artists_edit = QLineEdit()
        self.artists_edit.setPlaceholderText("Artists")
        self.product_image_path_edit = QLineEdit()
        self.product_image_path_edit.setPlaceholderText("No product image selected")
        self.choose_product_image_button = QPushButton("Choose Image")
        self.provider_combo = QComboBox()
        self.provider_combo.addItems(self._provider_labels())
        self.provider_combo.setCurrentText(self._default_provider_label())
        self.model_name_edit = QLineEdit(self._default_model_name(self.provider_combo.currentText()))
        self.model_name_edit.setPlaceholderText("Model")
        self.model_name_edit.setMinimumWidth(100)
        self.ask_model_button = QPushButton("Ask Model")
        self.build_package_button = QPushButton("Build Package")
        self.build_package_button.setObjectName("primaryBuildPackageButton")
        self.go_to_output_folder_button = QPushButton("Open Export Folder")
        self.dim_send_button = QPushButton("Send ZIP to DIM")
        self.use_support_button = QPushButton("Use Support")
        self.mark_row_reviewed_button = QPushButton("Mark Row Reviewed")
        self.mark_issue_reviewed_button = QPushButton("Mark Issue Reviewed")
        self.pose_preset_combo = QComboBox()
        self.pose_preset_combo.addItems([preset.label for preset in PoseConversionPreset])
        self.pose_source_edit = QLineEdit()
        self.pose_source_edit.setAcceptDrops(False)
        self.pose_source_edit.setPlaceholderText("Select a Genesis 8 or Genesis 9 pose product zip, folder or DSX")
        self.pose_output_edit = QLineEdit()
        self.pose_output_edit.setPlaceholderText("Output folder")
        self.pose_open_output_button = QPushButton("Open Export Folder")
        self.pose_send_button = QPushButton("Send ZIP to DIM")
        self.pose_product_name_edit = QLineEdit()
        self.pose_product_name_edit.setPlaceholderText("Converted product name")
        self.pose_store_combo = QComboBox()
        self.pose_store_combo.setEditable(True)
        self.pose_store_combo.addItems([store.display_name for store in self.store_catalog])
        self.pose_store_combo.setCurrentText(self.app_settings.default_store.display_name)
        self.pose_store_prefix_edit = QLineEdit(self.app_settings.default_store.dim_prefix)
        self.pose_store_prefix_edit.setPlaceholderText("Prefix")
        self.pose_store_code_edit = QLineEdit(self.app_settings.default_store.default_code)
        self.pose_store_code_edit.setPlaceholderText("Code")
        self.pose_token_edit = QLineEdit(str(self.app_settings.next_product_number))
        self.pose_token_edit.setPlaceholderText("Token")
        self._pose_token_last_auto = str(self.app_settings.next_product_number)
        self._pose_token_context: tuple[str, ...] | None = None
        self._pose_token_source = "generated"
        self._pose_token_is_new_generated = False
        self.pose_guid_edit = QLineEdit(str(uuid4()))
        self.pose_guid_edit.setPlaceholderText("GUID")
        self.pose_generate_guid_button = QPushButton("Generate")
        self.pose_artists_edit = QLineEdit()
        self.pose_artists_edit.setPlaceholderText("Artists")
        self.pose_convert_button = QPushButton("Convert Poses")
        self.pose_convert_button.setObjectName("primaryPoseConvertButton")
        self.pose_status_text = QTextEdit()
        self.pose_status_text.setAcceptDrops(False)
        self.pose_status_text.setPlaceholderText("No conversion run yet")
        self.summary_label = QLabel("No source analyzed")
        self.summary_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.issue_list = QListWidget()
        self.detail_view = QTextEdit()
        self.detail_view.setReadOnly(True)
        self.reviewed_issue_messages: set[str] = set()
        self.table_view = QTableView()
        self.table_view.setModel(self.table_model)
        self.table_view.setItemDelegateForColumn(
            self.table_model.column_index("Content Type"),
            SearchableComboDelegate(CONTENT_TYPE_OPTIONS, self.table_view),
        )
        compact_text_delegate = CompactLineEditDelegate(self.table_view)
        for column_name in ("Category", "Compatibility Base", "Compatibilities"):
            self.table_view.setItemDelegateForColumn(
                self.table_model.column_index(column_name),
                compact_text_delegate,
            )
        self.table_view.setAlternatingRowColors(True)
        self.table_view.setSortingEnabled(False)
        self.table_view.setWordWrap(False)
        self.table_view.horizontalHeader().setStretchLastSection(True)
        self.table_view.verticalHeader().setDefaultSectionSize(28)

        self._build_layout(product_workflow)
        self._connect_signals()
        self._refresh_gather_controls()
        self._refresh_shared_controls()
        self._refresh_package_actions()
        self._update_model_controls()
        self.statusBar()
        self._apply_style()

    def set_source_path(self, path: Path) -> None:
        self.source_edit.setText(str(path))

    def _select_dim_source(self, path: Path) -> None:
        self.set_source_path(path)
        if path.suffix.casefold() != ".dsx" or path.is_dir():
            self.analyze_current_source()

    def _analysis_library_roots(self) -> tuple[Path, ...]:
        return tuple(Path(root).expanduser() for root in self.app_settings.effective_libraries)

    def _review_source_changed(self) -> None:
        normalized_source = _source_selection(self.source_edit.text())
        if normalized_source != self._selected_review_source:
            had_review = bool(self.current_contract.get("source_snapshot"))
            self._selected_review_source = normalized_source
            self._clear_dim_review()
            source = Path(self.source_edit.text().strip()).resolve() if normalized_source else None
            self.dim_packager_page.destination.set_source(source)
            if had_review:
                self.statusBar().showMessage("Source changed. Review the new source before building.")
        self._refresh_gather_controls()

    def _clear_dim_review(self) -> None:
        self.current_contract = {"rows": [], "warnings": [], "hard_blockers": []}
        self._populate_product_fields()
        self._populate_gather_files()
        self.reviewed_issue_messages.clear()
        self.table_model.set_contract(self.current_contract)
        self.summary_label.setText("No source analyzed")
        self.issue_list.clear()
        self.issue_list.hide()
        self.dim_packager_page.show_review(False)
        self._dim_zips = ()
        self._refresh_package_actions()
        self.show_row_details(-1)
        self._refresh_gather_controls()

    def _refresh_gather_controls(self) -> None:
        source_text = self.source_edit.text().strip()
        valid = bool(source_text and DIM_SOURCE.accepts(Path(source_text)))
        is_dsx = valid and not Path(source_text).is_dir() and Path(source_text).suffix.lower() == ".dsx"
        self.gather_button.setVisible(is_dsx)
        self.analyze_button.setVisible(valid and not is_dsx)
        if valid and self.summary_label.text() in ("", "No source analyzed"):
            self.summary_label.setText("Ready to gather installed files." if is_dsx else "Ready to analyze.")
        elif not source_text:
            self.summary_label.clear()
        is_current = (
            bool(self.current_contract.get("source_snapshot"))
            and self.current_contract.get("source_selection") == self._selected_review_source
        )
        self.build_package_button.setEnabled(not self._shared_busy() and is_current)

    def gather_current_source(self) -> None:
        if self._shared_busy():
            return
        source = Path(self.source_edit.text().strip())
        if source.suffix.lower() != ".dsx":
            self._set_issue_lines(["Select a product DSX file to gather."])
            return
        self.tabs.setCurrentWidget(self.dim_packager_page)
        self._clear_dim_review()
        if self.run_analysis_synchronously:
            self._run_analysis_synchronously(source, None)
        else:
            self._start_analysis(source, None)

    def _populate_gather_files(self) -> None:
        entries = self.current_contract.get("gathered_files", [])
        self.dim_packager_page.set_gathered_files(entries)
        index = self.dim_packager_page.inspector_tabs.indexOf(self.dim_packager_page.gathered_files_tab)
        self.dim_packager_page.inspector_tabs.setTabEnabled(index, bool(entries))

    def analyze_current_source(self) -> None:
        if self._shared_busy():
            return
        source_text = self.source_edit.text().strip()
        if not source_text:
            self._set_issue_lines(["No source selected."])
            return
        source = Path(source_text)
        if source.suffix.lower() == ".dsx":
            self.gather_current_source()
            return
        self.tabs.setCurrentWidget(self.dim_packager_page)
        self._clear_dim_review()
        if self.run_analysis_synchronously:
            self._run_analysis_synchronously(source, None)
        else:
            self._start_analysis(source, None)

    def set_contract(self, contract: dict[str, Any]) -> None:
        self.current_contract = contract
        self.dim_packager_page.show_review(True)
        self._ensure_product_metadata()
        self._populate_product_fields()
        self._populate_gather_files()
        self._refresh_gather_controls()
        self.reviewed_issue_messages = set()
        self.table_model.set_contract(self.current_contract)
        self.summary_label.setText(self.summary_text())
        self._set_issue_lines(self._issue_lines())
        self.table_view.resizeColumnsToContents()
        self.show_row_details(0 if self.table_model.rowCount() else -1)

    def summary_text(self) -> str:
        product = self.current_contract.get("product", {})
        if not product:
            return "No source analyzed"
        artists = ", ".join(product.get("artists", [])) or "-"
        summary = (
            f"Type: {product.get('product_type', '-')}    "
            f"Artist: {product.get('primary_artist') or artists}    "
            f"Rows: {product.get('smart_content_count', 0)}    "
            f"Showing: {self.table_model.visible_row_count()} / {self.table_model.total_row_count()}    "
            f"Files: {product.get('total_files', 0)}    "
            f"Model: {product.get('model_provider') or 'off'}"
        )
        if self.current_contract.get("gathered_files"):
            counts: dict[str, int] = {}
            for item in self.current_contract["gathered_files"]:
                status = str(item.get("status", ""))
                counts[status] = counts.get(status, 0) + 1
            summary += (
                f"    Gather: {counts.get('included', 0)} included, "
                f"{counts.get('base', 0)} DAZ base, "
                f"{counts.get('external', 0)} external, "
                f"{counts.get('unknown', 0)} unknown, "
                f"{counts.get('missing', 0)} missing"
            )
        return summary

    def issue_text(self) -> str:
        return "\n".join(self._issue_lines())

    def detail_text(self) -> str:
        return self.detail_view.toPlainText()

    def show_row_details(self, visible_row: int) -> None:
        self.detail_view.setPlainText(self.table_model.row_details(visible_row))

    def apply_support_to_selected_row(self) -> None:
        if self.table_model.apply_support_to_row(self.table_view.currentIndex().row()):
            self._after_warning_resolution()

    def mark_selected_row_reviewed(self) -> None:
        if self.table_model.mark_row_reviewed(self.table_view.currentIndex().row()):
            self._after_warning_resolution()

    def mark_selected_issue_reviewed(self) -> None:
        item = self.issue_list.currentItem()
        if item is None:
            return
        message = item.data(Qt.ItemDataRole.UserRole)
        if message:
            self.reviewed_issue_messages.add(str(message))
            self._set_issue_lines(self._issue_lines())

    def dragEnterEvent(self, event) -> None:
        picker = self._current_source_picker()
        if picker is None:
            event.ignore()
        else:
            picker.dragEnterEvent(event)

    def dropEvent(self, event) -> None:
        picker = self._current_source_picker()
        if picker is None:
            event.ignore()
        else:
            picker.dropEvent(event)

    def _current_source_picker(self):
        return (self.tabs.currentWidget().source_picker if self.shell.currentWidget() is self.tabs else None)

    def _build_layout(self, product_workflow) -> None:
        self.tabs = QTabWidget()
        self.shell = QStackedWidget()
        self.shell.addWidget(self.tabs)
        self.setCentralWidget(self.shell)

        self.product_page = ProductPage(
            settings=lambda: self.app_settings,
            prepared_transfer=self._prepared_transfer,
            token_registry_path=self.token_registry_path,
            path_opener=self.output_folder_opener,
            workflow=product_workflow,
            open_setup=self._open_conversion_setup,
        )
        self.product_page.source_folder_selected.connect(self._remember_product_folder)
        self.tabs.addTab(self.product_page, "Full Product")
        self.dim_packager_page = DimPackagerPage(self)
        self.browse_button = self.dim_packager_page.source_picker.browse
        self.detail_layout = self.dim_packager_page.detail_layout
        self.package_action_bar = self.dim_packager_page.package_action_bar
        self.tabs.addTab(self.dim_packager_page, "DIM Packager")
        self.pose_converter_page = PoseConverterPage(self)
        self.tabs.addTab(self.pose_converter_page, "Pose Converters")
        self.character_conversion_page = CharacterConversionPage(
            settings=lambda: self.app_settings, libraries=self._analysis_library_roots,
            prepared_transfer=self._prepared_transfer, open_setup=self._open_conversion_setup,
        )
        self.tabs.addTab(self.character_conversion_page, "Character")
        toolbar = QWidget()
        actions = QHBoxLayout(toolbar)
        actions.setContentsMargins(0, 0, 12, 0)
        actions.setSpacing(3)
        self.help_button = self._utility_button("Help", _help_icon(), self.open_help)
        self.settings_button = self._utility_button("Settings", _settings_icon(), self.open_settings)
        actions.addWidget(self.help_button)
        actions.addWidget(self.settings_button)
        self.tabs.setCornerWidget(toolbar, Qt.Corner.TopRightCorner)
        self.settings_screen = QWidget()
        self.settings_layout = QVBoxLayout(self.settings_screen)
        self.settings_layout.setContentsMargins(0, 0, 0, 0)
        self.settings_layout.setSpacing(0)
        settings_header = QHBoxLayout()
        settings_header.setContentsMargins(20, 6, 12, 6)
        self.back_button = self._utility_button("Back to tools", _back_icon(), self.close_settings)
        settings_header.addWidget(self.back_button)
        settings_header.addStretch(1)
        settings_header.addWidget(self._utility_button("Help", _help_icon(), self.open_help))
        self.settings_layout.addLayout(settings_header)
        self.settings_page = self.create_settings_page()
        self.settings_layout.addWidget(self.settings_page, 1)
        self.shell.addWidget(self.settings_screen)
        self._return_focus = None
        self.setup_wizard = None
        QShortcut(QKeySequence("F1"), self, activated=self.open_help)
        QShortcut(QKeySequence("Ctrl+,"), self, activated=self._toggle_settings)
        self.tabs.currentChanged.connect(lambda _: self.statusBar().clearMessage())

    @staticmethod
    def _utility_button(label, icon, action) -> QToolButton:
        button = QToolButton()
        button.setIcon(icon)
        button.setIconSize(QSize(18, 18))
        button.setFixedSize(34, 34)
        button.setText(label)
        button.setAccessibleName(label)
        button.setToolTip(label)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.clicked.connect(action)
        return button

    def closeEvent(self, event) -> None:
        if self.setup_wizard is not None:
            self.setup_wizard.reject()
            if self.setup_wizard is not None:
                event.ignore()
                return
        if self.settings_page.is_running():
            self.open_settings()
            self.settings_page.prepare_status.setText("Wait for the DAZ setup check or atlas preparation to finish.")
            event.ignore()
            return
        if self._shared_busy():
            self.statusBar().showMessage("Wait for the current operation to finish before closing.")
            event.ignore()
            return
        super().closeEvent(event)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        apply_native_frame(self)

    def _connect_signals(self) -> None:
        self.gather_button.clicked.connect(self.gather_current_source)
        self.source_edit.textChanged.connect(self._review_source_changed)
        self.analyze_button.clicked.connect(self.analyze_current_source)
        self.source_edit.returnPressed.connect(self.analyze_current_source)
        for product_field in (
            self.product_name_edit,
            self.store_prefix_edit,
            self.store_code_edit,
            self.token_edit,
            self.guid_edit,
            self.artists_edit,
        ):
            product_field.textChanged.connect(self._product_metadata_changed)
        self.store_combo.currentTextChanged.connect(self._store_changed)
        self.generate_guid_button.clicked.connect(self.generate_product_guid)
        self.choose_product_image_button.clicked.connect(self.choose_product_image)
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.warnings_only_checkbox.toggled.connect(self._apply_filter)
        self.provider_combo.currentTextChanged.connect(self._provider_changed)
        self.ask_model_button.clicked.connect(self.ask_model_for_current_source)
        self.build_package_button.clicked.connect(self.build_current_package)
        self.go_to_output_folder_button.clicked.connect(self.open_output_folder)
        self.use_support_button.clicked.connect(self.apply_support_to_selected_row)
        self.mark_row_reviewed_button.clicked.connect(self.mark_selected_row_reviewed)
        self.mark_issue_reviewed_button.clicked.connect(self.mark_selected_issue_reviewed)
        self.pose_open_output_button.clicked.connect(self.open_pose_output_folder)
        self.pose_convert_button.clicked.connect(lambda: self.build_pose_converter_package(background=True))
        self.pose_send_button.clicked.connect(lambda: self._send_package_to_dim(self._pose_zips))
        self.dim_send_button.clicked.connect(lambda: self._send_package_to_dim(self._dim_zips))
        self.pose_source_edit.editingFinished.connect(self._pose_source_entered)
        self.pose_source_edit.textChanged.connect(self._refresh_shared_controls)
        self.pose_preset_combo.currentTextChanged.connect(self._pose_preset_changed)
        self.pose_store_combo.currentTextChanged.connect(self._pose_store_changed)
        self.pose_generate_guid_button.clicked.connect(self.generate_pose_guid)
        self.product_page.busy_changed.connect(self._refresh_shared_controls)
        self.character_conversion_page.busy_changed.connect(self._refresh_shared_controls)
        self.table_view.selectionModel().currentRowChanged.connect(
            lambda current, previous: self.show_row_details(current.row())
        )

    def create_settings_page(self) -> SettingsPage:
        page = SettingsPage(self.app_settings, self.store_catalog, self.settings_path, self.settings_screen)
        page.save_button.clicked.connect(lambda: self.save_settings_from_page(page))
        page.revert_button.clicked.connect(self._revert_settings_page)
        page.prepare_button.clicked.connect(lambda: self._start_preparation(page))
        page.prepared.connect(self._refresh_prepared_atlas)
        page.daz_connected.connect(self._save_daz_connection)
        page.run_wizard_button.clicked.connect(self.open_setup_wizard)
        page.busy_changed.connect(self._refresh_shared_controls)
        return page

    @Slot(object)
    def _save_daz_connection(self, connection) -> None:
        previous = self.app_settings
        updated = replace(previous, daz_connection=connection)
        try:
            save_settings(self.settings_path, updated)
        except OSError as exc:
            self.settings_page.save_status.setText(f"Connection not saved: {exc}")
            return
        self.app_settings = updated
        self._apply_settings_defaults_to_controls(previous)

    def open_settings(self) -> None:
        if self._shared_busy() and not self.settings_page.is_running():
            return
        if self.shell.currentWidget() is self.tabs:
            self._return_focus = self.focusWidget()
            self.shell.setCurrentWidget(self.settings_screen)
            self.back_button.setFocus()

    def close_settings(self) -> None:
        if self._shared_busy():
            return
        self.shell.setCurrentWidget(self.tabs)
        widget = self._return_focus
        if widget is not None and widget.isVisible() and widget.isEnabled():
            widget.setFocus()
        else:
            self.settings_button.setFocus()
        self._return_focus = None

    def _toggle_settings(self) -> None:
        if self.shell.currentWidget() is self.settings_screen:
            self.close_settings()
        elif self.settings_button.isEnabled():
            self.open_settings()

    def _open_conversion_setup(self, profile: str = "", *, show_preparation: bool = False) -> None:
        if self._shared_busy():
            return
        self.open_settings()
        page = self.settings_page
        if profile and page.prepare_profile.findData(profile) >= 0:
            page.prepare_profile.setCurrentIndex(page.prepare_profile.findData(profile))
            show_preparation = True
        if show_preparation:
            page.scroll.ensureWidgetVisible(page.preparation_section)
            page.prepare_button.setFocus()
        else:
            page.scroll.verticalScrollBar().setValue(0)
            page.check_setup_button.setFocus()

    def open_help(self) -> None:
        topic = -1 if self.shell.currentWidget() is self.settings_screen else self.tabs.currentIndex()
        open_tool_help(self, topic)

    def offer_setup_wizard(self) -> None:
        settings = self.app_settings
        if not (settings.setup_wizard_completed or settings.suppress_setup_wizard):
            self.open_setup_wizard()

    def open_setup_wizard(self) -> None:
        if self.setup_wizard is None and not self._shared_busy() and not self.settings_page.is_running():
            self.setup_wizard = SetupWizard(self.app_settings, self._save_wizard, self)
            self.setup_wizard.finished.connect(self._wizard_finished)
            self.setup_wizard.open()
            apply_native_frame(self.setup_wizard)

    def _save_wizard(self, updated: AppSettings) -> None:
        previous = self.app_settings
        save_settings(self.settings_path, updated)
        self.app_settings = updated
        page = self.settings_page
        if updated.default_output_folder != previous.default_output_folder:
            page.default_output_folder_edit.setText(updated.default_output_folder)
        if updated.dim_downloads_folder != previous.dim_downloads_folder:
            page.dim_downloads_folder_edit.setText(updated.dim_downloads_folder)
        if updated.content_libraries != previous.content_libraries:
            page.content_libraries_list.clear()
            page.content_libraries_list.addItems(updated.content_libraries)
        page.suppress_wizard.setChecked(updated.suppress_setup_wizard)
        page.setup_wizard_completed = updated.setup_wizard_completed
        if updated.daz_connection != previous.daz_connection:
            page.apply_connection(updated.daz_connection)
        self._apply_settings_defaults_to_controls(previous)

    def _wizard_finished(self) -> None:
        open_preparation = self.setup_wizard.open_preparation
        self.setup_wizard.deleteLater()
        self.setup_wizard = None
        if open_preparation:
            self._open_conversion_setup(show_preparation=True)
        elif self.shell.currentWidget() is self.settings_screen:
            self.settings_page.run_wizard_button.setFocus()
        else:
            self.product_page.browse_button.setFocus()

    def _revert_settings_page(self) -> None:
        page = self.settings_page
        if page.is_running():
            return
        self.settings_layout.removeWidget(page)
        page.deleteLater()
        self.settings_page = self.create_settings_page()
        self.settings_layout.addWidget(self.settings_page, 1)
        self.settings_page.save_button.setFocus()

    def _prepared_transfer(self) -> tuple[Path, ...]:
        return prepared_transfers(self.settings_path, self.app_settings.prepared_uv_size)

    def _refresh_prepared_atlas(self) -> None:
        if not self.product_page.is_running():
            self.product_page.settings_changed(self.app_settings)
        if not self.character_conversion_page.is_running():
            self.character_conversion_page.refresh_transfer()

    def _start_preparation(self, page: SettingsPage) -> None:
        if self.save_settings_from_page(page):
            page.start_prepare()

    @Slot(str)
    def _remember_product_folder(self, folder: str) -> None:
        if folder == self.app_settings.last_product_folder:
            return
        updated = replace(self.app_settings, last_product_folder=folder)
        try:
            save_settings(self.settings_path, updated)
        except OSError as exc:
            self.statusBar().showMessage(f"Product folder not saved: {exc}")
        else:
            self.app_settings = updated

    def save_settings_from_page(self, page: SettingsPage) -> bool:
        if self._shared_busy():
            page.save_status.setText("Wait for the current operation to finish before saving settings.")
            return False
        try:
            updated = replace(page.to_settings(), last_product_folder=self.app_settings.last_product_folder)
            save_settings(self.settings_path, updated)
        except (OSError, ValueError) as exc:
            page.save_status.setText(f"Settings not saved: {exc}")
            return False
        previous_settings = self.app_settings
        self.app_settings = updated
        self._apply_settings_defaults_to_controls(previous_settings)
        page.save_status.setText("Settings saved.")
        return True

    def _apply_settings_defaults_to_controls(self, previous_settings: AppSettings) -> None:
        self.product_page.settings_changed(previous_settings)
        self.character_conversion_page.refresh_transfer()
        self.pose_converter_page.destination.refresh()
        self.dim_packager_page.destination.refresh()
        self._refresh_package_actions()
        if (
            previous_settings.effective_libraries != self.app_settings.effective_libraries
            and Path(self.source_edit.text().strip()).suffix.casefold() == ".dsx"
        ):
            self._clear_dim_review()
        if self.pose_store_combo.currentText().strip() in ("", previous_settings.default_store.display_name):
            self.pose_store_combo.setCurrentText(self.app_settings.default_store.display_name)
        if self.pose_store_prefix_edit.text().strip() in ("", previous_settings.default_store.dim_prefix):
            self.pose_store_prefix_edit.setText(self.app_settings.default_store.dim_prefix)
        if self.pose_store_code_edit.text().strip() in ("", previous_settings.default_store.default_code):
            self.pose_store_code_edit.setText(self.app_settings.default_store.default_code)
        if self.pose_token_edit.text().strip() in ("", str(previous_settings.next_product_number)):
            self.pose_token_edit.setText(str(self.app_settings.next_product_number))
            self._pose_token_last_auto = str(self.app_settings.next_product_number)
            self._pose_token_context = None
            self._pose_token_source = "generated"
            self._pose_token_is_new_generated = False

    def set_pose_source_path(self, path: Path) -> None:
        source = Path(path)
        self.pose_source_edit.setText(str(source))
        resolved_source = source.resolve()
        self.pose_converter_page.destination.set_source(resolved_source)
        if self._pose_name_source != resolved_source:
            self._pose_zips = ()
            self._set_pose_status("")
        if self._pose_name_source != resolved_source or not self.pose_product_name_edit.text().strip():
            self._pose_name_source = resolved_source
            self._suggest_pose_name(source)
        self._refresh_pose_token_assignment()
        self._refresh_shared_controls()
        self._refresh_package_actions()

    def _pose_preset_changed(self, _preset_label: str) -> None:
        source_text = self.pose_source_edit.text().strip()
        if source_text:
            source = Path(source_text)
            if source.resolve() == self._pose_name_source and self.pose_product_name_edit.text() == self._pose_auto_name:
                self._suggest_pose_name(source)
            self.set_pose_source_path(source)

    def _suggest_pose_name(self, source: Path) -> None:
        self._pose_auto_name = _converted_pose_product_name(source, self._selected_pose_preset())
        self.pose_product_name_edit.setText(self._pose_auto_name)

    def _pose_source_entered(self) -> None:
        source_text = self.pose_source_edit.text().strip()
        if source_text:
            self.set_pose_source_path(Path(source_text))

    def build_pose_converter_package(self, *, background: bool = False) -> None:
        if self._shared_busy():
            return
        source_text = self.pose_source_edit.text().strip()
        if not source_text:
            self._set_pose_status("No pose product selected.")
            return
        source = Path(source_text)
        if source.resolve() != self._pose_name_source:
            self.set_pose_source_path(source)
        output = self.pose_converter_page.destination.path()
        self._refresh_pose_token_assignment()
        try:
            collisions = self._pose_token_collisions(source)
        except (OSError, ProductTokenRegistryError) as exc:
            self._set_pose_status(str(exc))
            return
        if collisions:
            self._set_pose_status("\n".join(collisions))
            return
        try:
            self.generate_pose_guid()
            self._save_pose_store_to_catalog()
        except Exception as exc:
            self._pose_failed(str(exc))
            return
        self._pose_zips = ()
        self._refresh_package_actions()
        self._set_pose_status("Converting pose product...")
        metadata, preset = self._pose_package_metadata(), self._selected_pose_preset()
        libraries = self._analysis_library_roots()

        def build(*_):
            options = {}
            if self.pose_package_builder is build_converted_pose_dim_package and source.suffix.casefold() == ".dsx":
                options["source_scan"] = scan_source(source, extra_libraries=libraries)
            return self.pose_package_builder(source, output, metadata=metadata, preset=preset, **options)

        if background:
            self._start_package_worker(build, lambda result: self._pose_finished(result, source), self._pose_failed)
        else:
            try:
                result = build()
            except Exception as exc:
                self._pose_failed(str(exc))
            else:
                self._pose_finished(result, source)

    def _pose_failed(self, message: str) -> None:
        self._set_pose_status(f"Pose conversion failed: {message}")
        self._analysis_progress(f"Pose conversion failed: {message}")

    def _pose_finished(self, result, source: Path) -> None:
        converted = getattr(result.conversion_report, "converted_count", 0)
        skipped = getattr(result.conversion_report, "skipped_count", 0)
        zip_path = getattr(result.package, "zip_path", "")
        self._pose_zips = tuple(getattr(result.package, "zip_paths", (Path(zip_path),) if zip_path else ()))
        package_summary = _dim_package_summary(self._pose_zips)
        self._refresh_package_actions()
        token_source = self._pose_token_source_for_build(source)
        try:
            self._record_pose_token_build(source, token_source=token_source)
        except (OSError, ProductTokenRegistryError) as exc:
            self._set_pose_status(f"Package built, but registry update failed: {exc}")
            self._analysis_progress(f"Pose package built, but registry update failed: {exc}")
            return
        self._advance_pose_generated_token_if_current(token_source)
        self._set_pose_status(
            f"Converted {converted} pose file(s).\n"
            f"Skipped {skipped} file(s).\n{package_summary}"
        )
        self._analysis_progress(package_summary)

    def open_pose_output_folder(self) -> None:
        output_folder = self._pose_zips[0].parent if self._pose_zips else self.pose_converter_page.destination.path()
        if output_folder is None:
            self._set_pose_status("No export folder selected.")
            return
        output_folder.mkdir(parents=True, exist_ok=True)
        self.output_folder_opener(output_folder)

    def _pose_store_changed(self, store_name: str) -> None:
        store = self._matching_store(store_name)
        if store is not None:
            self.pose_store_prefix_edit.setText(store.dim_prefix)
            if not self.pose_store_code_edit.text().strip():
                self.pose_store_code_edit.setText(store.default_code)
        self._refresh_pose_token_assignment()

    def _pose_package_metadata(self) -> dict[str, Any]:
        store_name = self.pose_store_combo.currentText().strip()
        matching_store = self._matching_store(store_name)
        return {
            "product_name": self.pose_product_name_edit.text().strip(),
            "store_display_name": store_name,
            "store_id": matching_store.store_id if matching_store is not None else store_name,
            "store_prefix": self.pose_store_prefix_edit.text().strip(),
            "store_code": self.pose_store_code_edit.text().strip(),
            "product_token": self.pose_token_edit.text().strip(),
            "global_id": self.pose_guid_edit.text().strip(),
        }

    def _selected_pose_preset(self) -> PoseConversionPreset:
        return PoseConversionPreset.from_label(self.pose_preset_combo.currentText())

    def _pose_workflow_label(self) -> str:
        return self._selected_pose_preset().label

    def _refresh_pose_token_assignment(self) -> None:
        source_text = self.pose_source_edit.text().strip()
        if not source_text:
            return
        source = Path(source_text)
        source_identity = source_identity_from_path(source)
        metadata = self._pose_package_metadata()
        context = self._pose_token_assignment_context(
            source=source,
            source_identity=source_identity,
            output_store_id=str(metadata.get("store_id") or ""),
        )
        if self._has_manual_pose_token(context):
            return
        if source_identity.source_product_token:
            self._set_pose_auto_token(
                source_identity.source_product_token,
                token_source="source",
                is_new_generated=False,
                context=context,
            )
            return
        try:
            assignment = resolve_product_token(
                self.token_registry_path,
                source_identity=source_identity,
                workflow_label=self._pose_workflow_label(),
                output_store_id=str(metadata.get("store_id") or ""),
                generated_product_name=self.pose_product_name_edit.text().strip(),
                next_product_number=self.app_settings.next_product_number,
            )
        except (OSError, ProductTokenRegistryError) as exc:
            self._set_pose_status(str(exc))
            return
        self._set_pose_auto_token(
            assignment.token,
            token_source=assignment.token_source,
            is_new_generated=assignment.is_new_generated,
            context=context,
        )

    def _pose_token_assignment_context(
        self,
        *,
        source: Path,
        source_identity,
        output_store_id: str,
    ) -> tuple[str, ...]:
        return (
            str(source),
            source_identity.source_key,
            source_identity.source_store_id,
            source_identity.source_product_token,
            source_identity.source_product_name,
            self._pose_workflow_label(),
            output_store_id,
        )

    def _set_pose_auto_token(
        self,
        token: str,
        *,
        token_source: str,
        is_new_generated: bool,
        context: tuple[str, ...],
    ) -> None:
        self.pose_token_edit.setText(token)
        self._pose_token_last_auto = token
        self._pose_token_context = context
        self._pose_token_source = token_source
        self._pose_token_is_new_generated = is_new_generated

    def _has_manual_pose_token(self, context: tuple[str, ...] | None = None) -> bool:
        current = self.pose_token_edit.text().strip()
        has_manual_token = bool(self._pose_token_last_auto and current and current != self._pose_token_last_auto)
        if context is None or not has_manual_token:
            return has_manual_token
        return context == self._pose_token_context

    def _pose_token_collisions(self, source: Path) -> tuple[str, ...]:
        token = self.pose_token_edit.text().strip()
        if not token:
            return ()
        metadata = self._pose_package_metadata()
        collisions = load_product_token_registry(self.token_registry_path).collisions_for(
            output_store_id=str(metadata.get("store_id") or ""),
            assigned_token=token,
            source_identity=source_identity_from_path(source),
            workflow_label=self._pose_workflow_label(),
        )
        return tuple(
            f"Product token already used in {collision.output_store_id} by {collision.product_name}"
            for collision in collisions
        )

    def _pose_token_source_for_build(self, source: Path) -> str:
        source_identity = source_identity_from_path(source)
        token = self.pose_token_edit.text().strip()
        if source_identity.source_product_token and token == source_identity.source_product_token:
            return "source"
        if self._has_manual_pose_token():
            return "manual"
        if self._pose_token_source == "generated":
            return "generated"
        if self._pose_token_source == "manual":
            return "manual"
        return "manual"

    def _record_pose_token_build(self, source: Path, *, token_source: str) -> None:
        record_product_token_build(
            self.token_registry_path,
            source_identity=source_identity_from_path(source),
            workflow_label=self._pose_workflow_label(),
            output_store_id=str(self._pose_package_metadata().get("store_id") or ""),
            generated_product_name=self.pose_product_name_edit.text().strip(),
            assigned_token=self.pose_token_edit.text().strip(),
            token_source=token_source,
        )

    def _advance_pose_generated_token_if_current(self, token_source: str) -> None:
        if (
            self._pose_token_is_new_generated
            and token_source == "generated"
            and self.pose_token_edit.text().strip() == str(self.app_settings.next_product_number)
        ):
            self._save_next_product_number(self.app_settings.next_product_number + 1)
            self._pose_token_is_new_generated = False

    def generate_pose_guid(self) -> None:
        self.pose_guid_edit.setText(str(uuid4()))

    def _save_pose_store_to_catalog(self) -> None:
        store_name = self.pose_store_combo.currentText().strip()
        if not store_name:
            return
        store = StoreSettings(
            display_name=store_name,
            store_id=self._pose_package_metadata()["store_id"],
            dim_prefix=self.pose_store_prefix_edit.text().strip(),
            default_code=self.pose_store_code_edit.text().strip(),
        )
        upsert_store(self.store_catalog_path, store)
        self.store_catalog = list(load_store_catalog(self.store_catalog_path))

    def _set_pose_status(self, message: str) -> None:
        self.pose_status_text.setPlainText(message)
        self.pose_converter_page.show_status(bool(message))

    def apply_model_to_selected_row(self) -> None:
        if self.table_model.apply_model_to_row(self.table_view.currentIndex().row()):
            self._after_warning_resolution()

    def build_current_package(self) -> None:
        if self._shared_busy():
            return
        source_text = self.source_edit.text().strip()
        if not source_text:
            self._set_issue_lines(["No source selected."])
            return
        source = Path(source_text)
        is_dsx = source.suffix.casefold() == ".dsx"
        retry = "Click Gather again" if is_dsx else "Click Analyze again"
        reviewed_snapshot = self.current_contract.get("source_snapshot")
        if not reviewed_snapshot or self.current_contract.get("source_selection") != _source_selection(source_text):
            action = "Gather" if is_dsx else "Analyze"
            self._set_issue_lines([f"Click {action} and review the files before building a package."])
            return
        try:
            fresh_scan = scan_source(source, extra_libraries=self._analysis_library_roots())
            if source_snapshot(fresh_scan) != reviewed_snapshot:
                subject = "Gathered files have changed" if is_dsx else "Source files have changed"
                raise ValueError(f"{subject}. {retry} to review before building.")
        except Exception as exc:
            self._clear_dim_review()
            self._set_issue_lines([f"Package build blocked: {exc}"])
            self._analysis_progress(f"Package build blocked. {retry}.")
            return
        if self.current_contract.get("hard_blockers"):
            self._set_issue_lines(self._issue_lines() + ["Package build blocked: resolve hard blockers first."])
            return
        product = self.current_contract.setdefault("product", {})
        self._product_metadata_changed()
        self._refresh_product_token_assignment(update_control=True)
        source_identity = source_identity_from_path(source)
        output_store_id = str(product.get("store_id", ""))
        assigned_token = str(product.get("product_token", ""))
        try:
            collisions = load_product_token_registry(self.token_registry_path).collisions_for(
                output_store_id=output_store_id,
                assigned_token=assigned_token,
                source_identity=source_identity,
                workflow_label="DIM Packager",
            )
        except (OSError, ProductTokenRegistryError) as exc:
            self._set_product_token_registry_issue(str(exc))
            return
        if collisions:
            first = collisions[0]
            message = f"Product token already used in {first.output_store_id} by {first.product_name}"
            warnings = [
                issue for issue in self.current_contract.get("warnings", [])
                if issue.get("code") != "product-token-collision"
            ]
            warnings.append({"code": "product-token-collision", "message": message})
            self.current_contract["warnings"] = warnings
            self._set_issue_lines(
                self._issue_lines()
            )
            return
        self._clear_product_token_warnings("product-token-collision")
        try:
            self._save_current_store_to_catalog()
            result = build_dim_package(
                fresh_scan,
                self.current_contract,
                self.dim_packager_page.destination.path(),
            )
        except Exception as exc:
            self._set_issue_lines([f"Package build failed: {exc}"])
            self._analysis_progress(f"Package build failed: {exc}")
            return
        self._dim_zips = result.zip_paths
        self._refresh_package_actions()
        token_source = self._product_token_source_for_build(source_identity)
        try:
            record_product_token_build(
                self.token_registry_path,
                source_identity=source_identity,
                workflow_label="DIM Packager",
                output_store_id=output_store_id,
                generated_product_name=str(product.get("product_name", "")),
                assigned_token=assigned_token,
                token_source=token_source,
            )
        except (OSError, ProductTokenRegistryError) as exc:
            self._advance_generated_product_token_if_current(product, token_source, assigned_token)
            self._set_product_token_registry_issue(str(exc))
            self._analysis_progress(f"Package built, but registry update failed: {exc}")
            return
        self._advance_generated_product_token_if_current(product, token_source, assigned_token)
        self._clear_product_token_warnings("product-token-collision", "product-token-registry")
        self._analysis_progress(_dim_package_summary(self._dim_zips))

    def open_output_folder(self) -> None:
        source_text = self.source_edit.text().strip()
        if not source_text:
            self._set_issue_lines(["No source selected."])
            return
        output_folder = self._dim_zips[0].parent if self._dim_zips else self.dim_packager_page.destination.path()
        output_folder.mkdir(parents=True, exist_ok=True)
        self.output_folder_opener(output_folder)

    def generate_product_guid(self) -> None:
        self.guid_edit.setText(str(uuid4()))

    def choose_product_image(self) -> None:
        file_name, _selected_filter = QFileDialog.getOpenFileName(
            self,
            "Select Product Image",
            "",
            "Images (*.jpg *.jpeg *.png)",
        )
        if file_name:
            self.set_product_image_path(Path(file_name))

    def set_product_image_path(self, path: Path) -> None:
        self._set_product_image_text(str(path))
        product = self.current_contract.setdefault("product", {})
        product["product_image"] = self.product_image_path_edit.text().strip()

    def ask_model_for_current_source(self) -> None:
        if self._shared_busy():
            return
        source_text = self.source_edit.text().strip()
        if not source_text:
            self._set_issue_lines(["No source selected."])
            return
        try:
            provider = self._selected_model_provider()
        except Exception as exc:
            self._set_issue_lines([f"Model analysis failed: {exc}"])
            return
        if provider is None:
            self._set_issue_lines(["Model provider is off."])
            return
        source = Path(source_text)
        if self.run_analysis_synchronously:
            self._run_analysis_synchronously(source, provider, show_deterministic=False)
        else:
            self._start_analysis(source, provider, show_deterministic=False)

    def _issue_lines(self) -> list[str]:
        product_warnings = self._product_warning_issues()
        row_warnings = [
            {"code": "row-warning", "message": message}
            for message in self.table_model.row_warning_messages()
        ]
        warnings = [
            issue for issue in product_warnings + row_warnings
            if issue.get("message", "") not in self.reviewed_issue_messages
        ]
        blockers = self.current_contract.get("hard_blockers", [])
        lines = [f"Hard blockers: {len(blockers)}", f"Warnings: {len(warnings)}"]
        for issue in blockers + warnings:
            message = issue.get("message", "")
            code = issue.get("code", "issue")
            lines.append(f"{code}: {message}")
        return lines

    def _set_issue_lines(self, lines: list[str]) -> None:
        self.issue_list.clear()
        for line in lines:
            item = QListWidgetItem(line)
            if ": " in line:
                item.setData(Qt.ItemDataRole.UserRole, line.split(": ", 1)[1])
            self.issue_list.addItem(item)
        self.issue_list.setVisible(bool(lines))

    def _apply_filter(self) -> None:
        self.table_model.set_filter_text(self.filter_edit.text())
        self.table_model.set_warnings_only(self.warnings_only_checkbox.isChecked())
        self.summary_label.setText(self.summary_text())
        self.show_row_details(0 if self.table_model.rowCount() else -1)
        self._set_issue_lines(self._issue_lines())
        self.table_view.resizeColumnsToContents()

    def _provider_changed(self, provider_name: str) -> None:
        current_model = self.model_name_edit.text().strip()
        if provider_name == "Ollama" and current_model in ("", "qwen3-4b", "qwen/qwen3-32b"):
            self.model_name_edit.setText("qwen3:4b")
        elif provider_name == "LM Studio" and current_model in ("", "qwen3:4b", "qwen3:8b"):
            self.model_name_edit.setText("qwen3-4b")
        self._update_model_controls()

    def _update_model_controls(self) -> None:
        can_use_model = self.provider_combo.currentText() != "Off" and not self._analyzing
        self.model_name_edit.setEnabled(can_use_model)
        self.ask_model_button.setEnabled(can_use_model)

    def _selected_model_provider(self) -> MetadataSuggestionProvider | None:
        provider_name = self.provider_combo.currentText()
        if provider_name == "Off":
            return None
        return self.model_provider_factory(
            self._provider_key(provider_name),
            self.model_name_edit.text().strip(),
        )

    def _provider_key(self, provider_name: str) -> str:
        if provider_name == "Ollama":
            return "ollama"
        if provider_name == "LM Studio":
            return "lm-studio"
        return "off"

    def _detect_available_model_providers(self) -> tuple[str, ...]:
        # The HTTP service does not require lms to be on PATH.
        # Ollama remains an explicit legacy provider, never an auto-selected Windows engine.
        return ("lm-studio",)

    def _provider_labels(self) -> list[str]:
        labels = []
        if "ollama" in self.available_model_providers:
            labels.append("Ollama")
        if "lm-studio" in self.available_model_providers:
            labels.append("LM Studio")
        labels.append("Off")
        return labels

    def _default_provider_label(self) -> str:
        if "lm-studio" in self.available_model_providers:
            return "LM Studio"
        if "ollama" in self.available_model_providers:
            return "Ollama"
        return "Off"

    def _default_model_name(self, provider_name: str) -> str:
        if provider_name == "Ollama":
            return "qwen3:4b"
        if provider_name == "LM Studio":
            return "qwen3-4b"
        return ""

    def _default_model_provider_factory(
        self,
        provider_key: str,
        model_name: str,
    ) -> MetadataSuggestionProvider:
        if provider_key == "ollama":
            return OllamaProvider(base_url=self.app_settings.ollama_base_url or AppSettings.defaults().ollama_base_url,
                                  model=model_name or "qwen3:4b", timeout_seconds=120)
        if provider_key == "lm-studio":
            return LMStudioProvider(base_url=self.app_settings.lm_studio_base_url or AppSettings.defaults().lm_studio_base_url,
                                    model=model_name or "qwen3-4b", timeout_seconds=120)
        raise ValueError(f"Unknown model provider: {provider_key}")

    def _run_analysis_synchronously(
        self,
        source: Path,
        provider: MetadataSuggestionProvider | None,
        show_deterministic: bool = True,
    ) -> None:
        self._active_analysis_source = _source_selection(str(source))
        self._set_analyzing(True)
        try:
            if provider is None:
                contract = analyze_source(source, progress=self._analysis_progress, extra_libraries=self._analysis_library_roots())
            elif show_deterministic:
                contract = analyze_source(source, provider=provider, progress=self._analysis_progress, extra_libraries=self._analysis_library_roots())
            else:
                context = _analyze_source_context(source, progress=self._analysis_progress, extra_libraries=self._analysis_library_roots())
                model_result = _request_model_result(provider, context, progress=self._analysis_progress)
                contract = _build_analysis_payload(context, model_result, progress=self._analysis_progress)
        except Exception as exc:
            self._analysis_failed(str(exc))
            return
        self._analysis_finished(contract)

    def _start_analysis(
        self,
        source: Path,
        provider: MetadataSuggestionProvider | None,
        show_deterministic: bool = True,
    ) -> None:
        self._active_analysis_source = _source_selection(str(source))
        self._set_analyzing(True)
        self.summary_label.setText("Analyzing..." if provider is None else "Asking model...")
        self._set_issue_lines(["Analyzing source..." if provider is None else "Asking model..."])
        thread = QThread(self)
        worker = AnalysisWorker(source, provider=provider, extra_libraries=self._analysis_library_roots())
        worker.moveToThread(thread)

        thread.started.connect(worker.run)
        worker.progress.connect(self._analysis_progress)
        if show_deterministic:
            worker.deterministic_finished.connect(self._analysis_deterministic_finished)
        worker.finished.connect(self._analysis_finished)
        worker.failed.connect(self._analysis_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._analysis_thread_finished)
        thread.finished.connect(thread.deleteLater)

        self.analysis_thread = thread
        self.analysis_worker = worker
        thread.start()

    def _analysis_deterministic_finished(self, contract: dict[str, Any]) -> None:
        if contract.get("source_selection") == self._selected_review_source:
            self.set_contract(contract)

    def _analysis_finished(self, contract: dict[str, Any]) -> None:
        if not self._analyzing or contract.get("source_selection") == self._selected_review_source:
            if self._should_merge_model_contract(contract):
                self._show_model_suggestions(contract)
            else:
                self.set_contract(contract)
        if self.analysis_thread is None:
            self._set_analyzing(False)

    def _analysis_failed(self, message: str) -> None:
        if self._active_analysis_source == self._selected_review_source:
            self.summary_label.setText("Analysis failed")
            self._set_issue_lines([f"Analysis failed: {message}"])
            self._analysis_progress(f"Analysis failed: {message}")
        if self.analysis_thread is None:
            self._set_analyzing(False)

    def _analysis_progress(self, message: str) -> None:
        self.statusBar().showMessage(message)

    def _analysis_thread_finished(self) -> None:
        self.analysis_thread = None
        self.analysis_worker = None
        self._set_analyzing(False)

    def _shared_busy(self) -> bool:
        return (self._analyzing or self._package_thread is not None or self.product_page.is_running()
                or self.character_conversion_page.is_running() or self.settings_page.is_running())

    def _refresh_shared_controls(self) -> None:
        busy = self._shared_busy()
        active = self.tabs.currentIndex()
        for index in range(self.tabs.count()):
            enabled = not busy or index == active
            self.tabs.setTabEnabled(index, enabled)
            self.tabs.setTabToolTip(index, "" if enabled else "Wait for the current operation to finish.")
        self.settings_button.setEnabled(not busy)
        self.back_button.setEnabled(not busy)
        self.settings_page.set_blocked(self._analyzing or self._package_thread is not None
                                       or self.product_page.is_running() or self.character_conversion_page.is_running())
        self.dim_packager_page.source_picker.setEnabled(not busy)
        self.pose_converter_page.source_picker.setEnabled(not busy)
        pose_ready = bool((value := self.pose_source_edit.text().strip()) and POSE_SOURCE.accepts(Path(value)))
        self.pose_converter_page.options.setVisible(pose_ready)
        self.pose_converter_page.options.setEnabled(not busy)
        self.pose_convert_button.setEnabled(not busy and pose_ready)
        package_busy = self._analyzing or self._package_thread is not None or self.settings_page.is_running()
        self.character_conversion_page.set_blocked(package_busy or self.product_page.is_running())
        self.product_page.set_blocked(package_busy or self.character_conversion_page.is_running())
        self.dim_packager_page.destination.setEnabled(not busy)
        self._refresh_gather_controls()
        self._refresh_package_actions()

    def _refresh_package_actions(self) -> None:
        busy = self._shared_busy()
        available = bool(self.app_settings.dim_downloads_folder.strip())
        for button, paths in ((self.dim_send_button, self._dim_zips), (self.pose_send_button, self._pose_zips)):
            button.setVisible(bool(paths))
            button.setText("Send ZIPs to DIM" if len(paths) > 1 else "Send ZIP to DIM")
            button.setEnabled(available and not busy)
            button.setToolTip("" if available else "Set the DIM downloads folder in Settings.")
        self.pose_open_output_button.setVisible(bool(self._pose_zips))
        self.pose_open_output_button.setEnabled(not busy)

    def _send_package_to_dim(self, paths: tuple[Path, ...]) -> None:
        configured = self.app_settings.dim_downloads_folder.strip()
        if not paths or not configured or self._shared_busy():
            return
        folder = Path(configured).expanduser()
        self._start_package_worker(
            lambda progress, _: send_zips_to_dim(paths, folder, progress),
            lambda count: self._analysis_progress(f"Sent {count} ZIP file(s) to DIM downloads."),
            lambda message: self._analysis_progress(f"Could not send ZIP to DIM: {message}"),
        )

    def _start_package_worker(self, work, finished, failed) -> None:
        self._package_thread = thread = QThread(self)
        self._package_worker = worker = ProductWorker(work)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._analysis_progress)
        self._package_success, self._package_failure = finished, failed
        worker.finished.connect(self._package_worker_succeeded)
        worker.failed.connect(self._package_worker_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(self._package_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._refresh_shared_controls()
        thread.start()

    @Slot(object)
    def _package_worker_succeeded(self, result) -> None:
        self._package_success(result)

    @Slot(str)
    def _package_worker_failed(self, message) -> None:
        self._package_failure(message)

    @Slot()
    def _package_thread_finished(self) -> None:
        self._package_thread = self._package_worker = None
        self._package_success = self._package_failure = None
        self._refresh_shared_controls()

    def _set_analyzing(self, analyzing: bool) -> None:
        self._analyzing = analyzing
        self.source_edit.setEnabled(not analyzing)
        self.browse_button.setEnabled(not analyzing)
        self.analyze_button.setEnabled(not analyzing)
        self.provider_combo.setEnabled(not analyzing)
        self.build_package_button.setEnabled(not analyzing)
        self.gather_button.setEnabled(not analyzing)
        self.go_to_output_folder_button.setEnabled(not analyzing)
        self.choose_product_image_button.setEnabled(not analyzing)
        self.pose_source_edit.setEnabled(not analyzing)
        self.pose_output_edit.setEnabled(not analyzing)
        self.pose_open_output_button.setEnabled(not analyzing)
        self._update_model_controls()
        self._refresh_shared_controls()

    def _after_warning_resolution(self) -> None:
        self.summary_label.setText(self.summary_text())
        self._set_issue_lines(self._issue_lines())
        self.show_row_details(0 if self.table_model.rowCount() else -1)
        self.table_view.resizeColumnsToContents()

    def _ensure_product_metadata(self) -> None:
        product = self.current_contract.setdefault("product", {})
        source_path = product.get("source_path", "")
        if not product.get("product_name"):
            product["product_name"] = Path(source_path).stem if source_path else ""
        if not product.get("store_display_name"):
            product["store_display_name"] = product.get("store_id") or self.app_settings.default_store.display_name
        matching_store = self._matching_store(str(product.get("store_display_name") or product.get("store_id") or ""))
        if not product.get("store_id"):
            product["store_id"] = matching_store.store_id if matching_store else self.app_settings.default_store.store_id
        if not product.get("store_prefix"):
            product["store_prefix"] = matching_store.dim_prefix if matching_store else self.app_settings.default_store.dim_prefix
        if not product.get("store_code"):
            product["store_code"] = matching_store.default_code if matching_store else self.app_settings.default_store.default_code
        if not product.get("product_token"):
            product["product_token"] = str(self.app_settings.next_product_number)
        if not product.get("global_id"):
            product["global_id"] = str(uuid4())
        artists = [str(artist) for artist in product.get("artists", []) if str(artist)]
        primary_artist = str(product.get("primary_artist", ""))
        if not artists and primary_artist:
            artists = [primary_artist]
            product["artists"] = artists
        if artists and not primary_artist:
            product["primary_artist"] = artists[0]
        self._refresh_product_token_assignment()

    def _populate_product_fields(self) -> None:
        product = self.current_contract.get("product", {})
        self._syncing_product_fields = True
        try:
            self.product_name_edit.setText(str(product.get("product_name", "")))
            self.store_combo.setCurrentText(str(product.get("store_display_name", "") or product.get("store_id", "")))
            self.store_prefix_edit.setText(str(product.get("store_prefix", "")))
            self.store_code_edit.setText(str(product.get("store_code", "")))
            self.token_edit.setText(str(product.get("product_token", "")))
            self.guid_edit.setText(str(product.get("global_id", "")))
            self.artists_edit.setText("; ".join(str(artist) for artist in product.get("artists", []) if str(artist)))
            self._set_product_image_text(str(product.get("product_image", "")))
        finally:
            self._syncing_product_fields = False

    def _store_changed(self, store_name: str) -> None:
        if self._syncing_product_fields:
            return
        store = self._matching_store(store_name)
        if store is not None:
            self.store_prefix_edit.setText(store.dim_prefix)
            if not self.store_code_edit.text().strip():
                self.store_code_edit.setText(store.default_code)
        self._product_metadata_changed()
        self._refresh_product_token_assignment(update_control=True)

    def _product_metadata_changed(self) -> None:
        if self._syncing_product_fields:
            return
        product = self.current_contract.setdefault("product", {})
        artists = _split_product_artists(self.artists_edit.text())
        store_name = self.store_combo.currentText().strip()
        matching_store = self._matching_store(store_name)
        product["product_name"] = self.product_name_edit.text().strip()
        product["store_display_name"] = store_name
        product["store_id"] = matching_store.store_id if matching_store is not None else store_name
        product["store_prefix"] = self.store_prefix_edit.text().strip()
        product["store_code"] = self.store_code_edit.text().strip()
        product["product_token"] = self.token_edit.text().strip()
        if self._has_manual_product_token():
            product["product_token_source"] = "manual"
            product["product_token_is_new_generated"] = False
        product["global_id"] = self.guid_edit.text().strip()
        product["product_image"] = self.product_image_path_edit.text().strip()
        product["artists"] = artists
        product["primary_artist"] = artists[0] if artists else ""
        self.summary_label.setText(self.summary_text())

    def _refresh_product_token_assignment(self, update_control: bool = False) -> None:
        product = self.current_contract.setdefault("product", {})
        source_path = str(product.get("source_path") or self.source_edit.text().strip())
        if not source_path:
            return
        if self._has_manual_product_token():
            product["product_token_source"] = "manual"
            product["product_token_is_new_generated"] = False
            return
        try:
            assignment = resolve_product_token(
                self.token_registry_path,
                source_identity=source_identity_from_path(Path(source_path)),
                workflow_label="DIM Packager",
                output_store_id=str(product.get("store_id", "")),
                generated_product_name=str(product.get("product_name", "")),
                next_product_number=self.app_settings.next_product_number,
            )
        except (OSError, ProductTokenRegistryError) as exc:
            product["product_token_registry_error"] = str(exc)
            self._set_product_token_registry_issue(str(exc))
            return
        product["product_token"] = assignment.token
        product["product_token_source"] = assignment.token_source
        product["product_token_is_new_generated"] = assignment.is_new_generated
        product["product_token_last_auto"] = assignment.token
        product.pop("product_token_registry_error", None)
        self._clear_product_token_warnings("product-token-registry")
        if update_control:
            self._syncing_product_fields = True
            try:
                self.token_edit.setText(assignment.token)
            finally:
                self._syncing_product_fields = False

    def _has_manual_product_token(self) -> bool:
        product = self.current_contract.setdefault("product", {})
        last_auto = str(product.get("product_token_last_auto", ""))
        current = str(product.get("product_token", ""))
        return bool(last_auto and current and current != last_auto)

    def _product_token_source_for_build(self, source_identity) -> str:
        product = self.current_contract.setdefault("product", {})
        assigned_token = str(product.get("product_token", ""))
        if source_identity.source_product_token and assigned_token == source_identity.source_product_token:
            return "source"
        if self._has_manual_product_token():
            return "manual"
        if (
            assigned_token == str(product.get("product_token_last_auto", ""))
            and str(product.get("product_token_source", "")) == "generated"
        ):
            return "generated"
        return "manual"

    def _advance_generated_product_token_if_current(
        self, product: dict[str, Any], token_source: str, assigned_token: str
    ) -> None:
        if (
            bool(product.get("product_token_is_new_generated"))
            and token_source == "generated"
            and assigned_token == str(self.app_settings.next_product_number)
        ):
            self._save_next_product_number(self.app_settings.next_product_number + 1)
            product["product_token_is_new_generated"] = False

    def _set_product_token_registry_issue(self, message: str) -> None:
        warnings = [
            issue for issue in self.current_contract.get("warnings", [])
            if issue.get("code") != "product-token-registry"
        ]
        warnings.append({"code": "product-token-registry", "message": message})
        self.current_contract["warnings"] = warnings
        self._set_issue_lines(self._issue_lines())

    def _clear_product_token_warnings(self, *codes: str) -> None:
        code_set = set(codes)
        warnings = [
            issue for issue in self.current_contract.get("warnings", [])
            if issue.get("code") not in code_set
        ]
        if warnings != self.current_contract.get("warnings", []):
            self.current_contract["warnings"] = warnings
            self._set_issue_lines(self._issue_lines())

    def _save_next_product_number(self, value: int) -> None:
        self.app_settings = replace(self.app_settings, next_product_number=value)
        save_settings(self.settings_path, self.app_settings)

    def _set_product_image_text(self, value: str) -> None:
        self.product_image_path_edit.setText(value)
        drop_zone = getattr(self, "product_image_drop_zone", None)
        if drop_zone is not None:
            drop_zone.set_image_path(self._resolved_product_image_path(value))

    def _resolved_product_image_path(self, value: str) -> Path | None:
        if not value:
            return None
        path = Path(value)
        if path.is_absolute():
            return path
        product = self.current_contract.get("product", {})
        source_path = product.get("source_path") or self.source_edit.text().strip()
        if not source_path or product.get("source_kind") == "zip":
            return None
        base = Path(str(product.get("content_root"))) if product.get("source_kind") == "dsx" else Path(str(source_path))
        content_root = "" if product.get("source_kind") == "dsx" else str(product.get("content_root") or "")
        candidate = base / content_root / value if content_root else base / value
        return candidate

    def _matching_store(self, value: str) -> StoreSettings | None:
        key = value.strip().lower()
        if not key:
            return None
        for store in self.store_catalog:
            if store.display_name.strip().lower() == key or store.store_id.strip().lower() == key:
                return store
        return None

    def _save_current_store_to_catalog(self) -> None:
        product = self.current_contract.get("product", {})
        store_name = str(product.get("store_display_name") or "").strip()
        if not store_name:
            return
        store = StoreSettings(
            display_name=store_name,
            store_id=str(product.get("store_id") or store_name),
            dim_prefix=str(product.get("store_prefix") or ""),
            default_code=str(product.get("store_code") or ""),
        )
        upsert_store(self.store_catalog_path, store)
        self.store_catalog = list(load_store_catalog(self.store_catalog_path))

    def _should_merge_model_contract(self, contract: dict[str, Any]) -> bool:
        product = contract.get("product", {})
        current_product = self.current_contract.get("product", {})
        return (
            bool(product.get("model_provider"))
            and bool(self.current_contract.get("rows"))
            and current_product.get("source_path") == product.get("source_path")
            and self.current_contract.get("source_snapshot") == contract.get("source_snapshot")
        )

    def _merge_model_contract(self, model_contract: dict[str, Any]) -> None:
        merged = deepcopy(self.current_contract)
        current_rows = self.table_model.approved_rows()
        model_rows_by_path = {
            row.get("path", ""): row
            for row in model_contract.get("rows", [])
        }
        for row in current_rows:
            model_row = model_rows_by_path.get(row.get("path", ""))
            if model_row is not None:
                row["model"] = deepcopy(model_row.get("model"))
        merged["rows"] = current_rows
        merged["product"] = {
            **merged.get("product", {}),
            "model_provider": model_contract.get("product", {}).get("model_provider", ""),
            "model_available": model_contract.get("product", {}).get("model_available", False),
        }
        current_warnings = [
            warning for warning in merged.get("warnings", [])
            if warning.get("code") != "model-warning"
        ]
        model_warnings = [
            warning for warning in model_contract.get("warnings", [])
            if warning.get("code") == "model-warning"
        ]
        merged["warnings"] = current_warnings + model_warnings

        self.current_contract = merged
        self.table_model.set_contract(merged)
        self.summary_label.setText(self.summary_text())
        self._set_issue_lines(self._issue_lines())
        self.table_view.resizeColumnsToContents()
        self.show_row_details(0 if self.table_model.rowCount() else -1)

    def _show_model_suggestions(self, model_contract: dict[str, Any]) -> None:
        diffs = _model_suggestion_diffs(self.current_contract, model_contract)
        self._merge_model_contract(model_contract)
        if not diffs:
            self._analysis_progress("Model finished: no suggested changes")
            return
        dialog = ModelSuggestionDialog(diffs, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected_diffs = dialog.selected_diffs()
        if not selected_diffs:
            return
        self.set_contract(_apply_model_suggestion_diffs(self.current_contract, selected_diffs))
        self._analysis_progress(f"Applied {len(selected_diffs)} model suggestion(s)")

    def _product_warning_issues(self) -> list[dict[str, str]]:
        row_warning_messages = set()
        for row in self.current_contract.get("rows", []):
            path = row.get("path", "")
            file_name = path.rsplit("/", 1)[-1]
            for warning in row.get("warnings", []):
                row_warning_messages.add(f"{path}: {warning}")
                row_warning_messages.add(f"{file_name}: {warning}")
        product_issues = []
        for issue in self.current_contract.get("warnings", []):
            message = issue.get("message", "")
            if message not in row_warning_messages:
                product_issues.append(issue)
        return product_issues

    def _apply_style(self) -> None:
        self.setStyleSheet(stylesheet())


def analyze_source(
    source: Path,
    provider: MetadataSuggestionProvider | None = None,
    progress: Callable[[str], None] | None = None,
    extra_libraries: tuple[Path, ...] = (),
) -> dict[str, Any]:
    context = _analyze_source_context(source, progress=progress, extra_libraries=extra_libraries)
    model_result = None
    if provider is not None:
        model_result = _request_model_result(provider, context, progress=progress)
    return _build_analysis_payload(context, model_result, progress=progress)


def _analyze_source_context(
    source: Path,
    progress: Callable[[str], None] | None = None,
    extra_libraries: tuple[Path, ...] = (),
) -> AnalysisContext:
    _report_progress(progress, "Scanning source...")
    scan = scan_source(source, extra_libraries=extra_libraries)
    snapshot = source_snapshot(scan)
    total_files = len(scan.files)
    _report_progress(progress, f"Scanned {total_files} files")
    _report_progress(progress, f"Classifying files... {total_files} / {total_files}")
    inventory = classify_inventory(scan)
    smart_content_count = len(inventory.smart_content)
    _report_progress(progress, f"Inferring metadata... {smart_content_count} / {smart_content_count}")
    inference = infer_metadata(scan, inventory)
    return AnalysisContext(
        scan=scan, inventory=inventory, inference=inference,
        source_selection=_source_selection(str(source)), source_snapshot=snapshot,
    )


def _request_model_result(
    provider: MetadataSuggestionProvider,
    context: AnalysisContext,
    progress: Callable[[str], None] | None = None,
) -> ModelSuggestionResult:
    smart_content_count = len(context.inventory.smart_content)
    _report_progress(
        progress,
        f"Asking {_provider_progress_label(provider)}... {smart_content_count} / {smart_content_count}",
    )
    return request_model_suggestions(provider, build_model_packet(context.inference))


def _build_analysis_payload(
    context: AnalysisContext,
    model_result: ModelSuggestionResult | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    _report_progress(progress, "Building review grid...")
    contract = build_review_contract(context.scan, context.inventory, context.inference, model_result)
    payload = contract_to_dict(contract)
    payload["source_selection"] = context.source_selection
    payload["source_snapshot"] = context.source_snapshot
    if context.scan.source_kind == "dsx":
        payload["gather_source"] = str(Path(context.scan.source_path).resolve())
        payload["gathered_files"] = [asdict(entry) for entry in context.scan.gathered_files]
    _report_progress(progress, _ready_status(payload))
    return payload


def _report_progress(progress: Callable[[str], None] | None, message: str) -> None:
    if progress is not None:
        progress(message)


def _provider_progress_label(provider: MetadataSuggestionProvider) -> str:
    name = str(getattr(provider, "name", "model")).strip() or "model"
    model = str(getattr(provider, "model", "")).strip()
    timeout_seconds = getattr(provider, "timeout_seconds", None)
    display_names = {
        "lm-studio": "LM Studio",
        "ollama": "Ollama",
    }
    parts = [display_names.get(name, name)]
    if model:
        parts.append(model)
    if timeout_seconds:
        parts.append(f"(up to {timeout_seconds}s)")
    return " ".join(parts)


def _model_suggestion_diffs(
    current_contract: dict[str, Any],
    model_contract: dict[str, Any],
) -> list[dict[str, Any]]:
    current_rows_by_path = {
        row.get("path", ""): row
        for row in current_contract.get("rows", [])
    }
    diffs: list[dict[str, Any]] = []
    for model_row in model_contract.get("rows", []):
        path = model_row.get("path", "")
        current_row = current_rows_by_path.get(path)
        model_fields = model_row.get("model")
        if current_row is None or not model_fields:
            continue
        final_fields = current_row.get("final", {})
        for field in ("content_type", "categories", "compatibility_base", "compatibilities"):
            current_value = _metadata_value(final_fields, field)
            suggested_value = _metadata_value(model_fields, field)
            if not _has_suggestion_value(suggested_value):
                continue
            if current_value != suggested_value:
                diffs.append(
                    _harden_model_diff(
                        {
                            "path": path,
                            "field": field,
                            "current": current_value,
                            "suggested": suggested_value,
                        }
                    )
                )

    return diffs


def _harden_model_diff(diff: dict[str, Any]) -> dict[str, Any]:
    reasons = _model_diff_risk_reasons(diff)
    if reasons:
        return {
            **diff,
            "risk": "blocked",
            "risk_reasons": reasons,
        }
    return diff


def _model_diff_risk_reasons(diff: dict[str, Any]) -> list[str]:
    path = str(diff.get("path", "")).lower().replace("\\", "/")
    field = str(diff.get("field", ""))
    current = diff.get("current")
    suggested = diff.get("suggested")
    reasons: list[str] = []
    if field == "categories":
        suggested_categories = _lower_list(suggested)
        if _path_contains_segment(path, "clothing") and any(
            category.startswith("/default/scenes") for category in suggested_categories
        ):
            reasons.append("category conflicts with clothing path")
        if _path_contains_segment(path, "materials") and any(
            category.startswith("/default/shaders") for category in suggested_categories
        ):
            reasons.append("category conflicts with materials path")
    if field == "compatibility_base":
        current_text = str(current or "").strip()
        suggested_text = str(suggested or "").strip()
        if not current_text and suggested_text:
            reasons.append("model added compatibility base")
        elif (
            current_text
            and suggested_text
            and current_text != suggested_text
            and _normalize_compatibility_base(current_text) == _normalize_compatibility_base(suggested_text)
        ):
            reasons.append("model shortened compatibility base")
    return reasons


def _path_contains_segment(path: str, segment: str) -> bool:
    return f"/{segment}/" in f"/{path}/"


def _lower_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).lower() for item in value if str(item)]
    text = str(value or "")
    return [text.lower()] if text else []


def _normalize_compatibility_base(value: str) -> str:
    normalized = value.strip().rstrip("/")
    if normalized.lower().endswith("/base"):
        normalized = normalized[:-5]
    return normalized.lower()


def _is_blocked_model_diff(diff: dict[str, Any]) -> bool:
    return diff.get("risk") == "blocked"


def _apply_model_suggestion_diffs(
    contract: dict[str, Any],
    diffs: list[dict[str, Any]],
) -> dict[str, Any]:
    updated = deepcopy(contract)
    rows_by_path = {
        row.get("path", ""): row
        for row in updated.get("rows", [])
    }
    for diff in diffs:
        if _is_blocked_model_diff(diff):
            continue
        row = rows_by_path.get(diff.get("path", ""))
        if row is None:
            continue
        final = row.setdefault("final", {})
        final[str(diff.get("field", ""))] = deepcopy(diff.get("suggested"))
    return updated


def _metadata_value(fields: dict[str, Any], field: str) -> Any:
    value = fields.get(field, [] if field in {"categories", "compatibilities"} else "")
    if field in {"categories", "compatibilities"}:
        if isinstance(value, str):
            return [value] if value else []
        return [str(item) for item in value if str(item)]
    return str(value)


def _has_suggestion_value(value: Any) -> bool:
    if isinstance(value, list):
        return bool(value)
    return bool(str(value))


def _model_diff_label(diff: dict[str, Any]) -> str:
    prefix = ""
    if _is_blocked_model_diff(diff):
        prefix = f"BLOCKED ({'; '.join(diff.get('risk_reasons', []))}) | "
    return (
        f"{prefix}{diff.get('path', '')} | "
        f"{_field_label(str(diff.get('field', '')))}: "
        f"{_display_diff_value(diff.get('current'))} -> {_display_diff_value(diff.get('suggested'))}"
    )


def _field_label(field: str) -> str:
    return {
        "content_type": "Content Type",
        "categories": "Category",
        "compatibility_base": "Compatibility Base",
        "compatibilities": "Compatibilities",
    }.get(field, field)


def _display_diff_value(value: Any) -> str:
    if isinstance(value, list):
        return "; ".join(str(item) for item in value) or "-"
    return str(value) or "-"


def _dim_package_summary(paths: tuple[Path, ...]) -> str:
    if len(paths) > 1:
        return f"Built {len(paths)} DIM ZIPs in {paths[0].parent}. Install every part."
    return f"Package built: {paths[0]}" if paths else "No ZIP file was reported."


def _split_product_artists(value: str) -> list[str]:
    normalized = value.replace("\n", ";").replace(",", ";")
    return [part.strip() for part in normalized.split(";") if part.strip()]


def _converted_pose_product_name(source: Path, preset: PoseConversionPreset = PoseConversionPreset.G8_TO_G9) -> str:
    support_name = _support_product_name_from_source(source)
    if support_name:
        return _convert_pose_product_name_for_preset(support_name, preset)
    name = source.stem
    name = re.sub(r"^[A-Z]{0,6}\d{8}-\d{2}_", "", name)
    return _convert_pose_product_name_for_preset(name, preset) or "Converted Pose Product"


def _support_product_name_from_source(source: Path) -> str:
    if source.is_file() and source.suffix.lower() == ".dsx":
        try:
            return parse_support_metadata(source.read_bytes()).product_name
        except (OSError, SupportParseError):
            return ""
    try:
        scan = scan_source(source)
    except Exception:
        return ""
    for source_file in scan.files:
        path = source_file.content_path.lower()
        if not path.startswith("runtime/support/") or not path.endswith(".dsx"):
            continue
        try:
            metadata = parse_support_metadata(read_source_file(scan, source_file))
        except (OSError, SupportParseError):
            continue
        if metadata.product_name:
            return metadata.product_name
    return ""


def _convert_pose_product_name_to_g9(name: str) -> str:
    return _convert_pose_product_name_for_preset(name, PoseConversionPreset.G8_TO_G9)


def _convert_pose_product_name_for_preset(name: str, preset: PoseConversionPreset) -> str:
    if preset == PoseConversionPreset.G8_TO_G9:
        replacements = (
            ("Genesis8Female", "Genesis9"),
            ("Genesis8Male", "Genesis9"),
            ("Genesis 8 Female", "Genesis 9"),
            ("Genesis 8 Male", "Genesis 9"),
            ("G8F", "G9"),
            ("G8M", "G9"),
        )
    elif preset == PoseConversionPreset.G9_TO_G8_MALE:
        replacements = (("Genesis9", "Genesis8Male"), ("Genesis 9", "Genesis 8 Male"), ("G9", "G8M"))
    elif preset == PoseConversionPreset.G9_TO_G8_MERGED:
        replacements = (("Genesis9", "Genesis8"), ("Genesis 9", "Genesis 8"), ("G9", "G8"))
    else:
        replacements = (("Genesis9", "Genesis8Female"), ("Genesis 9", "Genesis 8 Female"), ("G9", "G8F"))
    converted = name
    for old, new in replacements:
        converted = converted.replace(old, new)
    return converted


def _default_store_catalog_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "stores.json"


def _source_selection(value: str) -> str:
    value = value.strip()
    return str(Path(value).resolve()) if value else ""


def _settings_icon() -> QIcon:
    # Lucide Settings icon.
    svg = b"""
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"
        stroke="#e8eaed" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="M12.22 2h-.44a2 2 0 0 0-2 2v.18a2 2 0 0 1-1 1.73l-.43.25a2 2 0 0 1-2 0l-.15-.08
        a2 2 0 0 0-2.73.73l-.22.38a2 2 0 0 0 .73 2.73l.15.1a2 2 0 0 1 1 1.72v.51a2 2 0 0 1-1 1.74l-.15.09
        a2 2 0 0 0-.73 2.73l.22.38a2 2 0 0 0 2.73.73l.15-.08a2 2 0 0 1 2 0l.43.25a2 2 0 0 1 1 1.73V20
        a2 2 0 0 0 2 2h.44a2 2 0 0 0 2-2v-.18a2 2 0 0 1 1-1.73l.43-.25a2 2 0 0 1 2 0l.15.08
        a2 2 0 0 0 2.73-.73l.22-.38a2 2 0 0 0-.73-2.73l-.15-.1a2 2 0 0 1-1-1.72v-.51
        a2 2 0 0 1 1-1.74l.15-.09a2 2 0 0 0 .73-2.73l-.22-.38a2 2 0 0 0-2.73-.73l-.15.08
        a2 2 0 0 1-2 0l-.43-.25a2 2 0 0 1-1-1.73V4a2 2 0 0 0-2-2z"/>
      <circle cx="12" cy="12" r="3"/>
    </svg>
    """
    return _svg_icon(svg)


def _library_info_icon() -> QIcon:
    # Lucide Info icon.
    return _svg_icon(b"""
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"
        stroke="#e8eaed" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>
    </svg>
    """)


def _help_icon() -> QIcon:
    # Lucide Circle Help icon.
    return _svg_icon(b"""
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"
        stroke="#e8eaed" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/>
      <path d="M12 17h.01"/>
    </svg>
    """)


def _back_icon() -> QIcon:
    # Lucide Arrow Left icon.
    return _svg_icon(b"""
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"
        stroke="#e8eaed" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <path d="m12 19-7-7 7-7"/><path d="M19 12H5"/>
    </svg>
    """)


def _svg_icon(svg: bytes) -> QIcon:
    renderer = QSvgRenderer(svg)
    if not renderer.isValid():
        return QIcon()
    pixmap = QPixmap(36, 36)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


def _default_settings_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "settings.json"


def _default_token_registry_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "product-tokens.json"


def _open_folder_with_desktop(path: Path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def _ready_status(contract: dict[str, Any]) -> str:
    rows = len(contract.get("rows", []))
    blockers = len(contract.get("hard_blockers", []))
    warnings = len(contract.get("warnings", []))
    return f"Ready: {rows} rows, {blockers} blockers, {warnings} warnings"
