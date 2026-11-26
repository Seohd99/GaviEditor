import os
import time
from threading import Event

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import app as app_module
from gavi_desktop import font_settings as fs
from gavi_desktop.app import EditorWindow
from PySide6.QtCore import QMimeData, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox


def app():
    return QApplication.instance() or QApplication([])


def wait_for(application, predicate):
    deadline = time.monotonic() + 8
    while not predicate() and time.monotonic() < deadline:
        application.processEvents()
        time.sleep(0.005)
    assert predicate()


def answer_dialog(label, remember=False, delay=0):
    errors = []

    def answer():
        dialog = QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, QMessageBox)
            buttons = {button.text(): button for button in dialog.buttons()}
            assert {"읽기 모드", "편집 모드", "취소"} <= buttons.keys()
            dialog.checkBox().setChecked(remember)
            buttons[label].click()
        except Exception as exc:  # noqa: BLE001 - do not leave a failed UI assertion in a modal dialog
            errors.append(exc)
            if dialog is not None:
                dialog.close()

    QTimer.singleShot(delay, answer)
    return errors


def close(window):
    window.close()
    window._registration_pool.shutdown(wait=True)
    for session in window._retired:
        session.pool.shutdown(wait=True)
        if session.edit_controller is not None:
            session.edit_controller.wait()
        for controller in session._retired_edit_controllers:
            controller.wait()


@pytest.mark.parametrize(("label", "expected"), [("읽기 모드", "read"), ("편집 모드", "edit")])
def test_dialog_remembers_selected_mode_and_settings_can_be_changed(label, expected, monkeypatch):
    app()
    first, second = EditorWindow(), EditorWindow()
    try:
        assert fs.font_settings().open_mode() == "ask"
        errors = answer_dialog(label, remember=True)
        assert first._choose_open_mode() == expected
        assert not errors
        assert fs.FontSettings().open_mode() == expected
        assert first.open_mode_actions[expected].isChecked()
        assert second.open_mode_actions[expected].isChecked()
        monkeypatch.setattr(QMessageBox, "exec", lambda *_args: pytest.fail("remembered choice asked again"))
        assert second._choose_open_mode() == expected
        second.open_mode_actions["ask"].trigger()
        assert first.open_mode_actions["ask"].isChecked()
        assert fs.FontSettings().open_mode() == "ask"
    finally:
        close(first)
        close(second)


def test_cancel_with_remember_checked_opens_nothing_and_does_not_save(tmp_path):
    app()
    path = tmp_path / "existing.txt"
    path.write_bytes(b"unchanged")
    window = EditorWindow()
    try:
        errors = answer_dialog("취소", remember=True)
        assert not window.open_paths([path])
        assert not errors
        assert window.tabs.count() == 0
        assert window._registration_pool.idle()
        assert fs.font_settings().open_mode() == "ask"
        assert not (tmp_path / "gavi-config" / "GaviEditor.ini").exists()
        assert path.read_bytes() == b"unchanged"
    finally:
        close(window)


@pytest.mark.parametrize(("label", "editing"), [("읽기 모드", False), ("편집 모드", True)])
def test_open_multiple_files_in_chosen_mode_and_save_only_on_request(tmp_path, monkeypatch, label, editing):
    core = pytest.importorskip("gavi_core")
    if editing and not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    application = app()
    files = [tmp_path / "first.txt", tmp_path / "utf16.txt"]
    contents = [b"alpha\n", b"\xff\xfe" + "한글".encode("utf-16-le")]
    for path, data in zip(files, contents, strict=True):
        path.write_bytes(data)
    window = EditorWindow()
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", lambda *args: ([str(path) for path in files], ""))
    window.show()
    try:
        errors = answer_dialog(label)
        window.open_dialog()
        assert not errors
        wait_for(application, lambda: window.tabs.count() == 2)
        panes = [window.tabs.widget(index) for index in range(2)]
        if editing:
            wait_for(application, lambda: all(pane.edit_controller is not None and pane.edit_pending == 0 and
                                              pane.edit_canvas.isEnabled() for pane in panes))
        else:
            wait_for(application, lambda: all(pane.reader is not None for pane in panes))
            assert all(pane.edit_controller is None for pane in panes)
        assert [path.read_bytes() for path in files] == contents
        assert not warnings
        if editing:
            window.tabs.setCurrentWidget(panes[1])
            panes[1]._edit_command("insert", "앞")
            wait_for(application, lambda: panes[1].edit_pending == 0 and panes[1].edit_dirty)
            assert files[1].read_bytes() == contents[1]
            assert window.save_current()
            wait_for(application, lambda: panes[1].edit_pending == 0 and not panes[1].edit_dirty)
            assert files[1].read_bytes() == b"\xff\xfe" + "앞한글".encode("utf-16-le")
    finally:
        close(window)


