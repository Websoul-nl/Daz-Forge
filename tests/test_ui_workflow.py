import os
from pathlib import Path
from time import sleep
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QApplication, QLabel, QTextBrowser

from forge.character_conversion.daz_environment import DazConnection, DazProfile
from forge.settings import AppSettings, load_settings
from forge.ui.main_window import MainWindow
from forge.ui.setup_wizard import detect_dim_downloads
from forge.ui.widgets.workflow import export_folder, send_zips_to_dim


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _window(tmp_path, settings=None):
    return MainWindow(
        app_settings=settings, settings_path=tmp_path / "settings.json",
        token_registry_path=tmp_path / "tokens.json", store_catalog_path=tmp_path / "stores.json",
        available_model_providers=(),
    )


def _drop(window, *urls):
    mime = QMimeData()
    mime.setUrls(list(urls))
    event = QDropEvent(QPointF(), Qt.DropAction.CopyAction, mime,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    window.dropEvent(event)
    return event.isAccepted()


def test_source_types_and_settings_do_not_route_drops(qapp, tmp_path):
    window = _window(tmp_path)
    window.show()
    source = tmp_path / "Poses.zip"
    source.touch()
    wrong = tmp_path / "Notes.txt"
    wrong.touch()
    window.tabs.setCurrentWidget(window.pose_converter_page)
    assert not _drop(window, QUrl.fromLocalFile(str(wrong)))
    assert not _drop(window, QUrl.fromLocalFile(str(source)), QUrl.fromLocalFile(str(wrong)))
    assert not _drop(window, QUrl("https://example.invalid/Poses.zip"))
    assert window.pose_converter_page.options.isHidden()
    assert _drop(window, QUrl.fromLocalFile(str(source)))
    assert window.pose_convert_button.isEnabled()
    window.pose_product_name_edit.setText("My edited title")
    window.settings_button.click()
    assert not _drop(window, QUrl.fromLocalFile(str(source)))
    assert not window.source_edit.text()
    window.back_button.click()
    assert window.tabs.currentWidget() is window.pose_converter_page
    assert window.pose_product_name_edit.text() == "My edited title"
    window.close()


def test_export_destination_is_shared_and_override_is_local(qapp, tmp_path):
    exports, dim = tmp_path / "Exports", tmp_path / "DIM"
    window = _window(tmp_path, AppSettings(default_output_folder=str(exports), dim_downloads_folder=str(dim)))
    destinations = (
        window.product_page.destination, window.dim_packager_page.destination,
        window.pose_converter_page.destination, window.character_conversion_page.destination,
    )
    source = tmp_path / "Demo.zip"
    for destination in destinations:
        destination.set_source(source)
        assert destination.path() == exports
    custom = tmp_path / "One Job"
    destinations[2].override.setText(str(custom))
    updated = tmp_path / "New Exports"
    window.settings_page.default_output_folder_edit.setText(str(updated))
    assert window.save_settings_from_page(window.settings_page)
    assert [destination.path() for destination in destinations] == [updated, updated, custom, updated]
    destinations[2].reset_action.trigger()
    assert destinations[2].path() == updated
    assert load_settings(window.settings_path).dim_downloads_folder == str(dim)
    dsx = tmp_path / "Library" / "Runtime" / "Support" / "Product.dsx"
    assert export_folder(AppSettings.defaults(), dsx) == tmp_path / "Daz Forge Exports"


def test_wizard_skip_suppress_reopen_and_finish(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr("forge.ui.setup_wizard.daz_profiles", lambda: ())
    monkeypatch.setattr("forge.ui.setup_wizard.detect_dim_downloads", lambda: "")
    window = _window(tmp_path)
    window.show()
    window.offer_setup_wizard()
    wizard = window.setup_wizard
    assert wizard.suppress.text() == "Don't show at startup"
    wizard.skip_button.click()
    assert window.setup_wizard is None and not window.settings_path.exists()
    window.offer_setup_wizard()
    wizard = window.setup_wizard
    wizard.suppress.setChecked(True)
    wizard.skip_button.click()
    assert load_settings(window.settings_path).suppress_setup_wizard
    window.offer_setup_wizard()
    assert window.setup_wizard is None

    window.settings_button.click()
    window.settings_page.run_wizard_button.click()
    wizard = window.setup_wizard
    wizard.next.click()
    wizard.export.setText("relative/path")
    wizard.next.click()
    assert wizard.steps.currentIndex() == 1
    assert "absolute folder" in wizard.message.text()
    wizard.export.setText(str(tmp_path / "Exports"))
    wizard.next.click()
    wizard.dim.clear()
    wizard.next.click()
    saved = load_settings(window.settings_path)
    assert saved.setup_wizard_completed and saved.suppress_setup_wizard
    assert saved.default_output_folder == str(tmp_path / "Exports")
    assert saved.dim_downloads_folder == ""
    assert window.settings_page.default_output_folder_edit.text() == saved.default_output_folder
    assert window.setup_wizard is None
    assert window.focusWidget() is window.settings_page.run_wizard_button
    window.close()


@pytest.mark.parametrize("from_settings", [False, True])
def test_wizard_can_finish_at_prepare_forge_without_starting_it(qapp, tmp_path, monkeypatch, from_settings):
    monkeypatch.setattr("forge.ui.setup_wizard.daz_profiles", lambda: ())
    monkeypatch.setattr("forge.ui.setup_wizard.detect_dim_downloads", lambda: "")
    window = _window(tmp_path)
    window.show()
    if from_settings:
        window.open_settings()
    prepare_started = []
    monkeypatch.setattr(window, "_start_preparation", lambda *_: prepare_started.append(True))
    window.open_setup_wizard()
    wizard = window.setup_wizard
    assert not wizard.open_settings_button.isVisibleTo(wizard)
    wizard.next.click()
    wizard.export.setText(str(tmp_path / "Exports"))
    wizard.next.click()
    assert wizard.open_settings_button.isVisibleTo(wizard)
    qapp.processEvents()
    note = next(label for label in wizard.findChildren(QLabel) if "2048 px" in label.text())
    assert "4096 px" in note.text()
    assert note.height() >= note.heightForWidth(note.width())
    wizard.dim.setText("relative/path")
    wizard.open_settings_button.click()
    assert window.setup_wizard is wizard
    assert "absolute folder" in wizard.message.text()
    wizard.dim.setText(str(tmp_path / "Downloads"))
    wizard.open_settings_button.click()
    qapp.processEvents()
    assert window.setup_wizard is None
    assert window.shell.currentWidget() is window.settings_screen
    assert window.focusWidget() is window.settings_page.prepare_button
    assert not prepare_started
    saved = load_settings(window.settings_path)
    assert saved.setup_wizard_completed
    assert saved.default_output_folder == str(tmp_path / "Exports")
    assert saved.dim_downloads_folder == str(tmp_path / "Downloads")
    window.close()


def test_saved_temporary_daz_profile_stays_out_of_both_pickers(qapp, tmp_path, monkeypatch):
    executable = str(tmp_path / "DAZStudio.exe")
    default = DazProfile(executable, ".", "DAZ Studio 6")
    temporary = DazProfile(executable, "[ForgeHeadWear_1234]", "Forge temporary")
    monkeypatch.setattr("forge.ui.setup_wizard.daz_profiles", lambda: (default,))
    monkeypatch.setattr("forge.ui.main_window.daz_profiles", lambda: (default,))
    window = _window(tmp_path, AppSettings(daz_connection=DazConnection(temporary, (str(tmp_path),))))
    assert window.settings_page.daz_profile.currentData() == default
    assert window.settings_page.daz_profile.findText(temporary.label) < 0
    window.open_setup_wizard()
    assert window.setup_wizard.profile.currentData() == default
    assert window.setup_wizard.profile.findText(temporary.label) < 0
    assert window.app_settings.effective_libraries == (str(tmp_path),)
    window.close()


def test_wizard_connection_is_saved_on_finish(qapp, tmp_path, monkeypatch):
    profile = DazProfile(str(tmp_path / "DAZStudio.exe"), ".", "Test DAZ")
    connection = DazConnection(profile, (str(tmp_path / "Library"),))
    monkeypatch.setattr("forge.ui.setup_wizard.daz_profiles", lambda: (profile,))
    monkeypatch.setattr("forge.ui.setup_wizard.detect_dim_downloads", lambda: "")
    monkeypatch.setattr("forge.ui.setup_wizard.probe_daz_environment", lambda _: SimpleNamespace(connection=connection))
    window = _window(tmp_path)
    window.open_setup_wizard()
    wizard = window.setup_wizard
    wizard.connect_button.click()
    for _ in range(500):
        if wizard._thread is None:
            break
        qapp.processEvents()
        sleep(.01)
    assert wizard._thread is None
    assert "1 mapped libraries" in wizard.connection_status.text()
    assert not window.settings_path.exists()
    for _ in range(3):
        wizard.next.click()
    assert load_settings(window.settings_path).daz_connection == connection
    assert window._analysis_library_roots() == (tmp_path / "Library",)
    assert "Connected" in window.settings_page.daz_status.text()
    window.close()


def test_dim_detection_and_explicit_copy(tmp_path, monkeypatch):
    roaming = tmp_path / "Roaming"
    accounts = roaming / "DAZ 3D" / "InstallManager" / "UserAccounts"
    accounts.mkdir(parents=True)
    dim = tmp_path / "DIM"
    dim.mkdir()
    (accounts / "test.ini").write_text(f"[General]\nDownloadPath={dim.as_posix()}\n", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(roaming))
    assert Path(detect_dim_downloads()) == dim
    source = tmp_path / "Exported.zip"
    source.write_bytes(b"package")
    assert send_zips_to_dim((source,), dim, lambda _: None) == 1
    assert (dim / source.name).read_bytes() == source.read_bytes()
    source.write_bytes(b"changed")
    with pytest.raises(FileExistsError):
        send_zips_to_dim((source,), dim, lambda _: None)
    assert (dim / source.name).read_bytes() == b"package"
    second_path = tmp_path / "Second DIM"
    second_path.mkdir()
    (accounts / "second.ini").write_text(f"[General]\nDownloadPath={second_path.as_posix()}\n", encoding="utf-8")
    assert detect_dim_downloads() == ""


def test_context_help_opens_the_current_tool(qapp, tmp_path):
    window = _window(tmp_path)
    window.show()
    window.tabs.setCurrentWidget(window.character_conversion_page)
    window.help_button.click()
    browser = window.findChild(QTextBrowser)
    assert browser is not None
    assert browser.window().windowTitle() == "Forge Help | Character"
    assert "Export Materials" in browser.toPlainText()
    browser.window().close()
    window.close()


def test_dim_review_does_not_expand_a_compact_window(qapp, tmp_path):
    window = _window(tmp_path)
    window.resize(900, 600)
    window.tabs.setCurrentWidget(window.dim_packager_page)
    window.show()
    qapp.processEvents()
    window.set_contract({
        "rows": [], "warnings": [{"message": "Test review warning"}], "hard_blockers": [],
    })
    qapp.processEvents()
    assert window.height() == 600
    assert window.dim_packager_page.review_splitter.isVisible()
    assert window.build_package_button.isVisible()
    window.close()
