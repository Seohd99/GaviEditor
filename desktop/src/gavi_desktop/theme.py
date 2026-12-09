"""UI themes, vector toolbar icons and Windows chrome styling.

All four themes share the same layout proportions (Swiss minimal with the
rounded icon-and-label toolbar) and swap only colors, palettes and icon tints.
Changing a theme never reopens files, re-indexes or alters document data.
"""

import sys
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QAbstractScrollArea, QProxyStyle, QStyle

from .i18n import N_

THEME_ORDER = ("teal", "warm", "cobalt", "dark")

THEME_LABELS = {
    "teal": N_("스위스 틸"),
    "warm": N_("웜 알라바스터"),
    "cobalt": N_("스위스 코발트"),
    "dark": N_("그라파이트 다크"),
}


@dataclass(frozen=True)
class Theme:
    key: str
    label: str
    is_dark: bool
    window_bg: str
    menu_bg: str
    menu_border: str
    menu_text: str
    toolbar_bg: str
    toolbar_border: str
    toolbar_text: str
    tabbar_bg: str
    tabbar_border: str
    tab_text: str
    tab_hover: str
    tab_active_bg: str
    tab_active_text: str
    canvas_bg: str
    gutter_bg: str
    gutter_border: str
    gutter_text: str
    gutter_active: str
    editor_text: str
    active_line: str
    caret: str
    sel_bg: str
    sel_text: str
    match_bg: str
    match_border: str
    accent: str
    accent_soft: str
    accent_border: str
    accent_text: str
    seg_bg: str
    seg_border: str
    seg_active_bg: str
    seg_active_text: str
    seg_active_border: str
    hover_bg: str
    hover_border: str
    divider: str
    splitter: str
    text: str
    muted: str
    disabled_text: str
    input_bg: str
    input_border: str
    button_bg: str
    button_border: str
    csv_head_bg: str
    csv_head_text: str
    csv_head_border: str
    csv_head_separator: str
    csv_grid: str
    scroll_track: str
    scroll_thumb: str
    scroll_thumb_hover: str
    status_bg: str
    status_border: str
    status_text: str
    status_chip_bg: str
    hud_bg: str
    hud_border: str
    hud_text: str

    def __post_init__(self):
        colors = {
            "canvas_color": QColor(self.canvas_bg),
            "gutter_color": QColor(self.gutter_bg),
            "gutter_border_color": QColor(self.gutter_border),
            "gutter_text_color": QColor(self.gutter_text),
            "gutter_active_color": QColor(self.gutter_active),
            "editor_text_color": QColor(self.editor_text),
            "active_line_color": QColor(self.active_line),
            "caret_color": QColor(self.caret),
            "sel_bg_color": QColor(self.sel_bg),
            "match_bg_color": QColor(self.match_bg),
            "match_border_color": QColor(self.match_border),
            "accent_color": QColor(self.accent),
            "seg_bg_color": QColor(self.seg_bg),
            "seg_border_color": QColor(self.seg_border),
            "divider_color": QColor(self.divider),
            "tabbar_bg_color": QColor(self.tabbar_bg),
            "tabbar_border_color": QColor(self.tabbar_border),
        }
        for name, value in colors.items():
            object.__setattr__(self, name, value)


