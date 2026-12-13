from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Event, get_ident
from time import sleep
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPoint, QPointF, QSize, Qt, QUrl
from PySide6.QtGui import QCloseEvent, QDropEvent, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QFileDialog

from forge.material_converter.character import PBR, UBER
from forge.library_setup import BASE_ASSETS, G9_GEOMETRY, G9_UV
from forge.material_converter.product import SkinCandidate
from forge.pose_converter.converter import PoseConversionPreset
from forge.product_workflow import ProductExportResult, ProductMetadata, ProductRequest, TaskOption, TaskOutcome
from forge.settings import AppSettings, load_settings
from forge.ui import app as launcher
from forge.ui.main_window import MainWindow


@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


def _window(tmp_path: Path, **kwargs) -> MainWindow:
    return MainWindow(
        settings_path=tmp_path / "settings.json",
        store_catalog_path=tmp_path / "stores.json",
        token_registry_path=tmp_path / "tokens.json",
        available_model_providers=(),
        **kwargs,
    )


def _wait_for_job(page, qapp) -> None:
    for _ in range(500):
        qapp.processEvents()
        if not page.is_running():
            return
        sleep(0.01)
    pytest.fail("Product worker did not finish")


def _drop(window, path: Path) -> bool:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    event = QDropEvent(
        QPointF(8, 8), Qt.DropAction.CopyAction, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    window.dropEvent(event)
    return event.isAccepted()


def _visible_issues(window) -> str:
    return "\n".join(window.issue_list.item(index).text() for index in range(window.issue_list.count()))


class FakeWorkflow:
    ProductRequest = ProductRequest

    def __init__(self, path: Path, *, generation: str = "G8", poses: bool = True):
        self.choice_paths = (path / "Uber.duf", path / "PBR.duf")
        self.generation = generation
        self.poses = poses
        self.inspect_calls = []
        self.export_calls = []
        self.release_export = Event()
        self.release_export.set()
        self.fail_inspect = False

    def inspect_product(self, source, *, libraries, progress, control=None):
        self.inspect_calls.append((source, libraries, get_ident()))
        progress("Resolving assets")
        if self.fail_inspect:
            raise ValueError("Invalid DSX")
        return SimpleNamespace(
            source=source,
            metadata=ProductMetadata(
                "Mira G8", "DAZ 3D", "Example Vendor", ("A, Sr.", "B"), "42", "original-guid",
                image=str(source.with_suffix(".png")),
            ),
            generation=self.generation,
            skin_choices=tuple(
                SkinCandidate(path, path.stem, SimpleNamespace(shader=shader))
                for path, shader in zip(self.choice_paths, (UBER, PBR))
            ),
            diagnostics=("One referenced asset was not included.",),
            scan=SimpleNamespace(files=(1, 2, 3, 4)),
        )

    def task_options(self, inspection, *, mode, preset, skin, g9_library, uv, prepared_transfer=None):
        if mode == "repack":
            return (TaskOption("package", "Original product", 4, "Ready"),)
        skin_status = "Needs a choice" if skin is None else "Needs attention" if g9_library is None else "Ready"
        return (
            TaskOption("shape", "Shape", 1, "DAZ handoff", "Requires DAZ Studio"),
            TaskOption("skin", "Skin & makeup", 2, skin_status),
            TaskOption("poses", "Poses", int(self.poses), "Ready" if self.poses else "Not in product"),
            TaskOption("wardrobe", "Wardrobe", 1, "Copy only"),
            TaskOption("props", "Props", 0, "Not in product"),
            TaskOption("shaders", "Shaders", 1, "Not supported"),
        )

    def suggest_output_name(self, inspection, mode, preset):
        return inspection.metadata.name if mode == "repack" else f"Mira ({preset.label})"

    def export_product(self, inspection, request, *, output_dir, g9_library, token_registry_path, progress,
                       prepared_transfer=None):
        self.export_calls.append((request, output_dir, g9_library, token_registry_path, get_ident()))
        progress("Writing export")
        if not self.release_export.wait(timeout=3):
            raise RuntimeError("Test did not release export")
        folder = output_dir / request.metadata.name
        return ProductExportResult(
            folder, folder / "Review.json",
            tuple(TaskOutcome(key, "Converted", "Packaged") for key in request.tasks),
        )


def test_product_default_drop_and_browse_clear_old_review(qapp, tmp_path, monkeypatch):
    service = FakeWorkflow(tmp_path, poses=False)
    libraries = (tmp_path / "Installed", tmp_path / "Secondary")
    window = _window(
        tmp_path, product_workflow=service,
        app_settings=AppSettings(content_libraries=tuple(map(str, libraries)), default_daz_library=str(tmp_path / "Clean")),
    )
    page = window.product_page
    assert window.tabs.currentWidget() is page
    assert window.tabs.tabText(0) == "Product"
    assert page.editor.isHidden()
    assert not _drop(window, tmp_path / "Product.duf")
    assert _drop(window, tmp_path / "Product.DSX")
    _wait_for_job(page, qapp)

    source, roots, thread = service.inspect_calls[0]
    assert (source, roots) == (tmp_path / "Product.DSX", libraries)
    assert thread != get_ident()
    assert page.name_edit.text() == "Mira G8"
    assert page.mode_combo.currentText() == "Repack as-is"
    assert "source token" in page.identity_label.text()
    assert page.metadata_panel.isHidden()
    page.metadata_toggle.click()
    assert not page.metadata_panel.isHidden()
    assert page.vendor_edit.text() == "Example Vendor"
    assert page.artists_edit.text() == "A, Sr.; B"
    assert page.image_edit.text() == str(tmp_path / "Product.png")
    assert page.generation_label.text() == "Source generation: G8"
    assert "not included" in page.diagnostics.text()
    assert page.task_counts["package"].text() == "Original product (4)"
    assert page._request().tasks == ("package",)
    assert page.export_button.isEnabled()

    page.mode_combo.setCurrentIndex(1)
    assert "separate install identities" in page.identity_label.text()
    assert page.pose_target.isHidden()
    assert page.task_status["skin"].text() == "Needs a choice"
    assert not page.export_button.isEnabled()

    page.name_edit.setText("Mira Custom")
    page.vendor_edit.setText("Custom Vendor")
    page.inspect_button.click()
    _wait_for_job(page, qapp)
    assert page.mode_combo.currentData() == "convert"
    assert page.name_edit.text() == "Mira Custom"
    assert page.vendor_edit.text() == "Custom Vendor"

    service.fail_inspect = True
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(tmp_path / "Other.dsx"), ""))
    page.browse_button.click()
    _wait_for_job(page, qapp)
    assert page.source_label.text() == "Other.dsx"
    assert page.inspection is None
    assert page.editor.isHidden()
    assert page.status.text() == "Inspection failed: Invalid DSX"