def test_failed_initial_edit_restores_read_page(tmp_path, monkeypatch):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    application = app()
    path = tmp_path / "ambiguous.txt"
    original = "é\n".encode()
    path.write_bytes(original)
    first_read_started, release_first_read = Event(), Event()
    read_viewport = app_module._read_viewport
    warnings = []

    def delay_first_read(*args):
        if not first_read_started.is_set():
            first_read_started.set()
            assert release_first_read.wait(10)
        return read_viewport(*args)

    monkeypatch.setattr(app_module, "_read_viewport", delay_first_read)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: warnings.append(_args[-1]))
    window = EditorWindow()
    window.show()
    try:
        window.open_file(path, mode="edit")
        wait_for(application, lambda: first_read_started.is_set() and bool(warnings))
        session = window.tabs.currentWidget()
        wait_for(application, lambda: session.edit_controller is None)
        assert "UTF-8과 한국어 인코딩이 모두 가능한" in warnings[0]
        release_first_read.set()
        wait_for(application, lambda: not session._seek_running)
        assert window.tabs.count() == 1
        assert session.viewer.lines == ("é",)
        assert path.read_bytes() == original
    finally:
        release_first_read.set()
        close(window)


def test_drop_on_split_pane_opens_files_in_that_pane_and_chosen_mode(tmp_path, monkeypatch):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    application = app()
    first, other, dropped = tmp_path / "first.txt", tmp_path / "other.txt", tmp_path / "dropped.txt"
    first.write_bytes(b"first")
    other.write_bytes(b"other")
    dropped.write_bytes(b"dropped")
    window = EditorWindow()
    window.show()
    try:
        window.open_file(first)
        wait_for(application, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().reader is not None)
        window.open_file(other)
        wait_for(application, lambda: window.tabs.count() == 2 and window.tabs.currentWidget().reader is not None)
        window.set_split(True)
        pane = window.split_tabs.currentWidget()
        assert pane is not None
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(dropped))])
        event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        errors = answer_dialog("편집 모드", delay=30)
        pane.dropEvent(event)
        assert event.isAccepted()
        wait_for(application, lambda: window.split_tabs.count() == 2)
        assert not errors
        opened = window.split_tabs.currentWidget()
        wait_for(application, lambda: opened.edit_controller is not None and opened.edit_pending == 0 and
                 opened.edit_canvas.isEnabled())
        assert window.tabs.count() == 1
        assert dropped.read_bytes() == b"dropped"
    finally:
        close(window)


def test_reopening_existing_tab_does_not_change_its_mode(tmp_path, monkeypatch):
    application = app()
    path = tmp_path / "existing.txt"
    path.write_bytes(b"original")
    window = EditorWindow()
    window.show()
    try:
        monkeypatch.setattr(window, "_choose_open_mode", lambda: "read")
        assert window.open_paths([path])
        wait_for(application, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().reader is not None)
        session = window.tabs.currentWidget()
        monkeypatch.setattr(window, "_choose_open_mode", lambda: "edit")
        assert window.open_paths([path])
        wait_for(application, window._registration_pool.idle)
        application.processEvents()
        assert window.tabs.count() == 1 and window.tabs.currentWidget() is session
        assert session.edit_controller is None
        assert path.read_bytes() == b"original"
    finally:
        close(window)


def test_invalid_saved_open_mode_asks_again(tmp_path):
    app()
    config = tmp_path / "gavi-config" / "GaviEditor.ini"
    config.parent.mkdir(parents=True)
    config.write_text("[open]\nmode=unknown\n", encoding="utf-8")
    settings = fs.FontSettings()
    assert settings.open_mode() == "ask"
    assert "open_mode" in settings.load_problems
