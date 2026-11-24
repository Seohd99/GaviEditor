import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import app as app_module
from gavi_desktop import font_settings as fs
from gavi_desktop.app import EditorWindow
from gavi_desktop.font_dialog import FontSettingsDialog
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QAction, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox


def wait_for(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def wheel(widget, angle, modifiers=Qt.KeyboardModifier.NoModifier):
    # Every UI step is a separate deliberate notch, not a rate-limited burst.
    fs.font_settings().wheel.reset()
    event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, angle),
                        Qt.MouseButton.NoButton, modifiers, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget, event)
    return event


def visible_count(viewer):
    return viewer.viewport().height() // viewer.line_height() + 1


def close(window):
    window.close()
    window._registration_pool.shutdown(wait=True)
    for pane in window._retired:
        pane.pool.shutdown(wait=True)
        if pane.edit_controller is not None:
            pane.edit_controller.wait()


@pytest.fixture
def qt_app(monkeypatch):
    # A modal box would block forever offscreen; record it as a failure.
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    yield app
    assert not messages


@pytest.fixture
def numbered_file(tmp_path):
    path = tmp_path / "numbered.txt"
    path.write_bytes(b"".join(b"line %05d\n" % index for index in range(5000)))
    return path


def open_window(app, *paths):
    window = EditorWindow()
    window.resize(900, 600)
    window.show()
    for path in paths:
        window.open_file(path)
    # Hidden tabs receive their first page without painting it.
    wait_for(app, lambda: window.tabs.count() == len(paths) and all(
        window.tabs.widget(i).viewer.lines and window.tabs.widget(i).reader is not None
        for i in range(len(paths))))
    return window


def test_zoom_survives_tab_selection_and_split(qt_app, numbered_file, tmp_path):
    other = tmp_path / "other.txt"
    other.write_text("another document", encoding="utf-8")
    window = open_window(qt_app, numbered_file, other)
    try:
        first, second = (window.tabs.widget(index) for index in range(2))
        readers = (first.reader, second.reader)
        window.tabs.setCurrentWidget(first)
        wheel(first.viewer.viewport(), 120, Qt.KeyboardModifier.ControlModifier)
        zoomed = fs.current_font()
        assert first.viewer.font() == zoomed

        window.tabs.setCurrentWidget(second)
        qt_app.processEvents()
        assert second.viewer.font() == zoomed
        window.set_split(True)
        qt_app.processEvents()
        assert window.split_tabs.currentWidget() is second
        assert (first.viewer.font(), second.viewer.font()) == (zoomed, zoomed)
        window.set_split(False)
        qt_app.processEvents()
        assert (first.viewer.font(), second.viewer.font()) == (zoomed, zoomed)
        assert (first.reader, second.reader) == readers
    finally:
        close(window)


def test_ctrl_wheel_zooms_read_view_without_scrolling_or_reopening(qt_app, numbered_file, monkeypatch):
    opened = []
    original_reader = app_module.file_reader
    monkeypatch.setattr(app_module, "file_reader", lambda *args: opened.append(args) or original_reader(*args))
    window = open_window(qt_app, numbered_file)
    try:
        pane = window.tabs.currentWidget()
        pane.seek(11 * 1000)
        wait_for(qt_app, lambda: pane.viewer.offset == 11 * 1000 and not pane._seek_running)
        reader, generation, offset = pane.reader, pane.generation, pane.viewer.offset
        first_line = pane.viewer.lines[0]
        size = fs.font_settings().point_size()
        old_count = len(pane.viewer.lines)
        event = wheel(pane.viewer.viewport(), 120, Qt.KeyboardModifier.ControlModifier)
        assert event.isAccepted()
        assert fs.font_settings().point_size() == size + 1
        assert pane.viewer.font().pointSize() == size + 1
        for _ in range(5):
            wheel(pane.viewer.viewport(), 120, Qt.KeyboardModifier.ControlModifier)
        wait_for(qt_app, lambda: len(pane.viewer.lines) == visible_count(pane.viewer) and not pane._seek_running)
        assert len(pane.viewer.lines) < old_count
        assert pane.viewer.offset == offset
        assert pane.viewer.lines[0] == first_line
        assert pane.reader is reader
        assert pane.generation == generation
        assert len(opened) == 1
        wheel(pane.viewer.viewport(), -120, Qt.KeyboardModifier.ControlModifier)
        assert fs.font_settings().point_size() == size + 5
        assert pane.pending_lines == 0 and pane.viewer.offset == offset
    finally:
        close(window)