THEMES = {
    "teal": Theme(
        key="teal",
        label=THEME_LABELS["teal"],
        is_dark=False,
        window_bg="#fafafa",
        menu_bg="#f5f6f8",
        menu_border="#e5e7ec",
        menu_text="#272c35",
        toolbar_bg="#ffffff",
        toolbar_border="#e3e6eb",
        toolbar_text="#272c35",
        tabbar_bg="#f3f4f6",
        tabbar_border="#dfe2e7",
        tab_text="#626875",
        tab_hover="#f9fafb",
        tab_active_bg="#ffffff",
        tab_active_text="#111318",
        canvas_bg="#ffffff",
        gutter_bg="#fcfcfd",
        gutter_border="#e7e9ee",
        gutter_text="#99a0ac",
        gutter_active="#0f766e",
        editor_text="#13161c",
        active_line="#f3fbf9",
        caret="#0f766e",
        sel_bg="#cceee8",
        sel_text="#111318",
        match_bg="#fef08a",
        match_border="#d97706",
        accent="#0f766e",
        accent_soft="#ecfaf7",
        accent_border="#9ad8cf",
        accent_text="#ffffff",
        seg_bg="#eff1f4",
        seg_border="#dfe3e8",
        seg_active_bg="#0f766e",
        seg_active_text="#ffffff",
        seg_active_border="#0d635d",
        hover_bg="#eef0f4",
        hover_border="#dce0e7",
        divider="#e2e5ea",
        splitter="#d4d8df",
        text="#111318",
        muted="#626875",
        disabled_text="#9aa0ac",
        input_bg="#ffffff",
        input_border="#d1d5db",
        button_bg="#f5f6f8",
        button_border="#d1d5db",
        csv_head_bg="#fafafa",
        csv_head_text="#1e232c",
        csv_head_border="#cfd4dc",
        csv_head_separator="#87909e",
        csv_grid="#eff1f4",
        scroll_track="#ffffff",
        scroll_thumb="#c9ced6",
        scroll_thumb_hover="#a8b0bc",
        status_bg="#fafafa",
        status_border="#dfe2e7",
        status_text="#454b57",
        status_chip_bg="#eff1f4",
        hud_bg="rgba(17, 19, 24, 234)",
        hud_border="rgba(255, 255, 255, 32)",
        hud_text="#e5e7eb",
    ),
    "warm": Theme(
        key="warm",
        label=THEME_LABELS["warm"],
        is_dark=False,
        window_bg="#f8f6f2",
        menu_bg="#f4f0e9",
        menu_border="#e4ddd2",
        menu_text="#342c23",
        toolbar_bg="#faf8f4",
        toolbar_border="#e4ddd1",
        toolbar_text="#352b21",
        tabbar_bg="#f1ede5",
        tabbar_border="#dfd8cb",
        tab_text="#6f6457",
        tab_hover="#f8f5ef",
        tab_active_bg="#fdfcfa",
        tab_active_text="#221c16",
        canvas_bg="#fdfcfa",
        gutter_bg="#faf8f4",
        gutter_border="#e8e2d7",
        gutter_text="#a19586",
        gutter_active="#bd5b15",
        editor_text="#231e18",
        active_line="#f7f2e9",
        caret="#bd5b15",
        sel_bg="#f3dbbe",
        sel_text="#221c16",
        match_bg="#fce7a2",
        match_border="#dfa834",
        accent="#bd5b15",
        accent_soft="#faf0e4",
        accent_border="#e5c3a1",
        accent_text="#ffffff",
        seg_bg="#ede7dc",
        seg_border="#dfd6c8",
        seg_active_bg="#bd5b15",
        seg_active_text="#ffffff",
        seg_active_border="#a34d11",
        hover_bg="#eee8dd",
        hover_border="#ddd4c5",
        divider="#e0d8cb",
        splitter="#d9d1c4",
        text="#221d18",
        muted="#70665a",
        disabled_text="#a69b8d",
        input_bg="#ffffff",
        input_border="#d5cbbd",
        button_bg="#f5f1ea",
        button_border="#d5cbbd",
        csv_head_bg="#f9f7f3",
        csv_head_text="#3b3126",
        csv_head_border="#d5ccbe",
        csv_head_separator="#968671",
        csv_grid="#efeae0",
        scroll_track="#fdfcfa",
        scroll_thumb="#cfc6b8",
        scroll_thumb_hover="#b5aa99",
        status_bg="#f7f4ee",
        status_border="#dfd8cb",
        status_text="#4c4236",
        status_chip_bg="#ede7dc",
        hud_bg="rgba(38, 30, 22, 235)",
        hud_border="rgba(255, 232, 200, 42)",
        hud_text="#f5eee4",
    ),
    "cobalt": Theme(
        key="cobalt",
        label=THEME_LABELS["cobalt"],
        is_dark=False,
        window_bg="#f8f9fc",
        menu_bg="#f3f5f9",
        menu_border="#e2e6ef",
        menu_text="#263042",
        toolbar_bg="#fafbfd",
        toolbar_border="#dfe4ee",
        toolbar_text="#222c3e",
        tabbar_bg="#f1f4f9",
        tabbar_border="#dce2ec",
        tab_text="#5d677a",
        tab_hover="#f7f9fc",
        tab_active_bg="#ffffff",
        tab_active_text="#121722",
        canvas_bg="#ffffff",
        gutter_bg="#fafbfd",
        gutter_border="#e6eaf2",
        gutter_text="#94a0b4",
        gutter_active="#1d4ed8",
        editor_text="#141a26",
        active_line="#f3f7ff",
        caret="#1d4ed8",
        sel_bg="#cfe2ff",
        sel_text="#121722",
        match_bg="#fef08a",
        match_border="#eab308",
        accent="#1d4ed8",
        accent_soft="#eef4ff",
        accent_border="#bfd4fd",
        accent_text="#ffffff",
        seg_bg="#eaedf5",
        seg_border="#dce1ec",
        seg_active_bg="#1d4ed8",
        seg_active_text="#ffffff",
        seg_active_border="#1a44be",
        hover_bg="#eaeff8",
        hover_border="#d5deee",
        divider="#dde3ee",
        splitter="#d2d9e6",
        text="#121722",
        muted="#5d677a",
        disabled_text="#94a0b4",
        input_bg="#ffffff",
        input_border="#cbd4e2",
        button_bg="#f3f6fb",
        button_border="#cbd4e2",
        csv_head_bg="#f8fafd",
        csv_head_text="#1e293b",
        csv_head_border="#ccd5e3",
        csv_head_separator="#818fa7",
        csv_grid="#edf1f7",
        scroll_track="#ffffff",
        scroll_thumb="#c4cddb",
        scroll_thumb_hover="#9eaac0",
        status_bg="#f7f9fc",
        status_border="#dce2ec",
        status_text="#3f4b5e",
        status_chip_bg="#eaedf5",
        hud_bg="rgba(18, 23, 34, 235)",
        hud_border="rgba(255, 255, 255, 32)",
        hud_text="#e2e8f0",
    ),
    "dark": Theme(
        key="dark",
        label=THEME_LABELS["dark"],
        is_dark=True,
        window_bg="#14171c",
        menu_bg="#14171c",
        menu_border="#222731",
        menu_text="#bbc3d0",
        toolbar_bg="#181b22",
        toolbar_border="#262b36",
        toolbar_text="#d3d9e3",
        tabbar_bg="#14171c",
        tabbar_border="#252a35",
        tab_text="#858e9e",
        tab_hover="#1b1f27",
        tab_active_bg="#1a1e25",
        tab_active_text="#f3f5f8",
        canvas_bg="#1a1e25",
        gutter_bg="#171b21",
        gutter_border="#262b36",
        gutter_text="#5a6273",
        gutter_active="#2dd4bf",
        editor_text="#e1e6ee",
        active_line="#202630",
        caret="#2dd4bf",
        sel_bg="#204447",
        sel_text="#f3f5f8",
        match_bg="#4b4320",
        match_border="#facc15",
        accent="#2dd4bf",
        accent_soft="#1e4646",
        accent_border="#2fb6a8",
        accent_text="#0b1615",
        seg_bg="#111419",
        seg_border="#2f3747",
        seg_active_bg="#2dd4bf",
        seg_active_text="#0b1615",
        seg_active_border="#5eead4",
        hover_bg="#232833",
        hover_border="#313847",
        divider="#282e39",
        splitter="#2b313e",
        text="#e6e9ef",
        muted="#8b93a2",
        disabled_text="#5a6273",
        input_bg="#13161b",
        input_border="#333b4a",
        button_bg="#242934",
        button_border="#333b4a",
        csv_head_bg="#16191f",
        csv_head_text="#aeb7c6",
        csv_head_border="#2f3644",
        csv_head_separator="#666f81",
        csv_grid="#242933",
        scroll_track="#1a1e25",
        scroll_thumb="#39404f",
        scroll_thumb_hover="#525b6e",
        status_bg="#13161b",
        status_border="#252a35",
        status_text="#9ca5b5",
        status_chip_bg="#1d222b",
        hud_bg="rgba(13, 15, 20, 236)",
        hud_border="#2d3442",
        hud_text="#d4dce7",
    ),
}


