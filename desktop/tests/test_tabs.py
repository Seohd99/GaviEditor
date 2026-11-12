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
from PySide6.QtCore import Qt, QTimer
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
from gavi_desktop import app

original = app.EditorWindow
class TestWindow(original):
    def show(self):
        super().show()
        self.test_timer = QTimer(self)
        self.test_timer.timeout.connect(self.check_ready)
        self.test_timer.start(10)
        QTimer.singleShot(10000, self.timeout)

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
    window = EditorWindow()
    try:
        toolbar = window.findChild(QToolBar, "mainToolbar")
        assert toolbar is not None
        actions = toolbar.actions()
        for action in actions:
            action.trigger()
        app.processEvents()
        assert calls == ["new", "open", ("save", False), "undo", "redo", "show_text", b"auto"]
        menu_actions = [action for menu in window.menuBar().actions() for action in menu.menu().actions()]
        assert all(action in menu_actions for action in actions)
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
        QTest.mousePress(left_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start)
        QTest.mouseMove(left_bar, drop_between)
        assert window._drag_badge.isVisible() and window._drag_badge.text() == "l1.txt"
        assert window._drop_indicator.isVisible()
        QTest.mouseRelease(left_bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, drop_between)
        app.processEvents()
        assert not window._drag_badge.isVisible() and not window._drop_indicator.isVisible()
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
        assert (l1.reader, l2.reader, r1.reader, r2.reader) == readers
        assert (l1.generation, l2.generation, r1.generation, r2.generation) == generations
    finally:
        _close_editor(window)
