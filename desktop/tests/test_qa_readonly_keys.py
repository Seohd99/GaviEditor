"""QA: read mode keys work like edit mode without an edit model.

Every check drives a real shown EditorWindow with QTest input on the focused
read view: Ctrl+Left/Right, Ctrl+Up/Down (with Shift), Ctrl+A, Ctrl+C and
double-click. Selections are source byte offsets, so a whole-file selection
reads nothing; Ctrl+C reads the selected bytes on a worker, capped at 64 MiB,
and the opened file never changes.
"""

import os
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop.model import MAX_READ
from gavi_desktop.text_geometry import text_advance
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

CTRL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier
NONE = Qt.KeyboardModifier.NoModifier
LINE = "alpha beta_1, 한글 😀x"
TEXT = LINE + "\r\nnext  line\n"


def app():
    return QApplication.instance() or QApplication([])


def wait_for(application, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        application.processEvents()
        time.sleep(0.005)
    assert predicate()


def close(window):
    window.close()
    window._registration_pool.shutdown(wait=True)
    for session in window._retired:
        session.pool.shutdown(wait=True)
        if session.edit_controller is not None:
            session.edit_controller.wait()


@pytest.fixture
def editor_window(monkeypatch):
    core = pytest.importorskip("gavi_core")
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    from gavi_desktop.app import EditorWindow

    application = app()
    window = EditorWindow()
    window.resize(900, 600)
    window.show()
    window.activateWindow()
    try:
        yield application, window, warnings
    finally:
        close(window)


def settled(pane):
    return (not pane._read_job_running and not pane._read_jobs and pane.wheel_request is None and
            not pane._seek_running and pane._pending_seek is None and not pane.pending_lines)


def open_read(application, window, path):
    window.open_file(path)
    # Registration is asynchronous: wait for the tab of this path, not the current one.
    wait_for(application, lambda: window.current_session() is not None and
             window.current_session().path == str(path) and window.current_session().first_page)
    pane = window.current_session()
    pane.viewer.setFocus()
    wait_for(application, lambda: pane.viewer.hasFocus() and settled(pane))
    return pane


def key(application, pane, code, modifiers=NONE):
    """Press a key on the focused widget and wait for its read job and page."""
    QTest.keyClick(application.focusWidget(), code, modifiers)
    wait_for(application, lambda: settled(pane))
    return pane.viewer.anchor, pane.viewer.caret


def copied(application, pane, sentinel="kept"):
    QApplication.clipboard().setText(sentinel)
    key(application, pane, Qt.Key.Key_C, CTRL)
    return QApplication.clipboard().text()


def point(viewer, row, column, fraction=0.0):
    """Viewport point inside ``lines[row][column]``, ``fraction`` of its width from the left."""
    line = viewer.lines[row]
    left = text_advance(viewer._metrics, line[:column], viewer._tab_option)
    right = text_advance(viewer._metrics, line[:column + 1], viewer._tab_option)
    x = viewer.text_origin() - viewer.horizontalScrollBar().value() + left + (right - left) * fraction
    height = viewer.line_height()
    return QPoint(round(x), row * height + height // 2)


def click(application, pane, where, modifiers=NONE):
    QTest.mouseClick(pane.viewer.viewport(), Qt.MouseButton.LeftButton, modifiers, where)
    wait_for(application, lambda: settled(pane))


def double_click(application, pane, where):
    QTest.mouseDClick(pane.viewer.viewport(), Qt.MouseButton.LeftButton, NONE, where)
    wait_for(application, lambda: settled(pane))
    return pane.viewer.anchor, pane.viewer.caret


def view_state(pane):
    viewer = pane.viewer
    return (viewer.offset, viewer.lines, viewer.horizontalScrollBar().value(), viewer.verticalScrollBar().value())


def test_read_ctrl_arrows_stop_where_edit_mode_does_and_never_edit(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "words.txt"
    path.write_bytes(TEXT.encode())
    pane = open_read(application, window, path)
    viewer = pane.viewer
    before = view_state(pane)

    # No click yet: the first key starts at the top of the screen.
    assert viewer.caret is None
    right = [key(application, pane, Qt.Key.Key_Right, CTRL)[1] for _ in range(11)]
    assert right == [6, 12, 14, 21, 26, 28, 34, 38, 39, 39, 39]  # the edit canvas's own stops
    left = [key(application, pane, Qt.Key.Key_Left, CTRL)[1] for _ in range(10)]
    assert left == [38, 34, 28, 26, 21, 14, 12, 6, 0, 0]

    key(application, pane, Qt.Key.Key_Right, CTRL)
    key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT)
    assert key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT) == (6, 14)
    assert viewer.selected_text() == "beta_1, "
    assert key(application, pane, Qt.Key.Key_Left, CTRL | SHIFT) == (6, 12)
    assert copied(application, pane) == "beta_1"
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (6, 6)
    assert key(application, pane, Qt.Key.Key_Down, CTRL) == (28, 28)
    assert key(application, pane, Qt.Key.Key_Down, CTRL | SHIFT) == (28, 39)
    assert key(application, pane, Qt.Key.Key_Up, CTRL | SHIFT) == (28, 28)
    assert key(application, pane, Qt.Key.Key_Up, CTRL | SHIFT) == (28, 0)
    assert copied(application, pane) == LINE + "\r\n"

    # A click places the caret; Shift+click and Ctrl+Shift keys extend from it.
    click(application, pane, point(viewer, 1, 6, 0.1))
    assert (viewer.anchor, viewer.caret) == (34, 34)
    click(application, pane, point(viewer, 0, 6, 0.1), SHIFT)
    assert (viewer.anchor, viewer.caret) == (34, 6)
    assert key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT) == (34, 12)
    assert copied(application, pane) == TEXT.encode()[12:34].decode()

    # Edit keys and typing change nothing and start no edit session.
    for code in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace, Qt.Key.Key_Return):
        QTest.keyClick(application.focusWidget(), code)
    for code in (Qt.Key.Key_X, Qt.Key.Key_V, Qt.Key.Key_Delete, Qt.Key.Key_Backspace, Qt.Key.Key_Z):
        QTest.keyClick(application.focusWidget(), code, CTRL)
    QTest.keyClicks(application.focusWidget(), "typed")
    # QTest cannot map Hangul to a key code; send the text like an input method key.
    for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
        QApplication.sendEvent(application.focusWidget(), QKeyEvent(kind, 0, NONE, "한"))
    wait_for(application, lambda: settled(pane))
    assert (viewer.anchor, viewer.caret) == (34, 12)
    assert key(application, pane, Qt.Key.Key_A, CTRL) == (0, 39)
    assert copied(application, pane) == TEXT
    assert view_state(pane) == before
    assert pane.edit_controller is None and pane.edit_canvas is None
    assert viewer.hasFocus() and application.focusWidget() is viewer
    assert path.read_bytes() == TEXT.encode()
    assert not warnings