def test_product_picker_remembers_folder_across_launches(qapp, tmp_path, monkeypatch):
    support = tmp_path / "Runtime" / "Support"
    support.mkdir(parents=True)
    source = support / "Pablo.dsx"
    source.touch()
    window = _window(tmp_path)
    monkeypatch.setattr(window.product_page, "inspect_source", lambda: None)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(source), ""))
    window.product_page.browse_button.click()
    settings_path = tmp_path / "settings.json"
    assert load_settings(settings_path).last_product_folder == str(support)
    assert window.save_settings_from_page(window.settings_page)
    window.close()

    settings = load_settings(settings_path)
    assert settings.last_product_folder == str(support)
    starts = []

    def cancel(_parent, _title, start, _filter):
        starts.append(start)
        return "", ""

    monkeypatch.setattr(QFileDialog, "getOpenFileName", cancel)
    restarted = _window(tmp_path, app_settings=settings)
    restarted.product_page.browse_button.click()
    assert restarted.product_page._source is None
    assert load_settings(settings_path).last_product_folder == str(support)
    source.unlink()
    support.rmdir()
    restarted.product_page.browse_button.click()
    assert starts == [str(support), ""]
    restarted.close()


def test_launcher_shows_product_first_and_draws_the_settings_icon(qapp, tmp_path, monkeypatch):
    windows = []

    def create_window(*, app_settings, settings_path):
        windows.append(_window(tmp_path, app_settings=app_settings))
        return windows[-1]

    def check_visible_window(_app):
        window = windows[0]
        assert window.product_page.isVisible()
        assert not window.dim_packager_page.isVisible()
        assert not window.windowIcon().pixmap(QSize(32, 32)).isNull()
        icon = window.tabs.tabIcon(window.tabs.indexOf(window.settings_page)).pixmap(QSize(18, 18)).toImage()
        assert not icon.isNull()
        assert any(icon.pixelColor(x, y).alpha() for x in range(icon.width()) for y in range(icon.height()))
        return 0

    monkeypatch.setattr(launcher, "load_settings", lambda _: AppSettings.defaults())
    monkeypatch.setattr(launcher, "MainWindow", create_window)
    monkeypatch.setattr(QApplication, "exec", check_visible_window)
    assert launcher.main([]) == 0
    windows[0].hide()


def test_launcher_can_isolate_build_data(qapp, tmp_path, monkeypatch):
    seen = []

    def create_window(**kwargs):
        seen.append(kwargs)
        return _window(tmp_path)

    monkeypatch.setattr(launcher, "MainWindow", create_window)
    monkeypatch.setattr(QApplication, "exec", lambda _: 0)
    data_dir = tmp_path / "Installed Data"
    assert launcher.main(["--data-dir", str(data_dir)]) == 0
    assert seen[0]["settings_path"] == data_dir / "settings.json"
    assert seen[0]["store_catalog_path"] == data_dir / "stores.json"
    assert seen[0]["token_registry_path"] == data_dir / "product-tokens.json"
    assert load_settings(data_dir / "settings.json").content_libraries == ()


