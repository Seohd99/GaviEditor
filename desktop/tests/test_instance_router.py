import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import font_settings as fs
from gavi_desktop.app import EditorWindow, Workspace, _InstanceRouter, bring_to_front
from gavi_desktop.i18n import tr
from gavi_desktop.single_instance import InstanceServer, OpenRequest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

SOURCE = Path(__file__).resolve().parents[1] / "src"


def qapp():
    return QApplication.instance() or QApplication([])


def wait_until(app, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        app.processEvents()
        time.sleep(0.01)


class FakePrimary:
    def __init__(self):
        self.server = InstanceServer("gaviEditor-unused")
        self.closed = False

    def close(self):
        self.closed = True


def live_windows(workspace):
    return [window for window in workspace.windows if not window._closing]


def tab_names(window):
    return [window.tabs.tabText(index) for index in range(window.tabs.count())]


@pytest.fixture
def routed(tmp_path):
    app = qapp()
    fs.font_settings().set_open_mode("read")
    workspace = Workspace()
    primary = FakePrimary()
    first = EditorWindow(workspace)
    first.show()
    router = _InstanceRouter(workspace, primary)
    yield app, workspace, primary, router, first
    router.stop()
    for window in list(workspace.windows):
        window.close()
    app.processEvents()


def sample(tmp_path, name):
    path = tmp_path / name
    path.write_text(f"{name}\n", encoding="utf-8")
    return str(path)


def test_forwarded_files_open_as_tabs_in_last_active_window(routed, tmp_path):
    app, workspace, primary, _router, first = routed
    second = EditorWindow(workspace)
    second.show()
    workspace.last_active = first
    primary.server.requested.emit([OpenRequest((sample(tmp_path, "a.txt"),))])
    wait_until(app, lambda: tab_names(first) == ["a.txt"])
    assert tab_names(second) == []
    assert len(live_windows(workspace)) == 2


def test_new_window_setting_puts_forwarded_files_in_a_new_window(routed, tmp_path):
    app, workspace, primary, _router, first = routed
    fs.font_settings().set_open_target("window")
    primary.server.requested.emit([OpenRequest((sample(tmp_path, "a.txt"),))])
    wait_until(app, lambda: len(live_windows(workspace)) == 2)
    window = next(window for window in live_windows(workspace) if window is not first)
    wait_until(app, lambda: tab_names(window) == ["a.txt"])
    assert tab_names(first) == []


def test_launch_without_files_opens_a_new_window_with_a_blank_document(routed):
    app, workspace, primary, _router, first = routed
    primary.server.requested.emit([OpenRequest((), True)])
    wait_until(app, lambda: len(live_windows(workspace)) == 2)
    window = next(window for window in live_windows(workspace) if window is not first)
    assert tab_names(window) == [tr("새 문서")]


def test_launches_in_one_batch_ask_the_open_mode_once(routed, tmp_path, monkeypatch):
    app, _workspace, primary, _router, first = routed
    asked = []
    monkeypatch.setattr(EditorWindow, "_choose_open_mode", lambda self: asked.append(self) or "read")
    primary.server.requested.emit([OpenRequest((sample(tmp_path, "a.txt"),)),
                                   OpenRequest((sample(tmp_path, "b.txt"),))])
    wait_until(app, lambda: sorted(tab_names(first)) == ["a.txt", "b.txt"])
    assert asked == [first]


def test_launch_waits_while_a_dialog_is_open(routed, tmp_path, monkeypatch):
    app, _workspace, primary, _router, first = routed
    dialog_open = [True]
    monkeypatch.setattr(QApplication, "activeModalWidget", staticmethod(lambda: first if dialog_open[0] else None))
    primary.server.requested.emit([OpenRequest((sample(tmp_path, "a.txt"),))])
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        app.processEvents()
    assert tab_names(first) == []
    dialog_open[0] = False
    wait_until(app, lambda: tab_names(first) == ["a.txt"])


def test_last_window_closing_quits_only_without_pending_launches(routed, tmp_path, monkeypatch):
    app, workspace, primary, router, first = routed
    quits = []
    monkeypatch.setattr(app, "quit", lambda: quits.append(True))
    primary.server._pending.append(OpenRequest((sample(tmp_path, "a.txt"),)))
    first.close()
    wait_until(app, lambda: first._closing)
    router._last_window_closed()
    assert not quits and not primary.closed
    window = workspace.request_target()
    assert window is not None and window is not first
    wait_until(app, lambda: tab_names(window) == ["a.txt"])
    window.close()
    wait_until(app, lambda: window._closing)
    router._last_window_closed()
    assert quits == [True] and primary.closed


def test_bring_to_front_restores_minimized_window_without_unmaximizing():
    qapp()
    window = EditorWindow()
    try:
        window.showMaximized()
        window.setWindowState(window.windowState() | Qt.WindowState.WindowMinimized)
        bring_to_front(window)
        assert window.windowState() & Qt.WindowState.WindowMaximized
        assert not window.windowState() & Qt.WindowState.WindowMinimized
    finally:
        window.close()


def test_standalone_window_title_and_open_target_menu():
    qapp()
    window = EditorWindow(Workspace(standalone=True))
    try:
        assert window.windowTitle() == tr("{name} (독립 실행)", name="gaviEditor")
        assert window.open_target_actions["tab"].isChecked()
        window.open_target_actions["window"].trigger()
        assert fs.font_settings().open_target() == "window"
        assert window.open_target_actions["window"].isChecked()
        assert fs.FontSettings().open_target() == "window"
    finally:
        window.close()
    assert EditorWindow().windowTitle() == "gaviEditor"


PRIMARY_APP = r'''
import json, sys
from PySide6.QtCore import QTimer
from gavi_desktop import app

class TestWindow(app.EditorWindow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ready_printed = False
        self.test_timer = QTimer(self)
        self.test_timer.timeout.connect(self.check)
        self.test_timer.start(20)
        QTimer.singleShot(40000, self.close)

    def check(self):
        names = sorted(self.tabs.tabText(i) for i in range(self.tabs.count()))
        if names == ["first.txt"] and not self.ready_printed:
            self.ready_printed = True
            print("READY", flush=True)
        elif names == ["first.txt", "second.txt"]:
            self.test_timer.stop()
            print("TABS " + json.dumps(names), flush=True)
            self.close()

app.EditorWindow = TestWindow
sys.exit(app.main())
'''


def test_second_launch_adds_a_tab_to_the_running_editor(tmp_path):
    config = Path(os.environ[fs.CONFIG_DIR_ENV])
    config.mkdir(parents=True, exist_ok=True)
    (config / "GaviEditor.ini").write_text("[open]\nmode=read\n", encoding="utf-8")
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("first\n", encoding="utf-8")
    second.write_text("second\n", encoding="utf-8")
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(SOURCE), env.get("PYTHONPATH"))))
    running = subprocess.Popen([sys.executable, "-c", PRIMARY_APP, str(first)], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert running.stdout.readline().strip() == "READY"
        launched = subprocess.run([sys.executable, "-m", "gavi_desktop", second.name], cwd=tmp_path, env=env,
                                  capture_output=True, text=True, timeout=60, check=False)
        assert launched.returncode == 0, launched.stderr
        out, err = running.communicate(timeout=60)
    finally:
        if running.poll() is None:
            running.kill()
    assert running.returncode == 0, err
    assert 'TABS ["first.txt", "second.txt"]' in out
