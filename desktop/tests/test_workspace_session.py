import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import font_settings as fs
from gavi_desktop import workspace_session as ws
from gavi_desktop.app import EditorWindow, Workspace
from gavi_desktop.i18n import tr
from PySide6.QtWidgets import QApplication, QMessageBox

SOURCE = Path(__file__).resolve().parents[1] / "src"


def qapp():
    return QApplication.instance() or QApplication([])


def wait_until(app, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        app.processEvents()
        time.sleep(0.005)


def close_all(workspace):
    for window in list(workspace.windows):
        window.close()
        window._registration_pool.shutdown(wait=True)
        for session in window._retired:
            session.pool.shutdown(wait=True)
            if session.edit_controller is not None:
                session.edit_controller.wait()


def open_in(app, window, path, tabs=None, mode="read"):
    target = tabs if tabs is not None else window.active_tabs()
    count = target.count()
    window.open_file(path, tabs, mode)
    wait_until(app, lambda: target.count() == count + 1 and target.widget(count).first_page)
    return target.widget(count)


def names(tabs):
    return [tabs.tabText(index) for index in range(tabs.count())]


def keeper(workspace, path):
    session = ws.WorkspaceSession(workspace, path)
    session._timer.stop()  # tests write explicitly
    return session


def restored_window(app, path):
    workspace = Workspace()
    session = keeper(workspace, path)
    first = EditorWindow(workspace)
    assert session.restore(first, lambda: EditorWindow(workspace))
    wait_until(app, lambda: all(window._restore_layout is None for window in workspace.windows))
    return workspace, session, first


@pytest.fixture
def lines(tmp_path):
    def make(name, count=400, text=None):
        path = tmp_path / name
        path.write_bytes(text if text is not None else b"".join(b"%s line %05d\n" % (name.encode(), i)
                                                                for i in range(count)))
        return path
    return make


def test_session_data_is_validated_and_written_atomically(tmp_path):
    good = {"version": 1, "active": 5, "windows": [
        {"geometry": [1, 2, 300, 200], "maximized": False, "split": True, "splitter": [1, 1], "active_pane": 1,
         "panes": [[{"path": "a.txt", "mode": "edit", "current": True, "encoding": "cp949",
                     "fingerprint": [[1, 2], 10, 99], "top": 4, "caret": 6}],
                   [{"path": "b.csv", "view": "csv", "separator": ";"},
                    {"path": "", "mode": "read"}, "junk"]]},
        {"panes": [[], []]}, "junk"]}
    windows, active = ws.parse_session(good)
    assert active == 0 and len(windows) == 1
    window = windows[0]
    assert window["panes"][0] == [{"path": "a.txt", "mode": "edit", "current": True, "encoding": "cp949",
                                   "fingerprint": [[1, 2], 10, 99], "top": 4, "caret": 6}]
    # An unknown separator drops the table view, never the file.
    assert window["panes"][1] == [{"path": "b.csv", "mode": "read", "current": False}]
    assert window["split"] and window["active_pane"] == 1
    no_fingerprint = {"version": 1, "windows": [{"panes": [[{"path": "a", "top": 9}], []]}]}
    assert "top" not in ws.parse_session(no_fingerprint)[0][0]["panes"][0][0]
    for bad in (None, [], {"version": 2, "windows": []}, {"version": 1, "windows": "x"},
                {"version": 1, "windows": [{"panes": [[], []]}]}):
        assert ws.parse_session(bad) is None

    path = tmp_path / "workspace" / "session.json"
    assert ws.write_session(path, json.dumps(good))
    assert ws.read_session(path) == (windows, 0)
    assert list(path.parent.iterdir()) == [path]
    path.write_bytes(b"\xff{not json")
    assert ws.read_session(path) is None
    path.write_bytes(b" " * (ws.MAX_SESSION_BYTES + 1))
    assert ws.read_session(path) is None
    assert ws.read_session(tmp_path / "missing.json") is None


def test_restore_reopens_windows_panes_and_positions_and_opens_other_tabs_when_shown(tmp_path, lines):
    app = qapp()
    a, b, c = lines("a.txt"), lines("b.txt"), lines("c.txt")
    path = tmp_path / "session.json"
    workspace = Workspace()
    session = keeper(workspace, path)
    window = EditorWindow(workspace)
    window.resize(900, 600)
    window.show()
    try:
        first = open_in(app, window, a, window.tabs)
        second = open_in(app, window, b, window.tabs)
        window.set_split(True)  # the current tab (b) moves right
        open_in(app, window, c, window.tabs)
        window.tabs.setCurrentWidget(first)
        offset = len(b"a.txt line 00000\n") * 120
        first.seek(offset)
        wait_until(app, lambda: first.viewer.offset == offset)
        assert window.split_tabs.currentWidget() is second
        session._write(session.snapshot(fresh=True))
    finally:
        close_all(workspace)

    workspace, session, restored = restored_window(app, path)
    try:
        assert names(restored.tabs) == ["a.txt", "c.txt"] and names(restored.split_tabs) == ["b.txt"]
        assert restored.is_split()
        left, other = restored.tabs.widget(0), restored.tabs.widget(1)
        assert restored.tabs.currentWidget() is left
        wait_until(app, lambda: left.first_page and left.viewer.offset == offset)
        wait_until(app, lambda: restored.split_tabs.currentWidget().first_page)
        # The other tab registered its file but reads it only once shown.
        assert other._deferred_open and other.reader is None
        restored.tabs.setCurrentWidget(other)
        wait_until(app, lambda: not other._deferred_open and other.first_page)
        assert other.viewer.offset == 0
        # A tab never shown keeps its recorded state in the next snapshot.
        assert session.snapshot()["windows"][0]["panes"][0][0]["top"] == offset
    finally:
        close_all(workspace)


def test_changed_or_missing_files_drop_positions_or_tabs(tmp_path, lines):
    app = qapp()
    a, b = lines("a.txt"), lines("b.txt")
    path = tmp_path / "session.json"
    workspace = Workspace()
    session = keeper(workspace, path)
    window = EditorWindow(workspace)
    window.show()
    try:
        first = open_in(app, window, a)
        open_in(app, window, b)
        window.tabs.setCurrentWidget(first)
        first.seek(170)
        wait_until(app, lambda: first.viewer.offset == 170)
        session._write(session.snapshot(fresh=True))
    finally:
        close_all(workspace)
    with open(a, "ab") as stream:
        stream.write(b"appended\n")  # size and time change: the old position may point elsewhere
    b.unlink()

    workspace, session, restored = restored_window(app, path)
    try:
        assert names(restored.tabs) == ["a.txt"]
        tab = restored.tabs.widget(0)
        wait_until(app, lambda: tab.first_page)
        app.processEvents()
        assert tab.viewer.offset == 0
        notices = [box for box in restored.findChildren(QMessageBox) if box.windowTitle() == tr("복원하지 못한 파일")]
        assert len(notices) == 1 and str(b) in notices[0].text() and not notices[0].isModal()
    finally:
        close_all(workspace)


def test_windows_without_restorable_files_close_or_fall_back_to_a_new_document(tmp_path, lines):
    app = qapp()
    a, b = lines("a.txt"), lines("b.txt")
    data = {"version": 1, "active": 1, "windows": [
        {"panes": [[{"path": str(a), "current": True}], []]},
        {"panes": [[{"path": str(b), "current": True}], []]}]}
    path = tmp_path / "session.json"
    ws.write_session(path, json.dumps(data))
    b.unlink()
    workspace, _session, first = restored_window(app, path)
    try:
        wait_until(app, lambda: len(workspace.ordered_windows()) == 1)
        assert workspace.ordered_windows() == [first] and names(first.tabs) == ["a.txt"]
    finally:
        close_all(workspace)
    a.unlink()
    workspace, _session, first = restored_window(app, path)
    try:
        wait_until(app, lambda: names(first.tabs) == [tr("새 문서")])
    finally:
        close_all(workspace)


def test_closing_the_last_window_records_tabs_before_they_close_unless_cancelled(tmp_path, lines, monkeypatch):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    from PySide6.QtTest import QTest

    app = qapp()
    a = lines("a.txt")
    path = tmp_path / "session.json"
    workspace = Workspace()
    session = keeper(workspace, path)
    window = EditorWindow(workspace)
    window.show()
    try:
        open_in(app, window, a)
        window.new_document()
        draft = window.tabs.currentWidget()
        wait_until(app, lambda: draft.edit_pending == 0 and draft.edit_canvas.isEnabled())
        QTest.keyClicks(draft.edit_canvas, "draft")
        wait_until(app, lambda: draft.edit_pending == 0 and draft.edit_dirty)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Cancel)
        assert not window.close()
        assert session._final is None and not path.exists()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        assert window.close()
        session.finish_quit()  # the instance router does this when the last window has closed
        windows, _active = ws.read_session(path)
        # The file tab is recorded although closing removed it; the unsaved draft is not (yet).
        assert [tab["path"] for tab in windows[0]["panes"][0]] == [str(a.resolve())]
    finally:
        close_all(workspace)


