import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
if not hasattr(core, "EditableDocument") or not hasattr(core.EditableDocument, "backup_state"):
    pytest.skip("editable native extension with backups not built", allow_module_level=True)

from gavi_desktop import backup as bk
from gavi_desktop import font_settings as fs
from gavi_desktop import workspace_session as ws
from gavi_desktop.app import EditorWindow, Workspace
from gavi_desktop.i18n import tr
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

SOURCE = Path(__file__).resolve().parents[1] / "src"


def qapp():
    return QApplication.instance() or QApplication([])


def wait_until(app, predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        app.processEvents()
        time.sleep(0.005)


def settle(app, workspace):
    """Wait until no tab has edit work in flight (closing refuses while it has)."""
    def idle():
        return all(window.tabs.widget(index).edit_pending == 0
                   for window in workspace.windows for index in range(window.tabs.count()))
    wait_until(app, idle)


@pytest.fixture(autouse=True)
def no_blocking_warnings(monkeypatch):
    """A modal warning would block offscreen tests forever; record it instead."""
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args, **kwargs: shown.append(args[2:3]) or
                        QMessageBox.StandardButton.Ok)
    return shown


def close_all(workspace):
    for window in list(workspace.windows):
        window.close()
        window._registration_pool.shutdown(wait=True)
        for session in window._retired:
            session.pool.shutdown(wait=True)
            if session.edit_controller is not None:
                session.edit_controller.wait()
            for controller in session._retired_edit_controllers:
                controller.wait()


def text_of(session):
    document = session.edit_controller.document()
    return document.read(0, document.size)


def editing(app, window, path=None, encoding=None):
    """Open path (or a new document) in edit mode and wait until it can take input."""
    if path is None:
        window.new_document()
        session = window.tabs.currentWidget()
    else:
        count = window.tabs.count()
        window.open_file(path, window.tabs, "read")
        wait_until(app, lambda: window.tabs.count() == count + 1 and window.tabs.widget(count).first_page)
        session = window.tabs.widget(count)
        if encoding is not None:
            session.open_file(session.path, encoding)
            wait_until(app, lambda: session.reader is not None and session.reader.manual_encoding
                       and session.first_page)
        assert session.begin_edit()
    wait_until(app, lambda: session.edit_controller is not None and session._edit_loaded
               and session.edit_pending == 0 and session.edit_canvas.isEnabled())
    return session


def type_text(app, session, text):
    QTest.keyClicks(session.edit_canvas, text)
    wait_until(app, lambda: session.edit_pending == 0 and session.edit_dirty)


def backed_up(app, keeper, session):
    session._backup_revision = None
    keeper.tick()
    wait_until(app, lambda: session._backup_manifest is not None and not session._backup_running)
    return session._backup_manifest


@pytest.fixture
def runtime(tmp_path):
    return tmp_path / "workspace"


def make_workspace(runtime, with_session=True):
    workspace = Workspace()
    keeper = bk.BackupKeeper(workspace, runtime)
    keeper._timer.stop()
    session = None
    if with_session:
        session = ws.WorkspaceSession(workspace, ws.session_path(runtime.parent))
        session._timer.stop()
    return workspace, keeper, session