def test_shift_selection_crosses_pages_with_minimal_scrolling(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "pages.txt"
    endings = (b"\r\n", b"\n", b"\r")
    data = b"".join(f"{i:03d} 한글 line".encode() + endings[i % 3] for i in range(300))
    path.write_bytes(data)
    starts = [0]
    for i in range(300):
        starts.append(starts[-1] + len(f"{i:03d} 한글 line".encode()) + len(endings[i % 3]))
    pane = open_read(application, window, path)
    viewer = pane.viewer
    rows = viewer.viewport().height() // viewer.line_height()
    assert rows >= 6

    click(application, pane, point(viewer, 1, 0))
    assert viewer.caret == starts[1]
    for line in range(2, rows):
        assert key(application, pane, Qt.Key.Key_Down, CTRL | SHIFT) == (starts[1], starts[line])
    assert viewer.offset == 0  # the caret reached the last full row without scrolling
    for line in range(rows, rows + 2 * rows + 3):
        assert key(application, pane, Qt.Key.Key_Down, CTRL | SHIFT) == (starts[1], starts[line])
        # One row per step: the caret stays on the last full row.
        assert viewer.offset == starts[line - rows + 1] and viewer.shows(viewer.caret)
    caret_line = starts.index(viewer.caret)
    assert copied(application, pane) == data[starts[1]:viewer.caret].decode()
    # Ctrl+Up moves inside the screen first, then brings the caret's line to the top.
    top_line = starts.index(viewer.offset)
    for line in range(caret_line - 1, top_line - 4, -1):
        assert key(application, pane, Qt.Key.Key_Up, CTRL) == (starts[line], starts[line])
        assert viewer.offset == starts[min(line, top_line)] and viewer.shows(viewer.caret)
    # Ctrl+Shift+Left at the top line start selects the newline above the page.
    line = top_line - 3
    newline = endings[(line - 1) % 3]
    assert key(application, pane, Qt.Key.Key_Left, CTRL | SHIFT) == (starts[line], starts[line] - len(newline))
    assert viewer.offset == starts[line - 1] and viewer.shows(viewer.caret)
    assert copied(application, pane) == newline.decode()
    assert pane.edit_controller is None and path.read_bytes() == data
    assert not warnings


def test_select_all_in_the_middle_keeps_the_viewport_and_copies_without_bom(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "select-all.txt"
    body = b"".join(f"{i:03d} ".encode() + "가나다라".encode() * 40 + b"\r\n" for i in range(200))
    data = b"\xef\xbb\xbf" + body + "마지막 긴 줄 ".encode() + b"z" * 400
    path.write_bytes(data)
    pane = open_read(application, window, path)
    viewer = pane.viewer
    pane.seek(len(data) // 2)
    wait_for(application, lambda: settled(pane) and viewer.offset > 0)
    hbar = viewer.horizontalScrollBar()
    assert hbar.maximum() > 0
    hbar.setValue(hbar.maximum() // 2)
    application.processEvents()
    before = view_state(pane)
    assert before[2] > 0 and before[0] > 0

    assert key(application, pane, Qt.Key.Key_A, CTRL) == (3, len(data))
    assert view_state(pane) == before
    viewer.grab()  # paints the whole-page selection
    assert copied(application, pane) == data[3:].decode()
    assert view_state(pane) == before
    assert viewer.hasFocus() and application.focusWidget() is viewer
    # Ctrl+Left from the end moves there and shows it.
    assert key(application, pane, Qt.Key.Key_Left, CTRL)[1] == len(data) - 400
    assert viewer.shows(viewer.caret) and viewer.at_end
    assert pane.edit_controller is None and path.read_bytes() == data
    assert not warnings


class HugeReader:
    """A virtual multi-GiB file of 16-byte LF lines that counts the bytes read."""

    PATTERN = b"abcdefghijklmno\n"

    def __init__(self, size):
        self.size = size
        self.read_bytes = 0
        self.index_starts = 0

    def read(self, offset, length):
        length = max(0, min(length, self.size - offset))
        self.read_bytes += length
        first = offset % len(self.PATTERN)
        return (self.PATTERN * ((first + length) // len(self.PATTERN) + 1))[first:first + length]

    def check_unchanged(self):
        return True

    # A native-like index that never scans, so only the view reads the file.
    def start_indexing(self):
        self.index_starts += 1

    def cancel_indexing(self):
        pass

    def index_status(self):
        return {"scanned_bytes": 0, "complete": False, "error": None, "lines": 0, "newline_kinds": []}


def test_huge_select_all_reads_nothing_and_an_over_limit_copy_keeps_the_clipboard(
        tmp_path, editor_window, monkeypatch):
    from gavi_desktop import app as app_module

    application, window, warnings = editor_window
    reader = HugeReader(3 * 1024 ** 3)
    opened = []
    monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: opened.append(path) or reader)
    path = tmp_path / "huge.txt"
    path.write_bytes(b"placeholder\n")
    pane = open_read(application, window, path)
    viewer = pane.viewer
    pane.seek(reader.size // 2 + 5)
    wait_for(application, lambda: settled(pane) and viewer.offset == reader.size // 2)
    before = view_state(pane)

    reader.read_bytes = 0
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_A, CTRL)
    assert reader.read_bytes == 0
    assert viewer.selection_bounds() == (0, reader.size) and view_state(pane) == before
    QApplication.clipboard().setText("kept")
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_C, CTRL)
    assert reader.read_bytes == 0 and len(warnings) == 1 and "64 MiB" in warnings[0][2]
    wait_for(application, lambda: settled(pane))
    assert QApplication.clipboard().text() == "kept" and view_state(pane) == before
    warnings.clear()

    # From the selected end, Ctrl+Shift+Up reads a few bounded windows.
    reader.read_bytes = 0
    assert key(application, pane, Qt.Key.Key_Up, CTRL | SHIFT) == (0, reader.size - 16)
    assert 0 < reader.read_bytes < 8 * MAX_READ
    assert viewer.shows(viewer.caret) and viewer.offset > reader.size - 4096
    reader.read_bytes = 0
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (reader.size - 17, reader.size - 17)
    assert copied(application, pane) == "kept"  # nothing selected
    assert key(application, pane, Qt.Key.Key_Left, CTRL | SHIFT) == (reader.size - 17, reader.size - 32)
    assert copied(application, pane) == "abcdefghijklmno"
    assert reader.read_bytes < 4 * MAX_READ
    # No reopen, re-index or edit model for any of these keys.
    assert len(opened) == 1 and reader.index_starts == 1
    assert pane.edit_controller is None and pane.edit_canvas is None and not warnings


def test_word_and_shift_selection_cross_the_cut_and_the_top_of_a_long_line_page(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "long.txt"
    head = b"A" * (MAX_READ - 40) + b" "
    middle = b"x" * 5000 + b" " + b"W" * 3000 + b" "
    data = head + b"B" * 100 + b" " + middle + b"tail\nend\n"
    path.write_bytes(data)
    pane = open_read(application, window, path)
    viewer = pane.viewer
    assert viewer.truncated and viewer.lines[0].endswith("B" * 39)  # the page cuts inside the B word

    hbar = viewer.horizontalScrollBar()
    wait_for(application, lambda: hbar.maximum() > 0)
    hbar.setValue(hbar.maximum())
    application.processEvents()
    end = viewer.viewport().width() - 4
    click(application, pane, QPoint(end, viewer.line_height() // 2))
    assert len(head) < viewer.caret <= MAX_READ
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (len(head), len(head))
    # Shift+word crosses the page's cut; the copy is the whole word, not the shown part.
    assert key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT) == (len(head), len(head) + 101)
    assert viewer.shows(viewer.caret) and viewer.offset > 0
    assert copied(application, pane) == "B" * 100 + " "

    # A page that starts inside a word: double-click selects the whole word.
    word = len(head) + 101 + 5001
    pane.seek(word + 1000)
    wait_for(application, lambda: settled(pane) and viewer.offset == word + 1000)
    assert viewer.lines[0].startswith("W" * 2000 + " tail")
    hbar.setValue(0)
    application.processEvents()
    assert double_click(application, pane, point(viewer, 0, 3, 0.5)) == (word, word + 3000)
    assert viewer.offset == word + 1000  # double-click does not scroll
    assert copied(application, pane) == "W" * 3000
    # Ctrl+Left from the first shown column goes above the page and shows it.
    click(application, pane, point(viewer, 0, 0))
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (word, word)
    assert viewer.offset <= word and viewer.shows(word)
    assert pane.edit_controller is None and path.read_bytes() == data
    assert not warnings


def test_rapid_word_keys_on_a_long_line_apply_in_order_and_follow_the_caret(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "rapid.txt"
    line = " ".join(f"w{i:04d}" for i in range(3000))
    data = (line + "\n" + "short\n").encode()
    path.write_bytes(data)
    pane = open_read(application, window, path)
    viewer = pane.viewer
    hbar = viewer.horizontalScrollBar()
    click(application, pane, point(viewer, 0, 0))
    for _ in range(200):  # held down: queued (up to 256), each step reads bounded windows
        QTest.keyClick(application.focusWidget(), Qt.Key.Key_Right, CTRL)
    wait_for(application, lambda: settled(pane))
    assert (viewer.anchor, viewer.caret) == (1200, 1200)
    caret_x = text_advance(viewer._metrics, line[:1200], viewer._tab_option)
    width = viewer.viewport().width() - viewer.text_origin()
    assert hbar.value() > 0 and hbar.value() <= caret_x <= hbar.value() + width
    for _ in range(20):
        QTest.keyClick(application.focusWidget(), Qt.Key.Key_Left, CTRL | SHIFT)
    wait_for(application, lambda: settled(pane))
    assert (viewer.anchor, viewer.caret) == (1200, 1080)
    assert copied(application, pane) == line[1080:1200]
    assert hbar.value() <= text_advance(viewer._metrics, line[:1080], viewer._tab_option) <= hbar.value() + width
    assert key(application, pane, Qt.Key.Key_Up, CTRL) == (0, 0) and hbar.value() == 0
    assert pane.edit_controller is None and path.read_bytes() == data
    assert not warnings


@pytest.mark.parametrize("encoding, bom", [("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff"), ("cp949", b"")])
def test_encoded_files_step_select_and_copy_the_shown_text(tmp_path, editor_window, encoding, bom):
    application, window, warnings = editor_window
    text = "가나 다_라, end\r\n둘째 줄 끝\r셋째\n"
    path = tmp_path / f"encoded-{encoding}.txt"
    data = bom + text.encode(encoding)
    path.write_bytes(data)
    pane = open_read(application, window, path)
    if pane.reader.view_encoding != encoding:  # a short CP949 sample can stay ambiguous
        pane.open_file(path, encoding)
        wait_for(application, lambda: pane.first_page and settled(pane) and pane.reader is not None)
        pane.viewer.setFocus()
        wait_for(application, lambda: pane.viewer.hasFocus())
    viewer = pane.viewer
    assert pane.reader.view_encoding == encoding
    assert viewer.lines == ("가나 다_라, end", "둘째 줄 끝", "셋째")

    def offset(column):
        return len(bom) + len(text[:column].encode(encoding))

    stops = [key(application, pane, Qt.Key.Key_Right, CTRL)[1] for _ in range(7)]
    assert stops == [offset(column) for column in (3, 6, 8, 11, 13, 16, 18)]
    assert key(application, pane, Qt.Key.Key_Left, CTRL)[1] == offset(16)
    assert key(application, pane, Qt.Key.Key_Down, CTRL | SHIFT) == (offset(16), offset(20))
    assert copied(application, pane) == "줄 끝\r"
    assert double_click(application, pane, point(viewer, 0, 4, 0.7)) == (offset(3), offset(6))
    assert copied(application, pane) == "다_라"
    assert key(application, pane, Qt.Key.Key_A, CTRL) == (len(bom), len(data))
    assert copied(application, pane) == text
    assert key(application, pane, Qt.Key.Key_Up, CTRL)[1] == offset(len(text) - 3)
    assert pane.edit_controller is None and path.read_bytes() == data
    assert not warnings


def test_bom_invalid_bytes_and_cr_copy_as_shown(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "bad.txt"
    data = b"\xef\xbb\xbfab\xffcd \xe2\x82x \xed\xa0\x80end\rnext\r\n"
    path.write_bytes(data)
    pane = open_read(application, window, path)
    viewer = pane.viewer
    shown = data.decode("utf-8", errors="replace")
    assert viewer.lines == ("\ufeffab\ufffdcd \ufffdx \ufffd\ufffd\ufffdend", "next")
    assert key(application, pane, Qt.Key.Key_A, CTRL) == (3, len(data))
    assert copied(application, pane) == shown[1:]
    assert "\n".join(viewer.lines)[1:] == copied(application, pane).replace("\r\n", "\n").replace("\r", "\n")[:-1]
    # Invalid bytes are word characters, one unit each, as in edit mode.
    click(application, pane, point(viewer, 0, 1))
    assert viewer.caret == 3
    assert key(application, pane, Qt.Key.Key_Right, CTRL)[1] == 9
    assert key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT) == (9, 13)
    assert copied(application, pane) == "\ufffdx "
    assert double_click(application, pane, point(viewer, 0, 3, 0.5)) == (3, 8)
    assert copied(application, pane) == "ab\ufffdcd"
    assert key(application, pane, Qt.Key.Key_Left, CTRL)[1] == 3  # never into the BOM
    assert path.read_bytes() == data and pane.edit_controller is None
    assert not warnings


def test_copy_keeps_the_clipboard_when_the_file_changed_or_decoding_failed(tmp_path, editor_window, monkeypatch):
    from gavi_desktop import app as app_module

    application, window, warnings = editor_window
    path = tmp_path / "changed.txt"
    path.write_bytes(TEXT.encode())
    pane = open_read(application, window, path)
    key(application, pane, Qt.Key.Key_A, CTRL)

    def failing(*_args):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    original = app_module.copy_text
    monkeypatch.setattr(app_module, "copy_text", failing)
    assert copied(application, pane) == "kept"
    assert len(warnings) == 1
    monkeypatch.setattr(app_module, "copy_text", original)
    warnings.clear()

    path.write_bytes(b"external modification of the file")
    assert copied(application, pane) == "kept"
    assert len(warnings) == 1 and "변경" in warnings[0][2]
    warnings.clear()
    # Word keys fail the same way and keep the selection.
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (0, len(TEXT.encode()))
    assert len(warnings) == 1
    assert pane.edit_controller is None


def test_selection_follows_the_focused_tab_and_resets_on_reopen(tmp_path, editor_window):
    application, window, warnings = editor_window
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_bytes(TEXT.encode())
    second.write_bytes("둘째 파일 text\n".encode())
    one = open_read(application, window, first)
    key(application, one, Qt.Key.Key_A, CTRL)
    two = open_read(application, window, second)
    assert window.current_session() is two and application.focusWidget() is two.viewer
    assert copied(application, two) == "kept"  # the new tab has nothing selected
    assert key(application, two, Qt.Key.Key_Right, CTRL) == (7, 7)
    assert one.viewer.selection_bounds() == (0, 39)
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_Tab, CTRL)
    wait_for(application, lambda: window.current_session() is one and one.viewer.hasFocus())
    assert copied(application, one) == TEXT
    assert two.viewer.caret == 7

    # A key queued just before reopening is dropped with the old file.
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_Right, CTRL)
    one.open_file(first)
    wait_for(application, lambda: one.first_page and settled(one))
    assert one.viewer.caret is None and copied(application, one) == "kept"
    one.viewer.setFocus()
    wait_for(application, lambda: one.viewer.hasFocus())
    assert key(application, one, Qt.Key.Key_Right, CTRL) == (6, 6)
    assert not warnings