def test_launcher_can_prepare_using_only_its_saved_libraries(tmp_path, monkeypatch):
    data_dir = tmp_path / "Installed Data"
    data_dir.mkdir()
    library = tmp_path / "Base Library"
    (data_dir / "settings.json").write_text(json.dumps({"content_libraries": [str(library)]}))
    calls = []

    def prepare(libraries, path, size, stop, progress, *, profile):
        calls.append((libraries, path, size, stop.is_set(), profile))
        progress("Baking")
        return data_dir / "mock-manifest.json"

    monkeypatch.setattr(launcher, "prepare_transfer", prepare)
    assert launcher.main(["--data-dir", str(data_dir), "--prepare-atlas", "4k", "--prepare-profile", "g81m"]) == 0
    assert calls == [((str(library),), data_dir / "settings.json", 4096, False, "g81m")]
    assert "Baking" in (data_dir / "prepare-g81m-4096.log").read_text()


def test_product_counter_stop_and_following_zip_drop(qapp, tmp_path):
    class SlowWorkflow(FakeWorkflow):
        def inspect_product(self, source, *, libraries, progress, control=None):
            if source.suffix == ".dsx":
                control.report("Checking ownership", 115, "neighboring manifests checked", force=True)
                for _ in range(300):
                    control.check()
                    sleep(.01)
                raise RuntimeError("The test did not interrupt inspection")
            return super().inspect_product(source, libraries=libraries, progress=progress, control=control)

    window = _window(tmp_path, product_workflow=SlowWorkflow(tmp_path))
    page = window.product_page
    assert _drop(window, tmp_path / "Slow.dsx")
    for _ in range(100):
        qapp.processEvents()
        if "115 neighboring manifests checked" in page.scan_counter.text():
            break
        sleep(.01)
    assert "115 neighboring manifests checked" in page.scan_counter.text()
    assert not page.stop_button.isHidden() and page.stop_button.isEnabled()
    page.stop_button.click()
    _wait_for_job(page, qapp)
    assert page.inspection is None and not page.export_button.isEnabled()
    assert "Inspection stopped" in page.status.text()
    assert page.stop_button.isHidden()
    assert _drop(window, tmp_path / "Next.zip")
    _wait_for_job(page, qapp)
    assert page.inspection.source.name == "Next.zip"
    assert page.scan_counter.text() == "4 files in product"
    window.close()


def test_product_inventory_shows_included_accessories(qapp, tmp_path):
    class HeadWearableWorkflow(FakeWorkflow):
        def task_options(self, *args, **kwargs):
            return tuple(
                TaskOption("wardrobe", "Wardrobe & accessories", 2, "Included with Skin & makeup",
                           included_with="skin") if option.key == "wardrobe" else option
                for option in super().task_options(*args, **kwargs)
            )

    service = HeadWearableWorkflow(tmp_path, poses=False)
    g9 = tmp_path / "G9"
    for relative in (G9_GEOMETRY, G9_UV):
        path = g9 / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    window = _window(tmp_path, product_workflow=service, app_settings=AppSettings(content_libraries=(str(g9),)))
    page = window.product_page
    page.set_source(tmp_path / "Mira.dsx")
    _wait_for_job(page, qapp)
    page.mode_combo.setCurrentIndex(1)
    page.skin_combo.setCurrentIndex(page.skin_combo.findData(service.choice_paths[0]))
    assert page.task_counts["wardrobe"].text() == "Wardrobe & accessories (2)"
    assert page.task_status["wardrobe"].text() == "Included with Skin & makeup"
    assert page._ready_tasks() == ("skin",)
    assert "wardrobe" not in page._request().tasks
    window.close()