def test_plain_wheel_still_scrolls_without_zoom(qt_app, numbered_file):
    window = open_window(qt_app, numbered_file)
    try:
        pane = window.tabs.currentWidget()
        size = fs.font_settings().point_size()
        wheel(pane.viewer.viewport(), -120)
        wait_for(qt_app, lambda: pane.viewer.offset > 0)
        assert fs.font_settings().point_size() == size
    finally:
        close(window)


def test_zoom_shortcuts_from_focused_viewer(qt_app, numbered_file):
    window = open_window(qt_app, numbered_file)
    try:
        pane = window.tabs.currentWidget()
        pane.viewer.setFocus()
        settings = fs.font_settings()
        size = settings.point_size()
        ctrl = Qt.KeyboardModifier.ControlModifier
        QTest.keyClick(pane.viewer, Qt.Key.Key_Equal, ctrl)
        assert settings.point_size() == size + 1
        # Folding Ctrl+Shift+= into Ctrl++ is done by the platform key mapper,
        # which offscreen does not emulate; it is checked in a real window.
        QTest.keyClick(pane.viewer, Qt.Key.Key_Plus, ctrl)
        assert settings.point_size() == size + 2
        QTest.keyClick(pane.viewer, Qt.Key.Key_Plus, ctrl | Qt.KeyboardModifier.KeypadModifier)
        assert settings.point_size() == size + 3
        QTest.keyClick(pane.viewer, Qt.Key.Key_Minus, ctrl)
        assert settings.point_size() == size + 2
        QTest.keyClick(pane.viewer, Qt.Key.Key_0, ctrl)
        assert settings.point_size() == size
    finally:
        close(window)


def test_zoom_keeps_horizontal_column_and_measures_long_line_once(qt_app, tmp_path, monkeypatch):
    path = tmp_path / "wide.txt"
    path.write_bytes(b"".join(b"%04d " % index + b"x" * 5000 + b"\n" for index in range(200)))
    window = open_window(qt_app, path)
    try:
        pane = window.tabs.currentWidget()
        viewer = pane.viewer
        bar = viewer.horizontalScrollBar()
        bar.setValue(600)
        old_advance = viewer.fontMetrics().horizontalAdvance("0")
        measured = []
        original = viewer._metrics.__class__.horizontalAdvance

        def counting(metrics, text, *args):
            if len(text) > 4096:
                measured.append(len(text))
            return original(metrics, text, *args)
        monkeypatch.setattr(viewer._metrics.__class__, "horizontalAdvance", counting)
        shown = len(viewer.lines)
        fs.font_settings().step_size(4)
        wait_for(qt_app, lambda: not pane._seek_running and pane._pending_seek is None and
                 len(viewer.lines) == visible_count(viewer))
        new_advance = viewer.fontMetrics().horizontalAdvance("0")
        assert abs(bar.value() - round(600 * new_advance / old_advance)) <= 1
        # Each long line on screen is measured once for the new font; the
        # re-read page (a prefix of the same lines) reuses the widths.
        assert len(viewer.lines) < shown
        assert len(measured) == shown
    finally:
        close(window)


def test_shortcuts_do_not_conflict(qt_app):
    window = EditorWindow()
    try:
        owners = {}
        for action in window.findChildren(QAction):
            for shortcut in action.shortcuts():
                text = shortcut.toString()
                assert text not in owners, (text, owners.get(text), action.text())
                owners[text] = action.text()
        assert {"Ctrl++", "Ctrl+=", "Ctrl+-", "Ctrl+0"} <= set(owners)
    finally:
        close(window)


