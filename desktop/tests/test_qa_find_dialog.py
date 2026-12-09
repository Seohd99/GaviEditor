"""Find/replace tabs and Enter at the end of the document.

These tests use real windows, keyboard focus and key events. The end of
document prompt is the real QMessageBox, answered from the keyboard; nothing
replaces it with a patched function.
"""

import os
import sys
import time

import pytest
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QInputMethodEvent, QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
if not hasattr(core, "EditableDocument"):
    pytest.skip("editable native extension not built", allow_module_level=True)

from gavi_desktop import i18n
from gavi_desktop.app import EditorWindow

OK = QMessageBox.StandardButton.Ok
ENTER = Qt.Key.Key_Return
ESCAPE = Qt.Key.Key_Escape
CTRL = Qt.KeyboardModifier.ControlModifier
# BOM, CRLF, CR and LF, Hangul and a long line around four matches of "foo".
MANY = b"\xef\xbb\xbf" + "가 foo 한글\r\n".encode() + b"x" * 5000 + b" foo\rfoo\n" + "끝 foo".encode()
ONE = "한글 줄\r\nfoo 끝\n".encode()


def app():
    return QApplication.instance() or QApplication([])


def wait_for(predicate, timeout=5):
    application = app()
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        application.processEvents()
        time.sleep(0.005)
    assert predicate()


def settle(pane):
    """Let searches finish, including a prompt and the search it starts."""
    for _ in range(3):
        wait_for(lambda: pane.background_idle() and pane.edit_pending == 0)
        app().processEvents()


def press(key, modifier=Qt.KeyboardModifier.NoModifier, *, repeat=False):
    """Deliver a key like the platform does: to whatever has keyboard focus now."""
    widget = QApplication.focusWidget()
    assert widget is not None, "no widget has keyboard focus"
    if repeat:
        text = {ENTER: "\r", ESCAPE: "\x1b"}.get(key, "")
        QApplication.sendEvent(widget, QKeyEvent(QEvent.Type.KeyPress, key, modifier, text, True))
    else:
        QTest.keyClick(widget, key, modifier)
    return widget


def commit(text):
    """Type Hangul the way an input method delivers it to the focused widget."""
    event = QInputMethodEvent("", [])
    event.setCommitString(text)
    QApplication.sendEvent(QApplication.focusWidget(), event)


class PromptDriver:
    """Answer each real end of document prompt from the keyboard.

    Enter and Escape held since before the prompt keep auto-repeating at it
    first; then one fresh key from ``answers`` answers it (Escape must
    cancel, which the static prompt does not expose). offscreen has no
    window manager, so when the prompt closes with no window active, its
    owner is activated as Windows does for an owned window.
    """

    def __init__(self, *answers):
        self.answers = list(answers)
        self.prompts = []
        self.errors = []
        self._busy = False
        self._timer = QTimer()
        self._timer.setInterval(5)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    def stop(self):
        self._timer.stop()

    def _poll(self):
        box = QApplication.activeModalWidget()
        if self._busy or not isinstance(box, QMessageBox) or not box.isVisible():
            return
        focus = QApplication.focusWidget()
        if QApplication.activeWindow() is not box or focus is None or not box.isAncestorOf(focus):
            return  # keys reach a prompt only once it is the active window
        self._busy = True
        try:
            default = box.defaultButton()
            seen = {
                "text": box.text(),
                "owner": box.parentWidget(),
                "default": box.standardButton(default) if default is not None else None,
                "focus_on_default": default is not None and focus is default,
            }
            self.prompts.append(seen)
            owner = box.parentWidget().window()
            for held in (ENTER, ESCAPE, ENTER):
                if box.isVisible():
                    press(held, repeat=True)
            seen["open_after_held_keys"] = box.isVisible()
            if box.isVisible():
                if not self.answers:
                    raise AssertionError("unexpected prompt: " + box.text())
                press(self.answers.pop(0))
            seen["closed"] = not box.isVisible()
            if not box.isVisible() and QApplication.activeWindow() is None:
                owner.activateWindow()
        except Exception as exc:  # noqa: BLE001 - never leave a failed test inside a modal dialog
            self.errors.append(exc)
            if box.isVisible():
                box.reject()
        finally:
            self._busy = False

    def check(self, count, expected="처음부터"):
        assert not self.errors
        assert len(self.prompts) == count
        for seen in self.prompts:
            assert expected in seen["text"]
            assert seen["default"] == OK and seen["focus_on_default"]
            assert seen["open_after_held_keys"] and seen["closed"]


