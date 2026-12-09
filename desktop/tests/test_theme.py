import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import app as app_module
from gavi_desktop import font_settings as fs
from gavi_desktop import theme as theme_module
from gavi_desktop.app import EditorWindow
from gavi_desktop.csv_records import Field, Record
from gavi_desktop.csv_table import CsvTableModel, CsvTableView
from gavi_desktop.font_dialog import FontSettingsDialog
from PySide6.QtCore import QEvent, QPoint, QSize, Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QToolBar


def qt_app():
    return QApplication.instance() or QApplication([])


def wait_for(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def close_window(window):
    window.close()
    window._registration_pool.shutdown(wait=True)
    for session in window._retired:
        session.pool.shutdown(wait=True)
        if session.edit_controller is not None:
            session.edit_controller.wait()


def config_file():
    return Path(os.environ[fs.CONFIG_DIR_ENV]) / "GaviEditor.ini"


def test_default_theme_follows_system_color_scheme(monkeypatch):
    qt_app()
    monkeypatch.setattr(theme_module, "system_is_dark", lambda: False)
    settings = fs.FontSettings()
    assert settings.theme() == "teal"
    assert settings.load_problems == ()

    # Saving font zoom alone must not lock the unset theme preference.
    settings.step_size(1)
    assert settings.flush()
    assert "theme=" not in config_file().read_text(encoding="utf-8")

    monkeypatch.setattr(theme_module, "system_is_dark", lambda: True)
    assert fs.FontSettings().theme() == "dark"


def test_explicit_theme_persists_and_rejects_invalid_values(monkeypatch):
    qt_app()
    monkeypatch.setattr(theme_module, "system_is_dark", lambda: False)
    settings = fs.FontSettings()
    changes = []
    settings.theme_changed.connect(changes.append)

    for code in ("warm", "cobalt", "dark", "teal"):
        assert settings.set_theme(code)
        assert not settings.set_theme(code)
        assert settings.flush()
        assert fs.FontSettings().theme() == code
    assert changes == ["warm", "cobalt", "dark", "teal"]

    # Explicit light choice overrides a dark OS scheme.
    monkeypatch.setattr(theme_module, "system_is_dark", lambda: True)
    assert fs.FontSettings().theme() == "teal"

    # Font restore defaults leaves the selected theme untouched.
    settings.set_theme("warm")
    settings.step_size(2)
    settings.restore_defaults()
    assert settings.theme() == "warm"

    with pytest.raises(ValueError):
        settings.set_theme("neon")

    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("[view]\ntheme=rainbow\n", encoding="utf-8")
    broken = fs.FontSettings()
    assert broken.theme() == "dark"
    assert broken.load_problems == ("theme",)


def test_theme_menu_switches_live_across_windows_without_reopening(tmp_path, monkeypatch):
    app = qt_app()
    monkeypatch.setattr(theme_module, "system_is_dark", lambda: False)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: pytest.fail(f"unexpected warning: {args}"))
    opened = []
    original_reader = app_module.file_reader
    monkeypatch.setattr(app_module, "file_reader", lambda *args: opened.append(args) or original_reader(*args))

    first_file = tmp_path / "first.txt"
    second_file = tmp_path / "second.txt"
    first_file.write_bytes(b"alpha\nbeta\ngamma\n")
    second_file.write_bytes(b"one\ntwo\n")

    first = EditorWindow()
    second = first.new_window()
    first.show()
    second.show()
    try:
        first.open_file(first_file)
        second.open_file(second_file)
        wait_for(app, lambda: first.tabs.count() == 1 and first.tabs.currentWidget().first_page)
        wait_for(app, lambda: second.tabs.count() == 1 and second.tabs.currentWidget().first_page)
        pane1 = first.tabs.currentWidget()
        pane2 = second.tabs.currentWidget()
        snapshot = (pane1.reader, pane1.generation, pane1.viewer.offset, pane2.reader, pane2.generation)

        assert tuple(first.theme_actions) == theme_module.THEME_ORDER
        assert first.theme_actions["teal"].isChecked()

        for code in ("warm", "cobalt", "dark", "teal"):
            first.theme_actions[code].trigger()
            app.processEvents()
            expected = theme_module.THEMES[code]
            assert fs.font_settings().theme() == code
            assert first.theme_actions[code].isChecked()
            assert second.theme_actions[code].isChecked()
            assert pane1.viewer._theme is expected
            assert pane2.viewer._theme is expected
            assert first._toolbar._theme is expected
            assert second.tabs._theme is expected
            palette = app.palette()
            assert palette.base().color() == expected.canvas_color
            assert palette.alternateBase().color() == expected.gutter_color
            assert palette.base().color() != palette.alternateBase().color()

        assert (pane1.reader, pane1.generation, pane1.viewer.offset, pane2.reader, pane2.generation) == snapshot
        assert len(opened) == 2
    finally:
        close_window(second)
        close_window(first)


