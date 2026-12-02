import json
import os
import re
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QApplication, QWidget

from forge.analyzer.inference import infer_metadata
from forge.analyzer.inventory import classify_inventory
from forge.analyzer.model_provider import OllamaProvider
from forge.analyzer.review_contract import build_review_contract, contract_to_dict
from forge.analyzer.source import scan_source
from forge.pose_converter.converter import PoseConversionPreset
from forge.product_tokens import SourceProductIdentity, record_product_token_build, source_identity_from_path
from forge.ui.main_window import AnalysisWorker, MainWindow
from forge.ui.main_window import analyze_source
from forge.ui.main_window import _apply_model_suggestion_diffs, _model_diff_label, _model_suggestion_diffs
from forge.ui.delegates import CompactLineEditDelegate, SearchableComboDelegate
from forge.ui.pages.dim_packager_page import DimPackagerPage
from forge.ui.pages.pose_converter_page import PoseConverterPage
from forge.ui.review_model import ReviewTableModel
from forge.settings import AppSettings, StoreSettings, load_settings


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def write_file(path: Path, content: bytes | str = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        path.write_text(content, encoding="utf-8")
    else:
        path.write_bytes(content)


def _write_zip(path: Path, entries: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)


def dson(asset_type: str, author: str = "Websoul") -> bytes:
    return json.dumps(
        {
            "file_version": "0.6.1.0",
            "asset_info": {
                "id": "/People/Genesis%209/Test.duf",
                "type": asset_type,
                "contributor": {"author": author, "email": "", "website": ""},
                "revision": "1.0",
                "modified": "2026-06-05T00:00:00Z",
            },
        }
    ).encode("utf-8")


def review_payload(path: Path) -> dict:
    scan = scan_source(path)
    inventory = classify_inventory(scan)
    inference = infer_metadata(scan, inventory)
    return contract_to_dict(build_review_contract(scan, inventory, inference))


def manual_payload() -> dict:
    return {
        "product": {
            "product_type": "clothing/outfit",
            "primary_artist": "Websoul",
            "artists": ["Websoul"],
            "smart_content_count": 2,
            "total_files": 10,
            "model_provider": "off",
        },
        "warnings": [{"code": "inference-warning", "message": "Dress.duf: support-category-conflict"}],
        "hard_blockers": [],
        "rows": [
            {
                "path": "People/Genesis 9/Clothing/Websoul/Dress.duf",
                "final": {
                    "content_type": "Follower/Wardrobe",
                    "categories": ["/Default/Wardrobe"],
                    "compatibility_base": "",
                    "compatibilities": ["/Genesis 9/Base"],
                    "editable": True,
                },
                "deterministic": {
                    "content_type": "Follower/Wardrobe",
                    "categories": ["/Default/Wardrobe"],
                    "compatibility_base": "",
                    "compatibilities": ["/Genesis 9/Base"],
                    "confidence": 0.8,
                    "reason": "deterministic analyzer",
                },
                "model": {
                    "content_type": "Follower/Wardrobe",
                    "categories": ["/Default/Wardrobe/Dresses"],
                    "compatibility_base": "",
                    "compatibilities": ["/Genesis 9/Base"],
                    "confidence": 0.9,
                    "reason": "Model likes dresses.",
                },
                "support": {
                    "content_type": "Follower/Wardrobe",
                    "categories": ["/Default/Wardrobe"],
                    "compatibility_base": "",
                    "compatibilities": ["/Genesis 9/Base"],
                    "confidence": 1.0,
                    "reason": "existing support file",
                },
                "warnings": ["support-category-conflict"],
                "author": "Websoul",
                "asset_type": "wearable",
            },
            {
                "path": "People/Genesis 9/Clothing/Websoul/Materials/Dress Red.duf",
                "final": {
                    "content_type": "Preset/Materials",
                    "categories": ["/Default/Materials"],
                    "compatibility_base": "",
                    "compatibilities": ["/Genesis 9/Base"],
                    "editable": True,
                },
                "deterministic": {
                    "content_type": "Preset/Materials",
                    "categories": ["/Default/Materials"],
                    "compatibility_base": "",
                    "compatibilities": ["/Genesis 9/Base"],
                    "confidence": 0.8,
                    "reason": "deterministic analyzer",
                },
                "model": None,
                "support": None,
                "warnings": [],
                "author": "Websoul",
                "asset_type": "preset_material",
            },
        ],
    }


def test_main_window_wraps_packager_in_legacy_tab(qapp) -> None:
    window = MainWindow(available_model_providers=())

    assert isinstance(window.dim_packager_page, DimPackagerPage)
    index = window.tabs.indexOf(window.dim_packager_page)
    assert index > 0
    assert window.tabs.tabText(index) == "DIM Packager"
    assert _has_ancestor(window.source_edit, window.dim_packager_page)
    assert _has_ancestor(window.build_package_button, window.dim_packager_page)


def test_main_window_adds_pose_converter_tab(qapp) -> None:
    window = MainWindow(available_model_providers=())

    assert isinstance(window.pose_converter_page, PoseConverterPage)
    index = window.tabs.indexOf(window.pose_converter_page)
    assert index > 0
    assert window.tabs.tabText(index) == "Pose Converters"
    assert _has_ancestor(window.pose_source_edit, window.pose_converter_page)
    assert _has_ancestor(window.pose_product_name_edit, window.pose_converter_page)
    assert _has_ancestor(window.pose_convert_button, window.pose_converter_page)
    assert window.pose_convert_button.objectName() == "primaryPoseConvertButton"


def test_pose_converter_page_has_conversion_preset_dropdown(qapp) -> None:
    window = MainWindow(available_model_providers=())

    assert [window.pose_preset_combo.itemText(index) for index in range(window.pose_preset_combo.count())] == [
        "Genesis 8 -> Genesis 9",
        "Genesis 9 -> Genesis 8 Female",
        "Genesis 9 -> Genesis 8 Male",
        "Genesis 9 -> Genesis 8 Female + Male",
        "Genesis 9 -> Genesis 8 Merged",
    ]
    assert window.pose_preset_combo.currentText() == "Genesis 8 -> Genesis 9"
    assert _has_ancestor(window.pose_preset_combo, window.pose_converter_page)


def test_pose_converter_page_does_not_show_artist_field(qapp) -> None:
    window = MainWindow(available_model_providers=())

    assert not _has_ancestor(window.pose_artists_edit, window.pose_converter_page)
    assert "Artists" not in _widget_texts(window.pose_converter_page)


def test_main_window_styles_regular_dropdowns_like_inputs(qapp) -> None:
    window = MainWindow(available_model_providers=())
    style = window.styleSheet()

    assert "QLineEdit, QTextEdit, QPlainTextEdit, QComboBox {" in style
    assert "QComboBox::drop-down" in style
    assert "QComboBox QAbstractItemView" in style
    assert "chevron-down.svg" in style


def test_main_window_has_accessible_cog_settings_tab(qapp) -> None:
    window = MainWindow(available_model_providers=())
    index = window.tabs.indexOf(window.settings_page)
    assert index == window.tabs.count() - 1
    assert not window.tabs.tabIcon(index).isNull()
    assert window.tabs.tabBar().accessibleTabName(index) == "Settings"
    assert window.tabs.tabToolTip(index) == "Settings"
    assert window.tabs.cornerWidget(Qt.Corner.TopRightCorner) is None


def test_settings_page_saves_recommended_defaults(qapp, tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    window = MainWindow(
        available_model_providers=(),
        app_settings=AppSettings(
            default_store=StoreSettings("LOCAL USER", "LOCAL USER", "LU"),
            next_product_number=90000000,
        ),
        settings_path=settings_path,
    )

    dialog = window.create_settings_page()
    dialog.default_daz_library_edit.setText(str(tmp_path / "Daz Library"))
    dialog.dim_downloads_folder_edit.setText(str(tmp_path / "DIM Downloads"))
    dialog.default_output_folder_edit.setText(str(tmp_path / "Package Output"))
    dialog.default_staging_folder_edit.setText(str(tmp_path / "Staging"))
    dialog.default_store_combo.setCurrentText("Renderosity")
    dialog.default_store_prefix_edit.setText("RND")
    dialog.next_product_number_edit.setText("90000042")
    dialog.lm_studio_base_url_edit.setText("http://127.0.0.1:1234/v1")
    dialog.ollama_base_url_edit.setText("http://127.0.0.1:11434")
    dialog.preserve_staging_checkbox.setChecked(True)

    window.save_settings_from_page(dialog)

    saved = load_settings(settings_path)
    assert saved.default_daz_library == str(tmp_path / "Daz Library")
    assert saved.dim_downloads_folder == str(tmp_path / "DIM Downloads")
    assert saved.default_output_folder == str(tmp_path / "Package Output")
    assert saved.default_staging_folder == str(tmp_path / "Staging")
    assert saved.default_store.display_name == "Renderosity"
    assert saved.default_store.store_id == "Renderosity"
    assert saved.default_store.dim_prefix == "RND"
    assert saved.default_store.default_code == ""
    assert saved.next_product_number == 90000042
    assert saved.preserve_staging is True
    assert window.app_settings == saved


def test_settings_page_labels_daz_library_as_clean_test_library(qapp) -> None:
    window = MainWindow(available_model_providers=())

    dialog = window.create_settings_page()

    assert dialog.test_library_label.text() == "Test library"
    assert "clean DAZ content library" in dialog.test_library_label.toolTip()
    assert "not your main content library" in dialog.default_daz_library_edit.toolTip()
    assert not dialog.default_daz_library_edit.isEnabled()
    assert not dialog.default_staging_folder_edit.isEnabled()
    assert "uses its own temporary folders" in dialog.default_staging_folder_edit.toolTip()
    assert dialog.default_daz_library_edit.placeholderText() == "Optional clean DAZ test library"
    assert not hasattr(dialog, "default_store_code_edit")


def test_settings_save_does_not_overwrite_edited_pose_metadata(qapp, tmp_path: Path) -> None:
    settings_path = tmp_path / "settings.json"
    window = MainWindow(
        available_model_providers=(),
        app_settings=AppSettings(
            default_store=StoreSettings("LOCAL USER", "LOCAL USER", "LU"),
            next_product_number=90000000,
        ),
        settings_path=settings_path,
    )
    window.pose_store_combo.setCurrentText("Custom Store")
    window.pose_store_prefix_edit.setText("CST")
    window.pose_store_code_edit.setText("CUSTOM")
    window.pose_token_edit.setText("12345678")

    dialog = window.create_settings_page()
    dialog.default_store_combo.setCurrentText("Renderosity")
    dialog.default_store_prefix_edit.setText("RND")
    dialog.next_product_number_edit.setText("90000042")

    window.save_settings_from_page(dialog)

    assert window.pose_store_combo.currentText() == "Custom Store"
    assert window.pose_store_prefix_edit.text() == "CST"
    assert window.pose_store_code_edit.text() == "CUSTOM"
    assert window.pose_token_edit.text() == "12345678"


def test_packager_page_uses_product_and_selected_file_inspector_tabs(qapp) -> None:
    window = MainWindow(available_model_providers=())
    page = window.dim_packager_page

    assert page.inspector_tabs.count() == 4
    assert page.inspector_tabs.tabText(0) == "Product"
    assert page.inspector_tabs.tabText(1) == "Image"
    assert page.inspector_tabs.tabText(2) == "File"
    assert page.inspector_tabs.tabText(3) == "Gathered"
    assert page.inspector_tabs.tabToolTip(3) == "Gathered files"
    assert _has_ancestor(window.product_name_edit, page.product_tab)
    assert _has_ancestor(window.store_combo, page.product_tab)
    assert _has_ancestor(window.provider_combo, page.product_tab)
    assert _has_ancestor(window.model_name_edit, page.product_tab)
    assert _has_ancestor(window.ask_model_button, page.product_tab)
    assert page.product_ai_label.text() == "Product-wide AI Review"
    assert _has_ancestor(page.product_ai_label, page.product_tab)
    assert _has_ancestor(window.product_image_path_edit, page.product_image_tab)
    assert _has_ancestor(window.product_image_drop_zone, page.product_image_tab)
    assert _has_ancestor(window.detail_view, page.selected_file_tab)
    assert _has_ancestor(window.use_support_button, page.selected_file_tab)
    assert _has_ancestor(window.mark_row_reviewed_button, page.selected_file_tab)
    assert page.selected_file_actions_label.text() == "Selected File Actions"
    assert _has_ancestor(page.selected_file_actions_label, page.selected_file_tab)
    assert _has_ancestor(window.source_edit, page.source_toolbar)
    assert _has_ancestor(window.analyze_button, page.source_toolbar)
    assert page.footer_layout.itemAt(page.footer_layout.count() - 1).layout() is page.package_action_bar


def test_dsx_source_shows_gather_and_populates_preview(qapp, tmp_path: Path) -> None:
    preset = "Props/Websoul/Hero.duf"
    write_file(tmp_path / preset, dson("scene_subset"))
    dsx_path = tmp_path / "Runtime" / "Support" / "Hero.dsx"
    write_file(
        dsx_path,
        """
        <ContentDBInstall VERSION="1.0"><Products><Product VALUE="Hero">
          <StoreID VALUE="LOCAL USER"/>
          <ProductToken VALUE="323232"/>
          <Assets><Asset VALUE="/Props/Websoul/Hero.duf"/></Assets>
        </Product></Products></ContentDBInstall>
        """,
    )
    window = MainWindow(available_model_providers=(), run_analysis_synchronously=True)
    window.set_source_path(dsx_path)
    assert window.gather_button.isHidden() is False
    assert window.analyze_button.isHidden() is True
    assert window.build_package_button.isEnabled() is False

    window.gather_current_source()

    assert window.current_contract["product"]["source_kind"] == "dsx"
    assert window.current_contract["product"]["product_name"] == "Hero"
    assert window.current_contract["gathered_files"]
    assert window.dim_packager_page.gathered_file_table.rowCount() >= 2
    assert window.build_package_button.isEnabled() is True



def test_changed_dsx_contents_require_new_gather_before_packaging(qapp, tmp_path: Path) -> None:
    import os

    source_file = tmp_path / "Props" / "Websoul" / "Hero.duf"
    write_file(source_file, dson("scene_subset"))
    dsx_path = tmp_path / "Runtime" / "Support" / "Hero.dsx"
    write_file(dsx_path, """
    <ContentDBInstall><Products><Product VALUE="Hero">
      <StoreID VALUE="LOCAL USER"/>
      <Assets><Asset VALUE="/Props/Websoul/Hero.duf"/></Assets>
    </Product></Products></ContentDBInstall>""")
    window = MainWindow(available_model_providers=(), run_analysis_synchronously=True,
                        token_registry_path=tmp_path / "tokens.json")
    window.set_source_path(dsx_path)
    window.gather_current_source()

    stamp = source_file.stat().st_mtime_ns
    os.utime(source_file, ns=(stamp, stamp + 5_000_000_000))
    window.build_current_package()

    assert any("Gathered files have changed" in window.issue_list.item(i).text()
               for i in range(window.issue_list.count()))


def test_failed_regather_disables_build(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Props" / "Websoul" / "Hero.duf", dson("scene_subset"))
    dsx_path = tmp_path / "Runtime" / "Support" / "Hero.dsx"
    write_file(dsx_path, """
    <ContentDBInstall><Products><Product VALUE="Hero">
      <Assets><Asset VALUE="/Props/Websoul/Hero.duf"/></Assets>
    </Product></Products></ContentDBInstall>""")
    window = MainWindow(available_model_providers=(), run_analysis_synchronously=True)
    window.set_source_path(dsx_path)
    window.gather_current_source()

    assert window.build_package_button.isEnabled()
    dsx_path.write_text("<invalid xml", encoding="utf-8")
    window.gather_current_source()

    assert any("Analysis failed" in window.issue_list.item(i).text()
               for i in range(window.issue_list.count()))
    assert not window.build_package_button.isEnabled()
    assert window.dim_packager_page.gathered_file_table.rowCount() == 0


def test_pose_converter_tab_builds_converted_dim_package(qapp, tmp_path: Path) -> None:
    calls = {}
    source = tmp_path / "IM00083577-01_RoadTripPosesforGenesis8Female.zip"
    source.write_bytes(b"zip-ish")
    output = tmp_path / "out"

    def fake_builder(source_path, output_path, *, metadata, preset=PoseConversionPreset.G8_TO_G9):
        calls["source"] = source_path
        calls["output"] = output_path
        calls["metadata"] = metadata
        calls["preset"] = preset
        return SimpleNamespace(
            conversion_report=SimpleNamespace(converted_count=24, skipped_count=0),
            package=SimpleNamespace(zip_path=output_path / "RND90000001-01_RoadTripPosesforGenesis9.zip"),
        )

    window = MainWindow(available_model_providers=(), pose_package_builder=fake_builder)
    window.pose_preset_combo.setCurrentText("Genesis 9 -> Genesis 8 Female")
    window.set_pose_source_path(source)
    window.pose_output_edit.setText(str(output))
    window.pose_product_name_edit.setText("Road Trip Poses for Genesis 9")
    window.pose_store_combo.setCurrentText("Renderosity")
    window.pose_store_prefix_edit.setText("RND")
    window.pose_store_code_edit.setText("")
    window.pose_token_edit.setText("90000001")
    stale_guid = "11111111-2222-4333-8444-555555555555"
    window.pose_guid_edit.setText(stale_guid)
    window.build_pose_converter_package()

    assert calls["source"] == source
    assert calls["output"] == output
    assert calls["preset"] == PoseConversionPreset.G9_TO_G8_FEMALE
    assert calls["metadata"]["product_name"] == "Road Trip Poses for Genesis 9"
    assert calls["metadata"]["store_id"] == "Renderosity"
    assert calls["metadata"]["store_prefix"] == "RND"
    assert calls["metadata"]["product_token"] == "90000001"
    assert calls["metadata"]["global_id"] != stale_guid
    assert calls["metadata"]["global_id"] == window.pose_guid_edit.text()
    assert "artists" not in calls["metadata"]
    assert "Converted 24 pose file(s)" in window.pose_status_text.toPlainText()
    assert "RND90000001-01_RoadTripPosesforGenesis9.zip" in window.pose_status_text.toPlainText()


def test_pose_converter_prefills_readable_product_name_from_support_file(qapp, tmp_path: Path) -> None:
    source = tmp_path / "IM00083577-01_RoadTripPosesforGenesis8Female.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr(
            "Content/Runtime/Support/DAZ_3D_83577_Road_Trip_Poses_for_Genesis_8_Female.dsx",
            """
            <ContentDBInstall VERSION="1.0">
              <Products>
                <Product VALUE="Road Trip Poses for Genesis 8 Female">
                  <StoreID VALUE="DAZ 3D"/>
                </Product>
              </Products>
            </ContentDBInstall>
            """,
        )
        archive.writestr(
            "Content/People/Genesis 8 Female/Poses/Road Trip Poses for Genesis 8 Female/Road Trip 01.duf",
            dson("preset_pose"),
        )

    window = MainWindow(available_model_providers=())
    window.set_pose_source_path(source)

    assert window.pose_product_name_edit.text() == "Road Trip Poses for Genesis 9"


@pytest.mark.parametrize("converter_tab", [False, True])
@pytest.mark.parametrize("suffix", [".dsx", ".zip", ""])
def test_source_drop_routes_to_active_tab(qapp, tmp_path: Path, monkeypatch, converter_tab, suffix) -> None:
    source = tmp_path / ("Product" + suffix)
    calls = []
    window = MainWindow(available_model_providers=())
    monkeypatch.setattr(window, "set_pose_source_path", lambda path: calls.append(("pose", path)))
    monkeypatch.setattr(window, "set_source_path", lambda path: calls.append(("dim", path)))
    monkeypatch.setattr(window, "analyze_current_source", lambda: calls.append(("analyze", None)))
    window.tabs.setCurrentWidget(window.pose_converter_page if converter_tab else window.dim_packager_page)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(source))])
    event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)

    window.dropEvent(event)

    expected = [("pose" if converter_tab else "dim", source)]
    if not converter_tab and suffix != ".dsx":
        expected.append(("analyze", None))
    assert calls == expected
    assert event.isAccepted()


