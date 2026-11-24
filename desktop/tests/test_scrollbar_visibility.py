import time

import pytest
from gavi_desktop.app import EditorWindow
from gavi_desktop.font_settings import font_settings
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox


def wait_for(app, predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


@pytest.mark.parametrize("content", [
    b"", b"first\nsecond", b"first\nsecond\n", b"\xef\xbb\xbffirst\nsecond",
    b"\xff\xfe" + "first\nsecond".encode("utf-16-le"),
    b"\xfe\xff" + "first\nsecond".encode("utf-16-be"),
])
def test_short_file_has_no_vertical_scrollbar_in_read_or_edit(tmp_path, monkeypatch, content):
    pytest.importorskip("gavi_core")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "short.txt"
    path.write_bytes(content)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert not pane.viewer.verticalScrollBar().isVisible()
        wheel = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, -120),
                            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                            Qt.ScrollPhase.NoScrollPhase, False)
        app.sendEvent(pane.viewer.viewport(), wheel)
        app.processEvents()
        assert pane.viewer.offset == pane.viewer._first_offset
        pane.viewer.setFocus()
        QTest.keyClick(pane.viewer, Qt.Key.Key_E, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        assert not pane.edit_canvas.verticalScrollBar().isVisible()
        app.sendEvent(pane.edit_canvas.viewport(), wheel)
        app.processEvents()
        assert pane.edit_canvas.page.start_offset == 0
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_resizing_at_end_rechecks_fit_in_both_modes(tmp_path, monkeypatch):
    pytest.importorskip("gavi_core")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "rows.txt"
    path.write_bytes(b"row\n" * 50)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(500, 220)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.viewer.verticalScrollBar().isVisible())
        pane.viewer.verticalScrollBar().setValue(1_000_000)
        wait_for(app, lambda: pane.viewer.at_end and pane.viewer.offset > 0)
        window.resize(500, 1200)
        wait_for(app, lambda: not pane.viewer.verticalScrollBar().isVisible() and pane.viewer.offset == 0)

        pane.viewer.setFocus()
        QTest.keyClick(pane.viewer, Qt.Key.Key_E, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        assert not pane.edit_canvas.verticalScrollBar().isVisible()
        window.resize(500, 220)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.verticalScrollBar().isVisible())
        pane.edit_canvas.verticalScrollBar().setValue(1_000_000)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.page.at_end and
                 pane.edit_canvas.page.start_offset > 0)
        window.resize(500, 1200)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_canvas.verticalScrollBar().isVisible() and
                 pane.edit_canvas.page.start_offset == 0)
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_editing_growth_and_reduction_updates_vertical_scrollbar(monkeypatch):
    pytest.importorskip("gavi_core")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(500, 250)
    window.show()
    try:
        pane = window.new_document()
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        assert not pane.edit_canvas.verticalScrollBar().isVisible()
        pane._edit_command("insert", "row\n" * 100)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.verticalScrollBar().isVisible())
        pane._edit_command("document_end", False)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.page.start_offset > 0)
        pane._edit_command("select_all", None)
        pane._edit_command("insert", "small")
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_canvas.verticalScrollBar().isVisible())
        assert pane.edit_canvas.page.start_offset == 0
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.verticalScrollBar().isVisible())
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_font_size_rechecks_scrollbar_in_both_modes(tmp_path, monkeypatch):
    pytest.importorskip("gavi_core")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(500, 400)
    window.show()
    line_count = 17
    path = tmp_path / "font-rows.txt"
    path.write_bytes(b"row\n" * line_count)
    settings = font_settings()

    def rows(view):
        return view.viewport().height() // view.line_height()

    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        viewer = pane.viewer
        # The line height depends on the platform and font database (Windows,
        # offscreen with or without QT_QPA_FONTDIR), so size the window from the
        # measured default: every line plus the empty row edit mode shows after
        # the final newline fits, with half a row of slack for the edit frame.
        default_height = viewer.line_height()
        target = (line_count + 1) * default_height + default_height // 2
        window.resize(window.width(), window.height() + target - viewer.viewport().height())
        wait_for(app, lambda: viewer.viewport().height() == target and viewer.next_offset == viewer.size and
                 len(viewer.lines) == line_count and not viewer.verticalScrollBar().isVisible())
        assert rows(viewer) >= line_count
        settings.step_size(7)
        wait_for(app, lambda: viewer.line_height() > default_height)
        assert rows(viewer) < line_count
        wait_for(app, lambda: viewer.verticalScrollBar().isVisible())
        settings.reset_size()
        wait_for(app, lambda: viewer.line_height() == default_height and viewer.next_offset == viewer.size and
                 len(viewer.lines) == line_count and not viewer.verticalScrollBar().isVisible())

        viewer.setFocus()
        QTest.keyClick(viewer, Qt.Key.Key_E, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        canvas = pane.edit_canvas
        assert canvas.isVisible() and canvas.page.at_end and canvas.page.start_offset == 0
        assert rows(canvas) >= line_count + 1
        assert not canvas.verticalScrollBar().isVisible()
        settings.step_size(7)
        wait_for(app, lambda: canvas.line_height() > default_height)
        assert rows(canvas) < line_count + 1
        wait_for(app, lambda: pane.edit_pending == 0 and canvas.verticalScrollBar().isVisible())
        settings.reset_size()
        wait_for(app, lambda: pane.edit_pending == 0 and canvas.line_height() == default_height and
                 canvas.page.at_end and not canvas.verticalScrollBar().isVisible())
    finally:
        settings.reset_size()
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("length,vertical", [(300, False), (1_050_000, True)])
def test_long_single_line_keeps_needed_scrollbars(tmp_path, monkeypatch, length, vertical):
    pytest.importorskip("gavi_core")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    path = tmp_path / "long.txt"
    path.write_bytes(b"x" * length)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(500, 250)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.viewer.verticalScrollBar().isVisible() == vertical)
        wait_for(app, lambda: pane.viewer.horizontalScrollBar().isVisible())
        pane.viewer.setFocus()
        QTest.keyClick(pane.viewer, Qt.Key.Key_E, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        wait_for(app, lambda: pane.edit_canvas.verticalScrollBar().isVisible() == vertical)
        wait_for(app, lambda: pane.edit_canvas.horizontalScrollBar().isVisible())
        wait_for(app, lambda: pane.edit_pending == 0)
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()