def test_toolbar_geometry_is_identical_at_startup_and_after_theme_switches(monkeypatch):
    app = qt_app()
    monkeypatch.setattr(theme_module, "system_is_dark", lambda: False)
    window = EditorWindow()
    window.resize(1200, 400)
    window.show()
    try:
        app.processEvents()
        toolbar = window._toolbar
        margin = toolbar.LAYOUT_MARGIN

        def geometry():
            layout = toolbar.layout()
            first = toolbar.widgetForAction(toolbar.actions()[0])
            return (toolbar.height(), layout.contentsMargins(), layout.spacing(), first.geometry())

        startup = geometry()
        height, margins, spacing, first = startup
        assert (margins.left(), margins.top(), margins.right(), margins.bottom()) == (margin,) * 4
        assert spacing == toolbar.ITEM_SPACING
        assert (first.x(), first.y()) == (margin, margin)
        assert height == first.height() + 2 * margin + toolbar.WIDGET_MARGINS[3]
        for code in ("warm", "dark", "cobalt", "teal", "warm"):
            window.theme_actions[code].trigger()
            app.processEvents()
            assert geometry() == startup, code
    finally:
        close_window(window)


def test_toolbar_segmented_mode_tracks_text_and_csv_views(tmp_path, monkeypatch):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    app = qt_app()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "sample.csv"
    path.write_bytes(b"col1,col2\na,b\n")

    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        toolbar = window.findChild(QToolBar, "mainToolbar")
        text_btn = toolbar.widgetForAction(window._text_action)
        table_btn = toolbar.widgetForAction(window._table_action)
        preview_btn = toolbar.widgetForAction(window.markdown_action)
        assert text_btn.isVisible() and table_btn.isVisible() and not preview_btn.isVisible()
        assert text_btn.property("segActive") is True
        assert table_btn.property("segActive") is False

        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_view is not None and pane.csv_model.rowCount() == 1)
        assert text_btn.property("segActive") is False
        assert table_btn.property("segActive") is True

        pane.show_text()
        assert text_btn.property("segActive") is True
        assert table_btn.property("segActive") is False
    finally:
        close_window(window)


def test_all_themes_produce_valid_palettes_stylesheets_and_icons():
    qt_app()
    for code in theme_module.THEME_ORDER:
        theme = theme_module.THEMES[code]
        palette = theme_module.build_palette(theme)
        assert palette.base().color() != palette.alternateBase().color()
        qss = theme_module.build_stylesheet(theme)
        assert theme.accent in qss and theme.canvas_bg in qss
        assert theme.seg_active_bg == theme.accent
        assert theme.seg_active_text == theme.accent_text
        assert theme.seg_active_bg != theme.seg_bg
        assert theme.seg_active_bg != theme.toolbar_bg
        for icon_name in ("new", "open", "save", "undo", "redo", "text", "table", "split"):
            icon = theme_module.toolbar_icon(icon_name, theme.toolbar_text, theme.accent, theme.disabled_text)
            assert not icon.pixmap(QSize(16, 16)).isNull()