def test_manifest_validation_and_references(tmp_path):
    directory = tmp_path / "proc-1-2"
    directory.mkdir()
    good = {"version": 1, "kind": "utf8", "path": "C:/a.txt", "title": "a.txt", "skip_bom": False,
            "base": ["C:/a.txt", 3, 7, [1, 2]], "added": "e.tmp", "added_len": 4,
            "pieces": [[False, 0, 3], [True, 0, 4]], "revision": 2, "size": 7}
    bk.write_json(directory / "e.json", good)
    spec = bk.read_manifest(directory / "e.json")
    assert spec.kind == "utf8" and spec.base == ("C:/a.txt", 3, 7, (1, 2))
    assert spec.added_path == directory / "e.tmp" and spec.pieces == [(False, 0, 3), (True, 0, 4)]
    for change in ({"kind": "other"}, {"version": 2}, {"added": "../x.tmp"}, {"pieces": [[1, 0, 3]]},
                   {"base": ["a", -1, None, None]}, {"kind": "new"}, {"kind": "encoded"}):
        bk.write_json(directory / "bad.json", {**good, **change})
        assert bk.read_manifest(directory / "bad.json") is None, change
    (directory / "bad.json").write_bytes(b"\xff")
    assert bk.read_manifest(directory / "bad.json") is None

    assert bk.resolve_reference(tmp_path, "proc-1-2/e.json") == directory / "e.json"
    for reference in ("proc-1-2/../e.json", "other/e.json", "proc-1-2/e.txt", "proc-1-2/sub/e.json", 5):
        assert bk.resolve_reference(tmp_path, reference) is None
    assert bk.reference_for(tmp_path, directory / "e.json") == "proc-1-2/e.json"
    assert bk.reference_for(tmp_path / "elsewhere", directory / "e.json") is None


def test_directories_are_locked_adopted_only_when_ended_and_kept_with_manifests(runtime):
    qapp()
    own = bk.BackupDirectory.create(runtime)
    assert own is not None and (own.path / "owner.lock").exists()
    assert bk.BackupDirectory.adopt(own.path) is None  # still owned by a running process
    ended = runtime / "proc-1-1"
    ended.mkdir()
    (ended / "doc.json").write_text("{}", encoding="utf-8")
    empty = runtime / "proc-2-2"
    empty.mkdir()
    (empty / "gavi-edit-old.tmp").write_bytes(b"x")
    adopted = bk.ended_directories(runtime)
    assert sorted(directory.path.name for directory in adopted) == ["proc-1-1", "proc-2-2"]
    for directory in adopted:
        directory.release()
    assert ended.exists() and not empty.exists()
    own.release()
    assert not own.path.exists()
    # A primary instance clears ended directories without backups at start.
    (runtime / "proc-3-3").mkdir()
    workspace = Workspace()
    keeper = bk.BackupKeeper(workspace, runtime)
    keeper._timer.stop()
    keeper.remove_ended_without_backups()
    assert not (runtime / "proc-3-3").exists() and ended.exists() and keeper.own.path.exists()
    assert bk.BackupDirectory.adopt(ended) is not None  # left unlocked for the session or a later recovery
    keeper.release()


def test_modified_documents_are_backed_up_and_lose_the_backup_when_saved_or_closed(tmp_path, runtime, monkeypatch):
    app = qapp()
    path = tmp_path / "a.txt"
    path.write_bytes(b"hello\n")
    workspace, keeper, _session = make_workspace(runtime, with_session=False)
    window = EditorWindow(workspace)
    window.show()
    try:
        session = editing(app, window, path)
        scratch = session.edit_controller.document().scratch_path
        assert Path(scratch).parent == keeper.scratch_dir
        type_text(app, session, "X")
        manifest = backed_up(app, keeper, session)
        assert manifest == Path(scratch).with_suffix(".json") and manifest.exists()
        spec = bk.read_manifest(manifest)
        assert spec.kind == "utf8" and spec.path == str(path.resolve()) and spec.title == "a.txt"
        assert spec.base[0].endswith("a.txt") and spec.base[1] == 6
        restored = core.EditableDocument.restore(str(spec.added_path), spec.added_len, spec.pieces, spec.base)
        assert restored.read(0, restored.size) == text_of(session)
        restored.keep_scratch(True)
        del restored
        # No change since the last backup: nothing is written again.
        before = manifest.stat().st_mtime_ns
        keeper.tick()
        app.processEvents()
        assert not session._backup_running and manifest.stat().st_mtime_ns == before

        window.save_current(False, session)
        wait_until(app, lambda: not session.edit_saving and not session.edit_dirty)
        keeper.tick()
        wait_until(app, lambda: not manifest.exists())

        type_text(app, session, "Y")
        manifest = backed_up(app, keeper, session)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        settle(app, workspace)
        assert window.close_tab(0)
        close_all(workspace)
        assert not manifest.exists() and not Path(scratch).exists()
    finally:
        close_all(workspace)
        keeper.release()
    assert not keeper.own.path.exists()