def system_is_dark():
    """Return True when the platform reports a dark color scheme."""
    app = QGuiApplication.instance()
    if app is not None:
        hints = app.styleHints()
        if hints is not None and hasattr(hints, "colorScheme"):
            return hints.colorScheme() == Qt.ColorScheme.Dark
    return False


def default_theme():
    """Default to Graphite Dark when the OS is in dark mode, else Swiss Teal."""
    return "dark" if system_is_dark() else "teal"


def get_theme(name):
    return THEMES.get(name) or THEMES[default_theme()]


def build_palette(theme):
    """Build a cohesive QPalette while keeping Base != AlternateBase."""
    palette = QPalette()
    window = QColor(theme.window_bg)
    text = QColor(theme.text)
    base = QColor(theme.canvas_bg)
    alt = QColor(theme.gutter_bg)
    button = QColor(theme.button_bg)
    muted = QColor(theme.muted)
    disabled = QColor(theme.disabled_text)
    highlight = QColor(theme.accent)
    highlighted_text = QColor(theme.accent_text)
    mid = QColor(theme.gutter_text)
    midlight = QColor(theme.divider)
    dark = QColor(theme.splitter)

    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        palette.setColor(group, QPalette.ColorRole.Window, window)
        palette.setColor(group, QPalette.ColorRole.WindowText, text)
        palette.setColor(group, QPalette.ColorRole.Base, base)
        palette.setColor(group, QPalette.ColorRole.AlternateBase, alt)
        palette.setColor(group, QPalette.ColorRole.Text, QColor(theme.editor_text))
        palette.setColor(group, QPalette.ColorRole.Button, button)
        palette.setColor(group, QPalette.ColorRole.ButtonText, text)
        palette.setColor(group, QPalette.ColorRole.ToolTipBase, QColor(theme.canvas_bg))
        palette.setColor(group, QPalette.ColorRole.ToolTipText, text)
        palette.setColor(group, QPalette.ColorRole.PlaceholderText, muted)
        palette.setColor(group, QPalette.ColorRole.Highlight, highlight)
        palette.setColor(group, QPalette.ColorRole.HighlightedText, highlighted_text)
        palette.setColor(group, QPalette.ColorRole.Mid, mid)
        palette.setColor(group, QPalette.ColorRole.Midlight, midlight)
        palette.setColor(group, QPalette.ColorRole.Dark, dark)
        palette.setColor(group, QPalette.ColorRole.Link, highlight)

    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, base)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.AlternateBase, alt)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, button)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Mid, disabled)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Midlight, midlight)
    return palette