def test_pose_converter_dsx_source_prefills_name_and_token(qapp, tmp_path: Path) -> None:
    dsx = tmp_path / "Library" / "Runtime" / "Support" / "Product.dsx"
    write_file(dsx, '''<ContentDBInstall VERSION="1.0"><Products>
      <Product VALUE="Carry for Genesis 8 Female">
        <StoreID VALUE="DAZ 3D"/><ProductToken VALUE="83577"/>
        <Assets><Asset VALUE="/People/Genesis 8 Female/Poses/Carry/Pose.duf"/></Assets>
      </Product></Products></ContentDBInstall>''')
    window = MainWindow(available_model_providers=(), token_registry_path=tmp_path / "tokens.json")
    window.set_pose_source_path(dsx)

    assert window.pose_product_name_edit.text() == "Carry for Genesis 9"
    assert window.pose_token_edit.text() == "83577"
    assert not window.pose_source_edit.acceptDrops()


def test_pose_converter_drop_and_build_installed_dsx(qapp, tmp_path: Path) -> None:
    dsx = tmp_path / "Library" / "Runtime" / "Support" / "Product.dsx"
    pose = "People/Genesis 8 Female/Poses/Carry/Pose.duf"
    document = json.loads(dson("preset_pose"))
    document["scene"] = {"animations": [
        {"url": "name://@selection/lShldrBend:?rotation/x/value", "keys": [[0, 25]]},
    ]}
    write_file(dsx.parents[2] / pose, json.dumps(document))
    write_file(dsx, f'''<ContentDBInstall VERSION="1.0"><Products>
      <Product VALUE="Carry for Genesis 8 Female">
        <StoreID VALUE="DAZ 3D"/><ProductToken VALUE="83577"/>
        <Artists><Artist VALUE="Original Artist"/></Artists>
        <Assets><Asset VALUE="/{pose}"/></Assets>
      </Product></Products></ContentDBInstall>''')
    window = MainWindow(
        available_model_providers=(), settings_path=tmp_path / "settings.json",
        store_catalog_path=tmp_path / "stores.json", token_registry_path=tmp_path / "tokens.json",
    )
    window.tabs.setCurrentWidget(window.pose_converter_page)
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(dsx))])
    event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                       Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    window.dropEvent(event)
    window.pose_output_edit.setText(str(tmp_path / "packages"))
    window.pose_convert_button.click()

    assert "Converted 1 pose file(s)" in window.pose_status_text.toPlainText()
    archive_path = next((tmp_path / "packages").glob("*.zip"))
    with ZipFile(archive_path) as archive:
        assert "Content/People/Genesis 9/Poses/Carry/Pose.duf" in archive.namelist()