def test_quitting_keeps_unsaved_work_and_the_next_start_restores_it(tmp_path, runtime, monkeypatch):
    app = qapp()
    plain = tmp_path / "plain.txt"
    plain.write_bytes(b"first line\n")
    korean = tmp_path / "korean.txt"
    korean.write_bytes("가나다\n".encode("cp949"))
    saved = tmp_path / "saved.txt"
    saved.write_bytes(b"0123456789\n")
    workspace, keeper, session = make_workspace(runtime)
    window = EditorWindow(workspace)
    window.show()
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: asked.append(args) or QMessageBox.StandardButton.Cancel)
    try:
        edited = editing(app, window, plain)
        type_text(app, edited, "A")
        draft = editing(app, window)
        type_text(app, draft, "draft text")
        encoded = editing(app, window, korean, encoding="cp949")
        type_text(app, encoded, "B")
        # Saved during the session and edited again: the original is gone from disk.
        resaved = editing(app, window, saved)
        type_text(app, resaved, "S")
        window.save_current(False, resaved)
        wait_until(app, lambda: not resaved.edit_saving and not resaved.edit_dirty)
        type_text(app, resaved, "T")
        expected = {name: text_of(tab) for name, tab in
                    (("plain", edited), ("draft", draft), ("korean", encoded), ("saved", resaved))}
        window.tabs.setCurrentWidget(edited)
        settle(app, workspace)
        assert window.close()
        assert not asked  # nothing was asked: every change was kept
        session.finish_quit()
    finally:
        close_all(workspace)
        keeper.release()
    own = keeper.own.path
    assert own.exists() and len(list(own.glob("*.json"))) == 4
    windows, _active = ws.read_session(session.path)
    tabs = windows[0]["panes"][0]
    assert [tab.get("title") for tab in tabs] == ["plain.txt", tr("새 문서"), "korean.txt", "saved.txt"]
    assert all(tab["backup"].startswith(own.name + "/") for tab in tabs)

    workspace, keeper, session = make_workspace(runtime)
    first = EditorWindow(workspace)
    try:
        assert session.restore(first, lambda: EditorWindow(workspace))
        wait_until(app, lambda: first._restore_layout is None)
        labels = [first.tabs.tabText(index) for index in range(first.tabs.count())]
        assert labels == ["plain.txt", tr("새 문서"), "korean.txt", "saved.txt"]
        for index, name in enumerate(("plain", "draft", "korean", "saved")):
            first.tabs.setCurrentIndex(index)
            tab = first.tabs.widget(index)
            wait_until(app, lambda tab=tab: tab.edit_controller is not None and tab._edit_loaded
                       and tab.edit_pending == 0)
            assert tab.edit_dirty and text_of(tab) == expected[name], name
            wait_until(app, lambda index=index: first.tabs.tabText(index).endswith(" *"))
        korean_tab = first.tabs.widget(2)
        assert korean_tab._edit_source_encoding == "cp949"
        first.save_current(False, korean_tab)
        wait_until(app, lambda: not korean_tab.edit_saving and not korean_tab.edit_dirty)
        assert korean.read_bytes() == expected["korean"].decode("utf-8").encode("cp949")
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
        settle(app, workspace)
        fs.font_settings().set_startup_mode("new")  # closing now asks, and discarding drops the backups
        assert first.quit_application()
    finally:
        close_all(workspace)
        keeper.release()
    assert not own.exists()