def build_stylesheet(theme):
    """Build QSS matching D-1/D-2 proportions and the B-style rounded toolbar.

    Avoids setting background/color on Viewer, EditCanvas or QAbstractScrollArea
    so viewport painting keeps honoring QPalette overrides.
    """
    t = theme
    return f"""
QMainWindow, QDialog, QMessageBox, QInputDialog, QProgressDialog {{
    background-color: {t.window_bg};
    color: {t.text};
}}

QMenuBar {{
    background-color: {t.menu_bg};
    color: {t.menu_text};
    border-bottom: 1px solid {t.menu_border};
    padding: 1px 6px;
    spacing: 2px;
}}
QMenuBar::item {{
    background: transparent;
    padding: 2px 8px;
    border-radius: 4px;
}}
QMenuBar::item:selected, QMenuBar::item:pressed {{
    background-color: {t.hover_bg};
    color: {t.text};
}}

QMenu {{
    background-color: {t.canvas_bg};
    color: {t.text};
    border: 1px solid {t.divider};
    border-radius: 6px;
    padding: 4px;
}}
QMenu::item {{
    padding: 5px 24px 5px 12px;
    border-radius: 4px;
}}
QMenu::item:selected {{
    background-color: {t.accent_soft};
    color: {t.text};
}}
QMenu::item:disabled {{
    color: {t.disabled_text};
}}
QMenu::separator {{
    height: 1px;
    background-color: {t.divider};
    margin: 4px 8px;
}}

QToolBar#mainToolbar {{
    background-color: {t.toolbar_bg};
    border: none;
    border-bottom: 1px solid {t.toolbar_border};
    /* Margins and spacing are pinned in app._StyledToolBar, not QSS. */
}}
QWidget#modeSegment {{
    background: transparent;
}}
QToolBar#mainToolbar QToolButton {{
    background: transparent;
    color: {t.toolbar_text};
    border: 1px solid transparent;
    border-radius: 11px;
    padding: 2px 9px;
    min-height: 16px;
    font-weight: 500;
}}
QToolBar#mainToolbar QToolButton:hover {{
    background-color: {t.hover_bg};
    border-color: {t.hover_border};
}}
QToolBar#mainToolbar QToolButton:pressed {{
    background-color: {t.seg_bg};
}}
QToolBar#mainToolbar QToolButton:checked {{
    background-color: {t.accent_soft};
    border-color: {t.accent};
    color: {t.accent};
    font-weight: 600;
}}
QToolBar#mainToolbar QToolButton:disabled {{
    color: {t.disabled_text};
}}
QToolBar#mainToolbar QToolButton[iconOnly="true"] {{
    padding: 2px 6px;
}}
QToolBar#mainToolbar QToolButton[groupStart="true"] {{
    margin-left: 16px;
}}
QToolBar#mainToolbar QToolButton[segPos="left"] {{
    border-radius: 7px;
    padding: 2px 10px;
    margin: 0px;
    color: {t.toolbar_text};
    font-weight: 600;
}}
QToolBar#mainToolbar QToolButton[segPos="middle"] {{
    border-radius: 7px;
    padding: 2px 10px;
    margin: 0px;
    color: {t.toolbar_text};
    font-weight: 600;
}}
QToolBar#mainToolbar QToolButton[segPos="right"] {{
    border-radius: 7px;
    padding: 2px 10px;
    margin: 0px;
    color: {t.toolbar_text};
    font-weight: 600;
}}
QToolBar#mainToolbar QToolButton[segPos="left"]:hover,
QToolBar#mainToolbar QToolButton[segPos="middle"]:hover,
QToolBar#mainToolbar QToolButton[segPos="right"]:hover {{
    background-color: {t.hover_bg};
    border-color: transparent;
    color: {t.text};
}}
QToolBar#mainToolbar QToolButton[segActive="true"],
QToolBar#mainToolbar QToolButton[segActive="true"]:checked,
QToolBar#mainToolbar QToolButton[segActive="true"]:hover,
QToolBar#mainToolbar QToolButton[segActive="true"]:checked:hover {{
    background-color: {t.seg_active_bg};
    border: 1px solid {t.seg_active_border};
    color: {t.seg_active_text};
    font-weight: 600;
}}

QSplitter::handle {{
    background-color: {t.splitter};
}}
QSplitter::handle:horizontal {{
    width: 1px;
}}

QFrame#paneMarker[activePane="true"] {{
    background-color: {t.accent};
    border: none;
}}
QFrame#paneMarker[activePane="false"] {{
    background-color: {t.divider};
    border: none;
}}
QLabel#emptyPaneHint {{
    background-color: {t.canvas_bg};
    color: {t.muted};
    font-size: 13px;
}}

QTabWidget#editorTabs::pane {{
    border: none;
    border-top: 1px solid {t.tabbar_border};
    background-color: {t.canvas_bg};
}}
QTabWidget#editorTabs::tab-bar {{
    alignment: left;
}}
QTabWidget#editorTabs QTabBar {{
    background-color: {t.tabbar_bg};
    qproperty-drawBase: 0;
}}
QTabWidget#editorTabs QTabBar::tab {{
    background-color: transparent;
    color: {t.tab_text};
    border: none;
    border-right: 1px solid {t.tabbar_border};
    border-bottom: 2px solid transparent;
    padding: 3px 12px;
    min-height: 16px;
    margin: 0px;
}}
QTabWidget#editorTabs QTabBar::tab:hover {{
    background-color: {t.tab_hover};
    color: {t.text};
}}
QTabWidget#editorTabs QTabBar::tab:selected {{
    background-color: {t.tab_active_bg};
    color: {t.tab_active_text};
    border-bottom: 2px solid {t.accent};
    font-weight: 600;
}}

QTableView#csvTable {{
    background-color: {t.canvas_bg};
    color: {t.editor_text};
    border: none;
    gridline-color: {t.csv_grid};
    /* accent_soft (contrast ~1.1:1) hid drag selections; match text selection. */
    selection-background-color: {t.sel_bg};
    selection-color: {t.sel_text};
    outline: 0;
}}
QTableView#csvTable::item {{
    padding: 2px 6px;
    border-right: none;
}}
QTableView#csvTable::item:focus {{
    border: 1px solid {t.accent};
}}
QTableView#csvTable QHeaderView::section:horizontal {{
    background-color: {t.csv_head_bg};
    color: {t.csv_head_text};
    font-weight: 600;
    border: none;
    border-right: 2px solid {t.csv_head_separator};
    border-bottom: 2px solid {t.csv_head_border};
    padding: 5px 8px;
}}
QTableView#csvTable QHeaderView::section:vertical {{
    background-color: {t.gutter_bg};
    color: {t.gutter_text};
    border: none;
    border-right: 1px solid {t.gutter_border};
    border-bottom: 1px solid {t.csv_grid};
    padding: 0px 8px;
}}
QTableView#csvTable QTableCornerButton::section {{
    background-color: {t.csv_head_bg};
    border: none;
    border-right: 1px solid {t.gutter_border};
    border-bottom: 2px solid {t.csv_head_border};
}}

QTextBrowser#markdownPreview {{
    background-color: {t.canvas_bg};
    color: {t.editor_text};
    border: none;
    selection-background-color: {t.sel_bg};
    selection-color: {t.sel_text};
}}

QTabWidget#editorTabs Viewer,
QTabWidget#editorTabs EditCanvas {{
    border: 1px solid {t.canvas_bg};
}}

QStatusBar {{
    background-color: {t.status_bg};
    color: {t.status_text};
    border-top: 1px solid {t.status_border};
    min-height: 20px;
    padding: 0px 6px;
}}
QStatusBar::item {{
    border: none;
}}
QLabel#statusChip {{
    background-color: {t.status_chip_bg};
    color: {t.status_text};
    border-radius: 4px;
    padding: 1px 7px;
    margin: 2px 3px;
}}
QLabel#statusWarningChip {{
    background-color: {t.accent_soft};
    color: {t.accent};
    border: 1px solid {t.accent_border};
    border-radius: 4px;
    padding: 1px 7px;
    margin: 2px 3px;
}}

QLineEdit, QPlainTextEdit, QSpinBox, QComboBox {{
    background-color: {t.input_bg};
    color: {t.text};
    border: 1px solid {t.input_border};
    border-radius: 5px;
    padding: 4px 8px;
    selection-background-color: {t.sel_bg};
    selection-color: {t.sel_text};
}}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QComboBox:focus {{
    border-color: {t.accent};
}}
QComboBox QAbstractItemView {{
    background-color: {t.canvas_bg};
    color: {t.text};
    border: 1px solid {t.divider};
    selection-background-color: {t.accent_soft};
    selection-color: {t.text};
}}

QPushButton {{
    background-color: {t.button_bg};
    color: {t.text};
    border: 1px solid {t.button_border};
    border-radius: 5px;
    padding: 5px 12px;
    font-weight: 500;
}}
QPushButton:hover {{
    background-color: {t.hover_bg};
    border-color: {t.hover_border};
}}
QPushButton:pressed {{
    background-color: {t.seg_bg};
}}
QPushButton:default {{
    background-color: {t.accent};
    color: {t.accent_text};
    border-color: {t.accent};
    font-weight: 600;
}}
QPushButton:disabled {{
    color: {t.disabled_text};
}}

QCheckBox {{
    color: {t.text};
    spacing: 6px;
}}
QProgressBar {{
    background-color: {t.seg_bg};
    border: 1px solid {t.divider};
    border-radius: 5px;
    text-align: center;
    color: {t.text};
}}
QProgressBar::chunk {{
    background-color: {t.accent};
    border-radius: 4px;
}}

QToolTip {{
    background-color: {t.canvas_bg};
    color: {t.text};
    border: 1px solid {t.divider};
    border-radius: 5px;
    padding: 4px 7px;
}}

QScrollBar:vertical {{
    background-color: {t.scroll_track};
    width: 12px;
    margin: 0px;
    border-left: 1px solid {t.csv_grid};
}}
QScrollBar::handle:vertical {{
    background-color: {t.scroll_thumb};
    border-radius: 4px;
    min-height: 28px;
    margin: 2px;
}}
QScrollBar::handle:vertical:hover {{
    background-color: {t.scroll_thumb_hover};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
}}

QScrollBar:horizontal {{
    background-color: {t.scroll_track};
    height: 12px;
    margin: 0px;
    border-top: 1px solid {t.csv_grid};
}}
QScrollBar::handle:horizontal {{
    background-color: {t.scroll_thumb};
    border-radius: 4px;
    min-width: 28px;
    margin: 2px;
}}
QScrollBar::handle:horizontal:hover {{
    background-color: {t.scroll_thumb_hover};
}}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
    width: 0px;
}}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
}}
"""


