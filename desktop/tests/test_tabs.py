import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop.app import EditorWindow, Window
from gavi_desktop.documents import RegistrationDeferred
from PySide6.QtCore import QEvent, QMargins, QPoint, QRect, Qt, QTimer
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QToolBar


def wait_for(app, predicate):
    deadline = time.monotonic() + 5
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def test_main_opens_multiple_command_line_files(tmp_path):
    first = tmp_path / "한글 파일.txt"
    second = tmp_path / "second file.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    script = r'''
import json
import sys
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from gavi_desktop import app

original = app.EditorWindow
class TestWindow(original):
    def show(self):
        super().show()
        QTimer.singleShot(0, self.select_mode)
        self.test_timer = QTimer(self)
        self.test_timer.timeout.connect(self.check_ready)
        self.test_timer.start(10)
        QTimer.singleShot(10000, self.timeout)

    def select_mode(self):
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, QMessageBox):
            for button in dialog.buttons():
                if button.text() == "읽기 모드":
                    print("ASKED", flush=True)
                    button.click()
                    return

    def timeout(self):
        print("TIMEOUT", self.tabs.count(), [(self.tabs.widget(i).first_page,
              self.tabs.widget(i).viewer.lines) for i in range(self.tabs.count())], flush=True)
        self.close()

    def check_ready(self):
        if self.tabs.count() != 2:
            return
        panes = [self.tabs.widget(i) for i in range(self.tabs.count())]
        if not all(pane.viewer.lines for pane in panes):
            return
        self.test_timer.stop()
        print(json.dumps(sorted(pane.viewer.lines[0] for pane in panes)), flush=True)
        self.close()