def test_pose_converter_reuses_source_token_for_selected_store(qapp, tmp_path: Path) -> None:
    source = tmp_path / "IM00112833-01_FNTitanMkActionPoseforGenesis9.zip"
    _write_zip(
        source,
        {
            "Content/Runtime/Support/DAZ_3D_112833_FN_Titan.dsx": b'''<?xml version="1.0" encoding="utf-8"?>
<ContentDBInstall VERSION="1.0">
  <Products>
    <Product VALUE="FN Titan Mk Action Pose for Genesis 9">
      <StoreID VALUE="DAZ 3D"/>
      <ProductToken VALUE="112833"/>
    </Product>
  </Products>
</ContentDBInstall>''',
            "Content/People/Genesis 9/Poses/FN Titan/Pose.duf": b"{}",
        },
    )
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        token_registry_path=tmp_path / "tokens.json",
    )

    window.set_pose_source_path(source)
    window.pose_store_combo.setCurrentText("LOCAL USER")

    assert window.pose_token_edit.text() == "112833"


def test_pose_converter_generates_separate_tokens_for_presets_without_source_token(qapp, tmp_path: Path) -> None:
    source = tmp_path / "Loose Poses"
    source.mkdir()
    write_file(source / "People" / "Genesis 9" / "Poses" / "Loose" / "Pose.duf", "{}")
    registry_path = tmp_path / "tokens.json"
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=tmp_path / "settings.json",
        token_registry_path=registry_path,
    )

    window.set_pose_source_path(source)
    window.pose_preset_combo.setCurrentText("Genesis 9 -> Genesis 8 Female")
    female_token = window.pose_token_edit.text()
    record_product_token_build(
        registry_path,
        source_identity=source_identity_from_path(source),
        workflow_label="Genesis 9 -> Genesis 8 Female",
        output_store_id="LOCAL USER",
        generated_product_name=window.pose_product_name_edit.text(),
        assigned_token=female_token,
        token_source="generated",
    )
    window.app_settings = AppSettings(next_product_number=90000001)

    window.pose_preset_combo.setCurrentText("Genesis 9 -> Genesis 8 Male")

    assert female_token == "90000000"
    assert window.pose_token_edit.text() == "90000001"