def test_exit_records_every_window(tmp_path, lines):
    app = qapp()
    a, b = lines("a.txt"), lines("b.txt")
    path = tmp_path / "session.json"
    workspace = Workspace()
    session = keeper(workspace, path)
    left, right = EditorWindow(workspace), EditorWindow(workspace)
    left.show()
    right.show()
    try:
        open_in(app, left, a)
        open_in(app, right, b)
        workspace.last_active = right
        assert left.quit_application()
        assert workspace.ordered_windows() == []
        session.finish_quit()
        windows, active = ws.read_session(path)
        assert [window["panes"][0][0]["path"] for window in windows] == [str(a.resolve()), str(b.resolve())]
        assert active == 1
    finally:
        close_all(workspace)


def test_start_fresh_skips_restore_and_removes_the_session(tmp_path, lines):
    app = qapp()
    a = lines("a.txt")
    path = tmp_path / "session.json"
    workspace = Workspace()
    session = keeper(workspace, path)
    window = EditorWindow(workspace)
    window.show()
    try:
        open_in(app, window, a)
        session.write_current()
        assert path.exists()
        window.startup_actions["new"].trigger()
        assert fs.font_settings().startup_mode() == "new" and fs.FontSettings().startup_mode() == "new"
        session.write_current()
        assert not path.exists()
        ws.write_session(path, json.dumps({"version": 1, "windows": [{"panes": [[{"path": str(a)}], []]}]}))
        other = Workspace()
        assert not keeper(other, path).restore(EditorWindow(other), lambda: EditorWindow(other))
        close_all(other)
    finally:
        close_all(workspace)


