"""Shared Forge workspace styling and native Windows frame colors."""

import sys
from pathlib import Path

from PySide6.QtWidgets import QApplication, QLabel


_ASSETS = Path(__file__).with_name("assets")


def heading(text: str, *, section: bool = False) -> QLabel:
    label = QLabel(text)
    label.setProperty("forgeRole", "section" if section else "heading")
    return label


def set_status_tone(widget, tone: str) -> None:
    if widget.property("forgeTone") != tone:
        widget.setProperty("forgeTone", tone)
        widget.style().unpolish(widget)
        widget.style().polish(widget)


def apply_native_frame(window) -> None:
    if sys.platform != "win32" or QApplication.platformName() != "windows":
        return
    import ctypes
    from ctypes import wintypes

    class HighContrast(ctypes.Structure):
        _fields_ = [("size", wintypes.UINT), ("flags", wintypes.DWORD), ("scheme", wintypes.LPWSTR)]

    contrast = HighContrast(ctypes.sizeof(HighContrast))
    try:
        if ctypes.windll.user32.SystemParametersInfoW(0x0042, contrast.size, ctypes.byref(contrast), 0):
            if contrast.flags & 1:
                return
        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        set_attribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
        hwnd = int(window.winId())
        # Windows 11 uses COLORREF (BGR). Windows 10 ignores caption colors.
        for attribute, value in ((20, 1), (35, 0x1D1916), (36, 0xF5EFE9)):
            color = wintypes.DWORD(value)
            set_attribute(hwnd, attribute, ctypes.byref(color), ctypes.sizeof(color))
    except (AttributeError, OSError):
        pass


def stylesheet() -> str:
    return _STYLE.replace("@CHEVRON@", (_ASSETS / "chevron-down.svg").as_posix()
                          ).replace("@CHECK@", (_ASSETS / "check.svg").as_posix())