def test_all_product_tasks_are_sent_to_export_and_close_waits(qapp, tmp_path, monkeypatch):
    service = FakeWorkflow(tmp_path)
    g9, output = tmp_path / "G9", tmp_path / "Output"
    for relative in (G9_GEOMETRY, G9_UV):
        asset = g9 / relative
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.touch()
    opened = []
    window = _window(
        tmp_path, product_workflow=service, output_folder_opener=opened.append,
        app_settings=AppSettings(content_libraries=(str(g9),), default_output_folder=str(output)),
    )
    page = window.product_page
    page.set_source(tmp_path / "Mira.dsx")
    _wait_for_job(page, qapp)
    page.mode_combo.setCurrentIndex(1)
    assert page.name_edit.text() == "Mira (Genesis 8 -> Genesis 9)"
    assert page.pose_target.isHidden()
    assert "Target: Genesis 9" in page.generation_label.text()
    assert page.pose_target.count() == 1
    assert not page.findChildren(QCheckBox)
    assert page.task_counts["shape"].text() == "Shape (1)"
    assert page.task_counts["skin"].text() == "Skin & makeup (2)"
    assert page.task_status["wardrobe"].text() == "Copy only"
    assert page.task_status["skin"].text() == "Needs a choice"
    assert page.task_status["poses"].text() == "Ready"
    assert not page.export_button.isEnabled()
    page.skin_combo.setCurrentIndex(page.skin_combo.findData(service.choice_paths[0]))
    assert page._ready_tasks() == ("skin", "poses")
    page.name_edit.setText("Mira Custom")
    page.mode_combo.setCurrentIndex(0)
    page.mode_combo.setCurrentIndex(1)
    assert page.name_edit.text() == "Mira Custom"
    assert page.task_counts["poses"].text() == "Poses (1)"
    page.store_edit.setText("Custom Store")
    page.vendor_edit.setText("Custom Vendor")
    image = tmp_path / "Custom.jpg"
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(image), ""))
    page.metadata_toggle.click()
    page.browse_image_button.click()
    assert page.image_edit.text() == str(image)
    page.name_edit.clear()
    assert not page.export_button.isEnabled()
    page.name_edit.setText("Mira Custom")
    service.release_export.clear()
    try:
        page.export_button.click()
        assert page.is_running()
        assert not page.browse_button.isEnabled()
        assert not window.tabs.isTabEnabled(window.tabs.indexOf(window.settings_page))
        assert not _drop(window, tmp_path / "Another.dsx")
        close = QCloseEvent()
        window.closeEvent(close)
        assert not close.isAccepted()
    finally:
        service.release_export.set()
        _wait_for_job(page, qapp)

    request, destination, base, registry, thread = service.export_calls[0]
    assert thread != get_ident()
    assert (destination, base, registry) == (output, g9, tmp_path / "tokens.json")
    assert request.tasks == ("shape", "skin", "poses", "wardrobe", "shaders")
    assert request.preset is PoseConversionPreset.G8_TO_G9
    assert request.skin == service.choice_paths[0]
    assert not request.include_pbr
    assert request.metadata == ProductMetadata(
        "Mira Custom", "Custom Store", "Custom Vendor", ("A, Sr.", "B"), "42", "original-guid", image=str(image),
    )
    assert window.tabs.isTabEnabled(window.tabs.indexOf(window.settings_page))
    assert "Skin & makeup: Converted" in page.result_text.text()
    page.open_output_button.click()
    page.open_report_button.click()
    assert opened == [output / "Mira Custom", output / "Mira Custom" / "Review.json"]


def test_settings_routes_separate_roles_and_g9_pose_targets(qapp, tmp_path, monkeypatch):
    service = FakeWorkflow(tmp_path, generation="G9")
    path = tmp_path / "Mira.dsx"
    window = _window(tmp_path, product_workflow=service)
    page = window.product_page
    dialog = window.create_settings_page()
    roots = tmp_path / "First", tmp_path / "Second", tmp_path / "Unused"
    selected = iter((*roots, roots[0]))
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *args: str(next(selected)))
    for _ in range(4):
        dialog.add_content_library_button.click()
    assert dialog.content_libraries_list.count() == 3
    dialog.content_libraries_list.setCurrentRow(2)
    dialog.remove_content_library_button.click()
    dialog.default_daz_library_edit.setText(str(tmp_path / "Clean"))
    dialog.default_output_folder_edit.setText(str(tmp_path / "Default Export"))
    window.save_settings_from_page(dialog)

    settings = load_settings(tmp_path / "settings.json")
    assert settings == window.app_settings
    assert settings.content_libraries == tuple(map(str, roots[:2]))
    assert settings.default_daz_library == str(tmp_path / "Clean")
    assert window._analysis_library_roots() == roots[:2]
    assert page.output_edit.text() == settings.default_output_folder

    page.set_source(path)
    _wait_for_job(page, qapp)
    page.mode_combo.setCurrentIndex(1)
    assert page.pose_target.count() == 4
    assert page.pose_target.currentData() is PoseConversionPreset.G9_TO_G8_FEMALE
    page.pose_target.setCurrentIndex(1)
    assert page.name_edit.text() == "Mira (Genesis 9 -> Genesis 8 Male)"

    page.output_edit.setText(str(tmp_path / "Manual Export"))
    dialog = window.create_settings_page()
    dialog.content_libraries_list.setCurrentRow(0)
    dialog.remove_content_library_button.click()
    dialog.default_output_folder_edit.setText(str(tmp_path / "New Default"))
    window.save_settings_from_page(dialog)
    assert page.inspection is None
    assert "Inspect the product again" in page.status.text()
    assert page.output_edit.text() == str(tmp_path / "Manual Export")
    page.inspect_button.click()
    _wait_for_job(page, qapp)
    assert service.inspect_calls[-1][1] == (roots[1],)


