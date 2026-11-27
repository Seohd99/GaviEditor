import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QInputMethodEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
if not hasattr(core, "EditableDocument"):
    pytest.skip("editable native extension not built", allow_module_level=True)

from gavi_desktop.app import EditorWindow


def wait_for(app, predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def test_tab_shortcuts_work_from_focused_edit_canvas(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        for index in range(3):
            window.new_document()
            pane = window.tabs.currentWidget()
            wait_for(app, lambda index=index, pane=pane: window.tabs.count() == index + 1 and pane.edit_pending == 0 and
                     pane.edit_canvas.isEnabled())
        window.tabs.setCurrentIndex(1)
        pane = window.tabs.currentWidget()
        pane.edit_canvas.setFocus()
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert window.tabs.currentIndex() == 2
        pane = window.tabs.currentWidget()
        pane.edit_canvas.setFocus()
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Backtab,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        app.processEvents()
        assert window.tabs.currentIndex() == 1
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_split_background_updates_do_not_move_focus_or_input(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    window.activateWindow()
    try:
        left = window.new_document()
        wait_for(app, lambda: left._edit_loaded and left.edit_pending == 0)
        right = window.new_document()
        wait_for(app, lambda: right._edit_loaded and right.edit_pending == 0)
        window.set_split(True)
        wait_for(app, lambda: left.edit_pending == 0 and right.edit_pending == 0)
        left.edit_canvas.setFocus()
        wait_for(app, lambda: left.edit_canvas.hasFocus() and window.current_session() is left)

        # Both resize and an explicit background page update must leave the
        # user's active pane alone, even when the other pane is visible.
        window.resize(1031, 741)
        app.processEvents()
        right._edit_rows(12)
        wait_for(app, lambda: left.edit_pending == 0 and right.edit_pending == 0)
        assert left.edit_canvas.hasFocus() and window.current_session() is left
        QTest.keyClicks(app.focusWidget(), "X")
        wait_for(app, lambda: left.edit_pending == 0 and left.edit_dirty)
        assert left.edit_controller._session.document.read(0, 1) == b"X"
        assert right.edit_controller._session.document.size == 0
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_edit_open_and_save_leave_active_canvas_ready_for_typing(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "editable.txt"
    path.write_bytes(b"abc\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.viewer.setFocus()
        QTest.keyClick(pane.viewer, Qt.Key.Key_E, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        assert pane.edit_canvas.hasFocus()
        QTest.keyClicks(app.focusWidget(), "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty and not pane.edit_saving)
        assert pane.edit_canvas.hasFocus()
        QTest.keyClicks(app.focusWidget(), "Y")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert pane.edit_controller._session.document.read(0, 3) == b"XYa"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_finishing_edit_open_or_save_does_not_steal_other_pane_focus(tmp_path, monkeypatch):
    from gavi_desktop.edit_controller import EditController

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    window.activateWindow()
    entered, release = threading.Event(), threading.Event()
    try:
        left = window.new_document()
        wait_for(app, lambda: left._edit_loaded and left.edit_pending == 0)
        original_open = EditController._open

        def delayed_open(controller, factory, path):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("open was not released")
            return original_open(controller, factory, path)

        monkeypatch.setattr(EditController, "_open", delayed_open)
        right = window.new_document()
        assert entered.wait(5)
        window.set_split(True)
        left.edit_canvas.setFocus()
        wait_for(app, lambda: left.edit_canvas.hasFocus())
        release.set()
        wait_for(app, lambda: right._edit_loaded and right.edit_pending == 0 and left.edit_pending == 0)
        assert left.edit_canvas.hasFocus() and window.current_session() is left

        right.edit_canvas.setFocus()
        right._edit_command("insert", "right")
        wait_for(app, lambda: right.edit_pending == 0 and right.edit_dirty)
        entered.clear()
        release.clear()
        target = tmp_path / "saved-right.txt"

        def delayed_save(document, path, control):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("save was not released")
            return document.save(path, control)

        assert right.save_edit(target, core.SaveControl(), delayed_save)
        assert entered.wait(5)
        left.edit_canvas.setFocus()
        wait_for(app, lambda: left.edit_canvas.hasFocus())
        release.set()
        wait_for(app, lambda: right.edit_pending == 0 and not right.edit_saving)
        assert left.edit_canvas.hasFocus() and window.current_session() is left
        assert target.read_bytes() == b"right"
    finally:
        release.set()
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_closing_split_window_prompts_for_both_modified_documents(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    prompts = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: prompts.append(args) or QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        left = window.new_document()
        wait_for(app, lambda: left._edit_loaded and left.edit_pending == 0)
        left._edit_command("insert", "left")
        wait_for(app, lambda: left.edit_pending == 0 and left.edit_dirty)
        right = window.new_document()
        wait_for(app, lambda: right._edit_loaded and right.edit_pending == 0)
        right._edit_command("insert", "right")
        wait_for(app, lambda: right.edit_pending == 0 and right.edit_dirty)
        window.set_split(True)
        wait_for(app, lambda: left.edit_pending == 0 and right.edit_pending == 0)
        assert window.close()
        assert len(prompts) == 2
        assert not window.isVisible() and list(window.registry) == []
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("save_both", [False, True])
def test_closing_split_window_continues_after_saving_a_document(tmp_path, monkeypatch, save_both):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    target = tmp_path / "right.txt"
    other_target = tmp_path / "left.txt"
    prompts = []

    def answer(*args):
        prompts.append(args)
        return (QMessageBox.StandardButton.Save if len(prompts) == 1 or save_both
                else QMessageBox.StandardButton.Discard)

    monkeypatch.setattr(QMessageBox, "question", answer)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName",
                        lambda *args: (str(target if len(prompts) == 1 else other_target), ""))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        left = window.new_document()
        wait_for(app, lambda: left._edit_loaded and left.edit_pending == 0)
        left._edit_command("insert", "left")
        wait_for(app, lambda: left.edit_pending == 0 and left.edit_dirty)
        right = window.new_document()
        wait_for(app, lambda: right._edit_loaded and right.edit_pending == 0)
        right._edit_command("insert", "right")
        wait_for(app, lambda: right.edit_pending == 0 and right.edit_dirty)
        window.set_split(True)
        wait_for(app, lambda: left.edit_pending == 0 and right.edit_pending == 0)
        assert not window.close()  # saving continues asynchronously
        wait_for(app, lambda: not window.isVisible())
        assert len(prompts) == 2
        assert target.read_bytes() == b"right"
        if save_both:
            assert other_target.read_bytes() == b"left"
        assert list(window.registry) == []
    finally:
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_failed_save_cancels_window_close_continuation(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Save)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    target = [tmp_path / "missing-directory" / "file.txt"]
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target[0]), ""))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        pane = window.new_document()
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        pane._edit_command("insert", "content")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert not window.close()
        wait_for(app, lambda: bool(warnings) and pane.edit_pending == 0 and not pane.edit_saving)
        assert window.isVisible() and pane.edit_dirty and window._close_after_save is None

        # A later ordinary save-on-tab-close must not close the whole window.
        target[0] = tmp_path / "file.txt"
        assert not window.close_tab(0)
        wait_for(app, lambda: window.tabs.count() == 0)
        app.processEvents()
        assert window.isVisible() and target[0].read_bytes() == b"content"
    finally:
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        window.close()
        window._registration_pool.shutdown(wait=True)
        for retired in window._retired:
            retired.pool.shutdown(wait=True)
            if retired.edit_controller is not None:
                retired.edit_controller.wait()


def test_cancelled_save_target_check_cancels_window_close_continuation(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Save)
    target = tmp_path / "file.txt"
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    entered, release = threading.Event(), threading.Event()
    original = window.registry.prepare_save

    def slow_prepare(path):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("target inspection did not resume")
        return original(path)

    window.show()
    try:
        pane = window.new_document()
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        pane._edit_command("insert", "content")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        monkeypatch.setattr(window.registry, "prepare_save", slow_prepare)
        assert not window.close()
        assert entered.wait(5)
        progress = window.findChild(QProgressDialog)
        assert progress is not None
        progress.canceled.emit()
        release.set()
        wait_for(app, lambda: not pane.edit_saving and pane.edit_pending == 0)
        assert window.isVisible() and pane.edit_dirty and window._close_after_save is None
        assert not target.exists()

        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        assert window.close_tab(0)
        app.processEvents()
        assert window.isVisible()
    finally:
        release.set()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        window.close()
        window._registration_pool.shutdown(wait=True)
        for retired in window._retired:
            retired.pool.shutdown(wait=True)
            if retired.edit_controller is not None:
                retired.edit_controller.wait()


def test_document_navigation_shortcuts_preserve_shift_selection(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.new_document()
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "alpha\nbeta")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 10)
        pane.edit_canvas.setFocus()
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Home,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 0)
        assert pane.edit_canvas.anchor == 10
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 10)
        assert pane.edit_canvas.anchor == 10
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 0)
        assert pane.edit_canvas.anchor == 0
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("original", [b"original", b"\xff\xfe" + "original".encode("utf-16-le")])
def test_large_clipboard_paste_copy_and_undo(tmp_path, monkeypatch, original):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "clipboard.txt"
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        text = "한글\n" * 150_000
        QApplication.clipboard().setText(text)
        pane._edit_command("select_all", None)
        pane._edit_command("paste", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        pane._edit_command("select_all", None)
        QApplication.clipboard().setText("")
        pane._edit_command("copy", None)
        wait_for(app, lambda: pane.edit_pending == 0 and QApplication.clipboard().text() == text)
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert pane.edit_controller._session.document.read(0, 20) == b"original"
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_large_paste_cleanup_failure_warns_but_remains_undoable(tmp_path, monkeypatch):
    from gavi_desktop import editing

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "cleanup.txt"
    path.write_bytes(b"original")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    original_tempdir = tempfile.TemporaryDirectory

    class CleanupFailure(original_tempdir):
        def cleanup(self):
            super().cleanup()
            raise OSError("simulated cleanup failure")

    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        monkeypatch.setattr(editing.tempfile, "TemporaryDirectory", CleanupFailure)
        pane._edit_command("select_all", None)
        pane._edit_command("insert", "x\n" * 530_000)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty and warnings)
        assert "simulated cleanup failure" in warnings[0]
        assert pane.edit_canvas.caret == 1_060_000
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b"x\n" * 530_000
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert pane.edit_controller._session.document.read(0, 20) == b"original"
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b"original"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_utf8_bom_stays_at_start_during_edit_and_select_all(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "bom.txt"
    path.write_bytes(b"\xef\xbb\xbfhello")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        assert pane.edit_canvas.caret == 3
        pane._edit_command("left", False)
        pane._edit_command("backspace", None)
        wait_for(app, lambda: pane.edit_pending == 0)
        assert pane.edit_canvas.caret == 3
        assert not pane.edit_dirty
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b"\xef\xbb\xbfXhello"
        pane._edit_command("select_all", None)
        pane._edit_command("insert", "new")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b"\xef\xbb\xbfnew"
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b"\xef\xbb\xbfXhello"
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_utf8_bom_edit_can_change_encoding_without_inserting_marker(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "bom.txt"
    path.write_bytes(b"\xef\xbb\xbfhello")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] == "인코딩 변경 저장" else QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("CP949", True))
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current_with_encoding()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert path.read_bytes() == b"Xhello"
        assert not errors
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert path.read_bytes() == b"hello"
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("ending", [b"\n", b"\r", b"\r\n"])
def test_enter_uses_document_line_ending(tmp_path, monkeypatch, ending):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    path.write_bytes(b"first" + ending + b"second")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        for _ in range(8):
            QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Return)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == ending * 8 + b"first" + ending + b"second"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_ime_replacement_is_undoable_and_saved(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "ime.txt"
    path.write_bytes("가😀나".encode())
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("goto", 7)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 7)
        event = QInputMethodEvent()
        event.setCommitString("한", -2, 2)
        QApplication.sendEvent(pane.edit_canvas, event)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert not errors
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        pane._edit_command("redo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == "가한나".encode()
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_existing_file_edit_save_and_reopen(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "existing.txt"
    path.write_bytes(b"abc\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.tabs.tabText(0).endswith(" *")
        assert path.read_bytes() == b"abc\n"
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == b"Xabc\n"
        assert window.tabs.tabText(0) == "existing.txt"
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert path.read_bytes() == b"Xabc\n"
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        assert window.close_tab(0)
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_new_document_close_cancel_then_save(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "new.txt"
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.new_document()
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "new")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
        assert not window.close_tab(0)
        assert window.tabs.count() == 1
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Save)
        monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(path), ""))
        assert not window.close_tab(0)
        wait_for(app, lambda: window.tabs.count() == 0)
        assert path.read_bytes() == b"new"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("length", [200_000, 1024 * 1024 + 17])
