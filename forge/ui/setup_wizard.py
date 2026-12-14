from __future__ import annotations

from configparser import ConfigParser, Error as ConfigError
from dataclasses import replace
import os
from pathlib import Path

from PySide6.QtCore import QObject, QStandardPaths, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)

from forge.character_conversion.daz_environment import (
    custom_daz_profile, daz_profiles, is_temporary_forge_profile, merge_libraries, probe_daz_environment,
)
from forge.ui.theme import heading


class DazSetupWorker(QObject):
    finished = Signal(object, str)

    def __init__(self, profile, probe=probe_daz_environment):
        super().__init__()
        self.profile = profile
        self.probe = probe

    @Slot()
    def run(self):
        try:
            result = self.probe(self.profile)
        except (OSError, ValueError, TypeError) as exc:
            self.finished.emit(None, str(exc))
        else:
            self.finished.emit(result, "")


def detect_dim_downloads() -> str:
    candidates: list[Path] = []
    if roaming := os.environ.get("APPDATA"):
        accounts = Path(roaming) / "DAZ 3D" / "InstallManager" / "UserAccounts"
        for account in accounts.glob("*.ini"):
            config = ConfigParser(interpolation=None, strict=False)
            try:
                config.read(account, encoding="utf-8-sig")
            except (OSError, ConfigError, UnicodeError):
                continue
            for section in config.sections():
                if value := config.get(section, "DownloadPath", fallback="").strip().strip('"'):
                    path = Path(os.path.expandvars(value)).expanduser()
                    if path.is_absolute() and path.is_dir():
                        candidates.append(path.resolve())
    unique = tuple(dict.fromkeys(candidates))
    if unique:
        # Do not silently choose another account's downloads.
        return str(unique[0]) if len(unique) == 1 else ""
    if public := os.environ.get("PUBLIC"):
        default = Path(public) / "Documents" / "DAZ 3D" / "InstallManager" / "Downloads"
        if default.is_dir():
            return str(default)
    return ""