def test_check_setup_uses_unsaved_library_choices(qapp, tmp_path):
    window = _window(tmp_path, product_workflow=FakeWorkflow(tmp_path))
    window.show()
    tab_count = window.tabs.count()
    index = window.tabs.indexOf(window.settings_page)
    tab_bar = window.tabs.tabBar()
    QTest.mouseClick(tab_bar, Qt.MouseButton.LeftButton, pos=tab_bar.tabRect(index).center())
    dialog = window.settings_page
    assert window.tabs.currentWidget() is dialog
    assert window.tabs.tabText(index) == ""
    window.tabs.setCurrentWidget(window.product_page)
    QTest.mouseClick(tab_bar, Qt.MouseButton.LeftButton, pos=tab_bar.tabRect(index).center())
    assert window.tabs.currentWidget() is dialog
    assert window.tabs.count() == tab_count
    root = tmp_path / "New Library"
    geometry = root / G9_GEOMETRY
    geometry.parent.mkdir(parents=True)
    geometry.touch()
    for relative in BASE_ASSETS[0].files:
        asset = root / relative
        asset.parent.mkdir(parents=True, exist_ok=True)
        asset.touch()
    dialog.content_libraries_list.addItem(str(root))
    dialog.daz_profile.setCurrentIndex(dialog.daz_profile.count() - 1)
    before = dialog.prepare_button.mapToGlobal(QPoint())
    dialog.check_setup_button.click()
    qapp.processEvents()
    assert dialog.setup_dialog.isVisible()
    assert dialog.prepare_button.mapToGlobal(QPoint()) == before
    report = dialog.setup_report.toPlainText()
    assert "Genesis 9: Partial" in report
    assert str(geometry) in report
    assert "Genesis 8.1 Female: Not found" in report
    assert "Anatomical Elements (optional)" in report
    document = dialog.setup_report.document()
    for entry, color in (
        ("Genesis 8 Female: Found", "#73d6a0"),
        ("Genesis 8.1 Female: Not found", "#ff8b89"),
        ("Genesis 9: Partial", "#eac56c"),
    ):
        cursor = document.find(entry)
        assert not cursor.isNull()
        cursor.clearSelection()
        assert cursor.charFormat().foreground().color().name() == color
    cursor = document.find(str(geometry))
    cursor.clearSelection()
    assert cursor.charFormat().foreground().style() == Qt.BrushStyle.NoBrush
    assert not window.app_settings.content_libraries
    QTest.keyClick(dialog.setup_dialog, Qt.Key.Key_Escape)
    assert not dialog.setup_dialog.isVisible()
    assert dialog.prepare_button.mapToGlobal(QPoint()) == before
    window.close()


def test_daz_connection_saves_mapped_order_without_saving_other_edits(qapp, tmp_path, monkeypatch):
    from forge.character_conversion.daz_environment import DazConnection, DazProfile, DazSetup

    profile = DazProfile(str(tmp_path / "DAZStudio.exe"), ".", "DAZ Studio 6 Public Build")
    first, second, extra = (str(tmp_path / name) for name in ("Base", "Characters", "Extras"))
    mapped = DazConnection(profile, (first, second))
    monkeypatch.setattr("forge.ui.main_window.daz_profiles", lambda: (profile,))
    calls = []

    def probe(selected):
        calls.append((selected, get_ident()))
        if len(calls) == 2:
            raise ValueError("DAZ cannot start")
        return DazSetup(mapped, "Genesis 9: Found")

    monkeypatch.setattr("forge.ui.main_window.probe_daz_environment", probe)
    window = _window(tmp_path, product_workflow=FakeWorkflow(tmp_path),
                     app_settings=AppSettings(content_libraries=(extra, first)))
    window.open_settings()
    page = window.settings_page
    page.daz_profile.setCurrentIndex(0)
    assert page.daz_executable.text() == profile.executable
    page.default_output_folder_edit.setText("unsaved")
    assert page.check_setup_button.text() == "Connect"
    page.check_setup_button.click()
    _wait_for_job(page, qapp)
    assert calls == [(profile, calls[0][1])] and calls[0][1] != get_ident()
    assert "Genesis 9: Found" in page.setup_report.toPlainText()
    assert page.check_setup_button.text() == "Check Setup"
    assert window.app_settings.effective_libraries == (first, second, extra)
    assert load_settings(tmp_path / "settings.json").daz_connection == mapped
    assert load_settings(tmp_path / "settings.json").default_output_folder != "unsaved"
    assert page.default_output_folder_edit.text() == "unsaved"
    page.setup_dialog.close()
    page.check_setup_button.click()
    _wait_for_job(page, qapp)
    assert "DAZ cannot start" in page.setup_report.toPlainText()
    assert window.app_settings.daz_connection == mapped
    page.setup_dialog.close()
    window.close()