def test_long_line_end_and_fast_input_preserve_bytes(tmp_path, monkeypatch, length):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "long.txt"
    original = b"x" * length
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("document_end", False)
        for _ in range(30):
            pane._edit_command("insert", "z")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == original + b"z" * 30
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_long_line_wheel_moves_between_display_fragments(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "long-wheel.txt"
    path.write_bytes(b"x" * 200_000)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        assert pane.edit_canvas.page.lines[0].offsets[0] == 0
        pane._edit_command("wheel", 1)
        wait_for(app, lambda: pane.edit_pending == 0)
        assert pane.edit_canvas.page.lines[0].offsets[0] == 4096
        pane._edit_command("wheel", -1)
        wait_for(app, lambda: pane.edit_pending == 0)
        assert pane.edit_canvas.page.lines[0].offsets[0] == 0
        assert pane.edit_canvas.caret == 0
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_long_line_arrow_keys_move_display_rows_and_extend_selection(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "long-arrows.txt"
    path.write_bytes(b"x" * 200_000)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane.edit_canvas.setFocus()
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Down)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 4096)
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 8192)
        assert pane.edit_canvas.anchor == 4096
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Up, Qt.KeyboardModifier.ShiftModifier)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 4096)
        assert pane.edit_canvas.anchor == 4096
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le"])
def test_edit_newline_conversion_is_undoable_and_saves(tmp_path, monkeypatch, encoding):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    prefix = b"\xff\xfe" if encoding == "utf-16-le" else b""
    path = tmp_path / "source.txt"
    path.write_bytes(prefix + "one\r\ntwo\rthree\n".encode(encoding))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("LF", True))
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        assert window.normalize_current_newlines()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert not errors
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        pane._edit_command("redo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert path.read_bytes() == prefix + "one\ntwo\nthree\n".encode(encoding)
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("source_encoding,target_label,target_encoding", [
    ("utf-8", "UTF-16 BE", "utf-16-be"),
    ("utf-16-le", "UTF-8", "utf-8"),
])
def test_edit_save_with_encoding_preserves_undo_and_followup_saves(
        tmp_path, monkeypatch, source_encoding, target_label, target_encoding):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    prefix = b"\xff\xfe" if source_encoding == "utf-16-le" else b""
    target_prefix = b"\xfe\xff" if target_encoding == "utf-16-be" else b"\xef\xbb\xbf"
    path = tmp_path / "source.txt"
    path.write_bytes(prefix + "source".encode(source_encoding))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] in ("BOM", "인코딩 변경 저장") else QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: (target_label, True))
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current_with_encoding()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert not errors
        assert path.read_bytes() == target_prefix + "Xsource".encode(target_encoding)
        assert not pane.edit_dirty
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert not errors
        assert path.read_bytes() == target_prefix + "source".encode(target_encoding)
        pane._edit_command("redo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert path.read_bytes() == target_prefix + "Xsource".encode(target_encoding)
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_failed_edit_encoding_conversion_keeps_edits_and_original_format(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    path.write_bytes(b"source")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] == "인코딩 변경 저장" else QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: ("CP949", True))
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "😀")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current_with_encoding()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving and bool(errors))
        assert path.read_bytes() == b"source"
        assert pane.edit_dirty
        errors.clear()
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert path.read_bytes() == "😀source".encode()
        assert not errors
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("cancel", [False, True])
def test_save_as_target_inspection_does_not_block_ui(tmp_path, monkeypatch, cancel):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    target = tmp_path / "new.txt"
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    entered, release = threading.Event(), threading.Event()
    original = window.registry.prepare_save

    def slow_prepare(path):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("target inspection did not resume")
        return original(path)

    window.show()
    try:
        window.new_document()
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "test")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        monkeypatch.setattr(window.registry, "prepare_save", slow_prepare)
        assert window.save_current(True)
        wait_for(app, entered.is_set)
        ticks = []
        QTimer.singleShot(10, lambda: ticks.append(True))
        wait_for(app, lambda: bool(ticks))
        assert pane.edit_saving and pane.edit_pending and not target.exists()
        assert not window.close_tab(window.tabs.currentIndex())
        assert window.tabs.currentWidget() is pane
        if cancel:
            progress = window.findChild(QProgressDialog)
            assert progress is not None
            wait_for(app, progress.isVisible)
            progress.canceled.emit()
        release.set()
        wait_for(app, lambda: not pane.edit_saving and pane.edit_pending == 0)
        if cancel:
            assert not target.exists() and pane.edit_dirty
        else:
            assert target.read_bytes() == b"test" and not pane.edit_dirty
    finally:
        release.set()
        assert window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()
        app.processEvents()


