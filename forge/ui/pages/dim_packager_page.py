from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHeaderView,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from forge.ui.widgets.product_image import ProductImageDropZone
from forge.ui.widgets.workflow import DIM_SOURCE, ExportDestination, SourcePicker


def _scroll_pane(content: QWidget) -> QScrollArea:
    pane = QScrollArea()
    pane.setFrameShape(QFrame.Shape.NoFrame)
    pane.setWidgetResizable(True)
    pane.setWidget(content)
    return pane


class DimPackagerPage(QWidget):
    """Review and package one DAZ product as a DIM zip."""

    def __init__(self, controller: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.detail_layout: QVBoxLayout
        self.footer_layout: QVBoxLayout
        self.package_action_bar: QHBoxLayout
        self.product_ai_label: QLabel
        self.product_ai_separator: QFrame
        self.product_tab: QWidget
        self.product_image_tab: QWidget
        self.selected_file_actions_label: QLabel
        self.selected_file_tab: QWidget
        self.gathered_files_tab: QWidget
        self.gathered_file_table: QTableWidget
        self.source_toolbar: QWidget
        self.inspector_tabs: QTabWidget
        self._build_layout()

    def _build_layout(self) -> None:
        controller = self.controller
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 14)
        layout.setSpacing(10)
        title = QLabel("DIM Packager")
        title.setProperty("forgeRole", "heading")
        layout.addWidget(title)

        self.source_picker = self.source_toolbar = SourcePicker(
            DIM_SOURCE, lambda path: controller._select_dim_source(path),
            busy=controller._shared_busy, selection=controller.source_edit,
        )
        self.source_picker.add_action(controller.analyze_button)
        self.source_picker.add_action(controller.gather_button)
        layout.addWidget(self.source_toolbar)

        layout.addWidget(controller.summary_label)

        review_splitter = self.review_splitter = QSplitter(Qt.Orientation.Horizontal)
        grid_container = QWidget()
        grid_layout = QVBoxLayout(grid_container)
        grid_layout.setContentsMargins(0, 0, 0, 0)
        grid_layout.setSpacing(8)
        filter_bar = QHBoxLayout()
        filter_bar.addWidget(controller.filter_edit, 1)
        filter_bar.addWidget(controller.warnings_only_checkbox)
        grid_layout.addLayout(filter_bar)
        grid_layout.addWidget(controller.table_view, 1)
        review_splitter.addWidget(grid_container)

        self.inspector_tabs = QTabWidget()
        self.inspector_tabs.setMinimumWidth(380)
        self.product_tab = _scroll_pane(self._build_product_tab())
        self.product_image_tab = _scroll_pane(self._build_product_image_tab())
        self.selected_file_tab = _scroll_pane(self._build_selected_file_tab())
        self.gathered_files_tab = _scroll_pane(self._build_gathered_files_tab())
        self.inspector_tabs.addTab(self.product_tab, "Product")
        for pane, label, full_label in (
            (self.product_image_tab, "Image", "Product image"),
            (self.selected_file_tab, "File", "Selected file"),
            (self.gathered_files_tab, "Gathered", "Gathered files"),
        ):
            index = self.inspector_tabs.addTab(pane, label)
            self.inspector_tabs.setTabToolTip(index, full_label)
            self.inspector_tabs.tabBar().setAccessibleTabName(index, full_label)
        review_splitter.addWidget(self.inspector_tabs)
        review_splitter.setSizes([920, 380])
        layout.addWidget(review_splitter, 1)
        self.empty_space = QWidget()
        layout.addWidget(self.empty_space, 1)

        controller.issue_list.setFixedHeight(92)
        controller.issue_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        footer_container = QWidget()
        self.footer_layout = QVBoxLayout(footer_container)
        self.footer_layout.setContentsMargins(0, 0, 0, 0)
        self.footer_layout.setSpacing(8)
        self.footer_layout.addWidget(controller.issue_list)
        self.export_panel = QWidget()
        export_layout = QVBoxLayout(self.export_panel)
        export_layout.setContentsMargins(0, 0, 0, 0)
        self.package_action_bar = QHBoxLayout()
        self.package_action_bar.addWidget(controller.mark_issue_reviewed_button)
        self.destination = ExportDestination(lambda: controller.app_settings)
        self.package_action_bar.addWidget(self.destination, 1)
        self.package_action_bar.addWidget(controller.go_to_output_folder_button)
        self.package_action_bar.addWidget(controller.build_package_button)
        export_layout.addLayout(self.package_action_bar)
        result_row = QHBoxLayout()
        result_row.addStretch(1)
        result_row.addWidget(controller.dim_send_button)
        export_layout.addLayout(result_row)
        self.footer_layout.addWidget(self.export_panel)
        layout.addWidget(footer_container)
        self.show_review(False)
        controller.issue_list.hide()

    def show_review(self, reviewed: bool) -> None:
        self.review_splitter.setVisible(reviewed)
        self.export_panel.setVisible(reviewed)
        self.empty_space.setVisible(not reviewed)

    def _build_product_tab(self) -> QWidget:
        controller = self.controller
        tab = QWidget()
        layout = QGridLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setHorizontalSpacing(10)
        layout.setVerticalSpacing(8)
        layout.addWidget(QLabel("Product"), 0, 0)
        layout.addWidget(controller.product_name_edit, 0, 1, 1, 3)
        layout.addWidget(QLabel("Store"), 1, 0)
        layout.addWidget(controller.store_combo, 1, 1, 1, 3)
        layout.addWidget(QLabel("Prefix"), 2, 0)
        layout.addWidget(controller.store_prefix_edit, 2, 1)
        layout.addWidget(QLabel("Code"), 2, 2)
        layout.addWidget(controller.store_code_edit, 2, 3)
        layout.addWidget(QLabel("Token"), 3, 0)
        layout.addWidget(controller.token_edit, 3, 1, 1, 3)
        layout.addWidget(QLabel("GUID"), 4, 0)
        layout.addWidget(controller.guid_edit, 4, 1, 1, 2)
        layout.addWidget(controller.generate_guid_button, 4, 3)
        layout.addWidget(QLabel("Artists"), 5, 0)
        layout.addWidget(controller.artists_edit, 5, 1, 1, 3)
        self.product_ai_separator = QFrame()
        self.product_ai_separator.setFrameShape(QFrame.Shape.HLine)
        self.product_ai_separator.setFrameShadow(QFrame.Shadow.Sunken)
        layout.addWidget(self.product_ai_separator, 6, 0, 1, 4)
        self.product_ai_label = QLabel("Product-wide AI Review")
        self.product_ai_label.setObjectName("sectionLabel")
        layout.addWidget(self.product_ai_label, 7, 0, 1, 4)
        layout.addWidget(QLabel("Model"), 8, 0)
        model_bar = QHBoxLayout()
        model_bar.addWidget(controller.provider_combo)
        model_bar.addWidget(controller.model_name_edit, 1)
        model_bar.addWidget(controller.ask_model_button)
        layout.addLayout(model_bar, 8, 1, 1, 3)
        layout.setColumnStretch(1, 1)
        layout.setColumnStretch(3, 1)
        layout.setRowStretch(9, 1)
        return tab

    def _build_product_image_tab(self) -> QWidget:
        controller = self.controller
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        layout.addWidget(QLabel("Product image"))
        controller.product_image_drop_zone = ProductImageDropZone(controller.set_product_image_path)
        layout.addWidget(controller.product_image_drop_zone, 1)
        controller.product_image_path_edit.setReadOnly(True)
        layout.addWidget(controller.product_image_path_edit)
        button_bar = QHBoxLayout()
        button_bar.addStretch(1)
        button_bar.addWidget(controller.choose_product_image_button)
        layout.addLayout(button_bar)
        return tab

    def _build_selected_file_tab(self) -> QWidget:
        controller = self.controller
        tab = QWidget()
        controller.detail_view.setMinimumWidth(340)
        self.detail_layout = QVBoxLayout(tab)
        self.detail_layout.setContentsMargins(12, 12, 12, 12)
        self.detail_layout.setSpacing(8)
        self.selected_file_actions_label = QLabel("Selected File Actions")
        self.selected_file_actions_label.setObjectName("sectionLabel")
        self.detail_layout.addWidget(self.selected_file_actions_label)
        row_action_bar = QHBoxLayout()
        row_action_bar.addWidget(controller.use_support_button)
        row_action_bar.addWidget(controller.mark_row_reviewed_button)
        row_action_bar.addStretch(1)
        self.detail_layout.addLayout(row_action_bar)
        self.detail_layout.addWidget(controller.detail_view, 1)
        return tab

    def _build_gathered_files_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.addWidget(QLabel("Included product files and excluded dependencies"))
        self.gathered_file_table = QTableWidget(0, 3)
        self.gathered_file_table.setHorizontalHeaderLabels(["Status", "Content path", "Reason"])
        self.gathered_file_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.gathered_file_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.gathered_file_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.gathered_file_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.gathered_file_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.gathered_file_table)
        return tab

    def set_gathered_files(self, entries: list[dict]) -> None:
        table = self.gathered_file_table
        table.setSortingEnabled(False)
        table.setRowCount(len(entries))
        for row, item in enumerate(entries):
            values = (
                str(item.get("status", "")),
                str(item.get("content_path", "")),
                str(item.get("reason", "")),
            )
            for col, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setToolTip(str(item.get("source_path", "")) if col == 1 else value)
                table.setItem(row, col, cell)
        table.setSortingEnabled(True)