def _draw_icon(painter, name):
    """Draw a minimalist 24x24-coordinate stroke icon matching the design mockup."""
    if name == "new":
        path = QPainterPath()
        path.moveTo(14, 2.5)
        path.lineTo(6.5, 2.5)
        path.quadTo(4.5, 2.5, 4.5, 4.5)
        path.lineTo(4.5, 19.5)
        path.quadTo(4.5, 21.5, 6.5, 21.5)
        path.lineTo(17.5, 21.5)
        path.quadTo(19.5, 21.5, 19.5, 19.5)
        path.lineTo(19.5, 8)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawLine(QPointF(14, 2.5), QPointF(14, 8))
        painter.drawLine(QPointF(14, 8), QPointF(19.5, 8))
        painter.drawLine(QPointF(12, 11.8), QPointF(12, 17.8))
        painter.drawLine(QPointF(9, 14.8), QPointF(15, 14.8))
    elif name == "open":
        path = QPainterPath()
        path.moveTo(3, 7)
        path.quadTo(3, 5, 5, 5)
        path.lineTo(9.2, 5)
        path.lineTo(11.4, 7.2)
        path.lineTo(19, 7.2)
        path.quadTo(21, 7.2, 21, 9.2)
        path.lineTo(21, 18)
        path.quadTo(21, 20, 19, 20)
        path.lineTo(5, 20)
        path.quadTo(3, 20, 3, 18)
        path.closeSubpath()
        painter.drawPath(path)
    elif name == "save":
        path = QPainterPath()
        path.moveTo(5, 3)
        path.lineTo(16, 3)
        path.lineTo(21, 8)
        path.lineTo(21, 19)
        path.quadTo(21, 21, 19, 21)
        path.lineTo(5, 21)
        path.quadTo(3, 21, 3, 19)
        path.lineTo(3, 5)
        path.quadTo(3, 3, 5, 3)
        path.closeSubpath()
        painter.drawPath(path)
        painter.drawRect(QRectF(7, 13, 10, 8))
        painter.drawRect(QRectF(7, 3, 8, 5))
    elif name == "undo":
        path = QPainterPath()
        path.moveTo(9, 14)
        path.lineTo(4, 9)
        path.lineTo(9, 4)
        painter.drawPath(path)
        arc = QPainterPath()
        arc.moveTo(4.5, 9)
        arc.lineTo(14.5, 9)
        arc.cubicTo(20.5, 9, 20.5, 19.5, 14.5, 19.5)
        arc.lineTo(11, 19.5)
        painter.drawPath(arc)
    elif name == "redo":
        path = QPainterPath()
        path.moveTo(15, 14)
        path.lineTo(20, 9)
        path.lineTo(15, 4)
        painter.drawPath(path)
        arc = QPainterPath()
        arc.moveTo(19.5, 9)
        arc.lineTo(9.5, 9)
        arc.cubicTo(3.5, 9, 3.5, 19.5, 9.5, 19.5)
        arc.lineTo(13, 19.5)
        painter.drawPath(arc)
    elif name == "text":
        painter.drawLine(QPointF(4, 6.5), QPointF(20, 6.5))
        painter.drawLine(QPointF(4, 12), QPointF(20, 12))
        painter.drawLine(QPointF(4, 17.5), QPointF(14, 17.5))
    elif name == "table":
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
        painter.drawLine(QPointF(3, 9.8), QPointF(21, 9.8))
        painter.drawLine(QPointF(9, 4), QPointF(9, 20))
        painter.drawLine(QPointF(15, 4), QPointF(15, 20))
    elif name == "markdown":
        painter.drawRoundedRect(QRectF(2, 5, 20, 14), 2, 2)
        mark = QPainterPath()
        mark.moveTo(5.5, 15.5)
        mark.lineTo(5.5, 8.5)
        mark.lineTo(8.5, 12)
        mark.lineTo(11.5, 8.5)
        mark.lineTo(11.5, 15.5)
        painter.drawPath(mark)
        painter.drawLine(QPointF(17, 8.5), QPointF(17, 15.5))
        arrow = QPainterPath()
        arrow.moveTo(14.5, 13)
        arrow.lineTo(17, 15.5)
        arrow.lineTo(19.5, 13)
        painter.drawPath(arrow)
    elif name == "split":
        painter.drawRoundedRect(QRectF(3, 4, 18, 16), 2, 2)
        painter.drawLine(QPointF(12, 4), QPointF(12, 20))
    elif name == "search":
        painter.drawEllipse(QRectF(3, 3, 13, 13))
        painter.drawLine(QPointF(14, 14), QPointF(21, 21))