def test_a_backup_whose_file_changed_is_kept_and_the_file_is_shown(tmp_path, runtime, monkeypatch):
    app = qapp()
    path = tmp_path / "a.txt"
    path.write_bytes(b"hello\n")
    workspace, keeper, session = make_workspace(runtime)
    window = EditorWindow(workspace)
    window.show()
    try:
        edited = editing(app, window, path)
        type_text(app, edited, "X")
        settle(app, workspace)
        assert window.close()
        session.finish_quit()
    finally:
        close_all(workspace)
        keeper.release()
    path.write_bytes(b"changed elsewhere\n")

    workspace, keeper, session = make_workspace(runtime)
    first = EditorWindow(workspace)
    try:
        assert session.restore(first, lambda: EditorWindow(workspace))
        tab = None

        def shown():
            nonlocal tab
            tab = first.tabs.currentWidget()
            return tab is not None and tab.edit_controller is None and tab.first_page and tab.reader is not None
        wait_until(app, shown)
        assert tab.viewer.lines[0].startswith("changed")
        notices = [box for box in first.findChildren(QMessageBox) if box.windowTitle() == tr("복원하지 못한 변경 내용")]
        assert len(notices) == 1 and keeper.own.path.parent.name in notices[0].text()
        assert len(list(keeper.own.path.parent.glob("proc-*/*.json"))) == 1
    finally:
        close_all(workspace)
        keeper.release()
    assert len(list(runtime.glob("proc-*/*.json"))) == 1


CRASHING_APP = r'''
import os, sys
from PySide6.QtCore import QTimer
from PySide6.QtTest import QTest
from gavi_desktop import app

state = {"typed": False}

class TestWindow(app.EditorWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_timer = QTimer(self)
        self.test_timer.timeout.connect(self.step)
        self.test_timer.start(50)
        QTimer.singleShot(30000, lambda: os._exit(3))

    def step(self):
        session = self.tabs.currentWidget()
        if session is None or session.edit_controller is None or not session._edit_loaded:
            return
        if not state["typed"] and session.edit_pending == 0 and session.edit_canvas.isEnabled():
            QTest.keyClicks(session.edit_canvas, "unsaved crash text")
            state["typed"] = True
            return
        if state["typed"] and session._backup_manifest is not None and self.workspace.session is not None:
            self.workspace.session.write_current()
            if self.workspace.session._last is not None and "backup" in self.workspace.session._last:
                os._exit(0)  # crash: nothing closes, nothing is cleaned up

app.EditorWindow = TestWindow
sys.exit(app.main())
'''

RESTORED_APP = r'''
import json, sys
from PySide6.QtCore import QTimer
from gavi_desktop import app

class TestWindow(app.EditorWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_timer = QTimer(self)
        self.test_timer.timeout.connect(self.check)
        self.test_timer.start(50)
        QTimer.singleShot(30000, self.close)

    def check(self):
        session = self.tabs.currentWidget()
        if session is None or session.edit_controller is None or not session._edit_loaded or session.edit_pending:
            return
        self.test_timer.stop()
        document = session.edit_controller.document()
        print("RESTORED " + json.dumps([self.tabs.tabText(0), document.read(0, document.size).decode()]), flush=True)
        session.edit_controller.discard_backup()
        session.edit_dirty = False
        self.close()

app.EditorWindow = TestWindow
sys.exit(app.main())
'''


def test_unsaved_work_of_a_crashed_editor_comes_back_at_the_next_start(tmp_path):
    config = Path(os.environ[fs.CONFIG_DIR_ENV])
    config.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SOURCE), env.get("PYTHONPATH"))))
    crashed = subprocess.run([sys.executable, "-c", CRASHING_APP], env=env, capture_output=True, text=True,
                             timeout=60, check=False)
    assert crashed.returncode == 0, crashed.stderr
    leftovers = list((config / "workspace").glob("proc-*/*.json"))
    assert len(leftovers) == 1
    restarted = subprocess.run([sys.executable, "-c", RESTORED_APP], env=env, capture_output=True, text=True,
                               timeout=60, check=False)
    assert restarted.returncode == 0, restarted.stderr
    line = next(line for line in restarted.stdout.splitlines() if line.startswith("RESTORED "))
    label, text = json.loads(line.removeprefix("RESTORED "))
    assert label.startswith(tr("새 문서")) and text == "unsaved crash text"