class FakeSessionManager:
    def __init__(self, interaction=True):
        self.interaction = interaction
        self.cancelled = self.released = False

    def allowsInteraction(self):
        return self.interaction

    def cancel(self):
        self.cancelled = True

    def release(self):
        self.released = True


def test_windows_shutdown_records_session_and_offers_to_keep_unsaved_work(tmp_path, lines, monkeypatch):
    app = qapp()
    a = lines("a.txt")
    path = tmp_path / "session.json"
    workspace = Workspace()
    session = keeper(workspace, path)
    window = EditorWindow(workspace)
    window.show()
    try:
        tab = open_in(app, window, a)
        clean = FakeSessionManager()
        session.commit_data(clean)
        assert path.exists() and not clean.cancelled and not clean.released
        window._document_of(tab).modified = True
        asked = []
        monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: asked.append(args[2]) or
                            QMessageBox.StandardButton.Yes)
        silent = FakeSessionManager(interaction=False)
        session.commit_data(silent)
        assert not asked and not silent.cancelled
        manager = FakeSessionManager()
        session.commit_data(manager)
        assert len(asked) == 1 and "1" in asked[0]
        assert manager.cancelled and manager.released
        window._document_of(tab).modified = False
    finally:
        close_all(workspace)


PRIMARY_APP = r'''
import json, os, sys
from PySide6.QtCore import QTimer
from gavi_desktop import app

class TestWindow(app.EditorWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_timer = QTimer(self)
        self.test_timer.timeout.connect(self.check)
        self.test_timer.start(20)
        QTimer.singleShot(30000, self.close)

    def check(self):
        names = [self.tabs.tabText(i) for i in range(self.tabs.count())]
        current = self.tabs.currentWidget()
        if len(names) == int(os.environ["EXPECT_TABS"]) and current is not None and current.first_page:
            self.test_timer.stop()
            print("TABS " + json.dumps(names), flush=True)
            self.close()

app.EditorWindow = TestWindow
sys.exit(app.main())
'''