def test_pose_converter_reuses_registry_token_for_custom_store(qapp, tmp_path: Path) -> None:
    source = tmp_path / "Loose Custom Store Poses"
    source.mkdir()
    write_file(source / "People" / "Genesis 8 Female" / "Poses" / "Loose" / "Pose.duf", "{}")
    registry_path = tmp_path / "tokens.json"
    record_product_token_build(
        registry_path,
        source_identity=source_identity_from_path(source),
        workflow_label="Genesis 8 -> Genesis 9",
        output_store_id="CUSTOM STORE",
        generated_product_name="Loose Custom Store Poses",
        assigned_token="90000042",
        token_source="generated",
    )
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=tmp_path / "settings.json",
        token_registry_path=registry_path,
    )

    window.set_pose_source_path(source)

    assert window.pose_token_edit.text() == "90000000"

    window.pose_store_combo.setCurrentText("CUSTOM STORE")

    assert window.pose_token_edit.text() == "90000042"


def test_pose_converter_does_not_advance_generated_token_when_registry_recording_fails(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "Registry Failure Poses"
    source.mkdir()
    write_file(source / "People" / "Genesis 8 Female" / "Poses" / "Loose" / "Pose.duf", "{}")
    settings_path = tmp_path / "settings.json"
    output = tmp_path / "out"

    def fail_record(*args, **kwargs):
        raise OSError("registry write failed")

    def fake_builder(source_path, output_path, *, metadata, preset=PoseConversionPreset.G8_TO_G9):
        return SimpleNamespace(
            conversion_report=SimpleNamespace(converted_count=1, skipped_count=0),
            package=SimpleNamespace(zip_path=output_path / "LU90000000-01_RegistryFailurePoses.zip"),
        )

    monkeypatch.setattr("forge.ui.main_window.record_product_token_build", fail_record)
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=settings_path,
        store_catalog_path=tmp_path / "stores.json",
        token_registry_path=tmp_path / "tokens.json",
        pose_package_builder=fake_builder,
    )

    window.set_pose_source_path(source)
    window.pose_output_edit.setText(str(output))
    window.build_pose_converter_package()

    assert "Package built, but registry update failed: registry write failed" in window.pose_status_text.toPlainText()
    assert window.pose_token_edit.text() == "90000000"
    assert window.app_settings.next_product_number == 90000000
    assert not settings_path.exists()


def test_pose_converter_increments_next_number_only_for_new_generated_token(qapp, tmp_path: Path) -> None:
    source = tmp_path / "Loose Counter Poses"
    source.mkdir()
    write_file(source / "People" / "Genesis 8 Female" / "Poses" / "Loose" / "Pose.duf", "{}")
    settings_path = tmp_path / "settings.json"
    output = tmp_path / "out"
    calls = {}

    def fake_builder(source_path, output_path, *, metadata, preset=PoseConversionPreset.G8_TO_G9):
        calls["metadata"] = metadata
        return SimpleNamespace(
            conversion_report=SimpleNamespace(converted_count=1, skipped_count=0),
            package=SimpleNamespace(zip_path=output_path / "LU90000000-01_LooseCounterPoses.zip"),
        )

    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=settings_path,
        store_catalog_path=tmp_path / "stores.json",
        token_registry_path=tmp_path / "tokens.json",
        pose_package_builder=fake_builder,
    )

    window.set_pose_source_path(source)
    window.pose_output_edit.setText(str(output))
    window.build_pose_converter_package()

    assert calls["metadata"]["product_token"] == "90000000"
    assert window.app_settings.next_product_number == 90000001
    assert load_settings(settings_path).next_product_number == 90000001


def test_pose_converter_manual_token_does_not_block_new_source_token(qapp, tmp_path: Path) -> None:
    first_source = tmp_path / "Manual Token Poses"
    first_source.mkdir()
    write_file(first_source / "People" / "Genesis 8 Female" / "Poses" / "Loose" / "Pose.duf", "{}")
    second_source = tmp_path / "IM00112833-01_FNTitanMkActionPoseforGenesis9.zip"
    _write_zip(
        second_source,
        {
            "Content/Runtime/Support/DAZ_3D_112833_FN_Titan.dsx": b'''<?xml version="1.0" encoding="utf-8"?>
<ContentDBInstall VERSION="1.0">
  <Products>
    <Product VALUE="FN Titan Mk Action Pose for Genesis 9">
      <StoreID VALUE="DAZ 3D"/>
      <ProductToken VALUE="112833"/>
    </Product>
  </Products>
</ContentDBInstall>''',
            "Content/People/Genesis 9/Poses/FN Titan/Pose.duf": b"{}",
        },
    )
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=tmp_path / "settings.json",
        token_registry_path=tmp_path / "tokens.json",
    )

    window.set_pose_source_path(first_source)
    window.pose_token_edit.setText("12345678")

    window.set_pose_source_path(second_source)

    assert window.pose_token_edit.text() == "112833"


def test_dim_packager_reuses_source_token_and_logs_build(qapp, tmp_path: Path) -> None:
    source = tmp_path / "IM00083577-01_HeroProduct.zip"
    _write_zip(
        source,
        {
            "Content/Runtime/Support/DAZ_3D_83577_Hero_Product.dsx": b'''<?xml version="1.0" encoding="utf-8"?>
<ContentDBInstall VERSION="1.0">
  <Products>
    <Product VALUE="Hero Product">
      <StoreID VALUE="DAZ 3D"/>
      <ProductToken VALUE="83577"/>
    </Product>
  </Products>
</ContentDBInstall>''',
            "Content/Props/Hero.duf": b"{}",
        },
    )
    settings_path = tmp_path / "settings.json"
    registry_path = tmp_path / "product-tokens.json"
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=settings_path,
        token_registry_path=registry_path,
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()
    window.store_combo.setCurrentText("LOCAL USER")
    window.build_current_package()

    assert window.token_edit.text() == "83577"
    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    assert raw["entries"][0]["output_store_id"] == "LOCAL USER"
    assert raw["entries"][0]["assigned_token"] == "83577"
    assert raw["entries"][0]["token_source"] == "source"