def test_font_change_reaches_every_tab_and_new_tabs(qt_app, tmp_path, numbered_file):
    other = tmp_path / "other.txt"
    other.write_bytes(b"".join(b"other %05d\n" % index for index in range(3000)))
    window = open_window(qt_app, numbered_file, other)
    try:
        hidden = window.tabs.widget(0)
        current = window.tabs.widget(1)
        assert window.tabs.currentWidget() is current
        hidden_count = len(hidden.viewer.lines)
        size = fs.font_settings().point_size()
        fs.font_settings().step_size(6)
        assert hidden.viewer.font().pointSize() == size + 6
        assert current.viewer.font().pointSize() == size + 6
        assert hidden._font_reflow_pending
        wait_for(qt_app, lambda: len(current.viewer.lines) == visible_count(current.viewer))
        assert len(hidden.viewer.lines) == hidden_count
        window.tabs.setCurrentIndex(0)
        wait_for(qt_app, lambda: len(hidden.viewer.lines) == visible_count(hidden.viewer))
        assert not hidden._font_reflow_pending
        third = tmp_path / "third.txt"
        third.write_bytes(b"third\n")
        window.open_file(third)
        wait_for(qt_app, lambda: window.tabs.count() == 3 and window.tabs.widget(2).first_page)
        assert window.tabs.widget(2).viewer.font().pointSize() == size + 6
        fourth = tmp_path / "fourth.txt"
        fourth.write_bytes(b"fourth\n")
        second = window.new_window()
        try:
            second.open_file(fourth)
            wait_for(qt_app, lambda: second.tabs.count() == 1 and second.tabs.widget(0).first_page)
            assert second.tabs.widget(0).viewer.font().pointSize() == size + 6
            fs.font_settings().step_size(-1)
            assert all(window.tabs.widget(i).viewer.font().pointSize() == size + 5 for i in range(3))
            assert second.tabs.widget(0).viewer.font().pointSize() == size + 5
        finally:
            close(second)
    finally:
        close(window)


def gutter_color(viewer):
    return viewer.viewport().grab().toImage().pixelColor(2, 2)


def test_line_number_toggle_reaches_every_tab_without_rereading(qt_app, tmp_path, numbered_file, monkeypatch):
    opened = []
    original_reader = app_module.file_reader
    monkeypatch.setattr(app_module, "file_reader", lambda *args: opened.append(args) or original_reader(*args))
    other = tmp_path / "other.txt"
    other.write_bytes(b"other\n" * 100)
    window = open_window(qt_app, numbered_file, other)
    try:
        hidden, current = window.tabs.widget(0), window.tabs.widget(1)
        action = window.line_numbers_action
        palette = current.viewer.palette()
        assert palette.base().color() != palette.alternateBase().color()
        assert action.isChecked() and current.viewer.text_origin() > 8
        assert gutter_color(current.viewer) == palette.alternateBase().color()
        state = (current.viewer.lines, current.viewer.offset, current.request)
        action.trigger()
        assert not action.isChecked() and not fs.font_settings().line_numbers()
        assert current.viewer.text_origin() == 8 and hidden.viewer.text_origin() == 8
        assert hidden._layout_pending and not current._layout_pending
        qt_app.processEvents()
        assert gutter_color(current.viewer) == palette.base().color()
        assert (current.viewer.lines, current.viewer.offset, current.request) == state
        window.tabs.setCurrentIndex(0)
        wait_for(qt_app, lambda: not hidden._layout_pending)
        third = tmp_path / "third.txt"
        third.write_bytes(b"third\n")
        window.open_file(third)
        wait_for(qt_app, lambda: window.tabs.count() == 3 and window.tabs.widget(2).viewer.lines)
        assert not window.tabs.widget(2).viewer.show_line_numbers
        second = window.new_window()
        try:
            assert not second.line_numbers_action.isChecked()
            second.line_numbers_action.trigger()
            assert action.isChecked() and fs.font_settings().line_numbers()
            assert all(window.tabs.widget(i).viewer.text_origin() > 8 for i in range(3))
        finally:
            close(second)
        assert len(opened) == 3
    finally:
        close(window)