class SetupWizard(QDialog):
    def __init__(self, settings, save, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Forge Setup")
        self.setModal(True)
        self.resize(620, 465)
        self.settings = settings
        self._save = save
        self.connection = settings.daz_connection
        self.content_libraries = settings.content_libraries
        self._worker = self._thread = None
        self.open_preparation = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 18)
        self.step_label = QLabel()
        self.step_label.setProperty("forgeRole", "muted")
        layout.addWidget(self.step_label)
        self.steps = QStackedWidget()
        layout.addWidget(self.steps, 1)

        daz = self._step("Connect DAZ Studio", "Forge can read your mapped libraries from a saved DAZ Studio instance.")
        self.profile = QComboBox()
        profiles = list(daz_profiles())
        saved = self.connection.profile if self.connection else None
        if saved and is_temporary_forge_profile(saved.settings_source):
            saved = None
        if saved and not saved.custom and saved not in profiles:
            profiles.append(saved)
        for profile in profiles:
            self.profile.addItem(profile.label, profile)
        self.custom_index = self.profile.count()
        self.profile.addItem("Custom executable")
        self.profile.setAccessibleName("DAZ Studio instance")
        self.executable = QLineEdit()
        self.executable.setAccessibleName("DAZ Studio executable")
        self.executable.setReadOnly(True)
        self._custom = ""
        if saved:
            if saved.custom:
                self._custom = saved.executable
                self.profile.setCurrentIndex(self.custom_index)
            else:
                self.profile.setCurrentIndex(profiles.index(saved))
        profile_row = QHBoxLayout()
        profile_row.addWidget(self.profile, 1)
        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self._connect)
        profile_row.addWidget(self.connect_button)
        daz.addLayout(profile_row)
        exe_row = QHBoxLayout()
        exe_row.addWidget(self.executable, 1)
        browse = QPushButton("Browse...")
        browse.setAccessibleName("Browse for DAZ Studio")
        browse.clicked.connect(self._browse_executable)
        self.exe_browse = browse
        exe_row.addWidget(browse)
        daz.addLayout(exe_row)
        self.connection_status = QLabel()
        self.connection_status.setWordWrap(True)
        self.connection_status.setProperty("forgeRole", "muted")
        daz.addWidget(self.connection_status)
        manual_row = QHBoxLayout()
        self.manual_status = QLabel()
        self.manual_status.setProperty("forgeRole", "muted")
        self._show_manual_count()
        manual_row.addWidget(self.manual_status, 1)
        self.add_library = QPushButton("Add Library...")
        self.add_library.clicked.connect(self._add_library)
        manual_row.addWidget(self.add_library)
        daz.addLayout(manual_row)
        daz.addStretch(1)
        self.profile.currentIndexChanged.connect(self._profile_changed)
        self._profile_changed()

        exports = self._step("Choose an export folder", "Use a folder outside your installed DAZ content libraries.")
        documents = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        suggested = str((Path(documents) if documents else Path.home()) / "Daz Forge Exports")
        self.export = QLineEdit(settings.default_output_folder or suggested)
        self._folder_row(exports, "Export folder", self.export)
        exports.addStretch(1)

        dim = self._step(
            "DIM downloads",
            "Optional. Use the Downloads folder already configured in DAZ Install Manager. "
            "Forge only uses it when you choose Send ZIP to DIM.",
        )
        self.dim = QLineEdit(settings.dim_downloads_folder or detect_dim_downloads())
        self._folder_row(dim, "DIM downloads", self.dim)
        dim.addSpacing(10)
        dim.addWidget(heading("Skin conversion", section=True))
        prep_note = QLabel(
            "To convert Genesis 8 or 8.1 skins to Genesis 9, use Prepare Forge for your "
            "source profile. Choose one atlas resolution:\n"
            "2K (2048 px): faster prep, less disk space.\n"
            "4K (4096 px): finer UV remapping, slower prep, more disk space.\n"
            "Atlas resolution does not set the exported texture size."
        )
        prep_note.setWordWrap(True)
        prep_note.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        prep_note.setProperty("forgeRole", "muted")
        dim.addWidget(prep_note)
        self.open_settings_button = QPushButton("Open Settings")
        self.open_settings_button.setToolTip("Finish setup and go to Prepare Forge")
        self.open_settings_button.clicked.connect(lambda: self._finish(open_preparation=True))
        dim.addWidget(self.open_settings_button, alignment=Qt.AlignmentFlag.AlignLeft)
        dim.addStretch(1)

        self.message = QLabel()
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.suppress = QCheckBox("Don't show at startup")
        self.suppress.setChecked(settings.suppress_setup_wizard)
        layout.addWidget(self.suppress)
        actions = QHBoxLayout()
        self.skip_button = QPushButton("Skip for now")
        self.skip_button.clicked.connect(self.reject)
        actions.addWidget(self.skip_button)
        actions.addStretch(1)
        self.back = QPushButton("Back")
        self.back.clicked.connect(lambda: self._show_step(self.steps.currentIndex() - 1))
        actions.addWidget(self.back)
        self.next = QPushButton("Next")
        self.next.setProperty("forgeAction", "primary")
        self.next.clicked.connect(self._advance)
        actions.addWidget(self.next)
        layout.addLayout(actions)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self._show_step(0)

    def _step(self, title, description):
        step = QWidget()
        layout = QVBoxLayout(step)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(heading(title))
        label = QLabel(description)
        label.setWordWrap(True)
        label.setProperty("forgeRole", "muted")
        layout.addWidget(label)
        self.steps.addWidget(step)
        return layout

    def _folder_row(self, layout, label, edit):
        form = QFormLayout()
        field = QLabel(label)
        field.setBuddy(edit)
        row = QHBoxLayout()
        row.addWidget(edit, 1)
        browse = QPushButton("Browse...")
        browse.setAccessibleName(f"Browse for {label.lower()}")
        browse.clicked.connect(lambda: self._choose_folder(label, edit))
        row.addWidget(browse)
        form.addRow(field, row)
        layout.addLayout(form)

    def _choose_folder(self, title, edit):
        path = QFileDialog.getExistingDirectory(self, f"Select {title}", edit.text())
        if path:
            edit.setText(path)

    def _browse_executable(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Locate DAZ Studio", self.executable.text(), "DAZ Studio executable (DAZStudio.exe DAZStudio)",
        )
        if path:
            self._custom = path
            self.profile.setCurrentIndex(self.custom_index)
            self._profile_changed()

    def _add_library(self):
        start = self.content_libraries[-1] if self.content_libraries else ""
        path = QFileDialog.getExistingDirectory(self, "Select a DAZ Content Library", start)
        if path:
            self.content_libraries = merge_libraries(self.content_libraries, (path,))
            self._show_manual_count()

    def _show_manual_count(self):
        self.manual_status.setText(f"{len(self.content_libraries)} manually added libraries"
                                   if self.content_libraries else "No manual libraries")
        self.manual_status.setToolTip("\n".join(self.content_libraries))

    def _profile_changed(self):
        profile = self.profile.currentData()
        path = profile.executable if profile else self._custom
        self.executable.setText(path)
        current = self.connection and (
            self.connection.profile == profile or
            (profile is None and self.connection.profile.custom and self.connection.profile.executable == path)
        )
        if current:
            text = f"Connected | {len(self.connection.libraries)} mapped libraries"
            self.connect_button.setText("Check Again")
        else:
            text = "Not connected" if path else "DAZ Studio not found. Browse to it or continue without it."
            self.connect_button.setText("Connect")
        self.connection_status.setText(text)
        self.connect_button.setEnabled(bool(path) and self._thread is None)

    def _connect(self):
        try:
            profile = self.profile.currentData() or custom_daz_profile(self._custom)
        except (OSError, ValueError) as exc:
            self.connection_status.setText(str(exc))
            return
        self._thread = QThread(self)
        self._worker = DazSetupWorker(profile, probe_daz_environment)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.finished.connect(self._connected)
        self._worker.finished.connect(self._thread.quit)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._connection_finished)
        self._thread.finished.connect(self._thread.deleteLater)
        for control in (self.profile, self.connect_button, self.exe_browse, self.next, self.skip_button):
            control.setEnabled(False)
        self.connection_status.setText("Reading mapped libraries from DAZ Studio...")
        self._thread.start()

    @Slot(object, str)
    def _connected(self, result, error):
        if result is None:
            self.connection_status.setText(f"Could not connect: {error}")
        else:
            self.connection = result.connection
            if self.connection.profile.custom:
                self._custom = self.connection.profile.executable
                self.executable.setText(self._custom)
            self.connection_status.setText(f"Connected | {len(self.connection.libraries)} mapped libraries")

    @Slot()
    def _connection_finished(self):
        self._thread = self._worker = None
        for control in (self.profile, self.connect_button, self.exe_browse, self.next, self.skip_button):
            control.setEnabled(True)

    def _show_step(self, index):
        self.steps.setCurrentIndex(index)
        self.step_label.setText(f"Step {index + 1} of {self.steps.count()}")
        self.back.setVisible(index > 0)
        self.next.setText("Finish" if index == self.steps.count() - 1 else "Next")
        self.message.clear()

    def _advance(self):
        index = self.steps.currentIndex()
        if index < self.steps.count() - 1:
            if index == 1 and not self._valid_folder(self.export):
                return
            self._show_step(index + 1)
            return
        self._finish()

    def _finish(self, *, open_preparation=False):
        if not self._valid_folder(self.dim):
            return
        updated = replace(
            self.settings, daz_connection=self.connection, default_output_folder=self.export.text().strip(),
            dim_downloads_folder=self.dim.text().strip(), setup_wizard_completed=True,
            suppress_setup_wizard=self.suppress.isChecked(), content_libraries=self.content_libraries,
        )
        if self._persist(updated):
            self.open_preparation = open_preparation
            self.accept()

    def _valid_folder(self, edit):
        value = edit.text().strip()
        path = Path(value).expanduser()
        if value and (not path.is_absolute() or (path.exists() and not path.is_dir())):
            self.message.setText("Choose an absolute folder path or leave this field empty.")
            edit.setFocus()
            return False
        return True

    def _persist(self, settings):
        try:
            self._save(settings)
        except (OSError, ValueError) as exc:
            self.message.setText(f"Setup could not be saved: {exc}")
            return False
        return True

    def reject(self):
        if self._thread is not None:
            return
        suppressed = self.suppress.isChecked()
        if suppressed != self.settings.suppress_setup_wizard:
            if not self._persist(replace(self.settings, suppress_setup_wizard=suppressed)):
                return
        super().reject()
