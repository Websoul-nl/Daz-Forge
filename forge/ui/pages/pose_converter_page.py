from __future__ import annotations

from typing import Any
from PySide6.QtCore import Qt

from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from forge.ui.theme import heading
from forge.ui.widgets.workflow import ExportDestination, POSE_SOURCE, SourcePicker


class PoseConverterPage(QWidget):
    """Convert pose products into a new DIM package."""

    def __init__(self, controller: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self._build_layout()

    def _build_layout(self) -> None:
        controller = self.controller
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 18, 24, 14)
        layout.setSpacing(10)
        layout.addWidget(heading("Pose conversion"))

        self.source_picker = SourcePicker(
            POSE_SOURCE, lambda path: controller.set_pose_source_path(path),
            busy=controller._shared_busy, selection=controller.pose_source_edit,
        )
        layout.addWidget(self.source_picker)

        self.options = QWidget()
        options = QVBoxLayout(self.options)
        options.setContentsMargins(0, 0, 0, 0)
        preset_bar = QHBoxLayout()
        direction = QLabel("Convert &poses")
        direction.setBuddy(controller.pose_preset_combo)
        preset_bar.addWidget(direction)
        preset_bar.addWidget(controller.pose_preset_combo, 1)
        options.addLayout(preset_bar)

        product_bar = QHBoxLayout()
        product_label = QLabel("Product")
        product_label.setBuddy(controller.pose_product_name_edit)
        product_bar.addWidget(product_label)
        product_bar.addWidget(controller.pose_product_name_edit, 1)
        options.addLayout(product_bar)

        identity = QToolButton()
        identity.setText("Package identity")
        identity.setCheckable(True)
        identity.setArrowType(Qt.ArrowType.RightArrow)
        identity.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        options.addWidget(identity, alignment=Qt.AlignmentFlag.AlignLeft)
        metadata_panel = QWidget()
        metadata_panel.hide()
        identity.toggled.connect(metadata_panel.setVisible)
        identity.toggled.connect(lambda expanded: identity.setArrowType(
            Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow
        ))
        metadata_layout = QGridLayout(metadata_panel)
        metadata_layout.setContentsMargins(0, 0, 0, 0)
        metadata_layout.setHorizontalSpacing(10)
        metadata_layout.setVerticalSpacing(8)
        metadata_layout.addWidget(QLabel("Store"), 1, 0)
        metadata_layout.addWidget(controller.pose_store_combo, 1, 1, 1, 3)
        metadata_layout.addWidget(QLabel("Prefix"), 2, 0)
        metadata_layout.addWidget(controller.pose_store_prefix_edit, 2, 1)
        metadata_layout.addWidget(QLabel("Code"), 2, 2)
        metadata_layout.addWidget(controller.pose_store_code_edit, 2, 3)
        metadata_layout.addWidget(QLabel("Token"), 3, 0)
        metadata_layout.addWidget(controller.pose_token_edit, 3, 1)
        metadata_layout.addWidget(QLabel("GUID"), 3, 2)
        guid_bar = QHBoxLayout()
        guid_bar.setContentsMargins(0, 0, 0, 0)
        guid_bar.addWidget(controller.pose_guid_edit, 1)
        guid_bar.addWidget(controller.pose_generate_guid_button)
        metadata_layout.addLayout(guid_bar, 3, 3)
        metadata_layout.setColumnStretch(1, 1)
        metadata_layout.setColumnStretch(3, 1)
        options.addWidget(metadata_panel)
        layout.addWidget(self.options)
        self.options.hide()

        action_bar = QHBoxLayout()
        self.destination = ExportDestination(lambda: controller.app_settings, override=controller.pose_output_edit)
        action_bar.addWidget(self.destination, 1)
        action_bar.addWidget(controller.pose_convert_button)
        options.addLayout(action_bar)

        self.status_heading = heading("Conversion status", section=True)
        self.status_heading.hide()
        layout.addWidget(self.status_heading)
        controller.pose_status_text.setReadOnly(True)
        controller.pose_status_text.hide()
        layout.addWidget(controller.pose_status_text)
        result_bar = QHBoxLayout()
        result_bar.addStretch(1)
        result_bar.addWidget(controller.pose_open_output_button)
        result_bar.addWidget(controller.pose_send_button)
        layout.addLayout(result_bar)
        layout.addStretch(1)

    def show_status(self, visible: bool) -> None:
        self.status_heading.setVisible(visible)
        self.controller.pose_status_text.setVisible(visible)