app.EditorWindow = TestWindow
sys.exit(app.main())
'''
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(Path(__file__).resolve().parents[1] / "src"),
                                                       env.get("PYTHONPATH"))))
    result = subprocess.run([sys.executable, "-c", script, str(first), str(second)],
                            env=env, capture_output=True, text=True, timeout=20, check=False)
    assert result.returncode == 0, result.stderr
    assert "ASKED" in result.stdout
    assert '["first", "second"]' in result.stdout


def test_hidden_tab_first_paint_keeps_completed_index_status(tmp_path):
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first\n", encoding="utf-8")
    second.write_text("second\n", encoding="utf-8")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(first)
        window.open_file(second)
        wait_for(app, lambda: window.tabs.count() == 2)
        window.tabs.setCurrentIndex(1)
        pane = window.tabs.widget(0)
        wait_for(app, lambda: bool(pane.viewer.lines))
        wait_for(app, lambda: "indexed" in pane.statusBar().currentMessage() or
                 "인덱싱 완료" in pane.statusBar().currentMessage())
        assert not pane.first_page
        message = pane.statusBar().currentMessage()
        window.tabs.setCurrentWidget(pane)
        wait_for(app, lambda: pane.first_page)
        assert pane.statusBar().currentMessage() == message
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


def test_hidden_first_page_does_not_report_wait_as_render_time():
    app = QApplication.instance() or QApplication([])
    pane = Window()
    try:
        pane.open_started = time.perf_counter() - 60
        pane._first_page_hidden = True
        pane._painted()
        assert "첫 화면" not in pane.statusBar().currentMessage()
        assert "인덱싱 중" in pane.statusBar().currentMessage()
    finally:
        pane.close()
        pane.pool.shutdown(wait=True)
        app.processEvents()


def test_toolbar_reuses_working_menu_actions(monkeypatch):
    app = QApplication.instance() or QApplication([])
    calls = []
    monkeypatch.setattr(EditorWindow, "new_document", lambda self: calls.append("new"))
    monkeypatch.setattr(EditorWindow, "open_dialog", lambda self: calls.append("open"))
    monkeypatch.setattr(EditorWindow, "save_current", lambda self, flag: calls.append(("save", flag)))
    monkeypatch.setattr(EditorWindow, "_edit_current", lambda self, cmd: calls.append(cmd))
    monkeypatch.setattr(EditorWindow, "_call_current", lambda self, cmd: calls.append(cmd))
    monkeypatch.setattr(EditorWindow, "_table_current", lambda self, sep: calls.append(sep))
    monkeypatch.setattr(EditorWindow, "toggle_markdown_current", lambda self: calls.append("markdown"))
    monkeypatch.setattr(EditorWindow, "find_current", lambda self: calls.append("find"))
    window = EditorWindow()
    try:
        toolbar = window.findChild(QToolBar, "mainToolbar")
        assert toolbar is not None
        window.resize(1100, 500)
        window.show()
        app.processEvents()
        actions = [action for action, _ in window._toolbar_icons]
        menu_actions = [action for menu in window.menuBar().actions() for action in menu.menu().actions()]
        assert all(action in menu_actions for action in actions)
        for action in actions:
            shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            if shortcut:
                assert shortcut in toolbar.widgetForAction(action).toolTip()
        # An expanding spacer pushes the right-side controls to the right edge.
        redo_right = toolbar.widgetForAction(actions[4]).geometry().right()
        assert toolbar.widgetForAction(window.split_action).x() - redo_right > 60
        assert toolbar.widgetForAction(actions[-1]).geometry().right() > toolbar.width() - 20
        assert window._table_action.iconText() == "표 보기"
        window._table_action.setEnabled(True)
        window.markdown_action.setEnabled(True)
        for action in actions:
            action.trigger()
        assert calls == ["new", "open", ("save", False), "undo", "redo", "show_text", b"auto", "markdown", "find"]
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)


def test_independent_tabs_duplicate_and_close(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_bytes(b"a\nb\nc\n")
    second.write_bytes(b"one\ntwo\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(first)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        first_view = window.tabs.currentWidget()
        first_view.seek(2)
        wait_for(app, lambda: first_view.viewer.offset == 2)
        window.open_file(second)
        wait_for(app, lambda: window.tabs.count() == 2 and window.tabs.currentWidget().first_page)
        second_view = window.tabs.currentWidget()
        assert second_view.viewer.lines == ("one", "two")
        window.open_file(first)
        wait_for(app, lambda: window.tabs.currentWidget() is first_view)
        assert window.tabs.count() == 2
        assert first_view.viewer.offset == 2
        QTest.keyClick(window, Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert window.tabs.currentWidget() is second_view
        window.close_tab(window.tabs.currentIndex())
        assert window.tabs.count() == 1
        assert window.tabs.currentWidget() is first_view
        wait_for(app, lambda: not window._retired)
        window.open_file(second)
        wait_for(app, lambda: window.tabs.count() == 2 and window.tabs.currentWidget().first_page)
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for session in window._retired:
            session.pool.shutdown(wait=True)


def test_ctrl_tab_and_ctrl_shift_tab_switch_from_viewer_focus(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        for index in range(3):
            path = tmp_path / f"{index}.txt"
            path.write_text(str(index), encoding="utf-8")
            window.open_file(path)
            wait_for(app, lambda index=index: window.tabs.count() == index + 1 and
                     window.tabs.currentWidget().first_page)
        window.tabs.setCurrentIndex(1)
        viewer = window.tabs.currentWidget().viewer
        viewer.setFocus()
        QTest.keyClick(viewer, Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert window.tabs.currentIndex() == 2
        viewer = window.tabs.currentWidget().viewer
        viewer.setFocus()
        QTest.keyClick(viewer, Qt.Key.Key_Backtab,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        app.processEvents()
        assert window.tabs.currentIndex() == 1
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for session in window._retired:
            session.pool.shutdown(wait=True)


def test_missing_file_does_not_create_tab(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    errors = []
    monkeypatch.setattr("gavi_desktop.app.QMessageBox.warning", lambda *args: errors.append(args))
    try:
        window.open_file(tmp_path / "missing")
        wait_for(app, lambda: bool(errors))
        assert window.tabs.count() == 0
        assert list(window.registry) == []
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)


def test_close_waits_for_inflight_read_before_disposing_session(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    path = tmp_path / "slow.txt"
    path.write_bytes(b"data\n")
    entered = threading.Event()
    release = threading.Event()
    original = app_module.read_viewport

    def delayed(*args):
        entered.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    monkeypatch.setattr(app_module, "read_viewport", delayed)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path)
        wait_for(app, entered.is_set)
        session = window.tabs.currentWidget()
        window.close_tab(0)
        assert window.tabs.count() == 0
        window._cleanup_retired()
        assert session in window._retired
        release.set()
        wait_for(app, lambda: not window._retired)
    finally:
        release.set()
        window.close()
        window._registration_pool.shutdown(wait=True)
        for session in window._retired:
            session.pool.shutdown(wait=True)


def test_open_failure_removes_registered_document(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module

    path = tmp_path / "unreadable.txt"
    path.write_bytes(b"x")
    errors = []

    def fail(*args):
        raise OSError("open failed")

    monkeypatch.setattr(app_module, "file_reader", fail)
    monkeypatch.setattr(app_module.QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    try:
        window.open_file(path)
        wait_for(app, lambda: bool(errors) and window.tabs.count() == 0)
        assert list(window.registry) == []
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for session in window._retired:
            session.pool.shutdown(wait=True)


def test_new_document_and_duplicate_file_across_windows(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    path = tmp_path / "shared.txt"
    path.write_bytes(b"shared\n")
    app = QApplication.instance() or QApplication([])
    first = EditorWindow()
    first.show()
    second = first.new_window()
    try:
        first.new_document()
        assert first.tabs.count() == 1
        new_session = first.tabs.currentWidget()
        assert new_session.viewer.lines == ("",)
        if new_session.edit_controller is not None:
            wait_for(app, lambda: new_session.edit_pending == 0)
        first.open_file(path)
        wait_for(app, lambda: first.tabs.count() == 2 and first.tabs.currentWidget().first_page)
        shared = first.tabs.currentWidget()
        first.tabs.setCurrentIndex(0)
        second.open_file(path)
        wait_for(app, lambda: first.tabs.currentWidget() is shared)
        assert second.tabs.count() == 0
        first.close_tab(first.tabs.indexOf(shared))
        second.open_file(path)
        wait_for(app, lambda: second.tabs.count() == 1 and second.tabs.currentWidget().first_page)
        assert len(list(first.registry)) == 2
    finally:
        for window in (first, second):
            window.close()
            window._registration_pool.shutdown(wait=True)
            for session in window._retired:
                session.pool.shutdown(wait=True)


def test_startup_blank_tab_is_replaced_by_first_opened_file_only_while_untouched(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    broken = tmp_path / "broken.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    broken.write_bytes(b"x")
    errors = []

    def reader(path, monitor=None):
        if Path(path).name == broken.name:
            raise OSError("open failed")
        return fallback.FileReader(path)

    monkeypatch.setattr(app_module, "file_reader", reader)
    monkeypatch.setattr(app_module.QMessageBox, "warning", lambda *args: errors.append(args))
    app = QApplication.instance() or QApplication([])
    windows = [EditorWindow(), EditorWindow()]
    try:
        clean, dirty = windows
        for window in windows:
            window.show()
            window.open_startup_document()
            assert window.tabs.count() == 1
            blank = window.tabs.currentWidget()
            assert blank.viewer.lines == ("",)
        clean_blank = clean.tabs.currentWidget()
        # A failed open closes only its own tab; the launch tab survives.
        clean.open_file(broken)
        wait_for(app, lambda: bool(errors) and clean.tabs.count() == 1)
        assert clean.tabs.currentWidget() is clean_blank
        # Opened right away, before the launch tab's edit setup settled.
        clean.open_file(first)
        wait_for(app, lambda: clean.tabs.count() == 1 and clean.tabs.currentWidget() is not clean_blank
                 and clean.tabs.currentWidget().first_page)
        assert clean.tabs.currentWidget().viewer.lines == ("first",)
        assert all(document.path is not None for document in clean.registry)
        # Only the launch tab is replaced, and only once.
        clean.new_document()
        clean.open_file(second)
        wait_for(app, lambda: clean.tabs.count() == 3 and clean.tabs.currentWidget().first_page)

        dirty_blank = dirty.tabs.currentWidget()
        if dirty_blank.edit_controller is not None:
            wait_for(app, lambda: dirty_blank.edit_pending == 0)
        dirty_blank.edit_dirty = True  # typed text is never discarded silently
        dirty.open_file(second)
        wait_for(app, lambda: dirty.tabs.count() == 2 and dirty.tabs.currentWidget().first_page)
        assert dirty.tabs.indexOf(dirty_blank) == 0
        dirty_blank.edit_dirty = False

        # Splitting before opening a file keeps the launch tab on the left pane;
        # an immediate close while startup edit setup is still pending also succeeds.
        split_win = EditorWindow()
        windows.append(split_win)
        split_win.show()
        split_win.open_startup_document()
        split_blank = split_win.tabs.currentWidget()
        split_win.set_split(True)
        split_win.open_file(first)
        wait_for(app, lambda: split_win.split_tabs.count() == 1 and split_win.split_tabs.currentWidget().first_page)
        assert split_win.tabs.count() == 1 and split_win.tabs.currentWidget() is split_blank

        immediate = EditorWindow()
        windows.append(immediate)
        immediate.show()
        immediate.open_startup_document()
        assert immediate.close()
        assert not errors or len(errors) == 1  # only the earlier broken.txt open warning
        for window in windows:
            for index in range(window.tabs.count()):
                session = window.tabs.widget(index)
                if session.edit_controller is not None:
                    wait_for(app, lambda session=session: session.edit_pending == 0)
    finally:
        for window in windows:
            window.close()
            window._registration_pool.shutdown(wait=True)
            for session in window._retired:
                session.pool.shutdown(wait=True)
                if session.edit_controller is not None:
                    session.edit_controller.wait()


def test_closing_window_during_registration_does_not_orphan_document(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    path = tmp_path / "pending.txt"
    path.write_bytes(b"data")
    app = QApplication.instance() or QApplication([])
    first = EditorWindow()
    second = first.new_window()
    entered, release = threading.Event(), threading.Event()
    original_open = first.registry.prepare_open

    def delayed_open(path):
        entered.set()
        assert release.wait(5)
        return original_open(path)

    monkeypatch.setattr(first.registry, "prepare_open", delayed_open)
    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    try:
        first.open_file(path)
        assert entered.wait(2)
        first.close()
        release.set()
        wait_for(app, first._registration_pool.idle)
        assert list(second.registry) == []
        second.open_file(path)
        wait_for(app, lambda: second.tabs.count() == 1 and second.tabs.currentWidget().first_page)
    finally:
        release.set()
        for window in (first, second):
            window.close()
            window._registration_pool.shutdown(wait=True)
            for session in window._retired:
                session.pool.shutdown(wait=True)


def test_alias_open_waits_for_new_save_registration_without_blocking_ui(tmp_path, monkeypatch):
    pytest.importorskip("gavi_core")
    target, alias = tmp_path / "saved.txt", tmp_path / "alias.txt"
    app = QApplication.instance() or QApplication([])
    first = EditorWindow()
    first.show()
    second = first.new_window()
    entered, release, deferred, ui_tick = (threading.Event() for _ in range(4))
    original_prepare = first.registry.prepare_open
    original_register = first.registry.open_prepared

    def delayed_prepare(path):
        prepared = original_prepare(path)
        if threading.current_thread().name.startswith("gavi-edit") and str(path) == str(target):
            entered.set()
            if not release.wait(5):
                raise TimeoutError("test did not release save")
        return prepared

    def observe_register(prepared):
        try:
            return original_register(prepared)
        except RegistrationDeferred:
            deferred.set()
            raise

    monkeypatch.setattr(first.registry, "prepare_open", delayed_prepare)
    monkeypatch.setattr(first.registry, "open_prepared", observe_register)
    monkeypatch.setattr("gavi_desktop.app.QFileDialog.getSaveFileName", lambda *args: (str(target), ""))
    try:
        first.new_document()
        pane = first.tabs.currentWidget()
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        QTest.keyClicks(pane.edit_canvas, "saved")
        wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
        assert first.save_current(True)
        wait_for(app, entered.is_set)
        try:
            os.link(target, alias)
        except OSError as exc:
            pytest.skip(f"hard links unavailable: {exc}")
        second.open_file(alias)
        wait_for(app, deferred.is_set)
        QTimer.singleShot(0, ui_tick.set)
        wait_for(app, ui_tick.is_set)
        assert second.tabs.count() == 0
        assert len(list(first.registry)) == 1
        release.set()
        wait_for(app, lambda: pane.edit_pending == 0 and second._registration_pool.idle())
        app.processEvents()
        assert target.read_bytes() == b"saved"
        assert second.tabs.count() == 0
        assert len(list(first.registry)) == 1
        assert first.registry.open(alias)[0].path == target.resolve()
    finally:
        release.set()
        for window in (first, second):
            window.close()
            window._registration_pool.shutdown(wait=True)
            for session in window._retired:
                session.pool.shutdown(wait=True)
                if session.edit_controller is not None:
                    session.edit_controller.wait()


def test_close_cancels_deferred_registration(tmp_path, monkeypatch):
    path = tmp_path / "unrelated.txt"
    path.write_bytes(b"data")
    app = QApplication.instance() or QApplication([])
    first = EditorWindow()
    second = first.new_window()
    deferred = threading.Event()
    original_register = first.registry.open_prepared
    with first.workspace.condition:
        owner = first.registry.new()
        key = first.registry.reserve_save(owner, tmp_path / "pending.txt")

    def observe_register(prepared):
        try:
            return original_register(prepared)
        except RegistrationDeferred:
            deferred.set()
            raise

    monkeypatch.setattr(first.registry, "open_prepared", observe_register)
    try:
        second.open_file(path)
        wait_for(app, deferred.is_set)
        assert second.close()
        wait_for(app, second._registration_pool.idle)
        assert second.tabs.count() == 0
        with first.workspace.condition:
            assert list(first.registry) == [owner]
    finally:
        with first.workspace.condition:
            first.registry.release_save(owner, key)
            first.registry.remove(owner)
            first.workspace.condition.notify_all()
        first.close()
        second.close()
        first._registration_pool.shutdown(wait=True)
        second._registration_pool.shutdown(wait=True)


def _close_editor(window):
    window.close()
    window._registration_pool.shutdown(wait=True)
    for session in window._retired:
        session.pool.shutdown(wait=True)
        if session.edit_controller is not None:
            session.edit_controller.wait()


def _open_in(app, window, path, tabs=None):
    target = tabs if tabs is not None else window.active_tabs()
    count = target.count()
    window.open_file(path, tabs)
    wait_for(app, lambda: target.count() == count + 1 and target.currentWidget().first_page)
    return target.currentWidget()


def test_split_view_shows_two_documents_side_by_side_without_reopening(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    paths = []
    for name in ("left", "right", "third"):
        path = tmp_path / f"{name}.txt"
        path.write_bytes(f"{name}\n".encode() * 3)
        paths.append(path)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        left = _open_in(app, window, paths[0])
        right = _open_in(app, window, paths[1])
        readers = (left.reader, right.reader)
        generations = (left.generation, right.generation)
        assert not window.split_tabs.isVisible()
        window.split_action.trigger()
        app.processEvents()
        assert window.is_split() and window.split_action.isChecked()
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [left]
        assert [window.split_tabs.widget(i) for i in range(window.split_tabs.count())] == [right]
        assert left.isVisible() and right.isVisible()
        sizes = window.splitter.sizes()
        assert abs(sizes[0] - sizes[1]) <= 1, sizes
        wait_for(app, lambda: left.viewer.lines[:1] == ("left",) and right.viewer.lines[:1] == ("right",))
        # Moving between panes only resizes the view; the file is not reopened.
        assert (left.reader, right.reader) == readers
        assert (left.generation, right.generation) == generations
        assert window.active_tabs() is window.split_tabs and window.current_session() is right
        left.viewer.setFocus()
        app.processEvents()
        if QApplication.focusWidget() is left.viewer:
            assert window.current_session() is left
        window._set_active_tabs(window.split_tabs)
        third = _open_in(app, window, paths[2])
        assert window.tabs_of(third) is window.split_tabs and window.split_tabs.count() == 2
        window.open_file(paths[0])
        wait_for(app, lambda: window.current_session() is left)
        assert window.active_tabs() is window.tabs and window.tabs.count() == 1
        QTest.keyClick(window, Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
        app.processEvents()
        assert window.tabs.count() == 0 and window.split_tabs.count() == 2
        assert window._pane_parts[window.tabs][2].isVisible()
        window.split_action.trigger()
        app.processEvents()
        assert not window.is_split() and not window.split_tabs.isVisible()
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [right, third]
        assert window.active_tabs() is window.tabs
        assert not window._pane_parts[window.tabs][2].isVisible()
        assert (right.reader, right.generation) == (readers[1], generations[1])
    finally:
        _close_editor(window)


def test_split_view_targets_panes_for_open_drop_and_move(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        session = _open_in(app, window, first)
        window.set_split(True)
        app.processEvents()
        # A single tab stays left; the empty right pane becomes the target.
        assert window.tabs.count() == 1 and window.split_tabs.count() == 0
        assert window.active_tabs() is window.split_tabs
        hint = window._pane_parts[window.split_tabs][2]
        assert hint.isVisible()
        center = hint.mapTo(window, hint.rect().center())
        assert window._tabs_at(center) is window.split_tabs
        viewer = session.viewer
        assert window._tabs_at(viewer.mapTo(window, viewer.rect().center())) is window.tabs
        other = _open_in(app, window, second, window._tabs_at(center))
        assert window.tabs_of(other) is window.split_tabs and not hint.isVisible()
        window.equalize_split()
        sizes = window.splitter.sizes()
        assert abs(sizes[0] - sizes[1]) <= 1, sizes
        window._set_active_tabs(window.tabs)
        window.move_current_to_other_side()
        assert window.tabs.count() == 0 and window.split_tabs.count() == 2
        assert window.current_session() is session and window.active_tabs() is window.split_tabs
        assert window.split_tabs.tabToolTip(window.split_tabs.indexOf(session)) == str(first.resolve())
        window.close()
        assert window.tabs.count() == 0 and window.split_tabs.count() == 0
        assert list(window.registry) == []
    finally:
        _close_editor(window)


def test_clicking_back_from_empty_split_pane_reactivates_left_pane(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    window.activateWindow()
    hint = window._pane_parts[window.split_tabs][2]

    def click(widget, pos=None):
        QTest.mouseClick(widget, Qt.MouseButton.LeftButton, pos=pos or widget.rect().center())
        app.processEvents()

    try:
        left = _open_in(app, window, first)
        left.viewer.setFocus()
        app.processEvents()
        # Splitting with one tab activates the empty right pane; focus follows it.
        window.set_split(True)
        app.processEvents()
        assert window.active_tabs() is window.split_tabs and not left.viewer.hasFocus()
        click(left.viewer.viewport())
        assert window.active_tabs() is window.tabs and left.viewer.hasFocus()

        # Reported case: close every right tab, click the empty right pane,
        # then click the left text and open a new tab.
        right = _open_in(app, window, second, window.split_tabs)
        right.viewer.setFocus()
        app.processEvents()
        assert window.close_tab(window.split_tabs.indexOf(right), window.split_tabs)
        assert window.split_tabs.count() == 0 and hint.isVisible()
        click(left.viewer.viewport())
        assert window.active_tabs() is window.tabs
        click(hint)
        assert window.active_tabs() is window.split_tabs and not left.viewer.hasFocus()
        click(left.viewer.viewport())
        assert window.active_tabs() is window.tabs
        window.new_document()
        assert window.tabs.count() == 2 and window.split_tabs.count() == 0
        blank = window.tabs.currentWidget()
        if blank.edit_controller is not None:
            wait_for(app, lambda: blank.edit_pending == 0)
    finally:
        _close_editor(window)


def test_merging_split_keeps_panes_while_table_cell_is_being_edited(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    warnings = []
    monkeypatch.setattr(app_module.QMessageBox, "warning", lambda *args: warnings.append(args))
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        _open_in(app, window, first)
        right = _open_in(app, window, second)
        window.set_split(True)
        assert window.tabs_of(right) is window.split_tabs
        right.csv_view = SimpleNamespace(commit_editor=lambda: False)
        window.split_action.trigger()
        assert warnings and window.is_split() and window.split_action.isChecked()
        assert window.tabs_of(right) is window.split_tabs and window.split_tabs.isVisible()
        right.csv_view = None
        window.split_action.trigger()
        assert not window.is_split() and window.tabs.count() == 2
    finally:
        _close_editor(window)


def test_dragging_tabs_between_split_panes_moves_documents(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        paths = []
        for name in ("l1", "l2", "r1", "r2"):
            path = tmp_path / f"{name}.txt"
            path.write_bytes(f"{name}\n".encode())
            paths.append(path)
        l1 = _open_in(app, window, paths[0], window.tabs)
        l2 = _open_in(app, window, paths[1], window.tabs)
        window.set_split(True)
        # Move l2 back to the left so we start with 2 tabs on each side.
        window.move_current_to_other_side()
        r1 = _open_in(app, window, paths[2], window.split_tabs)
        r2 = _open_in(app, window, paths[3], window.split_tabs)
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [l1, l2]
        assert [window.split_tabs.widget(i) for i in range(window.split_tabs.count())] == [r1, r2]
        readers = (l1.reader, l2.reader, r1.reader, r2.reader)
        generations = (l1.generation, l2.generation, r1.generation, r2.generation)

        left_bar = window.tabs.tabBar()
        right_bar = window.split_tabs.tabBar()

        # Drag l1 from the left tab bar and drop between r1 and r2 on the right tab bar.
        start = left_bar.tabRect(0).center()
        r2_rect = right_bar.tabRect(1)
        drop_between = left_bar.mapFromGlobal(right_bar.mapToGlobal(r2_rect.topLeft()))
        assert not window.tabs.isMovable() and not window.split_tabs.isMovable()
        QTest.mousePress(left_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        QTest.mouseMove(left_bar, start + QPoint(QApplication.startDragDistance() - 1, 0))
        assert not window._drag_ghost.isVisible()
        QTest.mouseMove(left_bar, drop_between)
        ghost, overlay = window._drag_ghost, window._drop_overlay
        assert ghost.isVisible() and not ghost.pixmap().isNull()
        assert overlay.isVisible() and overlay.geometry() == QRect(
            window._pane_parts[window.split_tabs][0].mapTo(window, QPoint(0, 0)),
            window._pane_parts[window.split_tabs][0].size())
        # The insertion marker sits at r2's left edge, i.e. between r1 and r2.
        marker = window._drop_marker
        marker_x = right_bar.mapTo(window, QPoint(r2_rect.left(), 0)).x()
        assert marker.isVisible() and abs(marker.geometry().center().x() - marker_x) <= 1
        QTest.mouseRelease(left_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, drop_between)
        app.processEvents()
        assert not ghost.isVisible() and not overlay.isVisible() and not marker.isVisible()
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [l2]
        assert [window.split_tabs.widget(i) for i in range(window.split_tabs.count())] == [r1, l1, r2]
        assert window.current_session() is l1 and window.active_tabs() is window.split_tabs
        assert window.split_tabs.tabToolTip(1) == str(paths[0].resolve())

        # Drag l2 into the right viewer area: left pane becomes empty, l2 appends to the right.
        start = left_bar.tabRect(0).center()
        drop_viewer = left_bar.mapFromGlobal(l1.viewer.mapToGlobal(l1.viewer.rect().center()))
        QTest.mousePress(left_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        QTest.mouseMove(left_bar, drop_viewer)
        QTest.mouseRelease(left_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, drop_viewer)
        app.processEvents()
        assert window.tabs.count() == 0 and window._pane_parts[window.tabs][2].isVisible()
        assert [window.split_tabs.widget(i) for i in range(window.split_tabs.count())] == [r1, l1, r2, l2]

        # Drag r2 from the right tab bar onto the empty left pane hint.
        hint = window._pane_parts[window.tabs][2]
        start = right_bar.tabRect(2).center()
        drop_empty = right_bar.mapFromGlobal(hint.mapToGlobal(hint.rect().center()))
        QTest.mousePress(right_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        QTest.mouseMove(right_bar, drop_empty)
        QTest.mouseRelease(right_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, drop_empty)
        app.processEvents()
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [r2]
        assert [window.split_tabs.widget(i) for i in range(window.split_tabs.count())] == [r1, l1, l2]
        assert not hint.isVisible()
        assert window.current_session() is r2 and window.active_tabs() is window.tabs

        # Dragging out and back onto the source pane cancels: nothing moves.
        start = right_bar.tabRect(0).center()
        over_left = right_bar.mapFromGlobal(r2.viewer.mapToGlobal(r2.viewer.rect().center()))
        back_home = right_bar.mapFromGlobal(l1.viewer.mapToGlobal(l1.viewer.rect().center()))
        QTest.mousePress(right_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        QTest.mouseMove(right_bar, over_left)
        assert window._drop_overlay.isVisible()
        QTest.mouseMove(right_bar, back_home)
        assert window._drag_ghost.isVisible() and not window._drop_overlay.isVisible()
        QTest.mouseRelease(right_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, back_home)
        app.processEvents()
        assert not window._drag_ghost.isVisible()
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [r2]
        assert [window.split_tabs.widget(i) for i in range(window.split_tabs.count())] == [r1, l1, l2]
        assert (l1.reader, l2.reader, r1.reader, r2.reader) == readers
        assert (l1.generation, l2.generation, r1.generation, r2.generation) == generations
    finally:
        _close_editor(window)


def test_tab_drag_reorders_without_split_and_always_cleans_up(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QMouseEvent

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        sessions = []
        for name in ("a", "b", "c"):
            path = tmp_path / f"{name}.txt"
            path.write_bytes(f"{name}\n".encode())
            sessions.append(_open_in(app, window, path, window.tabs))
        a, b, c = sessions
        bar = window.tabs.tabBar()

        def order():
            return [window.tabs.widget(i) for i in range(window.tabs.count())]

        # Past the last tab (where Qt's moving tab used to be clipped) a is appended.
        start = bar.tabRect(0).center()
        past_end = QPoint(bar.tabRect(2).right() + 40, bar.height() // 2)
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        QTest.mouseMove(bar, past_end)
        marker = window._drop_marker
        assert window._drag_ghost.isVisible() and not window._drop_overlay.isVisible()
        assert marker.isVisible()
        assert abs(marker.geometry().center().x() - bar.mapTo(window, QPoint(bar.tabRect(2).right() + 1, 0)).x()) <= 1
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, past_end)
        app.processEvents()
        assert order() == [b, c, a] and not window._drag_ghost.isVisible() and not marker.isVisible()

        # Back to the front; dropping on the same slot or the document area does nothing.
        start = bar.tabRect(2).center()
        front = QPoint(bar.tabRect(0).left() + 2, bar.height() // 2)
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        QTest.mouseMove(bar, front)
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, front)
        app.processEvents()
        assert order() == [a, b, c]
        body = bar.mapFromGlobal(a.viewer.mapToGlobal(a.viewer.rect().center()))
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(1).center())
        QTest.mouseMove(bar, body)
        assert window._drag_ghost.isVisible() and not marker.isVisible()
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, body)
        app.processEvents()
        assert order() == [a, b, c]

        # A release taken by another program (e.g. a screenshot tool) never arrives:
        # the next move without the button, seen on any widget, cancels the drag.
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(0).center())
        QTest.mouseMove(bar, past_end)
        assert window._drag_ghost.isVisible() and QApplication.overrideCursor() is not None
        local = QPointF(a.viewer.rect().center())
        QApplication.sendEvent(a.viewer, QMouseEvent(
            QEvent.Type.MouseMove, local, QPointF(a.viewer.mapToGlobal(local.toPoint())),
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
        assert not window._drag_ghost.isVisible() and not marker.isVisible()
        assert QApplication.overrideCursor() is None and window._dragged_session is None
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, past_end)
        app.processEvents()
        assert order() == [a, b, c]

        # Escape cancels a drag in progress.
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(0).center())
        QTest.mouseMove(bar, past_end)
        assert window._drag_ghost.isVisible()
        QTest.keyClick(window.focusWidget() or window, Qt.Key.Key_Escape)
        assert not window._drag_ghost.isVisible() and QApplication.overrideCursor() is None
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, past_end)
        app.processEvents()
        assert order() == [a, b, c]

        # A plain click still just selects the tab.
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(2).center())
        assert window.tabs.currentWidget() is c and not window._drag_ghost.isVisible()

        # Closing the dragged tab mid-drag clears the ghost and cursor immediately.
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(2).center())
        QTest.mouseMove(bar, past_end)
        assert window._drag_ghost.isVisible() and QApplication.overrideCursor() is not None
        assert window.close_tab(2)
        assert not window._drag_ghost.isVisible() and QApplication.overrideCursor() is None
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, past_end)
    finally:
        _close_editor(window)


def test_dragging_a_tab_to_the_right_edge_splits_the_window(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        path = tmp_path / "only.txt"
        path.write_bytes(b"only\n")
        only = _open_in(app, window, path, window.tabs)
        bar = window.tabs.tabBar()
        frame = window._pane_parts[window.tabs][0]

        def at(widget_x_ratio):
            viewer = only.viewer
            point = viewer.mapTo(window, QPoint(int(viewer.width() * widget_x_ratio), viewer.height() // 2))
            return bar.mapFrom(window, point)

        def drag(start, end):
            QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
            QTest.mouseMove(bar, end)
            half = frame.width() // 2
            right_half = QRect(frame.mapTo(window, QPoint(half, 0)), frame.size().shrunkBy(QMargins(half, 0, 0, 0)))
            seen = window._drop_overlay.isVisible(), window._drop_overlay.geometry() == right_half
            QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
            app.processEvents()
            return seen

        # A single tab cannot split: the left pane would be empty.
        visible, _ = drag(bar.tabRect(0).center(), at(0.95))
        assert not visible and not window.is_split()

        second = tmp_path / "second.txt"
        second.write_bytes(b"second\n")
        other = _open_in(app, window, second, window.tabs)
        # The left part of the document area still cancels.
        visible, _ = drag(bar.tabRect(0).center(), at(0.5))
        assert not visible and not window.is_split()
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [only, other]

        # The right third previews the right half, then splits and moves the dragged tab.
        visible, previews_right_half = drag(bar.tabRect(0).center(), at(0.95))
        assert visible and previews_right_half
        assert window.is_split() and window.split_action.isChecked()
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [other]
        assert [window.split_tabs.widget(i) for i in range(window.split_tabs.count())] == [only]
        assert window.current_session() is only and not window._drop_overlay.isVisible()
    finally:
        _close_editor(window)


def test_double_click_detaches_tab_to_new_window_only_when_multiple_tabs_open(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        first_session = _open_in(app, window, first)
        bar = window.tabs.tabBar()
        app.processEvents()
        # A single tab neither closes nor opens a new window when double-clicked.
        QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(0).center())
        app.processEvents()
        assert len(window.workspace.windows) == 1
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [first_session]

        second_session = _open_in(app, window, second)
        readers = (second_session.reader, second_session.generation)
        app.processEvents()
        # Double-clicking empty space on the tab bar does nothing.
        empty_pos = QPoint(bar.tabRect(1).right() + 40, bar.height() // 2)
        QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, empty_pos)
        app.processEvents()
        assert len(window.workspace.windows) == 1 and window.tabs.count() == 2

        QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(1).center())
        app.processEvents()
        others = [w for w in window.workspace.windows if w is not window]
        assert len(others) == 1
        detached = others[0]
        assert detached.isVisible() and detached.isWindow() and detached.parent() is None
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [first_session]
        assert [detached.tabs.widget(i) for i in range(detached.tabs.count())] == [second_session]
        assert (second_session.reader, second_session.generation) == readers
        assert detached.tabs.tabToolTip(0) == str(second.resolve())

        # Both windows now hold one tab each, so double-clicking in either does nothing.
        detached_bar = detached.tabs.tabBar()
        QTest.mouseDClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bar.tabRect(0).center())
        QTest.mouseDClick(detached_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                            detached_bar.tabRect(0).center())
        app.processEvents()
        assert len(window.workspace.windows) == 2

        # Reopening the detached file focuses the new window without creating a duplicate tab.
        window.open_file(second)
        wait_for(app, lambda: detached.tabs.currentWidget() is second_session and window.tabs.count() == 1)

        # Signals such as open_failed follow the session to the new window, even after the source closes.
        _close_editor(window)
        assert detached in detached.workspace.windows
        second_session.open_failed.emit()
        app.processEvents()
        assert detached.tabs.count() == 0
        assert list(detached.registry) == []
    finally:
        for editor in list(window.workspace.windows) + [window]:
            _close_editor(editor)


def test_double_click_detaches_split_pane_tab_using_total_window_tab_count(tmp_path, monkeypatch):
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    try:
        left = _open_in(app, window, first)
        right = _open_in(app, window, second)
        window.set_split(True)
        app.processEvents()
        assert window.tabs.count() == 1 and window.split_tabs.count() == 1

        # Each pane has 1 tab, but the window has 2 tabs in total, so detaching succeeds.
        right_bar = window.split_tabs.tabBar()
        QTest.mouseDClick(right_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                            right_bar.tabRect(0).center())
        app.processEvents()
        others = [w for w in window.workspace.windows if w is not window]
        assert len(others) == 1
        detached = others[0]
        assert [window.tabs.widget(i) for i in range(window.tabs.count())] == [left]
        assert window.split_tabs.count() == 0 and window._pane_parts[window.split_tabs][2].isVisible()
        assert [detached.tabs.widget(i) for i in range(detached.tabs.count())] == [right]

        # Only 1 tab remains in the whole source window, so double-clicking it does nothing.
        left_bar = window.tabs.tabBar()
        QTest.mouseDClick(left_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                            left_bar.tabRect(0).center())
        app.processEvents()
        assert len(window.workspace.windows) == 2 and window.tabs.count() == 1
    finally:
        for editor in list(window.workspace.windows) + [window]:
            _close_editor(editor)


def test_double_click_guards_cell_edit_and_active_save(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    warnings = []
    monkeypatch.setattr(app_module.QMessageBox, "warning", lambda *args: warnings.append(args))
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(b"first\n")
    second.write_bytes(b"second\n")
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    try:
        _open_in(app, window, first)
        target = _open_in(app, window, second)
        target.csv_view = SimpleNamespace(commit_editor=lambda: False)
        assert window.detach_tab(1) is None
        assert len(warnings) == 1 and window.tabs.count() == 2

        target.csv_view = None
        target.edit_saving = True
        assert window.detach_tab(1) is None
        assert len(warnings) == 2 and window.tabs.count() == 2
        target.edit_saving = False

        target.edit_replacing = "all"
        assert window.detach_tab(1) is None
        assert len(warnings) == 3 and window.tabs.count() == 2
        target.edit_replacing = False
    finally:
        for editor in list(window.workspace.windows) + [window]:
            _close_editor(editor)


def _drag_tab(app, window, tabs, index, global_end, while_dragging=None):
    """Press a tab, move to global_end (outside the window is fine) and release."""
    bar = tabs.tabBar()
    start = bar.tabRect(index).center()
    end = bar.mapFromGlobal(global_end)
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
    QTest.mouseMove(bar, end)
    seen = while_dragging() if while_dragging is not None else None
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, end)
    app.processEvents()
    return seen


def _sessions_of(tabs):
    return [tabs.widget(i) for i in range(tabs.count())]


def _live_windows(window):
    return [w for w in window.workspace.windows if not w._closing]


def _side_by_side_editors(monkeypatch):
    """Two windows of one workspace inside the 800x600 offscreen screen."""
    from gavi_desktop import app as app_module
    from gavi_desktop import fallback

    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: fallback.FileReader(path))
    app = QApplication.instance() or QApplication([])
    left = EditorWindow()
    right = EditorWindow(left.workspace)
    left.setGeometry(0, 30, 380, 300)
    right.setGeometry(410, 30, 380, 300)
    left.show()
    right.show()
    app.processEvents()
    return app, left, right


def test_dropping_a_tab_outside_every_window_opens_it_in_a_new_window(tmp_path, monkeypatch):
    app, window, other = _side_by_side_editors(monkeypatch)
    _close_editor(other)
    try:
        paths = []
        for name in ("first", "second"):
            path = tmp_path / f"{name}.txt"
            path.write_bytes(f"{name}\n".encode())
            paths.append(path)
        first = _open_in(app, window, paths[0], window.tabs)
        frame = window.frameGeometry()

        # The only tab cannot leave its window: nothing previews and nothing opens.
        far = QPoint(600, 450)
        floating = _drag_tab(app, window, window.tabs, 0, far, lambda: window._float_ghost.isVisible())
        assert not floating and _live_windows(window) == [window]

        second = _open_in(app, window, paths[1], window.tabs)
        readers = (second.reader, second.generation)
        # Just past the frame edge still cancels.
        near = QPoint(frame.right() + EditorWindow.DETACH_MARGIN - 4, frame.center().y())
        _drag_tab(app, window, window.tabs, 1, near)
        assert _sessions_of(window.tabs) == [first, second]
        assert _live_windows(window) == [window]

        def dragging_outside():
            return (window._float_ghost.isVisible(), window._drag_ghost.isVisible(),
                    window._drop_overlay.isVisible())

        seen = _drag_tab(app, window, window.tabs, 1, far, dragging_outside)
        assert seen == (True, False, False)
        assert not window._float_ghost.isVisible()
        detached = next(w for w in _live_windows(window) if w is not window)
        assert _sessions_of(window.tabs) == [first]
        assert _sessions_of(detached.tabs) == [second]
        assert (second.reader, second.generation) == readers
        assert detached.size() == window.size()
        # The moved tab lands under the drop point (the grab point inside the tab).
        bar = detached.tabs.tabBar()
        landed = bar.mapToGlobal(bar.tabRect(0).topLeft() + window._drag_hotspot)
        assert (landed - far).manhattanLength() <= 2
    finally:
        for editor in list(window.workspace.windows) + [window]:
            _close_editor(editor)


def test_dropping_a_tab_on_another_window_moves_it_there(tmp_path, monkeypatch):
    app, left, right = _side_by_side_editors(monkeypatch)
    try:
        paths = {}
        for name in ("a1", "a2", "b1"):
            paths[name] = tmp_path / f"{name}.txt"
            paths[name].write_bytes(f"{name}\n".encode())
        a1 = _open_in(app, left, paths["a1"], left.tabs)
        a2 = _open_in(app, left, paths["a2"], left.tabs)
        b1 = _open_in(app, right, paths["b1"], right.tabs)
        readers = (a2.reader, a2.generation)
        right_bar = right.tabs.tabBar()
        before_b1 = right_bar.mapToGlobal(QPoint(right_bar.tabRect(0).left() + 2, right_bar.height() // 2))

        def previewing():
            marker = right._drop_marker
            return (right._drop_overlay.isVisible(), marker.isVisible(),
                    marker.geometry().x() <= right_bar.mapTo(right, right_bar.tabRect(0).topLeft()).x(),
                    left._float_ghost.isVisible(), left._drag_ghost.isVisible())

        seen = _drag_tab(app, left, left.tabs, 1, before_b1, previewing)
        assert seen == (True, True, True, True, False)
        assert not right._drop_overlay.isVisible() and not right._drop_marker.isVisible()
        assert _sessions_of(left.tabs) == [a1]
        assert _sessions_of(right.tabs) == [a2, b1]
        assert right.tabs.currentWidget() is a2 and right.tabs.tabToolTip(0) == str(paths["a2"].resolve())
        assert (a2.reader, a2.generation) == readers

        # The last tab may leave too; its empty window closes.
        document_area = right.mapToGlobal(right.rect().center())
        _drag_tab(app, left, left.tabs, 0, document_area)
        wait_for(app, lambda: left._closing)
        assert _sessions_of(right.tabs) == [a2, b1, a1]
        assert right.workspace.request_target() is right

        # Signals follow the moved session to its new window.
        a1.open_failed.emit()
        app.processEvents()
        assert _sessions_of(right.tabs) == [a2, b1]
    finally:
        for editor in list(left.workspace.windows) + [left, right]:
            _close_editor(editor)


def test_moving_a_tab_replaces_the_untouched_launch_tab_of_the_target(tmp_path, monkeypatch):
    app, left, right = _side_by_side_editors(monkeypatch)
    try:
        paths = [tmp_path / "a1.txt", tmp_path / "a2.txt"]
        for path in paths:
            path.write_bytes(path.stem.encode() + b"\n")
        _open_in(app, left, paths[0], left.tabs)
        a2 = _open_in(app, left, paths[1], left.tabs)
        right.open_startup_document()
        launch = right._startup_session
        wait_for(app, lambda: not launch.edit_pending)
        _drag_tab(app, left, left.tabs, 1, right.mapToGlobal(right.rect().center()))
        wait_for(app, lambda: _sessions_of(right.tabs) == [a2])
        assert right._startup_session is None
    finally:
        for editor in list(left.workspace.windows) + [left, right]:
            _close_editor(editor)