def test_editor_restarted_without_files_restores_the_previous_tabs(tmp_path, lines):
    config = Path(os.environ[fs.CONFIG_DIR_ENV])
    config.mkdir(parents=True, exist_ok=True)
    (config / "GaviEditor.ini").write_text("[open]\nmode=read\n", encoding="utf-8")
    a, b = lines("a.txt"), lines("b.txt")
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SOURCE), env.get("PYTHONPATH"))))

    def run(*paths):
        env["EXPECT_TABS"] = "2"
        result = subprocess.run([sys.executable, "-c", PRIMARY_APP, *map(str, paths)], env=env,
                                capture_output=True, text=True, timeout=60, check=False)
        assert result.returncode == 0, result.stderr
        return result.stdout

    assert 'TABS ["a.txt", "b.txt"]' in run(a, b)
    assert (config / "workspace" / "session.json").exists()
    assert 'TABS ["a.txt", "b.txt"]' in run()


def test_restore_keeps_edit_caret_manual_encoding_table_and_preview(tmp_path, lines):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    app = qapp()
    text = lines("edit.txt")
    korean = tmp_path / "korean.txt"
    korean.write_bytes("가나다\n라마바\n".encode("cp949"))
    table = tmp_path / "data.csv"
    table.write_bytes(b"a,b\n1,2\n3,4\n")
    note = tmp_path / "note.md"
    note.write_bytes(b"# Title\n\ntext\n")
    path = tmp_path / "session.json"
    workspace = Workspace()
    session = keeper(workspace, path)
    window = EditorWindow(workspace)
    window.resize(900, 600)
    window.show()
    try:
        edited = open_in(app, window, text, mode="edit")
        wait_until(app, lambda: edited.edit_controller is not None and edited._edit_loaded
                   and edited.edit_pending == 0)
        edited._edit_select(40, 40, edited.edit_canvas.page.revision)
        wait_until(app, lambda: edited.edit_pending == 0 and edited.edit_canvas.caret == 40)
        encoded = open_in(app, window, korean)
        encoded.open_file(encoded.path, "cp949")
        wait_until(app, lambda: encoded.reader is not None and encoded.reader.manual_encoding and encoded.first_page)
        grid = open_in(app, window, table)
        grid.start_csv(b",")
        wait_until(app, lambda: grid.csv_view is not None and grid._csv_separator == b",")
        preview = open_in(app, window, note)
        if not preview.markdown_preview_active():
            preview.toggle_markdown_preview()
        wait_until(app, lambda: preview.markdown_preview_active())
        state = window.session_state(fresh=True)
        session._write(session.snapshot(fresh=True))
    finally:
        close_all(workspace)
    recorded = state["panes"][0]
    assert recorded[0]["mode"] == "edit" and recorded[0]["caret"] == 40
    assert recorded[1]["encoding"] == "cp949" and recorded[1]["mode"] == "read"
    assert (recorded[2]["view"], recorded[2]["separator"]) == ("csv", ",")
    assert recorded[3]["view"] == "markdown"

    workspace, session, restored = restored_window(app, path)
    try:
        assert names(restored.tabs) == ["edit.txt", "korean.txt", "data.csv", "note.md"]
        checks = [
            lambda tab: tab.edit_controller is not None and tab._edit_loaded and tab.edit_pending == 0
            and tab.edit_canvas.caret == 40,
            lambda tab: tab.reader is not None and tab.reader.view_encoding == "cp949" and tab.reader.manual_encoding,
            lambda tab: tab.csv_view is not None and tab._csv_separator == b",",
            lambda tab: tab.markdown_preview_active(),
        ]
        for index, check in enumerate(checks):
            restored.tabs.setCurrentIndex(index)
            tab = restored.tabs.widget(index)
            wait_until(app, lambda tab=tab, check=check: check(tab))
    finally:
        close_all(workspace)


def test_periodic_write_waits_until_restore_finished(tmp_path, lines):
    app = qapp()
    a, b = lines("a.txt"), lines("b.txt")
    path = tmp_path / "session.json"
    ws.write_session(path, json.dumps({"version": 1, "windows": [
        {"panes": [[{"path": str(a)}, {"path": str(b), "current": True}], []]}]}))
    before = path.read_bytes()
    workspace = Workspace()
    session = keeper(workspace, path)
    first = EditorWindow(workspace)
    try:
        assert session.restore(first, lambda: EditorWindow(workspace))
        assert first._restore_pending == 2
        session.write_current()
        assert path.read_bytes() == before
        wait_until(app, lambda: first._restore_layout is None)
        session.write_current()
        windows, _active = ws.read_session(path)
        assert [tab["path"] for tab in windows[0]["panes"][0]] == [str(a.resolve()), str(b.resolve())]
        assert windows[0]["panes"][0][1]["current"]
    finally:
        close_all(workspace)