def test_dialog_apply_cancel_restore_and_ok(qt_app, numbered_file):
    window = open_window(qt_app, numbered_file)
    try:
        pane = window.tabs.currentWidget()
        settings = fs.font_settings()
        size = settings.point_size()
        dialog = FontSettingsDialog(settings, window)
        dialog.size.setValue(size + 4)
        dialog.bold.setChecked(True)
        assert dialog.preview.font().pointSize() == size + 4
        assert settings.point_size() == size
        dialog.reject()
        assert settings.point_size() == size
        assert pane.viewer.font().pointSize() == size

        dialog = FontSettingsDialog(settings, window)
        dialog.larger.click()
        dialog.larger.click()
        dialog.smaller.click()
        dialog.italic.setChecked(True)
        dialog.buttons.button(QDialogButtonBox.StandardButton.Apply).click()
        assert settings.point_size() == size + 1
        assert pane.viewer.font().italic()
        assert fs.FontSettings().point_size() == size + 1
        dialog.size.setValue(size + 9)
        dialog.reject()
        assert settings.point_size() == size + 1

        dialog = FontSettingsDialog(settings, window)
        assert dialog.size.value() == size + 1 and dialog.italic.isChecked()
        dialog.buttons.button(QDialogButtonBox.StandardButton.RestoreDefaults).click()
        assert dialog.size.value() == settings.default_point_size()
        assert not dialog.italic.isChecked()
        assert settings.point_size() == size + 1
        dialog.buttons.button(QDialogButtonBox.StandardButton.Ok).click()
        assert settings.point_size() == settings.default_point_size()
        assert not pane.viewer.font().italic()
        restarted = fs.FontSettings()
        assert restarted.point_size() == settings.default_point_size()
        assert not restarted.font().italic()
    finally:
        close(window)


def test_dialog_size_input_is_bounded(qt_app):
    settings = fs.font_settings()
    dialog = FontSettingsDialog(settings)
    dialog.size.setValue(1000)
    assert dialog.size.value() == fs.MAX_POINT_SIZE
    dialog.size.setValue(1)
    assert dialog.size.value() == fs.MIN_POINT_SIZE
    dialog.reject()


def test_settings_survive_application_restart(tmp_path):
    script = r'''
import json
import sys
from PySide6.QtCore import QTimer
from PySide6.QtGui import QAction
from gavi_desktop import app
from gavi_desktop.font_settings import font_settings

mode = sys.argv[1]
original = app.EditorWindow
class TestWindow(original):
    def _choose_open_mode(self):
        return "read"

    def show(self):
        super().show()
        QTimer.singleShot(50, self.run)

    def run(self):
        if mode == "change":
            for action in self.findChildren(QAction):
                if action.text() == "글자 크게":
                    action.trigger()
                    action.trigger()
            self.line_numbers_action.trigger()
        print(json.dumps({"size": font_settings().point_size(),
                          "default": font_settings().default_point_size(),
                          "line_numbers": font_settings().line_numbers(),
                          "menu_checked": self.line_numbers_action.isChecked()}), flush=True)
        self.close()

app.EditorWindow = TestWindow
sys.exit(app.main())
'''
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(Path(__file__).resolve().parents[1] / "src"),
                                                       env.get("PYTHONPATH"))))
    results = []
    for mode in ("change", "read"):
        result = subprocess.run([sys.executable, "-c", script, mode], env=env, capture_output=True,
                                text=True, timeout=30, check=False)
        assert result.returncode == 0, result.stderr
        results.append(json.loads(result.stdout.strip().splitlines()[-1]))
    assert results[0]["size"] == results[0]["default"] + 2
    assert results[1]["size"] == results[0]["default"] + 2
    assert results[0]["line_numbers"] is False and results[1]["line_numbers"] is False
    assert results[1]["menu_checked"] is False
    assert (Path(env[fs.CONFIG_DIR_ENV]) / "GaviEditor.ini").exists()


core = pytest.importorskip("gavi_core")
needs_edit = pytest.mark.skipif(not hasattr(core, "EditableDocument"), reason="editable native extension not built")