_STYLE = """
QWidget { background: #16191d; color: #e9edf3; font-size: 13px; }
QLabel, QCheckBox, QRadioButton { background: transparent; }
QLabel[forgeRole="heading"] { font-size: 22px; font-weight: 650; color: #f4f6fa; }
QLabel[forgeRole="section"] { font-size: 14px; font-weight: 650; color: #e9edf3; }
QLabel[forgeRole="muted"] { color: #aeb8c5; }
QLabel[forgeTone="ready"] { color: #76ddba; font-weight: 600; }
QLabel[forgeTone="missing"] { color: #ff8b89; font-weight: 600; }
QLabel[forgeTone="review"] { color: #efc87d; font-weight: 600; }
QLabel[forgeTone="handoff"] { color: #a9c8ff; }
QLabel[forgeTone="quiet"] { color: #aeb8c5; }
QWidget[forgeSurface="bar"] {
    background: #1d2228;
    border-top: 1px solid #343d48;
}
QWidget#productOutputRow { background: transparent; }
QWidget[forgeSurface="stripe"] { background: #1c2127; border-radius: 4px; }
QWidget[forgeSurface="stripe"] QCheckBox, QWidget[forgeSurface="stripe"] QLabel {
    background: transparent;
}
QLineEdit, QTextEdit, QPlainTextEdit, QComboBox {
    background: #20252c; border: 1px solid #394451; border-radius: 5px;
    padding: 6px 9px; selection-background-color: #326d60; selection-color: #ffffff;
    placeholder-text-color: #a2adbb;
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus,
QPushButton:focus, QToolButton:focus, QTableView:focus, QListWidget:focus, QTreeWidget#productInventory:focus {
    border-color: #8bb9ff;
}
QComboBox { padding-right: 28px; }
QComboBox::drop-down { subcontrol-origin: padding; width: 26px; border: none; }
QComboBox::down-arrow { image: url("@CHEVRON@"); width: 14px; height: 14px; }
QComboBox QAbstractItemView, QMenu {
    color: #e9edf3; background: #222830; border: 1px solid #465365;
    selection-background-color: #32465c; selection-color: #ffffff;
}
QLineEdit[tableEditor="true"], QComboBox[tableEditor="true"] {
    padding: 0 4px; min-height: 20px; border-radius: 3px;
}
QPushButton, QToolButton {
    color: #e9edf3; background: #232a33; border: 1px solid #3d4958;
    border-radius: 5px; padding: 6px 12px; min-height: 18px;
}
QToolButton { padding: 4px 8px; }
QPushButton:hover, QToolButton:hover { background: #303b48; border-color: #64758a; }
QPushButton:pressed, QToolButton:pressed, QToolButton:checked { background: #384757; }
QPushButton:disabled, QToolButton:disabled, QLineEdit:disabled, QComboBox:disabled {
    color: #a0a9b5; background: #1c2127; border-color: #343e49;
}
QPushButton[forgeAction="primary"], QPushButton#primaryBuildPackageButton,
QPushButton#primaryProductExportButton, QPushButton#primaryPoseConvertButton {
    color: #10251e; background: #79dcc0; border-color: #79dcc0; font-weight: 650;
}
QPushButton[forgeAction="primary"]:hover, QPushButton#primaryBuildPackageButton:hover,
QPushButton#primaryProductExportButton:hover, QPushButton#primaryPoseConvertButton:hover {
    background: #a0ead6; border-color: #a0ead6;
}
QPushButton[forgeAction="primary"]:focus, QPushButton#primaryBuildPackageButton:focus,
QPushButton#primaryProductExportButton:focus, QPushButton#primaryPoseConvertButton:focus {
    border-color: #ffffff;
}
QPushButton[forgeAction="primary"]:disabled, QPushButton#primaryBuildPackageButton:disabled,
QPushButton#primaryProductExportButton:disabled, QPushButton#primaryPoseConvertButton:disabled {
    color: #a8bbb5; background: #293d37; border-color: #3a554b;
}
QHeaderView::section {
    background: #242b34; color: #dce5ef; border: 0;
    border-right: 1px solid #354050; border-bottom: 1px solid #354050; padding: 7px;
}
QTableView, QListWidget, QTreeWidget#productInventory {
    background: #1d2229; alternate-background-color: #232a33; border: 1px solid #394451;
    border-radius: 5px; gridline-color: #343d48;
    selection-background-color: #32465c; selection-color: #f4f7fb;
}
QListWidget::item { padding: 4px 7px; }
QCheckBox { spacing: 8px; padding: 3px 2px; border: 1px solid transparent; }
QCheckBox::indicator {
    width: 14px; height: 14px; border: 1px solid #7d8b9b;
    border-radius: 3px; background: #222830;
}
QCheckBox::indicator:checked { background: #79dcc0; border-color: #79dcc0; image: url("@CHECK@"); }
QCheckBox::indicator:disabled { background: #1d2228; border-color: #586574; }
QCheckBox::indicator:checked:disabled { background: #416258; }
QCheckBox:focus { outline: none; border: 1px solid #8bb9ff; border-radius: 4px; }
QCheckBox:disabled { color: #abb5c2; }
QLabel#productSourceDrop, QLabel[imageDropZone="true"] {
    background: #1d272b; border: 1px dashed #56817b; border-radius: 6px;
    padding: 10px 12px; color: #d5efea;
}
QLabel#productSourceDrop { font-weight: 600; }
QTabWidget::pane { border: 0; border-top: 1px solid #343d48; }
QTabBar::tab {
    color: #bfcbda; background: #1c2127; border: 1px solid transparent;
    border-bottom: 2px solid transparent; padding: 9px 13px; margin-right: 2px;
}
QTabBar::tab:hover { color: #ffffff; background: #262e39; }
QTabBar::tab:selected { color: #f4f7fb; background: #222b33; border-bottom-color: #79dcc0; }
QTabBar::tab:disabled { color: #919cab; background: #1c2127; }
QTabBar::tab:focus { border-top-color: #8bb9ff; }
QScrollBar:vertical { width: 10px; background: #191d23; }
QScrollBar:horizontal { height: 10px; background: #191d23; }
QScrollBar::handle { background: #576575; border: 2px solid #191d23; border-radius: 4px; min-width: 22px; min-height: 22px; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
QProgressBar { background: #2a333d; border: 0; border-radius: 3px; }
QProgressBar::chunk { background: #79dcc0; border-radius: 3px; }
QToolTip { color: #f2f5fa; background: #293440; border: 1px solid #526177; padding: 5px; }
QStatusBar { color: #aeb8c5; background: #1a1e24; }
QStatusBar::item { border: 0; }
"""