def test_save_as_existing_file_refuses_overwrite_and_keeps_dirty(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source = tmp_path / "source.txt"
    target = tmp_path / "target.txt"
    source.write_bytes(b"source")
    target.write_bytes(b"target")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No
                        if args[1] == "덮어쓰기" else QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current(True)
        wait_for(app, lambda: not pane.edit_saving and pane.edit_pending == 0)
        assert not errors
        assert pane.edit_dirty
        assert source.read_bytes() == b"source"
        assert target.read_bytes() == b"target"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "cp949"])
def test_save_as_confirmed_overwrite_tracks_target_and_preserves_undo(tmp_path, monkeypatch, encoding):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, target = tmp_path / "source.txt", tmp_path / "target.txt"
    prefix = b"\xff\xfe" if encoding == "utf-16-le" else b""
    source.write_bytes(prefix + "source".encode(encoding))
    target.write_bytes(b"old target")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] == "덮어쓰기" else QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        if encoding == "cp949":
            pane.reader.view_encoding = "cp949"
            pane._manual_encoding = True
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current(True)
        wait_for(app, lambda: not pane.edit_saving and pane.edit_pending == 0)
        assert not errors
        assert target.read_bytes() == prefix + "Xsource".encode(encoding)
        assert source.read_bytes() == prefix + "source".encode(encoding)
        assert not pane.edit_dirty
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: not pane.edit_saving and pane.edit_pending == 0)
        assert target.read_bytes() == prefix + "source".encode(encoding)
        assert not errors
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_encoded_save_as_cleanup_warning_keeps_saved_document_and_undo(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, target = tmp_path / "source.txt", tmp_path / "new.txt"
    source.write_bytes(b"\xff\xfe" + "original".encode("utf-16-le"))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    original_unlink = Path.unlink

    def fail_staging_cleanup(item, *args, **kwargs):
        if item.name.startswith(".gavi-encoded-save-"):
            raise PermissionError("simulated cleanup failure")
        return original_unlink(item, *args, **kwargs)

    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_staging_cleanup)
            assert window.save_current(True)
            wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving and warnings)
        assert "simulated cleanup failure" in warnings[0]
        assert not pane.edit_dirty
        assert target.read_bytes() == b"\xff\xfe" + "Xoriginal".encode("utf-16-le")
        assert next(iter(window.registry)).path == target.resolve()
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert target.read_bytes() == b"\xff\xfe" + "original".encode("utf-16-le")
        assert source.read_bytes() == b"\xff\xfe" + "original".encode("utf-16-le")
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_utf8_save_as_cleanup_warning_registers_saved_path(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, target = tmp_path / "source.txt", tmp_path / "new.txt"
    source.write_bytes(b"original")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append((args[1], args[2])))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        document = pane.edit_controller._session.document

        class WarnOnSave:
            def __getattr__(self, name):
                return getattr(document, name)

            def save(self, *args):
                document.save(*args)
                return "simulated native cleanup warning"

        pane.edit_controller._session.document = WarnOnSave()
        assert window.save_current(True)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving and warnings)
        assert warnings == [("임시 파일 정리", "simulated native cleanup warning")]
        assert not pane.edit_dirty and target.read_bytes() == b"Xoriginal"
        assert source.read_bytes() == b"original"
        assert next(iter(window.registry)).path == target.resolve()
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert pane.edit_controller._session.document.read(0, 20) == b"original"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_save_as_refuses_file_created_after_target_inspection(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, target = tmp_path / "source.txt", tmp_path / "target.txt"
    source.write_bytes(b"source")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    original_prepare = window.registry.prepare_save
    calls = []

    def create_before_save(path):
        calls.append(path)
        if len(calls) == 2:
            target.write_bytes(b"external")
        return original_prepare(path)

    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        monkeypatch.setattr(window.registry, "prepare_save", create_before_save)
        assert window.save_current(True)
        wait_for(app, lambda: bool(errors) and not pane.edit_saving)
        assert target.read_bytes() == b"external"
        assert source.read_bytes() == b"source"
        assert pane.edit_dirty
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_overwrite_rejects_target_open_in_another_tab(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, target = tmp_path / "source.txt", tmp_path / "target.txt"
    source.write_bytes(b"source")
    target.write_bytes(b"target")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes
                        if args[1] == "덮어쓰기" else QMessageBox.StandardButton.Discard)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    window.show()
    try:
        window.open_file(target)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 2 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current(True)
        wait_for(app, lambda: bool(errors) and not pane.edit_saving)
        assert target.read_bytes() == b"target"
        assert source.read_bytes() == b"source"
        assert pane.edit_dirty
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_overwrite_rejects_replacement_after_confirmation(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, target = tmp_path / "source.txt", tmp_path / "target.txt"
    source.write_bytes(b"source")
    target.write_bytes(b"target")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))

    def answer(*args):
        if args[1] == "덮어쓰기":
            target.write_bytes(b"new external content")
            return QMessageBox.StandardButton.Yes
        return QMessageBox.StandardButton.Discard

    monkeypatch.setattr(QMessageBox, "question", answer)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current(True)
        wait_for(app, lambda: bool(errors) and not pane.edit_saving)
        assert target.read_bytes() == b"new external content"
        assert source.read_bytes() == b"source"
        assert pane.edit_dirty
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_drop_on_modified_pane_opens_new_tab_without_discarding(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    monkeypatch.setattr(window, "_choose_open_mode", lambda: "read")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(first)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(second))])
        event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pane.dropEvent(event)
        wait_for(app, lambda: window.tabs.count() == 2)
        assert pane.edit_dirty
        assert first.read_bytes() == b"first"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_drop_multiple_files_on_modified_pane_opens_tabs(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    paths = [tmp_path / f"{name}.txt" for name in ("first", "second", "third")]
    for path in paths:
        path.write_text(path.stem, encoding="utf-8")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    monkeypatch.setattr(window, "_choose_open_mode", lambda: "read")
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(paths[0])
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path)) for path in paths[1:]])
        drag = QDragEnterEvent(QPoint(10, 10), Qt.DropAction.CopyAction, mime,
                               Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pane.dragEnterEvent(drag)
        assert drag.isAccepted()
        event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        pane.dropEvent(event)
        wait_for(app, lambda: window.tabs.count() == 3)
        assert event.isAccepted()
        assert pane.edit_dirty
        assert paths[0].read_text(encoding="utf-8") == "first"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_edit_wheel_moves_view_not_caret_and_input_returns_to_caret(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "lines.txt"
    path.write_bytes(b"".join(f"{i:04d}\n".encode() for i in range(500)))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        canvas = pane.edit_canvas
        for _ in range(4):
            event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, -30),
                                Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                                Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(canvas.viewport(), event)
        expected = max(1, QApplication.wheelScrollLines())
        wait_for(app, lambda: pane.edit_pending == 0 and canvas.page.lines[0].text == f"{expected:04d}")
        assert canvas.caret == 0
        assert canvas._caret_rect() is None
        QTest.keyClicks(canvas, "X")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert canvas.page.lines[0].text == "X0000"
        assert canvas.caret == 1
        canvas.verticalScrollBar().setValue(1_000_000)
        wait_for(app, lambda: pane.edit_pending == 0 and canvas.page.at_end)
        assert any(line.text == "0499" for line in canvas.page.lines)
        assert canvas.caret == 1
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_edit_rapid_wheel_and_performance_overlay(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "wheel.txt"
    path.write_bytes(b"".join(f"{i:04d}\n".encode() for i in range(600)))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane.toggle_performance()
        assert pane.performance.enabled
        for _ in range(100):
            pane._edit_command("wheel", 3)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.page.lines[0].text == "0300")
        app.processEvents()
        assert pane.edit_canvas.caret == 0
        assert pane.performance.snapshot()["samples"]["paint_ms"] is not None
        assert pane.performance.snapshot()["counts"]["cache_hits"] is None
        pane.toggle_performance()
        assert not pane.performance.enabled
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("encoding,bom", [("cp949", b"")])
def test_ambiguous_korean_encoding_requires_manual_selection(tmp_path, monkeypatch, encoding, bom):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / f"{encoding}.txt"
    original = bom + "한글 문서".encode(encoding)
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: bool(errors) and pane.edit_controller is None)
        assert pane.edit_canvas is None
        assert "읽기 전용" in pane.statusBar().currentMessage()
        assert path.read_bytes() == original
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()
            for controller in pane._retired_edit_controllers:
                controller.wait()