def test_dim_packager_warns_for_same_store_token_collision(qapp, tmp_path: Path) -> None:
    registry_path = tmp_path / "product-tokens.json"
    record_product_token_build(
        registry_path,
        source_identity=SourceProductIdentity("path:first", source_product_name="First"),
        workflow_label="DIM Packager",
        output_store_id="LOCAL USER",
        generated_product_name="First",
        assigned_token="90000000",
        token_source="generated",
    )
    source = tmp_path / "Second"
    source.mkdir()
    write_file(source / "Props" / "Second.duf")
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        token_registry_path=registry_path,
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()
    window.store_combo.setCurrentText("LOCAL USER")
    window.build_current_package()

    assert "Product token already used in LOCAL USER by First" in window.issue_text()


def test_dim_packager_clears_token_collision_warning_after_manual_token_recovery(qapp, tmp_path: Path) -> None:
    registry_path = tmp_path / "product-tokens.json"
    record_product_token_build(
        registry_path,
        source_identity=SourceProductIdentity("path:first", source_product_name="First"),
        workflow_label="DIM Packager",
        output_store_id="LOCAL USER",
        generated_product_name="First",
        assigned_token="90000000",
        token_source="generated",
    )
    source = tmp_path / "Recovered Collision Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        token_registry_path=registry_path,
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()
    window.store_combo.setCurrentText("LOCAL USER")
    window.build_current_package()

    assert "product-token-collision" in window.issue_text()

    window.token_edit.setText("90000001")
    window.build_current_package()

    assert "product-token-collision" not in window.issue_text()


def test_dim_packager_preserves_manual_token_on_build(qapp, tmp_path: Path) -> None:
    source = tmp_path / "Manual Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))
    settings_path = tmp_path / "settings.json"
    registry_path = tmp_path / "product-tokens.json"
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=settings_path,
        token_registry_path=registry_path,
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()
    window.token_edit.setText("12345678")
    window.build_current_package()

    output = tmp_path / "Daz Forge Packages"
    assert not list(output.glob("*.json"))
    with ZipFile(next(output.glob("*.zip"))) as archive:
        support_xml = archive.read("Content/Runtime/Support/LOCAL_USER_12345678_Manual_Hero.dsx").decode("utf-8")
    assert 'ProductToken VALUE="12345678"' in support_xml
    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    assert raw["entries"][0]["assigned_token"] == "12345678"
    assert raw["entries"][0]["token_source"] == "manual"


def test_dim_packager_preserves_manual_token_after_store_change(qapp, tmp_path: Path) -> None:
    source = tmp_path / "Store Changed Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))
    registry_path = tmp_path / "product-tokens.json"
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        token_registry_path=registry_path,
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()
    window.token_edit.setText("12345678")
    window.store_combo.setCurrentText("Renderosity")
    window.build_current_package()

    assert window.token_edit.text() == "12345678"
    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    assert raw["entries"][0]["output_store_id"] == "Renderosity"
    assert raw["entries"][0]["assigned_token"] == "12345678"
    assert raw["entries"][0]["token_source"] == "manual"


def test_dim_packager_reports_invalid_registry_json(qapp, tmp_path: Path) -> None:
    source = tmp_path / "Broken Registry Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))
    registry_path = tmp_path / "product-tokens.json"
    registry_path.write_text("{broken", encoding="utf-8")
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        token_registry_path=registry_path,
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()
    window.build_current_package()

    assert "Invalid product token registry JSON" in window.issue_text()