@needs_edit
def test_edit_view_zoom_keeps_top_caret_and_document_bytes(qt_app, numbered_file, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    original = numbered_file.read_bytes()
    window = open_window(qt_app, numbered_file)
    try:
        pane = window.tabs.currentWidget()
        assert pane.begin_edit()
        wait_for(qt_app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        canvas = pane.edit_canvas
        pane._edit_seek(100 * 11)
        wait_for(qt_app, lambda: pane.edit_pending == 0 and canvas.page.lines[0].offsets[0] == 1100)
        pane._edit_select(1100 + 22, 1100 + 25, canvas.page.revision)
        wait_for(qt_app, lambda: pane.edit_pending == 0 and canvas.caret == 1125)
        top = canvas.page.lines[0].offsets[0]
        rows = len(canvas.page.lines)
        size = fs.font_settings().point_size()
        for _ in range(8):
            assert wheel(canvas.viewport(), 120, Qt.KeyboardModifier.ControlModifier).isAccepted()
        assert canvas.font().pointSize() == size + 8
        expected = canvas.viewport().height() // canvas.line_height()
        wait_for(qt_app, lambda: pane.edit_pending == 0 and len(canvas.page.lines) == expected)
        assert len(canvas.page.lines) < rows
        assert canvas.page.lines[0].offsets[0] == top
        assert (canvas.anchor, canvas.caret) == (1122, 1125)
        assert not pane.edit_dirty
        assert not pane.edit_controller._session.document.modified
        wheel(canvas.viewport(), -120)
        wait_for(qt_app, lambda: pane.edit_pending == 0 and canvas.page.lines[0].offsets[0] > top)
        assert fs.font_settings().point_size() == size + 8
    finally:
        close(window)
    assert numbered_file.read_bytes() == original


@needs_edit
def test_edit_view_line_number_toggle_keeps_page_and_click_mapping(qt_app, numbered_file, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    window = open_window(qt_app, numbered_file)
    try:
        pane = window.tabs.currentWidget()
        assert pane.begin_edit()
        wait_for(qt_app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        canvas = pane.edit_canvas
        assert canvas.text_origin() > 8
        top, rows, caret = canvas.page.lines[0].offsets[0], len(canvas.page.lines), canvas.caret
        fs.font_settings().set_line_numbers(False)
        assert canvas.text_origin() == 8
        metrics = canvas.fontMetrics()
        x = canvas.text_origin() + metrics.horizontalAdvance("line ") + 1
        assert canvas._offset_at(QPoint(x, metrics.height() // 2)) == 5
        assert canvas._caret_rect().x() == 8 + metrics.horizontalAdvance(canvas.page.lines[0].text[:caret])
        qt_app.processEvents()
        assert (canvas.page.lines[0].offsets[0], len(canvas.page.lines), canvas.caret) == (top, rows, caret)
        assert pane.edit_pending == 0 and not pane.edit_dirty
        fs.font_settings().set_line_numbers(True)
        assert canvas.text_origin() > 8
    finally:
        close(window)


@needs_edit
def test_csv_view_uses_editor_font_without_changing_data(qt_app, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "data.csv"
    original = b"name,value\n" + b"".join(b"row%03d,%d\n" % (index, index) for index in range(300))
    path.write_bytes(original)
    window = open_window(qt_app, path)
    try:
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(qt_app, lambda: pane.csv_view is not None and pane.csv_model.known > 0)
        view, model = pane.csv_view, pane.csv_model
        assert view.font().pointSize() == fs.font_settings().point_size()
        before = model.data(model.index(5, 0))
        base_height = view.verticalHeader().defaultSectionSize()
        scroll = view.verticalScrollBar().value()
        for _ in range(20):
            assert wheel(view.viewport(), 120, Qt.KeyboardModifier.ControlModifier).isAccepted()
        assert view.font().pointSize() == fs.font_settings().point_size()
        assert view.verticalHeader().defaultSectionSize() >= view.fontMetrics().height() + 8
        assert view.verticalHeader().defaultSectionSize() > base_height
        assert view.verticalScrollBar().value() == scroll
        assert model.data(model.index(5, 0)) == before
        wait_for(qt_app, lambda: pane.edit_pending == 0)
        assert not pane.edit_dirty
    finally:
        close(window)
    assert path.read_bytes() == original