def test_ambiguous_utf8_and_cp949_does_not_open_for_edit(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "ambiguous.txt"
    path.write_bytes(b"\xc2\x81")
    app = QApplication.instance() or QApplication([])
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: bool(errors) and pane.edit_controller is None)
        assert path.read_bytes() == b"\xc2\x81"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            for controller in pane._retired_edit_controllers:
                controller.wait()


def test_export_encoded_copy_keeps_original_document_modified(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "copy.txt"
    choices = iter([("UTF-16 BE", True), ("LF", True)])
    monkeypatch.setattr("gavi_desktop.app.QInputDialog.getItem", lambda *args: next(choices))
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(path), ""))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.new_document()
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "한글\r\n끝")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.export_current()
        wait_for(app, lambda: pane.edit_pending == 0 and path.exists())
        assert path.read_bytes() == b"\xfe\xff" + "한글\n끝".encode("utf-16-be")
        assert pane.edit_dirty
        assert next(iter(window.registry)).path is None
    finally:
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("editable", [False, True])
def test_export_cleanup_warning_preserves_success_and_source(tmp_path, monkeypatch, editable):
    from gavi_desktop.encoding import ExportProgress

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    source, target = tmp_path / "source.txt", tmp_path / "copy.txt"
    source.write_bytes(b"original")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    messages, results = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append((args[1], args[2])))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    original_unlink = os.unlink

    def fail_staging_cleanup(path, *args, **kwargs):
        if Path(path).name.startswith(".gavi-export-"):
            raise PermissionError("simulated cleanup failure")
        return original_unlink(path, *args, **kwargs)

    window.show()
    try:
        window.open_file(source)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        if editable:
            pane.begin_edit()
            wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
            pane._edit_command("insert", "X")
            wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        pane.edit_exported.connect(lambda path, error: results.append((path, error)))
        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", fail_staging_cleanup)
            export = pane.export_edit if editable else pane.export_readonly
            assert export(target, "utf-16-le", True, None, ExportProgress())
            wait_for(app, lambda: pane.edit_pending == 0 and results and messages)
        assert results == [(target, None)]
        assert messages[0][0] == "임시 파일 정리"
        assert "simulated cleanup failure" in messages[0][1]
        assert target.read_bytes() == b"\xff\xfe" + ("Xoriginal" if editable else "original").encode("utf-16-le")
        assert source.read_bytes() == b"original"
        if editable:
            assert pane.edit_dirty
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_invalid_utf8_beyond_sample_cannot_overwrite_original(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "late-invalid.txt"
    original = b"a" * (64 * 1024) + b"\xff"
    path.write_bytes(original)
    app = QApplication.instance() or QApplication([])
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "x")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert window.save_current()
        wait_for(app, lambda: bool(errors) and pane.edit_pending == 0)
        assert pane.edit_dirty
        assert path.read_bytes() == original
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_save_rejects_replacement_with_same_size_and_timestamp(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "source.txt"
    path.write_bytes(b"original")
    app = QApplication.instance() or QApplication([])
    errors = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: errors.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("insert", "x")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        original_stat = path.stat()
        other = tmp_path / "replacement.txt"
        other.write_bytes(b"external")
        os.utime(other, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        if sys.platform == "win32":
            import ctypes

            replace_file = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
            replace_file.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                     ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
            replace_file.restype = ctypes.c_int
            if not replace_file(str(path), str(other), None, 0, None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.replace(other, path)
        assert path.stat().st_mtime_ns == original_stat.st_mtime_ns
        assert window.save_current()
        wait_for(app, lambda: bool(errors) and pane.edit_pending == 0)
        assert pane.edit_dirty
        assert path.read_bytes() == b"external"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_edit_status_tracks_cursor_line_and_column_after_undo(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"\xef\xbb\xbf" + "가\r\n나\r끝\n".encode())
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_command("document_end", False)
        wait_for(app, lambda: "4줄 1열" in pane.statusBar().currentMessage())
        wait_for(app, lambda: "줄바꿈 혼합" in pane.statusBar().currentMessage())
        wait_for(app, lambda: pane.edit_canvas.top_line is not None)
        assert pane.edit_canvas.visible_line_labels()[:4] == ("1", "2", "3", "4")
        pane._edit_command("insert", "x😀")
        wait_for(app, lambda: "4줄 3열" in pane.statusBar().currentMessage())
        pane._edit_command("undo", None)
        wait_for(app, lambda: "4줄 1열" in pane.statusBar().currentMessage())
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_edit_line_numbers_follow_viewport_without_moving_caret(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "lines.txt"
    lines = [f"row{i:04d}\n".encode() for i in range(250)]
    path.write_bytes(b"".join(lines))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane._edit_seek(sum(map(len, lines[:100])))
        wait_for(app, lambda: pane.edit_canvas.top_line == 101)
        assert pane.edit_canvas.visible_line_labels()[:3] == ("101", "102", "103")
        assert pane.edit_canvas.caret == 0
        # The top line number comes with the page; the caret status follows from the worker.
        wait_for(app, lambda: "1줄 1열" in pane.statusBar().currentMessage())
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        top = pane.edit_canvas.page.lines[0].offsets[0]
        pane._edit_select(top + 3, top + 3, pane.edit_canvas.page.revision)
        wait_for(app, lambda: pane.edit_canvas.caret == top + 3)
        observed = []
        pane.edit_controller.updated.connect(lambda *args: observed.append(pane.edit_canvas.top_line))
        QTest.keyClicks(pane.edit_canvas, "abc")
        wait_for(app, lambda: pane.edit_pending == 0 and len(observed) == 3)
        assert observed == [101, 101, 101]
        wait_for(app, lambda: "101줄 7열" in pane.statusBar().currentMessage())
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_edit_newline_format_scans_past_sample_and_updates_after_edit(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"a\r\n" * 30000 + b"tail\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        wait_for(app, lambda: pane._newline_value == ("혼합", True))
        assert "줄바꿈 혼합 (표본)" not in pane.statusBar().currentMessage()
        pane._edit_command("document_end", False)
        wait_for(app, lambda: pane.edit_pending == 0)
        pane._edit_command("backspace", None)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        wait_for(app, lambda: pane._newline_value == ("CRLF", True))
        assert "줄바꿈 CRLF" in pane.statusBar().currentMessage()
        assert "(표본)" not in pane.statusBar().currentMessage()
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_newline_scan_discards_stale_revision_after_edit(tmp_path, monkeypatch):
    from gavi_desktop import newline_scan

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "source.txt"
    path.write_bytes(b"a\r\n" * 30000)
    entered = threading.Event()
    release = threading.Event()
    original_scan = newline_scan.NewlineScanner.scan

    def delayed(self, cancelled=lambda: False, progress=lambda *_args: None):
        if self.revision == 0:
            entered.set()
            assert release.wait(5)
        return original_scan(self, cancelled, progress)

    monkeypatch.setattr(newline_scan.NewlineScanner, "scan", delayed)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        wait_for(app, entered.is_set)
        pane._edit_command("document_end", False)
        wait_for(app, lambda: pane.edit_pending == 0)
        pane._edit_command("insert", "\n")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        release.set()
        wait_for(app, lambda: pane._newline_value == ("혼합", True))
        assert "줄바꿈 혼합" in pane.statusBar().currentMessage()
    finally:
        release.set()
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_escape_key_does_not_insert_control_character(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.new_document()
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane.edit_canvas.setFocus()
        QTest.keyClicks(pane.edit_canvas, "abc")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 3)
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Escape)
        app.processEvents()
        wait_for(app, lambda: pane.edit_pending == 0)
        assert pane.edit_controller._session.document.read(0, 10) == b"abc"
        assert "\x1b" not in pane.edit_canvas.page.lines[0].text
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


@pytest.mark.parametrize("editable", [False, True])
def test_find_next_matches_case_option_and_confirms_wrap(tmp_path, monkeypatch, editable):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"Alpha\nALPHA\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    prompts = []

    def answer(*args):
        prompts.append(args[2])
        return [QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Ok][len(prompts) - 1]

    monkeypatch.setattr(QMessageBox, "question", answer)
    try:
        window.open_file(path)
        wait_for(app, lambda: window.current_session() is not None and window.current_session().first_page)
        pane = window.current_session()
        if editable:
            pane.begin_edit()
            wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())

        def match_end():
            return pane.edit_canvas.caret if editable else pane._search_next

        dialog = window.show_find_dialog()
        assert dialog.match_case.isChecked()
        dialog.find_edit.setText("alpha")
        dialog.find_next_button.click()
        wait_for(app, lambda: "검색 결과가 없습니다" in dialog.status_label.text())
        assert not prompts
        dialog.match_case.setChecked(False)
        dialog.find_next_button.click()
        wait_for(app, lambda: match_end() == 5)
        dialog.find_next_button.click()
        wait_for(app, lambda: match_end() == 11)
        dialog.close()
        window.find_next()
        wait_for(app, lambda: len(prompts) == 1)
        assert match_end() == 11
        window.find_next()
        wait_for(app, lambda: match_end() == 5 and len(prompts) == 2)
        assert all("처음부터" in prompt for prompt in prompts)

        dialog = window.show_find_dialog()
        assert not dialog.match_case.isChecked()
        dialog.select_all_button.click()
        wait_for(app, lambda: "2개 일치" in dialog.status_label.text())
        if editable:
            copied = []
            pane.edit_controller.copied.connect(copied.append)
            pane._edit_command("copy", None)
            wait_for(app, lambda: pane.edit_pending == 0)
            assert copied == ["Alpha\nALPHA"]
    finally:
        if window._find_dialog is not None:
            window._find_dialog.close()
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_find_replace_dialog_select_all_and_replace_operations(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    path = tmp_path / "replace.txt"
    path.write_bytes(b"\xef\xbb\xbffoo bar foo\nbaz foo\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        dialog = window.show_find_dialog()
        assert dialog is not None and dialog.isVisible()
        dialog.find_edit.setText("foo")

        # Select All in read-only mode highlights matches and reports count.
        dialog.select_all_button.click()
        wait_for(app, lambda: pane.viewer.highlight_pattern == "foo")
        assert "3" in dialog.status_label.text()
        QTest.keyClick(pane.viewer, Qt.Key.Key_Escape)
        assert pane.viewer.highlight_pattern == ""

        # Enter edit mode and test Select All + Copy + Escape.
        pane.begin_edit()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        dialog.select_all_button.click()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.highlight_pattern == "foo")
        assert "3" in dialog.status_label.text()
        QApplication.clipboard().setText("")
        pane._edit_command("copy", None)
        wait_for(app, lambda: pane.edit_pending == 0 and QApplication.clipboard().text() == "foo\nfoo\nfoo")
        QTest.keyClick(pane.edit_canvas, Qt.Key.Key_Escape)
        assert pane.edit_canvas.highlight_pattern == ""

        # Replace one: first click selects the first match (or replaces if already selected),
        # then replaces and advances to the next match.
        pane._edit_command("document_home", False)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 3)
        dialog.find_next_button.click()
        wait_for(app, lambda: pane.edit_pending == 0 and (pane.edit_canvas.anchor, pane.edit_canvas.caret) == (3, 6))
        dialog.replace_edit.setText("QUX")
        dialog.replace_button.click()
        wait_for(app, lambda: pane.edit_pending == 0 and (pane.edit_canvas.anchor, pane.edit_canvas.caret) == (11, 14))
        assert pane.edit_controller._session.document.read(0, 40) == b"\xef\xbb\xbfQUX bar foo\nbaz foo\n"

        # Replace All replaces remaining matches in a single undoable step while preserving UTF-8 BOM.
        dialog.replace_all_button.click()
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving)
        assert pane.edit_controller._session.document.read(0, 40) == b"\xef\xbb\xbfQUX bar QUX\nbaz QUX\n"
        assert "2" in dialog.status_label.text()

        # Single undo restores the state right before Replace All; second undo restores original.
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0)
        assert pane.edit_controller._session.document.read(0, 40) == b"\xef\xbb\xbfQUX bar foo\nbaz foo\n"
        pane._edit_command("undo", None)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        assert pane.edit_controller._session.document.read(0, 40) == b"\xef\xbb\xbffoo bar foo\nbaz foo\n"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_replace_jobs_do_not_overlap_and_report_cancellation(monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop.encoding import ExportProgress
    from gavi_desktop.i18n import tr

    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.new_document()
        pane = window.tabs.currentWidget()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane.edit_canvas.setFocus()
        QTest.keyClicks(pane.edit_canvas, "foo foo foo")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 11)
        document = pane.edit_controller._session.document
        statuses = []
        pane.search_status_changed.connect(statuses.append)

        # Replace All cannot start while a single replace is still queued, so
        # the single replace can never release Replace All's lock.
        pane._edit_command("document_home", False)
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == 0)
        assert pane.replace_one("foo", "X")
        assert not pane.replace_all("foo", "Z")
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_replacing)
        assert document.read(0, 20) == b"X foo foo"

        # A cancelled Replace All reports cancellation, not "no match".
        control = ExportProgress()
        control.cancel()
        assert pane.replace_all("foo", "Z", control, None)
        wait_for(app, lambda: pane.edit_pending == 0 and not pane.edit_saving and not pane.edit_replacing)
        assert statuses[-1] == tr("바꾸기를 취소했습니다.")
        assert document.read(0, 20) == b"X foo foo"

        # A replace whose look-ahead search is cancelled still publishes and reports it.
        controller = pane.edit_controller
        finished = []
        controller.replace_finished.connect(lambda *args: finished.append(args))
        controller._session.select(2, 5)
        cancelled = threading.Event()
        cancelled.set()
        controller._submit(controller._replace_one, "foo", "Y", cancelled)
        wait_for(app, lambda: bool(finished))
        assert finished[-1] == (1, None, None)
        assert document.read(0, 20) == b"X Y foo"

        # Table view: the warning comes first and no progress dialog is created.
        def no_progress(*args):
            raise AssertionError("progress dialog created")

        monkeypatch.setattr(app_module, "QProgressDialog", no_progress)
        warnings.clear()
        pane.csv_view = object()
        try:
            assert not window.replace_all_current("foo", "Z")
        finally:
            pane.csv_view = None
        assert len(warnings) == 1
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_double_click_detaches_unsaved_new_document_and_rebinds_window_signals(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    target = tmp_path / "detached-unsaved.txt"
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        unsaved = window.new_document()
        wait_for(app, lambda: unsaved.edit_pending == 0 and unsaved.edit_canvas.isEnabled())
        QTest.keyClicks(unsaved.edit_canvas, "unsaved")
        wait_for(app, lambda: unsaved.edit_pending == 0 and unsaved.edit_dirty)
        assert window.tabs.tabText(0).endswith(" *")

        other = window.new_document()
        wait_for(app, lambda: other.edit_pending == 0 and other.edit_canvas.isEnabled())

        bar = window.tabs.tabBar()
        QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(0).center())
        app.processEvents()

        others = [editor for editor in window.workspace.windows if editor is not window]
        assert len(others) == 1
        detached = others[0]
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [other]
        assert [detached.tabs.widget(i) for i in range(detached.tabs.count())] == [unsaved]
        assert unsaved.edit_dirty and detached.tabs.tabText(0).endswith(" *")

        # Close the original window first; the detached unsaved tab must keep working cleanly.
        assert window.close()
        window._registration_pool.shutdown(wait=True)

        QTest.keyClicks(unsaved.edit_canvas, "!")
        wait_for(app, lambda: unsaved.edit_pending == 0 and unsaved.edit_dirty)
        monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
        assert detached.save_current(True)
        wait_for(app, lambda: unsaved.edit_pending == 0 and not unsaved.edit_dirty)
        assert target.read_bytes() == b"unsaved!"
        assert detached.tabs.tabText(0) == target.name
        assert detached.tabs.tabToolTip(0) == str(target.resolve())

        # Save-on-close uses edit_close_ready, which must now close the tab in the detached window.
        QTest.keyClicks(unsaved.edit_canvas, "?")
        wait_for(app, lambda: unsaved.edit_pending == 0 and unsaved.edit_dirty)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Save)
        assert not detached.close_tab(0)
        wait_for(app, lambda: detached.tabs.count() == 0)
        assert target.read_bytes() == b"unsaved!?"
    finally:
        for editor in list(window.workspace.windows) + [window]:
            editor.close()
            editor._registration_pool.shutdown(wait=True)
            for pane in editor._retired:
                pane.pool.shutdown(wait=True)
                if pane.edit_controller is not None:
                    pane.edit_controller.wait()