def test_dim_packager_reports_registry_read_error_during_token_refresh(qapp, tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "Registry Read Error Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))

    def fail_resolve(*args, **kwargs):
        raise OSError("registry read failed")

    monkeypatch.setattr("forge.ui.main_window.resolve_product_token", fail_resolve)
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        token_registry_path=tmp_path / "product-tokens.json",
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()

    assert "registry read failed" in window.issue_text()


def test_dim_packager_clears_registry_warning_after_token_refresh_recovers(qapp, tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "Recovered Registry Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))
    calls = {"count": 0}

    def flaky_resolve(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("registry read failed")
        from forge.product_tokens import resolve_product_token

        return resolve_product_token(*args, **kwargs)

    monkeypatch.setattr("forge.ui.main_window.resolve_product_token", flaky_resolve)
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        token_registry_path=tmp_path / "product-tokens.json",
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()

    assert "product-token-registry" in window.issue_text()

    window._refresh_product_token_assignment(update_control=True)

    assert "product-token-registry" not in window.issue_text()


def test_dim_packager_advances_generated_token_when_registry_recording_fails(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "Registry Write Failure Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))
    settings_path = tmp_path / "settings.json"

    def fail_record(*args, **kwargs):
        raise OSError("registry write failed")

    monkeypatch.setattr("forge.ui.main_window.record_product_token_build", fail_record)
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=settings_path,
        token_registry_path=tmp_path / "product-tokens.json",
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()
    window.build_current_package()

    assert "registry write failed" in window.issue_text()
    assert window.app_settings.next_product_number == 90000001
    assert load_settings(settings_path).next_product_number == 90000001


def test_dim_packager_retry_syncs_visible_generated_token_after_registry_recording_failure(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    source = tmp_path / "Registry Retry Hero"
    write_file(source / "Props" / "Hero.duf", dson("scene_subset"))
    settings_path = tmp_path / "settings.json"
    registry_path = tmp_path / "product-tokens.json"
    attempts = {"count": 0}
    recorded_tokens = []

    def flaky_record(*args, **kwargs):
        attempts["count"] += 1
        recorded_tokens.append(kwargs["assigned_token"])
        if attempts["count"] == 1:
            raise OSError("registry write failed")
        record_product_token_build(*args, **kwargs)

    monkeypatch.setattr("forge.ui.main_window.record_product_token_build", flaky_record)
    window = MainWindow(
        app_settings=AppSettings(next_product_number=90000000),
        settings_path=settings_path,
        token_registry_path=registry_path,
        run_analysis_synchronously=True,
    )

    window.set_source_path(source)
    window.analyze_current_source()

    window.build_current_package()

    assert "registry write failed" in window.issue_text()
    assert window.token_edit.text() == "90000000"
    assert window.app_settings.next_product_number == 90000001

    window.build_current_package()

    assert recorded_tokens == ["90000000", "90000001"]
    assert window.current_contract["product"]["product_token"] == "90000001"
    assert window.token_edit.text() == "90000001"


def _has_ancestor(widget: QWidget, ancestor: QWidget) -> bool:
    current: QWidget | None = widget
    while current is not None:
        if current is ancestor:
            return True
        current = current.parentWidget()
    return False


def _widget_texts(widget: QWidget) -> set[str]:
    texts = set()
    for child in widget.findChildren(QWidget):
        text_method = getattr(child, "text", None)
        if callable(text_method):
            texts.add(str(text_method()))
    return texts


def test_table_model_exposes_review_rows_and_headers(tmp_path: Path) -> None:
    write_file(tmp_path / "People" / "Genesis 9" / "Hair" / "Websoul" / "Hero Hair.duf", dson("wearable"))

    model = ReviewTableModel(review_payload(tmp_path))

    assert model.rowCount() == 1
    assert model.columnCount() >= 8
    assert model.headerData(0, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole) == "File"
    assert model.data(model.index(0, model.column_index("Content Type")), Qt.ItemDataRole.DisplayRole) == "Follower/Hair"
    assert model.data(model.index(0, model.column_index("Category")), Qt.ItemDataRole.DisplayRole) == "/Default/Hair"


def test_table_model_edits_final_fields(tmp_path: Path) -> None:
    write_file(tmp_path / "People" / "Genesis 9" / "Hair" / "Websoul" / "Hero Hair.duf", dson("wearable"))
    model = ReviewTableModel(review_payload(tmp_path))

    category_index = model.index(0, model.column_index("Category"))
    content_type_index = model.index(0, model.column_index("Content Type"))

    assert model.setData(category_index, "/Default/Hair/Long", Qt.ItemDataRole.EditRole)
    assert model.setData(content_type_index, "Follower/Hair", Qt.ItemDataRole.EditRole)

    approved = model.approved_rows()
    assert approved[0]["final"]["categories"] == ["/Default/Hair/Long"]
    assert approved[0]["final"]["content_type"] == "Follower/Hair"


def test_table_model_filters_by_text_and_warnings_only() -> None:
    model = ReviewTableModel(manual_payload())

    model.set_filter_text("red")

    assert model.rowCount() == 1
    assert "Dress Red.duf" in model.data(model.index(0, model.column_index("File")), Qt.ItemDataRole.DisplayRole)

    model.set_filter_text("")
    model.set_warnings_only(True)

    assert model.rowCount() == 1
    assert "Dress.duf" in model.data(model.index(0, model.column_index("File")), Qt.ItemDataRole.DisplayRole)


def test_table_model_formats_selected_row_details() -> None:
    model = ReviewTableModel(manual_payload())

    details = model.row_details(0)

    assert "People/Genesis 9/Clothing/Websoul/Dress.duf" in details
    assert "Final" in details
    assert "Deterministic" in details
    assert "Model" in details
    assert "support-category-conflict" in details


def test_table_model_can_apply_support_or_mark_row_reviewed() -> None:
    model = ReviewTableModel(manual_payload())

    assert model.apply_support_to_row(0)

    approved = model.approved_rows()
    assert approved[0]["final"]["categories"] == ["/Default/Wardrobe"]
    assert approved[0]["warnings"] == []

    model.set_warnings_only(True)
    assert model.rowCount() == 0

    model.set_warnings_only(False)
    model.setData(model.index(0, model.column_index("Category")), "/Default/Wardrobe/Dresses", Qt.ItemDataRole.EditRole)
    approved = model.approved_rows()
    approved[0]["warnings"] = ["support-category-conflict"]
    model.set_contract({**manual_payload(), "rows": approved})

    assert model.mark_row_reviewed(0)
    assert model.approved_rows()[0]["warnings"] == []


def test_table_model_can_apply_model_suggestion() -> None:
    model = ReviewTableModel(manual_payload())

    assert model.apply_model_to_row(0)

    approved = model.approved_rows()
    assert approved[0]["final"]["categories"] == ["/Default/Wardrobe/Dresses"]
    assert approved[0]["warnings"] == []


class StaticProvider:
    name = "fake-model"
    model = "local-test"

    def suggest(self, packet):
        return {
            "suggestions": [
                {
                    "path": "Scripts/Websoul/Tool.dsa",
                    "content_type": "Script/Utility",
                    "categories": ["/Default/Utilities/Scripts"],
                    "compatibility_base": "",
                    "compatibilities": [],
                    "confidence": 0.7,
                    "reason": "Script path is a utility.",
                }
            ]
        }


class TimedOllamaProvider(StaticProvider):
    name = "ollama"
    model = "qwen3:4b"
    timeout_seconds = 35


class ChangeProvider(StaticProvider):
    def suggest(self, packet):
        return {
            "suggestions": [
                {
                    "path": "Scripts/Websoul/Tool.dsa",
                    "content_type": "Script/Utility",
                    "categories": ["/Default/Scripts/Utilities"],
                    "compatibility_base": "",
                    "compatibilities": [],
                    "confidence": 0.7,
                    "reason": "A deliberately different script category.",
                }
            ]
        }


def test_analyze_source_can_include_model_suggestions(tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")

    payload = analyze_source(tmp_path, provider=StaticProvider())

    assert payload["product"]["model_provider"] == "fake-model"
    assert payload["product"]["model_available"] is True
    assert payload["rows"][0]["model"]["categories"] == ["/Default/Utilities/Scripts"]


def test_analyze_source_reports_progress_messages(tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    messages = []

    payload = analyze_source(tmp_path, progress=messages.append)

    assert payload["product"]["smart_content_count"] == 1
    assert messages[0] == "Scanning source..."
    assert "Classifying files... 1 / 1" in messages
    assert "Inferring metadata... 1 / 1" in messages
    assert "Building review grid..." in messages
    assert messages[-1] == "Ready: 1 rows, 0 blockers, 1 warnings"


def test_analyze_source_progress_names_model_provider(tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    messages = []

    analyze_source(tmp_path, provider=StaticProvider(), progress=messages.append)

    assert "Asking fake-model local-test... 1 / 1" in messages


def test_analyze_source_progress_shows_friendly_provider_timeout(tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    messages = []

    analyze_source(tmp_path, provider=TimedOllamaProvider(), progress=messages.append)

    assert "Asking Ollama qwen3:4b (up to 35s)... 1 / 1" in messages


def test_main_window_analyzes_source_and_populates_review(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")

    window = MainWindow(run_analysis_synchronously=True)
    window.provider_combo.setCurrentText("Off")
    window.set_source_path(tmp_path)
    window.analyze_current_source()

    assert "script/tool" in window.summary_text()
    assert window.table_model.rowCount() == 1
    assert "Scripts/Websoul/Tool.dsa" in window.current_contract["rows"][0]["path"]
    assert "Hard blockers: 0" in window.issue_text()
    assert window.statusBar().currentMessage() == "Ready: 1 rows, 0 blockers, 1 warnings"


def test_main_window_prefills_product_metadata_fields(qapp, tmp_path: Path) -> None:
    product_root = tmp_path / "Hero Product"
    write_file(product_root / "Props" / "Websoul" / "Tool.duf", dson("scene_subset"))

    window = MainWindow(run_analysis_synchronously=True)
    window.set_source_path(product_root)
    window.analyze_current_source()

    assert window.product_name_edit.text() == "Hero Product"
    assert window.store_combo.currentText() == "LOCAL USER"
    assert window.store_prefix_edit.text() == "LU"
    assert window.store_code_edit.text() == ""
    assert window.token_edit.text() == "90000000"
    assert window.artists_edit.text() == "Websoul"
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", window.guid_edit.text())
    assert window.current_contract["product"]["product_token"] == "90000000"
    assert window.current_contract["product"]["global_id"] == window.guid_edit.text()


def test_main_window_product_metadata_edits_update_contract(qapp) -> None:
    window = MainWindow(available_model_providers=())
    window.set_contract(manual_payload())

    window.product_name_edit.setText("Better Product")
    window.store_combo.setEditText("Renderosity")
    window.store_prefix_edit.setText("RND")
    window.store_code_edit.setText("SADE")
    window.token_edit.setText("12345678")
    window.guid_edit.setText("bf8660f0-d6be-4171-abdd-19a3315e4170")
    window.artists_edit.setText("Sade; Websoul")

    product = window.current_contract["product"]
    assert product["product_name"] == "Better Product"
    assert product["store_display_name"] == "Renderosity"
    assert product["store_id"] == "Renderosity"
    assert product["store_prefix"] == "RND"
    assert product["store_code"] == "SADE"
    assert product["product_token"] == "12345678"
    assert product["global_id"] == "bf8660f0-d6be-4171-abdd-19a3315e4170"
    assert product["primary_artist"] == "Sade"
    assert product["artists"] == ["Sade", "Websoul"]


def test_main_window_store_dropdown_fills_prefix_field(qapp) -> None:
    window = MainWindow(available_model_providers=())
    window.set_contract(manual_payload())

    window.store_combo.setCurrentText("Renderosity")

    assert window.store_prefix_edit.text() == "RND"
    assert window.current_contract["product"]["store_display_name"] == "Renderosity"
    assert window.current_contract["product"]["store_id"] == "Renderosity"
    assert window.current_contract["product"]["store_prefix"] == "RND"


def test_main_window_can_generate_new_product_guid(qapp) -> None:
    window = MainWindow(available_model_providers=())
    window.set_contract(manual_payload())
    old_guid = window.guid_edit.text()

    window.generate_product_guid()

    assert window.guid_edit.text() != old_guid
    assert window.current_contract["product"]["global_id"] == window.guid_edit.text()


def test_main_window_package_actions_are_bottom_accent_and_open_output(qapp, tmp_path: Path) -> None:
    opened = []
    source = tmp_path / "Hero Product"
    source.mkdir()
    window = MainWindow(available_model_providers=(), output_folder_opener=opened.append)
    window.set_source_path(source)

    assert window.build_package_button.objectName() == "primaryBuildPackageButton"
    assert window.go_to_output_folder_button.text() == "Go to Output Folder"
    assert window.dim_packager_page.footer_layout.itemAt(
        window.dim_packager_page.footer_layout.count() - 1
    ).layout() is window.package_action_bar

    window.open_output_folder()

    assert opened == [tmp_path / "Daz Forge Packages"]


def test_main_window_prefills_product_metadata_from_support_file(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Props" / "Sadriel" / "Jewelry.duf", dson("scene_subset", author="Sadriel"))
    write_file(
        tmp_path / "Runtime" / "Support" / "LOCAL_USER_Celtic_Jewelry.dsx",
        """
        <ContentDBInstall VERSION="1.0">
          <Products>
            <Product VALUE="Celtic Jewelry for Genesis 8 and 9">
              <StoreID VALUE="LOCAL USER"/>
              <GlobalID VALUE="bf8660f0-d6be-4171-abdd-19a3315e4170"/>
              <ProductToken VALUE="884422"/>
              <Artists>
                <Artist VALUE="Sade"/>
                <Artist VALUE="Sadriel"/>
              </Artists>
            </Product>
          </Products>
        </ContentDBInstall>
        """,
    )

    window = MainWindow(run_analysis_synchronously=True)
    window.set_source_path(tmp_path)
    window.analyze_current_source()

    assert window.product_name_edit.text() == "Celtic Jewelry for Genesis 8 and 9"
    assert window.store_combo.currentText() == "LOCAL USER"
    assert window.store_prefix_edit.text() == "LU"
    assert window.store_code_edit.text() == ""
    assert window.guid_edit.text() == "bf8660f0-d6be-4171-abdd-19a3315e4170"
    assert window.token_edit.text() == "884422"
    assert window.artists_edit.text() == "Sade; Sadriel"


def test_main_window_prefills_product_image_from_support_image(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Props" / "Sadriel" / "Jewelry.duf", dson("scene_subset", author="Sadriel"))
    write_file(
        tmp_path / "Runtime" / "Support" / "LOCAL_USER_Celtic_Jewelry.dsx",
        """
        <ContentDBInstall VERSION="1.0">
          <Products><Product VALUE="Celtic Jewelry"/></Products>
        </ContentDBInstall>
        """,
    )
    write_file(tmp_path / "Runtime" / "Support" / "LOCAL_USER_Celtic_Jewelry.png", b"not a real png")

    window = MainWindow(run_analysis_synchronously=True)
    window.set_source_path(tmp_path)
    window.analyze_current_source()

    assert window.product_image_path_edit.text() == "Runtime/Support/LOCAL_USER_Celtic_Jewelry.png"
    assert window.current_contract["product"]["product_image"] == "Runtime/Support/LOCAL_USER_Celtic_Jewelry.png"


def test_main_window_product_image_picker_updates_contract(qapp, tmp_path: Path) -> None:
    image_path = tmp_path / "cover.jpg"
    write_file(image_path, b"image-ish")
    window = MainWindow(available_model_providers=())

    window.set_product_image_path(image_path)

    assert window.product_image_path_edit.text() == str(image_path)
    assert window.current_contract["product"]["product_image"] == str(image_path)


def test_product_image_drop_zone_updates_contract(qapp, tmp_path: Path) -> None:
    image_path = tmp_path / "drop.png"
    write_file(image_path, b"image-ish")
    window = MainWindow(available_model_providers=())

    window.product_image_drop_zone.handle_dropped_path(image_path)

    assert window.product_image_path_edit.text() == str(image_path)
    assert window.current_contract["product"]["product_image"] == str(image_path)


def test_main_window_status_bar_can_show_analysis_progress(qapp) -> None:
    window = MainWindow(available_model_providers=())

    window._analysis_progress("Classifying files... 5 / 34")

    assert window.statusBar().currentMessage() == "Classifying files... 5 / 34"


def test_main_window_starts_analysis_without_blocking_ui(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    window = MainWindow()
    started = {}

    def fake_start(source, provider) -> None:
        started["source"] = source
        started["provider"] = provider

    window._start_analysis = fake_start
    window.set_source_path(tmp_path)

    window.analyze_current_source()

    assert started["source"] == tmp_path
    assert started["provider"] is None


def test_main_window_busy_state_disables_analysis_controls(qapp) -> None:
    window = MainWindow(available_model_providers=("ollama",))

    window._set_analyzing(True)

    assert window.browse_button.isEnabled() is False
    assert window.source_edit.isEnabled() is False
    assert window.analyze_button.isEnabled() is False
    assert window.ask_model_button.isEnabled() is False

    window._set_analyzing(False)

    assert window.browse_button.isEnabled() is True
    assert window.source_edit.isEnabled() is True
    assert window.analyze_button.isEnabled() is True
    assert window.ask_model_button.isEnabled() is True


def test_main_window_filter_controls_and_details_panel(qapp) -> None:
    window = MainWindow()
    window.set_contract(manual_payload())

    window.filter_edit.setText("red")

    assert window.table_model.rowCount() == 1
    assert "Showing: 1 / 2" in window.summary_text()

    window.filter_edit.setText("")
    window.warnings_only_checkbox.setChecked(True)
    window.show_row_details(0)

    assert window.table_model.rowCount() == 1
    assert "support-category-conflict" in window.detail_text()


def test_main_window_warning_resolution_buttons(qapp) -> None:
    window = MainWindow()
    window.set_contract(manual_payload())
    window.warnings_only_checkbox.setChecked(True)
    window.table_view.selectRow(0)

    window.mark_selected_row_reviewed()

    assert window.table_model.rowCount() == 0
    assert "Dress.duf: support-category-conflict" not in window.issue_text()


def test_main_window_loads_source_without_model_provider(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")

    def factory(provider_key, model_name):
        raise AssertionError("source loading should not ask the model")

    window = MainWindow(model_provider_factory=factory, run_analysis_synchronously=True, available_model_providers=("ollama",))
    window.set_source_path(tmp_path)

    window.analyze_current_source()

    assert window.current_contract["product"]["model_provider"] == ""
    assert window.current_contract["rows"][0]["model"] is None


def test_main_window_can_ask_configured_model_provider(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    requested = {}
    captured = {}

    def factory(provider_key, model_name):
        requested["provider_key"] = provider_key
        requested["model_name"] = model_name
        return StaticProvider()

    window = MainWindow(model_provider_factory=factory, run_analysis_synchronously=True, available_model_providers=("ollama",))
    window._show_model_suggestions = lambda contract: captured.setdefault("contract", contract)
    window.set_source_path(tmp_path)
    window.analyze_current_source()

    window.ask_model_for_current_source()

    assert requested == {"provider_key": "ollama", "model_name": "qwen3:4b"}
    assert captured["contract"]["product"]["model_provider"] == "fake-model"
    assert captured["contract"]["rows"][0]["model"]["reason"] == "Script path is a utility."


def test_main_window_has_source_analyze_and_ask_model_actions(qapp) -> None:
    window = MainWindow(available_model_providers=("ollama",))

    assert window.analyze_button.text() == "Analyze"
    assert window.ask_model_button.text() == "Ask Model"


def test_model_provider_controls_default_to_lm_studio_and_can_be_disabled(qapp) -> None:
    window = MainWindow(available_model_providers=("ollama", "lm-studio"))

    assert window.provider_combo.currentText() == "LM Studio"
    assert window.model_name_edit.text() == "qwen3-4b"
    assert window.model_name_edit.isEnabled() is True
    assert window.ask_model_button.isEnabled() is True

    window.provider_combo.setCurrentText("Off")

    assert window.model_name_edit.isEnabled() is False
    assert window.ask_model_button.isEnabled() is False


def test_model_provider_switch_updates_default_model_name(qapp) -> None:
    window = MainWindow(available_model_providers=("ollama", "lm-studio"))

    window.provider_combo.setCurrentText("LM Studio")

    assert window.model_name_edit.text() == "qwen3-4b"


def test_model_provider_selector_hides_not_installed_providers(qapp) -> None:
    window = MainWindow(available_model_providers=("ollama",))

    options = [window.provider_combo.itemText(index) for index in range(window.provider_combo.count())]

    assert options == ["Ollama", "Off"]
    assert window.provider_combo.currentText() == "Ollama"


def test_analysis_worker_emits_deterministic_contract_before_model_contract(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    worker = AnalysisWorker(tmp_path, provider=StaticProvider())
    deterministic_payloads = []
    final_payloads = []

    worker.deterministic_finished.connect(deterministic_payloads.append)
    worker.finished.connect(final_payloads.append)

    worker.run()

    assert len(deterministic_payloads) == 1
    assert deterministic_payloads[0]["product"]["model_provider"] == ""
    assert deterministic_payloads[0]["rows"][0]["model"] is None
    assert len(final_payloads) == 1
    assert final_payloads[0]["product"]["model_provider"] == "fake-model"
    assert final_payloads[0]["rows"][0]["model"]["reason"] == "Script path is a utility."


def test_main_window_merges_model_result_without_overwriting_user_edits(qapp, tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    window = MainWindow(available_model_providers=())
    deterministic_payload = analyze_source(tmp_path)
    model_payload = analyze_source(tmp_path, provider=StaticProvider())

    window.set_contract(deterministic_payload)
    category_index = window.table_model.index(0, window.table_model.column_index("Category"))
    assert window.table_model.setData(category_index, "/Default/Custom/Scripts", Qt.ItemDataRole.EditRole)

    window._analysis_finished(model_payload)

    assert window.table_model.approved_rows()[0]["final"]["categories"] == ["/Default/Custom/Scripts"]
    assert window.table_model.approved_rows()[0]["model"]["categories"] == ["/Default/Utilities/Scripts"]
    assert window.current_contract["product"]["model_provider"] == "fake-model"


def test_model_suggestion_diffs_show_only_model_changes(tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    deterministic_payload = analyze_source(tmp_path)
    model_payload = analyze_source(tmp_path, provider=ChangeProvider())

    diffs = _model_suggestion_diffs(deterministic_payload, model_payload)

    assert diffs == [
        {
            "path": "Scripts/Websoul/Tool.dsa",
            "field": "categories",
            "current": ["/Default/Utilities/Scripts"],
            "suggested": ["/Default/Scripts/Utilities"],
        }
    ]


def test_apply_model_suggestion_diffs_copies_checked_findings_only(tmp_path: Path) -> None:
    write_file(tmp_path / "Scripts" / "Websoul" / "Tool.dsa", "// script")
    deterministic_payload = analyze_source(tmp_path)
    model_payload = analyze_source(tmp_path, provider=ChangeProvider())
    diffs = _model_suggestion_diffs(deterministic_payload, model_payload)

    updated = _apply_model_suggestion_diffs(deterministic_payload, diffs)

    assert updated["rows"][0]["final"]["categories"] == ["/Default/Scripts/Utilities"]
    assert deterministic_payload["rows"][0]["final"]["categories"] == ["/Default/Utilities/Scripts"]


def test_model_suggestion_diffs_block_risky_outfit_changes() -> None:
    deterministic_payload = {
        "rows": [
            {
                "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Darcy Button.duf",
                "final": {
                    "categories": ["/Default/Wardrobe"],
                    "compatibility_base": "",
                },
            },
            {
                "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Materials/Iray/Darcy !Clear All.duf",
                "final": {
                    "categories": ["/Default/Materials"],
                    "compatibility_base": "",
                },
            },
            {
                "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Darcy !Simulation Plane.duf",
                "final": {
                    "categories": ["/Default/Wardrobe"],
                    "compatibility_base": "/Genesis 9/Base",
                },
            },
        ]
    }
    model_payload = {
        "rows": [
            {
                "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Darcy Button.duf",
                "model": {
                    "categories": ["/Default/Scenes"],
                    "compatibility_base": "/Genesis 9",
                },
            },
            {
                "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Materials/Iray/Darcy !Clear All.duf",
                "model": {
                    "categories": ["/Default/Shaders"],
                    "compatibility_base": "/Genesis 9",
                },
            },
            {
                "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Darcy !Simulation Plane.duf",
                "model": {
                    "categories": ["/Default/Wardrobe"],
                    "compatibility_base": "/Genesis 9",
                },
            },
        ]
    }

    diffs = _model_suggestion_diffs(deterministic_payload, model_payload)

    assert len(diffs) == 5
    assert {diff["field"] for diff in diffs} == {"categories", "compatibility_base"}
    assert all(diff["risk"] == "blocked" for diff in diffs)
    assert {reason for diff in diffs for reason in diff["risk_reasons"]} == {
        "category conflicts with clothing path",
        "category conflicts with materials path",
        "model added compatibility base",
        "model shortened compatibility base",
    }


def test_apply_model_suggestion_diffs_skips_blocked_findings() -> None:
    payload = {
        "rows": [
            {
                "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Darcy Button.duf",
                "final": {
                    "categories": ["/Default/Wardrobe"],
                    "compatibility_base": "",
                },
            }
        ]
    }
    diffs = [
        {
            "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Darcy Button.duf",
            "field": "categories",
            "current": ["/Default/Wardrobe"],
            "suggested": ["/Default/Scenes"],
            "risk": "blocked",
            "risk_reasons": ["category conflicts with clothing path"],
        }
    ]

    updated = _apply_model_suggestion_diffs(payload, diffs)

    assert updated["rows"][0]["final"]["categories"] == ["/Default/Wardrobe"]


def test_model_diff_label_marks_blocked_suggestions() -> None:
    label = _model_diff_label(
        {
            "path": "People/Genesis 9/Clothing/PandyGirl/Darcy Outfit/Darcy Button.duf",
            "field": "categories",
            "current": ["/Default/Wardrobe"],
            "suggested": ["/Default/Scenes"],
            "risk": "blocked",
            "risk_reasons": ["category conflicts with clothing path"],
        }
    )

    assert label.startswith("BLOCKED (category conflicts with clothing path)")


def test_ollama_default_provider_has_timeout_for_background_analysis(qapp) -> None:
    window = MainWindow(available_model_providers=("ollama",))

    provider = window._default_model_provider_factory("ollama", "qwen3:4b")

    assert isinstance(provider, OllamaProvider)
    assert provider.timeout_seconds == 120


def test_model_provider_selector_falls_back_to_off_when_none_installed(qapp) -> None:
    window = MainWindow(available_model_providers=())

    options = [window.provider_combo.itemText(index) for index in range(window.provider_combo.count())]

    assert options == ["Off"]
    assert window.provider_combo.currentText() == "Off"
    assert window.model_name_edit.isEnabled() is False
    assert window.ask_model_button.isEnabled() is False


def test_content_type_column_uses_searchable_picker(qapp) -> None:
    window = MainWindow()
    delegate = window.table_view.itemDelegateForColumn(window.table_model.column_index("Content Type"))

    assert isinstance(delegate, SearchableComboDelegate)
    assert "Follower/Accessory" in delegate.options
    assert "Preset/Materials" in delegate.options


def test_editable_text_columns_use_compact_table_editor(qapp) -> None:
    window = MainWindow()

    for column_name in ("Category", "Compatibility Base", "Compatibilities"):
        delegate = window.table_view.itemDelegateForColumn(window.table_model.column_index(column_name))
        assert isinstance(delegate, CompactLineEditDelegate)

    window = MainWindow()
    window.set_contract(manual_payload())
    window.issue_list.setCurrentRow(2)
    window.mark_selected_issue_reviewed()

    assert "Dress.duf: support-category-conflict" not in window.issue_text()


def test_windows_provider_discovery_does_not_select_installed_ollama(qapp):
    window = MainWindow()
    assert window.available_model_providers == ("lm-studio",)
    assert window.provider_combo.currentText() == "LM Studio"