def _render_icon_pixmap(name, color_hex, size=16, ratio=1.0):
    pixels = max(1, round(size * ratio))
    pixmap = QPixmap(pixels, pixels)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scale = size / 24.0
    painter.scale(scale, scale)
    pen = QPen(QColor(color_hex), 1.85)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    _draw_icon(painter, name)
    painter.end()
    return pixmap


_ICON_CACHE = {}


def toolbar_icon(name, color_hex, active_hex=None, disabled_hex=None):
    """Return a crisp DPR-aware QIcon drawn with QPainter."""
    key = (name, color_hex, active_hex, disabled_hex)
    cached = _ICON_CACHE.get(key)
    if cached is not None:
        return cached
    icon = QIcon()
    for ratio in (1.0, 2.0):
        icon.addPixmap(_render_icon_pixmap(name, color_hex, 16, ratio), QIcon.Mode.Normal, QIcon.State.Off)
        if active_hex:
            icon.addPixmap(_render_icon_pixmap(name, active_hex, 16, ratio), QIcon.Mode.Normal, QIcon.State.On)
            icon.addPixmap(_render_icon_pixmap(name, active_hex, 16, ratio), QIcon.Mode.Active, QIcon.State.On)
        if disabled_hex:
            icon.addPixmap(_render_icon_pixmap(name, disabled_hex, 16, ratio), QIcon.Mode.Disabled, QIcon.State.Off)
    _ICON_CACHE[key] = icon
    return icon