def test_moving_an_edited_tab_to_another_window_keeps_changes_and_undo(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    app = QApplication.instance() or QApplication([])
    left = EditorWindow()
    right = EditorWindow(left.workspace)
    left.show()
    right.show()
    try:
        left.new_document()
        stays = left.tabs.currentWidget()
        left.new_document()
        pane = left.tabs.currentWidget()
        wait_for(app, lambda: stays.edit_pending == 0 and pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "abc")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert left.move_session_to_window(pane, right)
        assert [left.tabs.widget(i) for i in range(left.tabs.count())] == [stays]
        assert right.tabs.currentWidget() is pane and pane.edit_dirty
        assert right.tabs.tabText(0).endswith(" *")
        # The undo history came along: undoing in the new window reaches the unmodified state.
        for _ in range(5):
            if not pane.edit_dirty:
                break
            right._edit_current("undo")
            wait_for(app, lambda: pane.edit_pending == 0)
        assert not pane.edit_dirty and not right.tabs.tabText(0).endswith(" *")
        # Modification signals now update the new window's tab.
        QTest.keyClicks(pane.edit_canvas, "Z")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert right.tabs.tabText(0).endswith(" *")
    finally:
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        for window in (left, right):
            window.close()
            window._registration_pool.shutdown(wait=True)
            for retired in window._retired:
                retired.pool.shutdown(wait=True)
                if retired.edit_controller is not None:
                    retired.edit_controller.wait()