def close(window, monkeypatch):
    if window._find_dialog is not None:
        window._find_dialog.close()
    # Only for the save question of a document a failed test left modified.
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    window.close()
    window._registration_pool.shutdown(wait=True)
    for session in window._retired:
        session.pool.shutdown(wait=True)
        if session.edit_controller is not None:
            session.edit_controller.wait()
        for controller in session._retired_edit_controllers:
            controller.wait()


def open_window(path, editable, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    app()
    window = EditorWindow()
    window.show()
    window.open_file(path)
    wait_for(lambda: window.current_session() is not None and window.current_session().first_page)
    pane = window.current_session()
    if editable:
        pane.begin_edit()
        wait_for(lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
    window.activateWindow()
    (pane.edit_canvas if editable else pane.viewer).setFocus()
    wait_for(lambda: QApplication.activeWindow() is window)
    return window, pane


def open_dialog(window, shortcut="F"):
    """Open the dialog with Ctrl+F or Ctrl+H typed in the editor window."""
    assert QApplication.activeWindow() is window
    press(getattr(Qt.Key, "Key_" + shortcut), CTRL)
    dialog = window._find_dialog
    wait_for(lambda: dialog is not None and QApplication.activeWindow() is dialog)
    return dialog


def current_match(pane):
    if pane.edit_controller is not None:
        return pane.edit_canvas.anchor, pane.edit_canvas.caret
    return pane._search_next


def match_at(pane, content, index):
    start = -1
    for _ in range(index + 1):
        start = content.index(b"foo", start + 1)
    return (start, start + 3) if pane.edit_controller is not None else start + 3


def document_bytes(pane, path):
    if pane.edit_controller is not None:
        assert not pane.edit_dirty
        return pane.edit_controller._session.document.read(0, 1 << 16)
    return path.read_bytes()


def keyboard_in(widget):
    assert QApplication.activeWindow() is widget.window()
    assert QApplication.focusWidget() is widget


def test_find_and_replace_are_two_tabs_sharing_inputs(tmp_path, monkeypatch):
    path = tmp_path / "tabs.txt"
    path.write_bytes(ONE)
    window, pane = open_window(path, True, monkeypatch)
    try:
        dialog = open_dialog(window, "F")
        tabs = dialog.mode_tabs
        assert [tabs.tabText(index) for index in range(tabs.count())] == ["찾기", "바꾸기"]
        assert "Ctrl+F" in tabs.tabToolTip(0) and "Ctrl+H" in tabs.tabToolTip(1)
        assert dialog.windowTitle() == "찾기 및 바꾸기"
        label = dialog._form.labelForField(dialog.replace_edit)
        assert label.buddy() is dialog.replace_edit
        assert dialog._form.labelForField(dialog.find_edit).buddy() is dialog.find_edit

        def visible():
            widgets = (dialog.find_edit, dialog.replace_edit, label, dialog.match_case,
                       dialog.find_prev_button, dialog.find_next_button,
                       dialog.select_all_button, dialog.replace_button, dialog.replace_all_button, dialog.close_button)
            return [widget.isVisible() for widget in widgets]

        assert tabs.currentIndex() == 0
        assert visible() == [True, False, False, True, True, True, True, False, False, True]
        assert dialog.find_next_button.isDefault()
        assert not any(button.autoDefault() for button in
                       (dialog.find_prev_button, dialog.select_all_button,
                        dialog.replace_button, dialog.replace_all_button))
        keyboard_in(dialog.find_edit)
        QTest.keyClicks(QApplication.focusWidget(), "foo")
        press(Qt.Key.Key_Tab)
        keyboard_in(dialog.match_case)
        press(Qt.Key.Key_Space)
        assert not dialog.match_case.isChecked()

        # The tab header switches without clearing anything.
        QTest.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=tabs.tabRect(1).center())
        assert tabs.currentIndex() == 1
        assert visible() == [True, True, True, True, True, True, False, True, True, True]
        assert dialog.find_next_button.isDefault()
        assert dialog.find_edit.text() == "foo" and not dialog.match_case.isChecked()
        QTest.mouseClick(dialog.replace_edit, Qt.MouseButton.LeftButton)
        keyboard_in(dialog.replace_edit)
        commit("바")
        QTest.mouseClick(tabs, Qt.MouseButton.LeftButton, pos=tabs.tabRect(0).center())
        assert visible() == [True, False, False, True, True, True, True, False, False, True]
        keyboard_in(dialog.find_edit)  # not left on a hidden input
        assert (dialog.find_edit.text(), dialog.replace_edit.text()) == ("foo", "바")
        assert not dialog.match_case.isChecked()

        # Ctrl+H / Ctrl+F (and Ctrl+Tab) switch while the dialog has the keyboard.
        press(Qt.Key.Key_H, CTRL)
        assert tabs.currentIndex() == 1
        keyboard_in(dialog.replace_edit)
        assert dialog.replace_edit.selectedText() == "바"
        press(Qt.Key.Key_F, CTRL)
        assert tabs.currentIndex() == 0
        keyboard_in(dialog.find_edit)
        press(Qt.Key.Key_Tab, CTRL)
        assert tabs.currentIndex() == 1

        # ... and from the editor window, keeping what the open dialog holds.
        window.activateWindow()
        pane.edit_canvas.setFocus()
        wait_for(lambda: QApplication.activeWindow() is window)
        assert open_dialog(window, "F") is dialog and tabs.currentIndex() == 0
        keyboard_in(dialog.find_edit)
        window.activateWindow()
        wait_for(lambda: QApplication.activeWindow() is window)
        assert open_dialog(window, "H") is dialog and tabs.currentIndex() == 1
        keyboard_in(dialog.replace_edit)
        assert (dialog.find_edit.text(), dialog.replace_edit.text()) == ("foo", "바")
        assert not dialog.match_case.isChecked()
        assert document_bytes(pane, path) == ONE
    finally:
        close(window, monkeypatch)


def test_dialog_text_in_english(tmp_path, monkeypatch):
    monkeypatch.setattr(i18n, "_language", "en")
    path = tmp_path / "english.txt"
    path.write_bytes(ONE)
    window, _pane = open_window(path, False, monkeypatch)
    try:
        dialog = open_dialog(window, "H")
        tabs = dialog.mode_tabs
        assert [tabs.tabText(index) for index in range(tabs.count())] == ["Find", "Replace"]
        assert tabs.tabToolTip(1) == "Replace (Ctrl+H)"
        assert dialog.windowTitle() == "Find and Replace"
        assert [button.text() for button in (dialog.find_prev_button, dialog.find_next_button,
                                             dialog.replace_button, dialog.replace_all_button)] == [
            "Find &Previous", "&Find Next", "&Replace", "Replace &All",
        ]
        assert dialog.select_all_button.text() == "Select &All"
        assert dialog.match_case.text() == "Match &case"
        assert dialog._form.labelForField(dialog.replace_edit).text() == "Replace with"
    finally:
        close(window, monkeypatch)


@pytest.mark.parametrize("editable", [False, True], ids=["read", "edit"])
def test_held_enter_through_the_end_of_many_matches(tmp_path, monkeypatch, editable):
    path = tmp_path / "many.txt"
    path.write_bytes(MANY)
    window, pane = open_window(path, editable, monkeypatch)
    driver = PromptDriver(ENTER)
    try:
        dialog = open_dialog(window, "F")
        QTest.keyClicks(QApplication.focusWidget(), "foo")
        for index in range(4):  # a fresh press, then the key repeats
            press(ENTER, repeat=index > 0)
            settle(pane)
            assert current_match(pane) == match_at(pane, MANY, index)
            keyboard_in(dialog.find_edit)
        assert not driver.prompts

        # The end: the held key cannot answer the prompt; a fresh Enter is OK.
        press(ENTER, repeat=True)
        settle(pane)
        driver.check(1)
        assert driver.prompts[0]["owner"] is dialog
        assert current_match(pane) == match_at(pane, MANY, 0)
        keyboard_in(dialog.find_edit)

        # That Enter keeps repeating: nothing happens until a fresh press.
        for _ in range(3):
            press(ENTER, repeat=True)
            settle(pane)
        assert current_match(pane) == match_at(pane, MANY, 0)
        keyboard_in(dialog.find_edit)
        press(ENTER)
        settle(pane)
        assert current_match(pane) == match_at(pane, MANY, 1)
        driver.check(1)
        assert document_bytes(pane, path) == MANY
    finally:
        driver.stop()
        close(window, monkeypatch)


@pytest.mark.parametrize("editable", [False, True], ids=["read", "edit"])
def test_one_match_escape_then_consecutive_prompt(tmp_path, monkeypatch, editable):
    path = tmp_path / "one.txt"
    path.write_bytes(ONE)
    window, pane = open_window(path, editable, monkeypatch)
    driver = PromptDriver(ESCAPE, ENTER)
    try:
        dialog = open_dialog(window, "F")
        QTest.keyClicks(QApplication.focusWidget(), "foo")
        press(ENTER)
        settle(pane)
        assert current_match(pane) == match_at(pane, ONE, 0)

        # Escape is an explicit Cancel: no wrap, keyboard back in the dialog.
        press(ENTER, repeat=True)
        settle(pane)
        driver.check(1)
        assert "검색 결과가 없습니다" in dialog.status_label.text()
        assert current_match(pane) == match_at(pane, ONE, 0)
        keyboard_in(dialog.find_edit)
        for _ in range(2):
            press(ENTER, repeat=True)
            settle(pane)
        driver.check(1)

        # A fresh Enter asks again; OK finds the only match from the start.
        dialog.set_status("")
        press(ENTER)
        settle(pane)
        driver.check(2)
        assert current_match(pane) == match_at(pane, ONE, 0)
        assert "검색 결과가 없습니다" not in dialog.status_label.text()
        keyboard_in(dialog.find_edit)
        assert document_bytes(pane, path) == ONE
    finally:
        driver.stop()
        close(window, monkeypatch)


@pytest.mark.parametrize("editable", [False, True], ids=["read", "edit"])
def test_missing_text_reports_no_match_without_repeated_prompts(tmp_path, monkeypatch, editable):
    path = tmp_path / "none.txt"
    path.write_bytes(MANY)
    window, pane = open_window(path, editable, monkeypatch)
    driver = PromptDriver(ENTER)
    try:
        if editable:  # from the end, the search can start over once
            pane._edit_command("document_end", False)
            settle(pane)
            pane.edit_canvas.setFocus()
        before = current_match(pane)
        dialog = open_dialog(window, "F")
        commit("없는 말")
        press(ENTER)
        settle(pane)
        for _ in range(3):
            press(ENTER, repeat=True)
            settle(pane)
        driver.check(1 if editable else 0)
        assert "검색 결과가 없습니다" in dialog.status_label.text()
        assert current_match(pane) == before
        keyboard_in(dialog.find_edit)
        assert document_bytes(pane, path) == MANY
    finally:
        driver.stop()
        close(window, monkeypatch)


def test_enter_in_replace_tab_finds_and_only_buttons_replace(tmp_path, monkeypatch):
    content = b"foo foo foo\nfoo foo\nfoo foo\n"
    path = tmp_path / "replace.txt"
    path.write_bytes(content)
    window, pane = open_window(path, True, monkeypatch)
    driver = PromptDriver()
    document = pane.edit_controller._session.document
    try:
        dialog = open_dialog(window, "H")
        assert dialog.mode_tabs.currentIndex() == 1
        keyboard_in(dialog.find_edit)  # nothing to find yet
        QTest.keyClicks(QApplication.focusWidget(), "foo")
        press(Qt.Key.Key_Tab)
        keyboard_in(dialog.replace_edit)
        QTest.keyClicks(dialog.replace_edit, "X")
        for index in range(2):
            press(ENTER, repeat=index > 0)
            settle(pane)
        assert current_match(pane) == (4, 7)
        assert document.read(0, 64) == content

        # Clicking Replace replaces once and leaves the keyboard on it...
        QTest.mouseClick(dialog.replace_button, Qt.MouseButton.LeftButton)
        settle(pane)
        assert document.read(0, 64) == b"foo X foo\nfoo foo\nfoo foo\n"
        assert current_match(pane) == (6, 9)
        keyboard_in(dialog.replace_button)
        # ... where Enter, also held, still only finds.
        press(ENTER)
        settle(pane)
        assert current_match(pane) == (10, 13)
        press(ENTER, repeat=True)
        settle(pane)
        assert current_match(pane) == (14, 17)
        assert document.read(0, 64) == b"foo X foo\nfoo foo\nfoo foo\n"
        keyboard_in(dialog.replace_button)
        # Space chooses the focused button explicitly.
        press(Qt.Key.Key_Space)
        settle(pane)
        assert document.read(0, 64) == b"foo X foo\nfoo X\nfoo foo\n"

        for _ in range(8):
            if QApplication.focusWidget() is dialog.replace_all_button:
                break
            press(Qt.Key.Key_Tab)
        keyboard_in(dialog.replace_all_button)
        before = current_match(pane)
        press(ENTER)
        settle(pane)
        assert current_match(pane) != before
        assert document.read(0, 64) == b"foo X foo\nfoo X\nfoo foo\n"
        driver.check(0)
    finally:
        driver.stop()
        close(window, monkeypatch)


def test_f3_prompt_from_editor_keeps_held_enter_out_of_document(tmp_path, monkeypatch):
    path = tmp_path / "f3.txt"
    path.write_bytes(ONE)
    window, pane = open_window(path, True, monkeypatch)
    driver = PromptDriver(ENTER)
    document = pane.edit_controller._session.document
    try:
        dialog = open_dialog(window, "F")
        QTest.keyClicks(QApplication.focusWidget(), "foo")
        press(ENTER)
        settle(pane)
        match = match_at(pane, ONE, 0)
        assert current_match(pane) == match
        press(ESCAPE)
        assert not dialog.isVisible()
        window.activateWindow()
        pane.edit_canvas.setFocus()
        wait_for(lambda: QApplication.activeWindow() is window)

        press(Qt.Key.Key_F3)
        settle(pane)
        driver.check(1)
        assert driver.prompts[0]["owner"] is pane
        assert current_match(pane) == match
        keyboard_in(pane.edit_canvas)
        # The Enter that answered keeps repeating into the editor: ignored.
        for _ in range(3):
            press(ENTER, repeat=True)
            settle(pane)
        assert document.read(0, 64) == ONE and not pane.edit_dirty
        assert current_match(pane) == match
        # A fresh Enter is typing again (the file's first newline is CRLF).
        press(ENTER)
        settle(pane)
        assert document.read(0, 64) == ONE.replace(b"foo", b"\r\n")
        pane._edit_command("undo", None)
        settle(pane)
        assert document.read(0, 64) == ONE and not pane.edit_dirty
    finally:
        driver.stop()
        close(window, monkeypatch)


def test_dialog_mnemonics_and_shift_f3_drive_find_select_and_replace(tmp_path, monkeypatch):
    alt = Qt.KeyboardModifier.AltModifier
    shift = Qt.KeyboardModifier.ShiftModifier
    content = b"foo Foo foo\nfoo\n"
    path = tmp_path / "mnemonics.txt"
    path.write_bytes(content)
    window, pane = open_window(path, True, monkeypatch)
    driver = PromptDriver()
    document = pane.edit_controller._session.document
    try:
        dialog = open_dialog(window, "F")
        keyboard_in(dialog.find_edit)
        QTest.keyClicks(QApplication.focusWidget(), "foo")
        # Alt+C toggles case-sensitivity; Alt+F finds next, Alt+P finds previous.
        assert dialog.match_case.isChecked()
        press(Qt.Key.Key_C, alt)
        wait_for(lambda: not dialog.match_case.isChecked())
        press(Qt.Key.Key_F, alt)
        wait_for(lambda: pane.edit_pending == 0 and current_match(pane) == (0, 3))
        press(Qt.Key.Key_F, alt)
        wait_for(lambda: pane.edit_pending == 0 and current_match(pane) == (4, 7))
        press(Qt.Key.Key_P, alt)
        wait_for(lambda: pane.edit_pending == 0 and current_match(pane) == (0, 3))
        press(Qt.Key.Key_C, alt)
        wait_for(lambda: dialog.match_case.isChecked())
        press(Qt.Key.Key_F, alt)
        wait_for(lambda: pane.edit_pending == 0 and current_match(pane) == (8, 11))
        press(Qt.Key.Key_F3, shift)
        settle(pane)
        assert current_match(pane) == (0, 3)

        # Alt+A on Find tab selects all matches; Alt+A on Replace tab replaces all.
        press(Qt.Key.Key_A, alt)
        wait_for(lambda: pane.edit_pending == 0 and "3" in dialog.status_label.text()
                 and pane.edit_canvas.highlight_pattern == "foo")

        press(Qt.Key.Key_H, CTRL)
        assert dialog.mode_tabs.currentIndex() == 1
        keyboard_in(dialog.replace_edit)
        QTest.keyClicks(dialog.replace_edit, "bar")
        pane._edit_command("document_home", False)
        settle(pane)
        press(Qt.Key.Key_F, alt)
        wait_for(lambda: pane.edit_pending == 0 and current_match(pane) == (0, 3))
        press(Qt.Key.Key_R, alt)
        wait_for(lambda: pane.edit_pending == 0 and not pane.edit_replacing
                 and document.read(0, 64) == b"bar Foo foo\nfoo\n" and current_match(pane) == (8, 11))
        press(Qt.Key.Key_A, alt)
        wait_for(lambda: pane.edit_pending == 0 and not pane.edit_replacing
                 and document.read(0, 64) == b"bar Foo bar\nbar\n")

        # Shift+F3 also works directly from the editor window.
        press(ESCAPE)
        window.activateWindow()
        pane.edit_canvas.setFocus()
        wait_for(lambda: QApplication.activeWindow() is window)
        pane._edit_command("undo", None)
        pane._edit_command("undo", None)
        settle(pane)
        assert document.read(0, 64) == content
        pane.edit_canvas.command.emit("document_end", False)
        settle(pane)
        press(Qt.Key.Key_F3, shift)
        settle(pane)
        assert current_match(pane) == (12, 15)
        press(Qt.Key.Key_F3, shift)
        settle(pane)
        assert current_match(pane) == (8, 11)
        driver.check(0)
    finally:
        driver.stop()
        close(window, monkeypatch)


@pytest.mark.parametrize("editable", [False, True], ids=["read", "edit"])
def test_find_previous_wraps_from_end_after_prompt_and_cancels_on_escape(tmp_path, monkeypatch, editable):
    path = tmp_path / "wrap_prev.txt"
    path.write_bytes(MANY)
    window, pane = open_window(path, editable, monkeypatch)
    driver = PromptDriver(ESCAPE, ENTER)
    try:
        dialog = open_dialog(window, "F")
        QTest.keyClicks(QApplication.focusWidget(), "foo")
        press(ENTER)
        settle(pane)
        first_match = match_at(pane, MANY, 0)
        last_match = match_at(pane, MANY, 3)
        if not editable:
            # Read mode stores the start of the first match in _search_prev; ensure backward reaches start.
            assert pane._search_prev == MANY.index(b"foo")

        # Escape cancels wrapping from the beginning of the document.
        press(Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
        settle(pane)
        driver.check(1, expected="끝에서부터")
        assert "검색 결과가 없습니다" in dialog.status_label.text()

        # Enter accepts wrapping to the last match, then Shift+F3 walks backwards.
        dialog.set_status("")
        press(Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
        settle(pane)
        driver.check(2, expected="끝에서부터")
        assert current_match(pane) == last_match
        for index in (2, 1, 0):
            press(Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
            settle(pane)
            assert current_match(pane) == match_at(pane, MANY, index)
        assert current_match(pane) == first_match
        assert document_bytes(pane, path) == MANY
    finally:
        driver.stop()
        close(window, monkeypatch)


def test_close_button_does_not_steal_default_on_reopen(tmp_path, monkeypatch):
    path = tmp_path / "reopen.txt"
    path.write_bytes(ONE)
    window, pane = open_window(path, False, monkeypatch)
    try:
        dialog = open_dialog(window, "F")
        assert dialog.find_next_button.isDefault()
        assert not dialog.close_button.isDefault()

        QTest.mouseClick(dialog.close_button, Qt.MouseButton.LeftButton)
        wait_for(lambda: not dialog.isVisible())

        window.activateWindow()
        pane.viewer.setFocus()
        wait_for(lambda: QApplication.activeWindow() is window)

        reopened = open_dialog(window, "F")
        assert reopened is dialog
        assert reopened.find_next_button.isDefault()
        assert not reopened.close_button.isDefault()
        assert QApplication.focusWidget() is reopened.find_edit

        QTest.keyClicks(reopened.find_edit, "foo")
        press(ENTER)
        settle(pane)
        assert reopened.isVisible()
        assert current_match(pane) == match_at(pane, ONE, 0)
    finally:
        close(window, monkeypatch)