def test_csv_header_separator_marks_resize_handle_in_every_theme():
    app = qt_app()
    model = CsvTableModel(1)
    model.header = ("Name", "City", "Country")
    model.columns = len(model.header)
    model.complete = True
    view = CsvTableView()
    view.resize(480, 160)
    view.setModel(model)
    view.show()
    try:
        header = view.horizontalHeader()
        viewport = header.viewport()
        for code in theme_module.THEME_ORDER:
            theme = theme_module.THEMES[code]
            view.setStyleSheet(theme_module.build_stylesheet(theme))
            app.processEvents()
            edge = header.sectionViewportPosition(0) + header.sectionSize(0)
            y = viewport.height() // 2
            image = viewport.grab().toImage()
            scale = image.devicePixelRatio()
            assert image.pixelColor(int((edge - 1) * scale), int(y * scale)) == QColor(theme.csv_head_separator), code

            handle = QPoint(edge - 1, y)
            QTest.mouseMove(viewport, handle - QPoint(12, 0))
            QTest.mouseMove(viewport, handle)
            assert viewport.cursor().shape() == Qt.CursorShape.SplitHCursor, code

        first_width, second_width = view.columnWidth(0), view.columnWidth(1)
        target = handle + QPoint(24, 0)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=handle)
        QTest.mouseMove(viewport, target)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=target)
        assert view.columnWidth(0) == first_width + 24
        assert view.columnWidth(1) == second_width
    finally:
        view.close()
        view.setStyleSheet("")
        view.deleteLater()
        app.sendPostedEvents(view, QEvent.Type.DeferredDelete)


def test_csv_drag_selection_is_visible_in_every_theme():
    app = qt_app()
    model = CsvTableModel(1)
    model.header = ("a", "b", "c")
    model.columns = len(model.header)
    model.known = 6
    model.complete = True
    for row in range(model.known):
        model.cache[row] = Record(row + 1, row * 10, row * 10 + 10, tuple(
            Field(f"r{row}c{column}", row * 10 + column * 3, row * 10 + column * 3 + 2, True)
            for column in range(model.columns)))
    view = CsvTableView()
    view.resize(480, 240)
    view.setModel(model)
    view.show()
    try:
        viewport = view.viewport()
        start = view.visualRect(model.index(1, 0)).center()
        end = view.visualRect(model.index(3, 2)).center()
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(viewport, (start + end) / 2)
        QTest.mouseMove(viewport, end)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=end)
        selected = {(index.row(), index.column()) for index in view.selectionModel().selectedIndexes()}
        assert selected == {(row, column) for row in range(1, 4) for column in range(3)}

        def cell_color(image, row, column):
            rect = view.visualRect(model.index(row, column))
            scale = image.devicePixelRatio()
            return image.pixelColor(int((rect.right() - 3) * scale), int(rect.center().y() * scale))

        for code in theme_module.THEME_ORDER:
            theme = theme_module.THEMES[code]
            view.setStyleSheet(theme_module.build_stylesheet(theme))
            app.processEvents()
            image = viewport.grab().toImage()
            # A non-current selected cell, so the focus border does not count.
            assert cell_color(image, 2, 1) == QColor(theme.sel_bg), code
            assert cell_color(image, 5, 1) == QColor(theme.canvas_bg), code
    finally:
        view.close()
        view.setStyleSheet("")
        view.deleteLater()
        app.sendPostedEvents(view, QEvent.Type.DeferredDelete)


def test_window_chrome_colors_match_menu_bar_as_colorref():
    warm = theme_module.THEMES["warm"]
    colors = dict(theme_module.window_chrome_colors(warm))
    # COLORREF is 0x00BBGGRR: menu_bg #f4f0e9 -> 0x00e9f0f4.
    assert colors[theme_module.DWMWA_CAPTION_COLOR] == 0x00E9F0F4
    for code in theme_module.THEME_ORDER:
        theme = theme_module.THEMES[code]
        colors = dict(theme_module.window_chrome_colors(theme))
        caption = colors[theme_module.DWMWA_CAPTION_COLOR]
        bg = QColor(theme.menu_bg)
        assert caption == (bg.blue() << 16) | (bg.green() << 8) | bg.red()
        assert set(colors) == {
            theme_module.DWMWA_CAPTION_COLOR,
            theme_module.DWMWA_TEXT_COLOR,
            theme_module.DWMWA_BORDER_COLOR,
        }