# DWM window attributes. Caption, text and border colors need Windows 11
# (build 22000+); older systems reject them and keep the default title bar.
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36


def _colorref(color):
    """Convert a theme color to a Win32 COLORREF (0x00BBGGRR)."""
    c = QColor(color)
    return (c.blue() << 16) | (c.green() << 8) | c.red()


def window_chrome_colors(theme):
    """Title bar caption, text and border COLORREFs matching the menu bar."""
    return (
        (DWMWA_CAPTION_COLOR, _colorref(theme.menu_bg)),
        (DWMWA_TEXT_COLOR, _colorref(theme.menu_text)),
        (DWMWA_BORDER_COLOR, _colorref(theme.menu_border)),
    )


def apply_window_chrome(window, theme):
    """Sync the native Windows title bar with the theme's menu bar colors."""
    if sys.platform != "win32":
        return
    app = QGuiApplication.instance()
    if app is None or app.platformName() == "offscreen":
        return
    if not window.isWindow() or not window.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
        return
    try:
        import ctypes

        hwnd = int(window.winId())
        dwm = ctypes.windll.dwmapi

        def set_attr(attr, value):
            data = ctypes.c_uint32(value)
            return dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(data), ctypes.sizeof(data)) == 0

        dark = 1 if theme.is_dark else 0
        for attr in (DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_USE_IMMERSIVE_DARK_MODE_OLD):
            if set_attr(attr, dark):
                break
        for attr, value in window_chrome_colors(theme):
            set_attr(attr, value)
    except (AttributeError, OSError, ValueError):
        pass