def test_custom_daz_executable_works_without_discovery_and_is_used_for_prep(qapp, tmp_path, monkeypatch):
    from forge.character_conversion.daz_environment import DazConnection, DazSetup
    from forge.character_conversion.prepare import PrepareCancelled

    exe = tmp_path / "Custom Install" / ("DAZStudio.exe" if os.name == "nt" else "DAZStudio")
    exe.parent.mkdir()
    exe.touch()
    monkeypatch.setattr("forge.ui.main_window.daz_profiles", lambda: ())
    probed = []
    prepared = []

    def probe(profile):
        probed.append(profile)
        return DazSetup(DazConnection(profile, (str(tmp_path / "DAZ Library"),)), "Genesis 9: Found")

    def prepare(*args, **kwargs):
        prepared.append(kwargs["studio"])
        raise PrepareCancelled

    monkeypatch.setattr("forge.ui.main_window.probe_daz_environment", probe)
    monkeypatch.setattr("forge.ui.main_window.prepare_transfer", prepare)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(exe), ""))
    window = _window(tmp_path, product_workflow=FakeWorkflow(tmp_path))
    window.open_settings()
    page = window.settings_page
    assert page.daz_profile.currentText() == "Custom executable"
    assert not page.daz_executable.text()
    page.daz_executable_browse.click()
    assert page.daz_executable.text() == str(exe)
    page.check_setup_button.click()
    _wait_for_job(page, qapp)
    assert len(probed) == 1
    saved = load_settings(tmp_path / "settings.json")
    assert saved.daz_connection.profile == probed[0]
    assert probed[0].custom and probed[0].settings_source == "." and probed[0].executable == str(exe)
    page.setup_dialog.close()
    page.prepare_button.click()
    _wait_for_job(page, qapp)
    assert prepared == [exe]

    restored = window.create_settings_page()
    assert restored.daz_profile.currentText() == "Custom executable"
    assert restored.daz_executable.text() == str(exe)
    assert restored.check_setup_button.text() == "Check Setup"
    page.daz_executable.selectAll()
    QTest.keyClicks(page.daz_executable, str(tmp_path / exe.name))
    page.check_setup_button.click()
    assert "could not be found" in page.daz_status.text()
    assert len(probed) == 1 and load_settings(tmp_path / "settings.json").daz_connection == saved.daz_connection
    window.close()


def test_library_info_dismisses_without_moving_settings(qapp, tmp_path):
    window = _window(tmp_path, product_workflow=FakeWorkflow(tmp_path))
    window.show()
    window.open_settings()
    qapp.processEvents()
    page = window.settings_page
    page.advanced_button.click()
    qapp.processEvents()
    before = page.prepare_button.mapToGlobal(QPoint())
    assert page.library_info_popup.isHidden()
    page.library_info_button.click()
    assert page.library_info_popup.isVisible()
    text = page.library_info.text()
    assert all(term in text for term in ("product DSX", "Starter Essentials", "Anatomical Elements", "Genesis 8.1"))
    assert page.prepare_button.mapToGlobal(QPoint()) == before
    QTest.keyClick(page.library_info_popup, Qt.Key.Key_Escape)
    assert page.library_info_popup.isHidden()
    assert page.prepare_button.mapToGlobal(QPoint()) == before
    window.close()


def test_product_export_stays_visible_when_review_notes_expand(qapp, tmp_path):
    class LongNotes(FakeWorkflow):
        def inspect_product(self, *args, **kwargs):
            product = super().inspect_product(*args, **kwargs)
            product.diagnostics = tuple(f"Review entry {i}" for i in range(100))
            return product

    window = _window(tmp_path, product_workflow=LongNotes(tmp_path))
    window.show()
    page = window.product_page
    page.set_source(tmp_path / "Mira.dsx")
    _wait_for_job(page, qapp)
    assert page.diagnostics.isHidden()
    assert page.diagnostics_toggle.text() == "Review notes (100)"
    assert page.export_button.isVisible()
    before = page.export_button.mapToGlobal(QPoint())
    page.diagnostics_toggle.click()
    qapp.processEvents()
    assert not page.diagnostics.isHidden()
    assert page.export_button.mapToGlobal(QPoint()) == before
    window.close()


def test_prepare_settings_passes_4k_and_can_stop(qapp, tmp_path, monkeypatch):
    from forge.character_conversion.prepare import PrepareCancelled

    calls = []

    def slow_prepare(libraries, settings_file, size, stop, progress, *, profile):
        calls.append((libraries, settings_file, size, profile, get_ident()))
        if not stop.wait(3):
            raise RuntimeError("Test did not stop preparation")
        raise PrepareCancelled

    monkeypatch.setattr("forge.ui.main_window.prepare_transfer", slow_prepare)
    window = _window(tmp_path, product_workflow=FakeWorkflow(tmp_path))
    window.open_settings()
    page = window.settings_page
    root = tmp_path / "Library"
    page.content_libraries_list.addItem(str(root))
    page.prepare_profile.setCurrentIndex(page.prepare_profile.findData("g81m-legacy"))
    page.prepare_size.setCurrentIndex(page.prepare_size.findData(4096))
    page.prepare_button.click()
    assert page.is_running()
    assert not page.prepare_button.isEnabled()
    page.stop_prepare_button.click()
    _wait_for_job(page, qapp)
    assert calls == [((str(root),), tmp_path / "settings.json", 4096, "g81m-legacy", calls[0][-1])]
    assert calls[0][-1] != get_ident()
    assert load_settings(tmp_path / "settings.json").prepared_uv_size == 4096
    assert "Previous atlases were kept" in page.prepare_status.text()
    window.close()