def test_theme_switch_preserves_font_settings_views_and_scroll_offsets(tmp_path, monkeypatch):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    app = qt_app()
    monkeypatch.setattr(theme_module, "system_is_dark", lambda: False)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: pytest.fail(f"unexpected warning: {args}"))

    csv_path = tmp_path / "data.csv"
    csv_path.write_bytes(b"col1,col2\n" + b"".join(f"row{i},val{i}\n".encode() for i in range(40)))

    window = EditorWindow()
    window.resize(640, 420)
    window.show()
    font_dialog = None
    try:
        window.new_document()
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.widget(0).edit_canvas is not None)
        edit_pane = window.tabs.widget(0)
        edit_pane.edit_canvas.command.emit("insert", "a" * 200)
        wait_for(app, lambda: edit_pane.edit_pending == 0 and edit_pane.edit_canvas.horizontalScrollBar().maximum() > 0)

        window.open_file(csv_path)
        wait_for(app, lambda: window.tabs.count() == 2 and window.tabs.widget(1).first_page)
        csv_pane = window.tabs.widget(1)
        csv_pane.start_csv(b",")
        wait_for(app, lambda: csv_pane.csv_view is not None and csv_pane.csv_model.rowCount() >= 40)
        csv_pane.csv_view.setColumnWidth(0, 210)
        csv_pane.csv_view.verticalScrollBar().setValue(8)

        # Change font after all views are already polished under the initial theme.
        custom = QFont("Consolas", 19)
        custom.setWeight(QFont.Weight.Bold)
        custom.setItalic(True)
        settings = fs.font_settings()
        settings.set_font(custom)
        settings.set_line_numbers(False)
        settings.set_open_mode("read")
        settings.set_language("en")
        settings.flush()
        app.processEvents()

        window.tabs.setCurrentWidget(edit_pane)
        wait_for(app, lambda: edit_pane.edit_pending == 0)
        edit_hbar = edit_pane.edit_canvas.horizontalScrollBar()
        edit_hbar.setValue(edit_hbar.maximum())
        expected_hscroll = edit_hbar.value()
        assert expected_hscroll > 0
        expected_lh = edit_pane.edit_canvas.line_height()
        expected_row_h = csv_pane.csv_view.verticalHeader().defaultSectionSize()

        font_dialog = FontSettingsDialog(settings, window)
        font_dialog.show()
        font_dialog.size.setValue(23)
        app.processEvents()

        def assert_preserved(expected_font, expected_line_height, expected_csv_row_h, expected_scroll):
            assert settings.font() == expected_font
            assert settings.line_numbers() is False
            assert settings.open_mode() == "read"
            assert settings.language() == "en"
            for widget in (edit_pane.viewer, edit_pane.edit_canvas, csv_pane.viewer, csv_pane.csv_view):
                assert widget.font() == expected_font
            assert edit_pane.viewer.line_height() == expected_line_height
            assert edit_pane.edit_canvas.line_height() == expected_line_height
            assert csv_pane.viewer.line_height() == expected_line_height
            assert edit_hbar.value() == expected_scroll
            assert csv_pane.csv_view.verticalHeader().defaultSectionSize() == expected_csv_row_h
            assert csv_pane.csv_view.columnWidth(0) == 210
            assert csv_pane.csv_view.verticalScrollBar().value() == 8
            assert font_dialog.preview.font().pointSize() == 23

        for code in ("dark", "warm", "cobalt", "teal"):
            window.theme_actions[code].trigger()
            wait_for(app, lambda: edit_pane.edit_pending == 0)
            assert_preserved(custom, expected_lh, expected_row_h, expected_hscroll)

        # Zoom again after switching themes and confirm a subsequent switch keeps the new size.
        assert settings.step_size(3)
        app.processEvents()
        wait_for(app, lambda: edit_pane.edit_pending == 0)
        zoomed = settings.font()
        assert zoomed.pointSize() == 22
        zoomed_lh = edit_pane.edit_canvas.line_height()
        zoomed_row_h = csv_pane.csv_view.verticalHeader().defaultSectionSize()
        zoomed_scroll = edit_hbar.value()

        window.theme_actions["dark"].trigger()
        wait_for(app, lambda: edit_pane.edit_pending == 0)
        assert_preserved(zoomed, zoomed_lh, zoomed_row_h, zoomed_scroll)

        reloaded = fs.FontSettings()
        assert reloaded.font() == zoomed
        assert reloaded.theme() == "dark"
        assert reloaded.line_numbers() is False
        assert reloaded.open_mode() == "read"
        assert reloaded.language() == "en"
    finally:
        if font_dialog is not None:
            font_dialog.close()
        wait_for(app, lambda: edit_pane.edit_pending == 0)
        close_window(window)
