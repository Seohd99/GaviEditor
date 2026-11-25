"""QA 1, 6, 7: page keys, Ctrl+A view retention and minimal caret scrolling.

Every check drives a real shown EditorWindow through QTest key events so the
focus, shortcut and asynchronous worker paths are the ones a user exercises.
"""

import os
import sys
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
if not hasattr(core, "EditableDocument"):
    pytest.skip("editable native extension not built", allow_module_level=True)

from gavi_desktop.app import EditorWindow

CTRL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier


def wait_for(app, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def line_starts(data):
    """Byte offset of every logical line start (CRLF, LF and CR endings)."""
    starts = [0]
    index = 0
    while index < len(data):
        byte = data[index]
        if byte == 13:
            index += 2 if data[index + 1:index + 2] == b"\n" else 1
            starts.append(index)
        elif byte == 10:
            index += 1
            starts.append(index)
        else:
            index += 1
    return starts


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    app = QApplication.instance() or QApplication([])
    instance = EditorWindow()
    instance.resize(640, 420)
    instance.show()
    instance.activateWindow()
    instance.warnings = warnings
    try:
        yield app, instance
    finally:
        instance.close()
        instance._registration_pool.shutdown(wait=True)
        for pane in instance._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()
    assert not warnings


@pytest.fixture
def app_path(window, tmp_path):
    """A BOM file of short Korean rows with mixed LF and CRLF endings."""
    app, instance = window
    path = tmp_path / "pages.txt"
    lines = []
    for i in range(160):
        ending = b"\r\n" if i % 4 else b"\n"
        lines.append(f"{i:03d} 한글 줄".encode() + ending)
    data = b"\xef\xbb\xbf" + b"".join(lines)
    path.write_bytes(data)
    return app, instance, path, data


def open_read(app, window, path):
    window.open_file(path)
    wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
    pane = window.tabs.currentWidget()
    pane.viewer.setFocus()
    wait_for(app, lambda: pane.viewer.hasFocus())
    return pane


def open_edit(app, window, path):
    pane = open_read(app, window, path)
    assert pane.begin_edit()
    canvas_ready(app, pane)
    pane.edit_canvas.setFocus()
    wait_for(app, lambda: pane.edit_canvas.hasFocus())
    return pane


def canvas_ready(app, pane):
    canvas = pane.edit_canvas

    def settled():
        # Scrollbars appear in a later layout pass and change the row count.
        bars = (canvas.horizontalScrollBar(), canvas.verticalScrollBar())
        return (pane._edit_loaded and pane.edit_pending == 0 and canvas.isEnabled() and
                all(bar.isVisible() == (bar.maximum() > 0) for bar in bars) and
                pane.edit_controller._rows == visible_rows(canvas) == len(canvas.page.lines))

    wait_for(app, settled)


def settle(app, pane):
    wait_for(app, lambda: pane.edit_pending == 0)
    app.processEvents()


def visible_rows(canvas):
    return max(1, canvas.viewport().height() // canvas.line_height())


def top_offset(pane):
    return pane.edit_canvas.page.lines[0].offsets[0]


def caret_row(pane):
    canvas = pane.edit_canvas
    row = canvas._active_row()
    assert row is not None, "caret must stay on screen"
    return row


def key(app, pane, code, modifiers=Qt.KeyboardModifier.NoModifier, wait=True):
    widget = app.focusWidget()
    assert widget is pane.edit_canvas
    QTest.keyClick(widget, code, modifiers)
    if wait:
        settle(app, pane)


# --- QA 1: PageUp / PageDown -------------------------------------------------


def test_edit_page_keys_move_one_screen_with_overlap_column_and_clamping(app_path):
    app, window, path, data = app_path
    pane = open_edit(app, window, path)
    canvas = pane.edit_canvas
    rows = visible_rows(canvas)
    assert rows >= 4 and len(canvas.page.lines) == rows
    starts = line_starts(data)
    starts[0] = 3  # the UTF-8 BOM is not part of the first row
    total = len(starts)  # the trailing empty row after the final newline is a row too
    key(app, pane, Qt.Key.Key_Down)
    key(app, pane, Qt.Key.Key_Down)
    for _ in range(3):
        key(app, pane, Qt.Key.Key_Right)
    assert (top_offset(pane), caret_row(pane), canvas.caret) == (3, 2, starts[2] + 3)

    # One screen less one overlapping row; the caret keeps its row and column.
    key(app, pane, Qt.Key.Key_PageDown)
    assert top_offset(pane) == starts[rows - 1]
    assert caret_row(pane) == 2 and canvas.caret == starts[rows + 1] + 3
    assert canvas.anchor == canvas.caret
    assert canvas.hasFocus()

    # Shift extends from the original anchor; PageUp returns exactly.
    key(app, pane, Qt.Key.Key_PageDown, SHIFT)
    assert top_offset(pane) == starts[2 * (rows - 1)]
    assert canvas.anchor == starts[rows + 1] + 3 and canvas.caret == starts[2 * (rows - 1) + 2] + 3
    key(app, pane, Qt.Key.Key_PageUp, SHIFT)
    assert top_offset(pane) == starts[rows - 1]
    assert canvas.anchor == canvas.caret == starts[rows + 1] + 3
    key(app, pane, Qt.Key.Key_PageUp)
    assert (top_offset(pane), canvas.caret) == (3, starts[2] + 3)

    # Fast repeated keys are each applied once, in order.
    for _ in range(4):
        key(app, pane, Qt.Key.Key_PageDown, wait=False)
    settle(app, pane)
    assert top_offset(pane) == starts[4 * (rows - 1)]
    assert caret_row(pane) == 2

    # At the end the last page stays full and the caret stops on the last row.
    for _ in range(total // (rows - 1) + 3):
        key(app, pane, Qt.Key.Key_PageDown, wait=False)
    settle(app, pane)
    assert top_offset(pane) == starts[total - rows]
    assert canvas.caret == len(data) and caret_row(pane) == rows - 1
    assert len(canvas.page.lines) == rows

    # At the start PageUp clamps to the first row, column kept.
    for _ in range(total // (rows - 1) + 3):
        key(app, pane, Qt.Key.Key_PageUp, wait=False)
    settle(app, pane)
    assert top_offset(pane) == 3 and canvas.caret == starts[0] + 3
    key(app, pane, Qt.Key.Key_PageUp)
    assert top_offset(pane) == 3 and canvas.caret == starts[0] + 3

    # With the caret scrolled out of view, paging starts from the caret's row.
    pane._edit_command("wheel", 3 * rows)
    settle(app, pane)
    assert top_offset(pane) == starts[3 * rows] and canvas._active_row() is None
    key(app, pane, Qt.Key.Key_PageDown)
    assert top_offset(pane) == starts[rows - 1] and canvas.caret == starts[rows - 1] + 3
    assert not pane.edit_dirty


def test_edit_page_down_in_long_line_moves_display_fragments(window, tmp_path):
    app, window = window
    path = tmp_path / "long.txt"
    data = "가".encode() * 3 + b"x" * 400_000 + b"\nend\n"
    path.write_bytes(data)
    pane = open_edit(app, window, path)
    canvas = pane.edit_canvas
    rows = visible_rows(canvas)
    first_row = canvas.page.lines[1].offsets[0]
    assert first_row == 4096 + 6  # three Korean syllables use two extra bytes each
    key(app, pane, Qt.Key.Key_Right)
    key(app, pane, Qt.Key.Key_PageDown)
    assert top_offset(pane) == canvas.page.lines[0].offsets[0] == first_row + (rows - 2) * 4096
    assert caret_row(pane) == 0 and canvas.caret == top_offset(pane) + 1
    key(app, pane, Qt.Key.Key_PageUp)
    assert top_offset(pane) == 0 and canvas.caret == 3


def test_read_view_page_keys_scroll_visible_rows(window, tmp_path):
    app, window = window
    path = tmp_path / "read.txt"
    data = b"".join(f"{i:04d} 읽기 줄\r\n".encode() if i % 3 else f"{i:04d} read\n".encode()
                    for i in range(400))
    path.write_bytes(data)
    pane = open_read(app, window, path)
    viewer = pane.viewer
    rows = max(1, viewer.viewport().height() // viewer.line_height())
    starts = line_starts(data)
    assert rows >= 4 and viewer.offset == 0
    QTest.keyClick(viewer, Qt.Key.Key_PageDown)
    wait_for(app, lambda: viewer.offset == starts[rows - 1])
    assert viewer.lines[0] == f"{rows - 1:04d} " + ("읽기 줄" if (rows - 1) % 3 else "read")
    QTest.keyClick(viewer, Qt.Key.Key_PageUp)
    wait_for(app, lambda: viewer.offset == 0)
    QTest.keyClick(viewer, Qt.Key.Key_Down)
    wait_for(app, lambda: viewer.offset == starts[1])
    QTest.keyClick(viewer, Qt.Key.Key_Up)
    wait_for(app, lambda: viewer.offset == 0)
    for _ in range(3):
        QTest.keyClick(viewer, Qt.Key.Key_PageDown)
    wait_for(app, lambda: viewer.offset == starts[3 * (rows - 1)] and pane.wheel_request is None)
    pages = 400 // max(1, rows - 1) + 5
    for _ in range(pages):
        QTest.keyClick(viewer, Qt.Key.Key_PageDown)
    wait_for(app, lambda: viewer.at_end and pane.wheel_request is None and not pane.pending_lines)
    assert viewer.lines[-1] == "0399 read"
    end = viewer.offset
    QTest.keyClick(viewer, Qt.Key.Key_PageDown)
    wait_for(app, lambda: pane.wheel_request is None and not pane.pending_lines)
    assert viewer.offset == end
    for _ in range(pages):
        QTest.keyClick(viewer, Qt.Key.Key_PageUp)
    wait_for(app, lambda: viewer.offset == 0 and pane.wheel_request is None and not pane.pending_lines)
    assert viewer.hasFocus() and pane.edit_controller is None


# --- QA 6: Ctrl+A ------------------------------------------------------------


@pytest.mark.parametrize("where", ["start", "middle", "end"])
def test_select_all_keeps_view_focus_and_allows_copy_and_typing(window, tmp_path, where):
    app, window = window
    path = tmp_path / "select-all.txt"
    body = b"".join(f"{i:03d} ".encode() + "가나다라".encode() * 30 + b"\r\n" for i in range(200))
    data = b"\xef\xbb\xbf" + body + "마지막 긴 줄 ".encode() + b"z" * 400
    path.write_bytes(data)
    pane = open_edit(app, window, path)
    canvas = pane.edit_canvas
    hbar = canvas.horizontalScrollBar()
    assert hbar.maximum() > 0
    if where == "middle":
        pane._edit_seek(len(data) // 2)
        settle(app, pane)
        top = top_offset(pane)
        pane._edit_select(top, top, canvas.page.revision)
        settle(app, pane)
        key(app, pane, Qt.Key.Key_Down)
        key(app, pane, Qt.Key.Key_End)
        assert hbar.value() > 0
    elif where == "end":
        key(app, pane, Qt.Key.Key_End, CTRL)
        key(app, pane, Qt.Key.Key_Home)
        assert canvas.caret > len(data) - 600 and hbar.value() == 0
    else:
        key(app, pane, Qt.Key.Key_End)
        assert hbar.value() > 0
    before = (top_offset(pane), hbar.value(), canvas.verticalScrollBar().value())
    key(app, pane, Qt.Key.Key_A, CTRL)
    assert (canvas.anchor, canvas.caret) == (3, len(data))
    assert (top_offset(pane), hbar.value(), canvas.verticalScrollBar().value()) == before
    assert canvas.hasFocus() and app.focusWidget() is canvas
    QApplication.clipboard().setText("")
    key(app, pane, Qt.Key.Key_C, CTRL)
    wait_for(app, lambda: QApplication.clipboard().text() == data[3:].decode().replace("\r\n", "\n")
             or QApplication.clipboard().text() == data[3:].decode())
    assert (top_offset(pane), hbar.value(), canvas.verticalScrollBar().value()) == before
    assert (canvas.anchor, canvas.caret) == (3, len(data)) and canvas.hasFocus()
    QTest.keyClicks(app.focusWidget(), "Z")
    wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_dirty)
    document = pane.edit_controller._session.document
    assert document.read(0, document.size) == b"\xef\xbb\xbfZ"


def test_read_view_select_all_does_not_start_edit_or_move_view(window, tmp_path):
    app, window = window
    path = tmp_path / "read-select.txt"
    path.write_bytes(b"".join(f"line {i}\n".encode() for i in range(300)))
    pane = open_read(app, window, path)
    viewer = pane.viewer
    QTest.keyClick(viewer, Qt.Key.Key_PageDown)
    wait_for(app, lambda: viewer.offset > 0 and pane.wheel_request is None)
    before = (viewer.offset, viewer.horizontalScrollBar().value())
    QTest.keyClick(viewer, Qt.Key.Key_A, CTRL)
    for _ in range(5):
        app.processEvents()
    assert pane.edit_controller is None and pane.edit_canvas is None
    assert (viewer.offset, viewer.horizontalScrollBar().value()) == before
    assert viewer.hasFocus()


# --- QA 7: caret at the viewport edge -----------------------------------------


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_down_and_enter_at_bottom_row_scroll_one_row(window, tmp_path, newline):
    app, window = window
    path = tmp_path / "bottom.txt"
    data = b"".join(f"{i:03d} 줄".encode() + newline for i in range(120)) + b"tail"
    path.write_bytes(data)
    pane = open_edit(app, window, path)
    canvas = pane.edit_canvas
    rows = visible_rows(canvas)
    starts = line_starts(data)
    for _ in range(rows - 1):
        key(app, pane, Qt.Key.Key_Down, wait=False)
    settle(app, pane)
    assert (top_offset(pane), caret_row(pane)) == (0, rows - 1)

    key(app, pane, Qt.Key.Key_Down)
    assert top_offset(pane) == starts[1] and caret_row(pane) == rows - 1
    key(app, pane, Qt.Key.Key_Down, SHIFT)
    assert top_offset(pane) == starts[2] and caret_row(pane) == rows - 1
    key(app, pane, Qt.Key.Key_Right)  # collapse the selection at its end
    key(app, pane, Qt.Key.Key_Home)

    # Typing on the bottom row does not scroll; Enter scrolls exactly one row.
    QTest.keyClicks(canvas, "ab")
    settle(app, pane)
    assert top_offset(pane) == starts[2] and caret_row(pane) == rows - 1
    key(app, pane, Qt.Key.Key_Return)
    assert top_offset(pane) == starts[3] and caret_row(pane) == rows - 1
    document = pane.edit_controller._session.document
    caret = canvas.caret
    assert document.read(caret - len(newline) - 2, len(newline) + 2) == b"ab" + newline

    # Up on the top row scrolls exactly one row back.
    for _ in range(rows - 1):
        key(app, pane, Qt.Key.Key_Up, wait=False)
    settle(app, pane)
    assert top_offset(pane) == starts[3] and caret_row(pane) == 0
    key(app, pane, Qt.Key.Key_Up)
    assert top_offset(pane) == starts[2] and caret_row(pane) == 0


def test_document_end_and_enter_on_last_row(window, tmp_path):
    app, window = window
    path = tmp_path / "end.txt"
    data = b"".join(f"{i:03d}\r\n".encode() for i in range(150)) + b"last"
    path.write_bytes(data)
    pane = open_edit(app, window, path)
    canvas = pane.edit_canvas
    rows = visible_rows(canvas)
    starts = line_starts(data)

    # Ctrl+End shows a full last page with the caret on the bottom row.
    key(app, pane, Qt.Key.Key_End, CTRL)
    assert canvas.caret == len(data)
    assert top_offset(pane) == starts[len(starts) - rows] and caret_row(pane) == rows - 1
    key(app, pane, Qt.Key.Key_Down)
    assert canvas.caret == len(data) and top_offset(pane) == starts[len(starts) - rows]

    # Enter at the end of the document still keeps the context above it.
    key(app, pane, Qt.Key.Key_Return)
    assert top_offset(pane) == starts[len(starts) - rows + 1] and caret_row(pane) == rows - 1
    assert canvas.page.lines[-2].text == "last"

    # A distant jump keeps its own behaviour: the target row starts the page.
    key(app, pane, Qt.Key.Key_Home, CTRL)
    assert top_offset(pane) == 0 and canvas.caret == 0
    # So do go-to and search targets, even just below the screen.
    pane._edit_command("goto", starts[rows + 2])
    settle(app, pane)
    assert top_offset(pane) == starts[rows + 2] and caret_row(pane) == 0


def test_long_line_fragments_scroll_one_row_at_edges(window, tmp_path):
    app, window = window
    path = tmp_path / "fragments.txt"
    data = b"x" * (4096 * 120) + b"\nend"
    path.write_bytes(data)
    pane = open_edit(app, window, path)
    canvas = pane.edit_canvas
    rows = visible_rows(canvas)
    for _ in range(rows - 1):
        key(app, pane, Qt.Key.Key_Down, wait=False)
    settle(app, pane)
    key(app, pane, Qt.Key.Key_Right)
    assert (top_offset(pane), caret_row(pane), canvas.caret) == (0, rows - 1, (rows - 1) * 4096 + 1)

    key(app, pane, Qt.Key.Key_Down)
    assert top_offset(pane) == 4096 and caret_row(pane) == rows - 1
    assert canvas.caret == rows * 4096 + 1

    # Up from the top row of a fragmented line moves back exactly one fragment.
    pane._edit_seek(60 * 4096)
    settle(app, pane)
    top = top_offset(pane)
    assert top % 4096 == 0 and top > 4096 * 10
    pane._edit_select(top + 5, top + 5, canvas.page.revision)
    settle(app, pane)
    key(app, pane, Qt.Key.Key_Up)
    assert top_offset(pane) == top - 4096 and caret_row(pane) == 0 and canvas.caret == top - 4096 + 5


class CountingDocument:
    revision = 0
    modified = False

    def __init__(self, data):
        self.data = data
        self.reads = []

    @property
    def size(self):
        return len(self.data)

    def check_unchanged(self):
        return True

    def read(self, offset, length):
        self.reads.append(length)
        return self.data[offset:offset + length]


@pytest.mark.parametrize("data", [
    b"x" * 6_000_000,
    "가".encode() * 2_000_000,
    b"".join(b"%07d\r\n" % i for i in range(700_000)),
], ids=["ascii-line", "korean-line", "short-crlf"])
def test_page_and_edge_moves_read_bounded_windows(data):
    """No key move scans the document: each reads a few bounded windows."""
    from gavi_desktop.edit_controller import _NEARBY, EditController
    from gavi_desktop.editing import EditingSession
    from gavi_desktop.model import MAX_READ

    controller = EditController(lambda _: None)
    try:
        document = CountingDocument(data)
        controller._session = EditingSession(document)
        controller._rows = 40
        controller._session.move(len(data) // 2 // 3 * 3)
        controller._publish()
        for command, value in (("page_down", False), ("page_down", True), ("page_up", False),
                               ("document_end", False), ("page_up", False), ("up", False),
                               ("document_home", False), ("page_down", False)):
            document.reads.clear()
            result = controller._command(command, value)
            controller._publish(result is not False, nearby=result is _NEARBY)  # as _run does
            assert max(document.reads) <= MAX_READ, command
            assert sum(document.reads) < 3 * 1024 * 1024 < len(data), command
            page = controller._display_page
            assert any(line.offsets[0] <= controller._session.selection.caret <= line.offsets[-1]
                       for line in page.lines), command
    finally:
        controller.close()
        controller.wait()