def test_atlas_status_and_backup_info_show_each_resolution(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog, QTableWidget, QTextEdit
    from forge.character_conversion.prepare import ANATOMY_JOIN_RECIPE, ATLAS_PROFILES

    atlas = tmp_path / "prepared-uv" / "4096" / "test-version" / "g8-base-male-to-g9" / "manifest.json"
    atlas.parent.mkdir(parents=True)
    (atlas.parent / "anatomy.npz").touch()
    atlas.write_text(json.dumps({"parts": {"Anatomy": {"join_recipe": ANATOMY_JOIN_RECIPE - 1,
                                                        "file": "anatomy.npz"}}}))
    monkeypatch.setattr("forge.ui.main_window.active_transfer", lambda path, size, profile:
                        atlas if (size, profile) == (4096, "g8m") else None)
    window = _window(tmp_path, product_workflow=FakeWorkflow(tmp_path))
    window.show()
    window.open_settings()
    page = window.settings_page
    page.prepare_profile.setCurrentIndex(page.prepare_profile.findData("g8m"))
    assert page.atlas_status.text() == "Ready at 4K (used instead of 2K)"
    assert page.atlas_status.property("forgeTone") == "ready"
    page.check_prep_button.click()
    report, = (child for child in page.findChildren(QDialog) if child.windowTitle() == "Atlas preparation status")
    table = report.findChild(QTableWidget)
    row = tuple(ATLAS_PROFILES).index("g8m")
    assert table.item(row, 1).text() == "Optional"
    assert table.item(row, 2).text() == "Ready · AE needs refresh"
    assert table.item(0, 1).text() == "Not prepared"
    QTest.keyClick(report, Qt.Key.Key_Escape)
    page.prepare_profile.setCurrentIndex(page.prepare_profile.findData("all"))
    assert page.atlas_status.text() == f"1 of {len(ATLAS_PROFILES)} profiles ready"
    page.atlas_info_button.click()
    dialog, = (child for child in page.findChildren(QDialog) if child.windowTitle() == "Atlas backup locations")
    text = dialog.findChild(QTextEdit).toPlainText()
    assert str(tmp_path / "prepared-uv") in text
    assert f"4K: {atlas.parent}" in text
    assert "2K: Not prepared" in text
    QTest.keyClick(dialog, Qt.Key.Key_Escape)
    window.close()


def test_prepare_all_uses_selected_size_and_continues_after_a_missing_profile(qapp, tmp_path, monkeypatch):
    from forge.character_conversion.prepare import ATLAS_PROFILES

    calls = []

    def prepare(libraries, settings_file, size, stop, progress, *, profile):
        calls.append((size, profile))
        if profile == "g8m":
            raise ValueError("Missing male base mesh")
        manifest = tmp_path / f"{profile}.json"
        manifest.write_text('{"parts": {}}')
        return manifest

    monkeypatch.setattr("forge.ui.main_window.prepare_transfer", prepare)
    window = _window(tmp_path, product_workflow=FakeWorkflow(tmp_path))
    window.open_settings()
    page = window.settings_page
    page.prepare_profile.setCurrentIndex(page.prepare_profile.findData("all"))
    page.prepare_size.setCurrentIndex(page.prepare_size.findData(4096))
    assert not hasattr(page, "female_ae_fit_browse")
    page.prepare_button.click()
    _wait_for_job(page, qapp)
    assert calls == [(4096, key) for key in ATLAS_PROFILES]
    assert "5 of 6 profiles prepared at 4K" in page.prepare_status.text()
    assert "See Check Prep" in page.prepare_status.text()
    assert page._prep_errors == {("g8m", 4096): "Missing male base mesh"}
    window.close()


def test_prepare_all_keeps_completed_profiles_when_stopped(tmp_path, monkeypatch):
    from threading import Event
    from forge.ui.main_window import PrepareWorker

    stop = Event()
    completed = tmp_path / "completed.json"

    def prepare(libraries, settings_file, size, stop, progress, *, profile):
        assert profile == "g8f"
        stop.set()
        return completed

    monkeypatch.setattr("forge.ui.main_window.prepare_transfer", prepare)
    worker = PrepareWorker((), tmp_path / "settings.json", 2048, stop, "all")
    received = []
    worker.finished.connect(received.append)
    worker.run()
    assert received[0].stopped and received[0].completed == {"g8f": completed}


def _make_product(root: Path) -> Path:
    prop = root / "Props" / "Lamp.duf"
    prop.parent.mkdir(parents=True)
    prop.write_text(json.dumps({"asset_info": {"type": "scene_subset"}}), encoding="utf-8")
    dsx = root / "Runtime" / "Support" / "Lamp.dsx"
    dsx.parent.mkdir(parents=True)
    dsx.write_text(
        '<ContentDBInstall><Products><Product VALUE="Lamp"><StoreID VALUE="LOCAL USER"/>'
        '<ProductToken VALUE="4321"/><GlobalID VALUE="de7b7da9-fbd9-43ee-97ec-ac9ecb6b3809"/>'
        '<Assets><Asset VALUE="/Props/Lamp.duf"/></Assets></Product></Products></ContentDBInstall>',
        encoding="utf-8",
    )
    return dsx


def test_real_product_repack_writes_review_with_install_identity(qapp, tmp_path):
    dsx = _make_product(tmp_path / "Library")
    original_image = dsx.with_suffix(".png")
    custom_image = tmp_path / "Cover.png"
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.black)
    assert image.save(str(original_image))
    image.fill(Qt.GlobalColor.white)
    assert image.save(str(custom_image))
    window = _window(tmp_path, app_settings=AppSettings(default_output_folder=str(tmp_path / "Exports")))
    page = window.product_page
    assert _drop(window, dsx)
    _wait_for_job(page, qapp)
    assert page.export_button.isEnabled(), page.status.text()
    assert page.image_edit.text() == str(original_image)
    page.image_edit.setText(str(custom_image))
    page.export_button.click()
    _wait_for_job(page, qapp)

    assert page.result is not None, page.status.text()
    assert page.result.outcomes[0].status == "Copied", page.result.outcomes[0].message
    report = json.loads(page.result.report.read_text(encoding="utf-8"))
    assert report["install_identities"][0]["product_token"] == "4321"
    assert report["install_identities"][0]["global_id"] == "de7b7da9-fbd9-43ee-97ec-ac9ecb6b3809"
    assert report["output_metadata"]["image"] == str(custom_image)
    with ZipFile(page.result.outcomes[0].files[0]) as archive:
        assert "Content/Props/Lamp.duf" in archive.namelist()
        support_images = [name for name in archive.namelist() if name.startswith("Content/Runtime/Support/")
                          and name.endswith(".png")]
        assert any(archive.read(name) == custom_image.read_bytes() for name in support_images)