_applied_theme_key = None


class TabCloseProxyStyle(QProxyStyle):
    """Draw a minimal theme-matched tab close button on QTabBar."""

    def __init__(self, theme, base_style=None):
        super().__init__(base_style)
        self._theme = theme

    def set_theme(self, theme):
        self._theme = theme

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PrimitiveElement.PE_IndicatorTabClose:
            rect = option.rect
            hovered = bool(option.state & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_Sunken))
            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            if hovered:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(self._theme.hover_bg))
                painter.drawRoundedRect(QRectF(rect).adjusted(1, 1, -1, -1), 4.0, 4.0)
            cx = rect.center().x() + 0.5
            cy = rect.center().y() + 0.5
            half = 3.2
            pen = QPen(QColor(self._theme.text if hovered else self._theme.muted), 1.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(pen)
            painter.drawLine(QPointF(cx - half, cy - half), QPointF(cx + half, cy + half))
            painter.drawLine(QPointF(cx + half, cy - half), QPointF(cx - half, cy + half))
            painter.restore()
            return
        super().drawPrimitive(element, option, painter, widget)


def apply_application_theme(theme):
    """Apply palette and stylesheet to QApplication once per theme.

    Qt's QStyleSheetStyle::unpolish restores each widget's initial pre-polish
    QFont when QApplication.setStyleSheet replaces the stylesheet, discarding
    later setFont() calls (e.g. font dialog or Ctrl+wheel zoom) and clamping
    EditCanvas horizontal scroll ranges during the transient FontChange.
    Preserve explicit widget fonts and scroll offsets across the swap.
    """
    global _applied_theme_key
    app = QGuiApplication.instance()
    if app is None:
        return
    if _applied_theme_key == theme.key and hasattr(app, "styleSheet") and app.styleSheet():
        return
    _applied_theme_key = theme.key
    preserved_fonts = []
    preserved_scrolls = []
    if hasattr(app, "allWidgets") and hasattr(app, "setStyleSheet"):
        for widget in app.allWidgets():
            if widget.testAttribute(Qt.WidgetAttribute.WA_SetFont):
                preserved_fonts.append((widget, QFont(widget.font())))
                if isinstance(widget, QAbstractScrollArea):
                    preserved_scrolls.append((
                        widget,
                        widget.horizontalScrollBar().value(),
                        widget.verticalScrollBar().value(),
                    ))
    app.setPalette(build_palette(theme))
    if hasattr(app, "setStyleSheet"):
        app.setStyleSheet(build_stylesheet(theme))
        for widget, font in preserved_fonts:
            try:
                if widget.font() != font or not widget.testAttribute(Qt.WidgetAttribute.WA_SetFont):
                    widget.setFont(font)
            except RuntimeError:
                continue
        for widget, h_value, v_value in preserved_scrolls:
            try:
                h_bar = widget.horizontalScrollBar()
                if h_bar.value() != h_value:
                    h_bar.setValue(h_value)
                v_bar = widget.verticalScrollBar()
                if v_bar.value() != v_value:
                    v_bar.setValue(v_value)
            except RuntimeError:
                continue