def test_legacy_dim_discards_review_when_selection_changes(qapp, tmp_path):
    dsx = _make_product(tmp_path / "Library")
    window = _window(tmp_path, run_analysis_synchronously=True)
    window.set_source_path(dsx)
    window.gather_current_source()
    assert window.build_package_button.isEnabled()
    assert window.table_model.rowCount()
    window.product_name_edit.setText("Custom Lamp")
    window.set_source_path(tmp_path / "Other.zip")

    assert window.table_model.rowCount() == 0
    assert window.product_name_edit.text() == ""
    assert window.dim_packager_page.gathered_file_table.rowCount() == 0
    assert not window.build_package_button.isEnabled()
    window.set_source_path(dsx)
    assert not window.build_package_button.isEnabled()
    window.build_current_package()
    assert "Click Gather" in _visible_issues(window)


@pytest.mark.parametrize("archive", (False, True))
def test_legacy_dim_rechecks_same_path_before_build(qapp, tmp_path, archive):
    source = tmp_path / ("Product.zip" if archive else "Product")

    def write_source(comment):
        if archive:
            with ZipFile(source, "w") as file:
                file.writestr("Content/Scripts/Tool.dsa", comment)
        else:
            preset = source / "Scripts" / "Tool.dsa"
            preset.parent.mkdir(parents=True, exist_ok=True)
            preset.write_text(comment, encoding="utf-8")

    write_source("// original")
    window = _window(tmp_path, run_analysis_synchronously=True)
    window.set_source_path(source)
    window.analyze_current_source()
    assert window.build_package_button.isEnabled()
    write_source("// changed, different size")
    window.build_current_package()
    assert "Source files have changed" in _visible_issues(window)
    assert not window.build_package_button.isEnabled()
    window.analyze_current_source()
    assert window.build_package_button.isEnabled()


def test_legacy_pose_resuggests_on_source_and_preset_without_clobbering_current_edit(qapp, tmp_path):
    window = _window(tmp_path)
    window.set_pose_source_path(tmp_path / "Road Trip G9.zip")
    window.pose_preset_combo.setCurrentText(PoseConversionPreset.G9_TO_G8_FEMALE.label)
    assert window.pose_product_name_edit.text() == "Road Trip G8F"
    window.pose_preset_combo.setCurrentText(PoseConversionPreset.G9_TO_G8_MALE.label)
    assert window.pose_product_name_edit.text() == "Road Trip G8M"
    window.pose_product_name_edit.setText("Custom Road Trip")
    window.pose_preset_combo.setCurrentText(PoseConversionPreset.G9_TO_G8_FEMALE.label)
    assert window.pose_product_name_edit.text() == "Custom Road Trip"
    window.pose_source_edit.setText(str(tmp_path / "Carry G9.zip"))
    window.pose_source_edit.editingFinished.emit()
    assert window.pose_product_name_edit.text() == "Carry G8F"
