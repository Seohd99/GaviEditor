"""QA 2/5: Ctrl+arrow word and paragraph keys and double-click word selection."""

import os
import sys
import threading
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop.editing import (
    WORD_CHUNK,
    WORD_MEMORY,
    EditingSession,
    Selection,
    _unit_length,
    word_bounds,
    word_left,
    word_right,
)
from gavi_desktop.text_geometry import text_advance
from gavi_desktop.words import (
    SEPARATOR,
    SPACE,
    WORD,
    char_class,
    run_end,
    word_span,
)
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit

CTRL = Qt.KeyboardModifier.ControlModifier
SHIFT = Qt.KeyboardModifier.ShiftModifier
COMBINING_ACUTE = chr(0x301)
FAMILY = chr(0x200D).join(chr(code) for code in (0x1F468, 0x1F469, 0x1F467))


def app():
    return QApplication.instance() or QApplication([])


def wait_for(application, predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        application.processEvents()
        time.sleep(0.005)
    assert predicate()


class MemoryDocument:
    def __init__(self, data):
        self.data = data
        self.revision = 0
        self.read_lengths = []
        self._undo = []
        self._redo = []

    @property
    def size(self):
        return len(self.data)

    def read(self, offset, length):
        self.read_lengths.append(length)
        return self.data[offset:offset + length]

    def replace(self, offset, length, data):
        self._undo.append(self.data)
        self._redo.clear()
        self.data = self.data[:offset] + data + self.data[offset + length:]
        self.revision += 1

    def undo(self):
        if not self._undo:
            return False
        self._redo.append(self.data)
        self.data = self._undo.pop()
        self.revision += 1
        return True

    def redo(self):
        if not self._redo:
            return False
        self._undo.append(self.data)
        self.data = self._redo.pop()
        self.revision += 1
        return True


def _qt_positions(data):
    """Plain text for QPlainTextEdit and each unit boundary's position in it."""
    text = data.decode("utf-8")
    positions = {0: 0}
    offset = position = 0
    while offset < len(data):
        length = _unit_length(data, offset)
        unit = data[offset:offset + length]
        position += 1 if unit in (b"\r", b"\n", b"\r\n") else len(unit.decode("utf-8").encode("utf-16-le")) // 2
        offset += length
        positions[offset] = position
    for newline in ("\r\n", "\r"):
        text = text.replace(newline, "\n")
    return text, positions


def _qt_stops(editor, text, key, start):
    editor.setPlainText(text)
    cursor = editor.textCursor()
    cursor.setPosition(start)
    editor.setTextCursor(cursor)
    stops = [start]
    for _ in range(64):
        QTest.keyClick(editor, key, CTRL)
        position = editor.textCursor().position()
        if position == stops[-1]:
            break
        stops.append(position)
    return stops


def _our_stops(data, step, start):
    document = MemoryDocument(data)
    stops = [start]
    for _ in range(64):
        position = step(document, stops[-1])
        if position == stops[-1]:
            break
        stops.append(position)
    return stops


QT_SAMPLES = [
    "foo.bar baz",
    "  lead  trail  ",
    "a_b c-d (x) [y]",
    "안녕하세요, 세계! 123_456",
    "x😀y z " + FAMILY + " ok",
    "e" + COMBINING_ACUTE + "t ok",
    "3.14 + 2 == x",
    "tab\there\t\tthere",
    "ㅋㅋㅋ ㅎㅎ 한글abc123",
    "ab\ncd\n\nef",
    "ab\r\ncd\r\n\r\nef",
    "ab\rcd\r\ref",
    "a  \r\n  b\nc\rd",
]


@pytest.mark.parametrize("sample", QT_SAMPLES)
def test_word_steps_match_qt_plain_text_edit(sample):
    """Ctrl+Left/Right stop where Qt's own Windows editor widgets stop."""
    app()
    editor = QPlainTextEdit()
    try:
        data = sample.encode("utf-8")
        text, positions = _qt_positions(data)
        right = [positions[offset] for offset in _our_stops(data, word_right, 0)]
        left = [positions[offset] for offset in _our_stops(data, word_left, len(data))]
        assert right == _qt_stops(editor, text, Qt.Key.Key_Right, 0)
        assert left == _qt_stops(editor, text, Qt.Key.Key_Left, positions[len(data)])
    finally:
        editor.close()


def test_character_classes_and_unicode_punctuation():
    assert [char_class(c) for c in " \t 　"] == [SPACE] * 4
    ascii_separators = ".,!?-'\"(){}[]<>/\\|+=*&^%$#@~`:;"
    assert len(ascii_separators) == 31  # all ASCII punctuation and symbols except "_"
    assert [char_class(c) for c in ascii_separators] == [SEPARATOR] * 31
    assert [char_class(c) for c in "a_1가ㅋ漢😀" + COMBINING_ACUTE + chr(0x200D)] == [WORD] * 9
    # Unicode punctuation stops a word like ASCII punctuation (UAX #29);
    # Qt's own list is ASCII only, so this is the one deliberate extension.
    text = "“안녕”이라고 …끝。다음"
    assert [char_class(c) for c in "“”…。、「」·"] == [SEPARATOR] * 8
    data = text.encode("utf-8")
    stops = [len(data[:offset].decode("utf-8")) for offset in _our_stops(data, word_right, 0)]
    assert stops == [0, 1, 3, 4, 8, 9, 10, 11, 13]
    assert word_span(text, 2) == (1, 3)
    assert word_span(text, 6) == (4, 7)
    assert word_span("", 0) == (0, 0)
    assert word_span("ab cd", 9) == (5, 5)
    # A shown line's word is its whole run, however long.
    huge = "x" * 300_000 + " " + "-" * 200_000
    assert word_span(huge, 0) == word_span(huge, 150_000) == word_span(huge, 299_999) == (0, 300_000)
    assert word_span(huge, 300_000) == (300_000, 300_001)
    assert word_span(huge, len(huge) - 1) == (300_001, len(huge))
    # Astral characters: emoji are word characters, astral punctuation separates.
    astral_separator = chr(0x10100)  # AEGEAN WORD SEPARATOR LINE, Po
    assert char_class(astral_separator) == SEPARATOR
    text = "a😀b" + astral_separator * 3 + "-c" + "😀" * 5
    assert word_span(text, 0) == (0, 3)
    assert word_span(text, 4) == (3, 7)
    assert word_span(text, len(text) - 1) == (7, len(text))
    data = b"a" * 50_000 + astral_separator.encode() + b"b" * 50_000
    document = MemoryDocument(data)
    assert word_right(document, 0) == 50_000
    assert word_right(document, 50_000) == 50_004
    assert word_left(document, len(data)) == 50_004
    assert word_bounds(document, 50_000) == (50_000, 50_004)


def test_run_scanner_matches_char_class_for_every_code_point():
    """The regexes that scan long runs classify exactly like char_class()."""
    mismatches = []
    for code in range(0x110000):
        char = chr(code)
        matched = [kind for kind in (SPACE, SEPARATOR, WORD) if run_end(char, 0, kind)]
        expected = [] if char in "\r\n" else [char_class(char)]  # line breaks end every run
        if matched != expected:
            mismatches.append(hex(code))
    assert not mismatches


@pytest.mark.parametrize("prefix_length", [0, WORD_CHUNK - 1, 2 * WORD_CHUNK - 1])
def test_word_steps_cross_16_and_32_kib_windows(prefix_length):
    prefix = b"x" * max(0, prefix_length - 1) + b" " * min(1, prefix_length)
    word = "가".encode() * 12_000  # 36,000 bytes over 16 and 32 KiB windows
    data = prefix + b" " + word + b" \r\nnext"
    first = len(prefix) + 1
    last = first + len(word)
    document = MemoryDocument(data)
    assert word_right(document, first) == last + 1
    assert word_left(document, last + 1) == first
    assert max(document.read_lengths) <= WORD_CHUNK
    middle = first + 3 * 5462  # a character past the first 16 KiB window
    assert word_bounds(document, middle) == (first, last)
    assert word_bounds(document, last) == (last, last + 1)
    assert word_bounds(document, last + 1) == (last + 1, last + 1)  # CRLF is never selected
    assert word_right(document, last + 1) == last + 3
    assert word_left(document, last + 3) == last + 1


def _bounded(document, total, phases=2):
    """Reads stayed one 16 KiB window at a time and about one pass over ``total`` bytes.

    Each run a step crosses (a word, then its spaces) may read one window past
    its end. Besides the windows come a 4-byte unit read and up to three 7-byte
    boundary checks per window.
    """
    lengths = document.read_lengths
    chunks = total // WORD_CHUNK + 2 * phases
    assert max(lengths) <= WORD_CHUNK <= WORD_MEMORY // 4
    assert len(lengths) <= 4 * chunks + 4
    assert sum(lengths) <= total + phases * WORD_CHUNK + 32 * chunks
    lengths.clear()


def test_coordinator_repro_long_ascii_word_reaches_its_real_end():
    data = b"a" * 98_000 + b" ok"
    document = MemoryDocument(data)
    assert word_right(document, 0) == 98_001
    _bounded(document, 98_001)
    assert word_bounds(document, 0) == (0, 98_000)
    _bounded(document, 98_000)
    assert word_bounds(document, 97_999) == (0, 98_000)
    _bounded(document, 98_000)
    assert word_left(document, 98_001) == 0
    _bounded(document, 98_001)
    assert word_left(document, 98_000) == 0
    _bounded(document, 98_000)
    assert word_left(document, 98_002) == 98_001
    assert word_right(document, 98_001) == 98_003


@pytest.mark.parametrize("unit", ["a", "가", "😀", "-", "…", " ", "\xa0", "\xff"])
def test_long_runs_of_every_class_reach_real_boundaries(unit):
    # "\xff" stands for an invalid byte, which counts as a word character.
    raw = b"\xff" if unit == "\xff" else unit.encode()
    run = raw * (110_000 // len(raw) + 1)  # 100k+ bytes over many 16 KiB windows
    data = b"\xef\xbb\xbf" + b"\n" + run + b"\r\nz"
    first, last = 4, 4 + len(run)
    document = MemoryDocument(data)
    assert word_right(document, first) == last
    _bounded(document, len(run))
    assert word_left(document, last, floor=3) == first
    _bounded(document, len(run))
    assert word_bounds(document, first, floor=3) == (first, last)
    assert word_bounds(document, last - len(raw), floor=3) == (first, last)
    _bounded(document, 4 * len(run))
    assert word_right(document, last) == last + 2  # CRLF as one unit
    assert word_left(document, last + 2) == last


def test_bom_floor_and_a_long_word_with_invalid_bytes_and_crlf():
    word = ("가" * 20_000).encode() + b"\xe0\xff" + b"b" * 50_000
    data = b"\xef\xbb\xbf" + word + b"\r\n" + word
    document = MemoryDocument(data)
    end = 3 + len(word)
    assert word_left(document, end, floor=3) == 3
    assert word_bounds(document, 3 + 30_000, floor=3) == (3, end)
    assert word_right(document, 3) == end
    assert word_right(document, end) == end + 2
    assert word_bounds(document, end + 2 + 99, floor=3) == (end + 2, len(data))
    assert word_left(document, len(data), floor=3) == end + 2
    session = EditingSession(document, start_offset=3)
    session.word_right(extend=True)
    assert session.selection == Selection(3, end)
    session.move(end)
    session.delete_word_left()
    assert document.data == data[:3] + data[end:]
    assert session.undo() and document.data == data


def test_long_word_selection_shift_delete_and_undo_in_session():
    data = b"x " + b"a" * 120_000 + b" ok"
    document = MemoryDocument(data)
    session = EditingSession(document)
    session.word_right()
    assert session.selection == Selection(2, 2)
    session.word_right(extend=True)
    assert session.selection == Selection(2, 120_003)
    session.word_left(extend=True)
    assert session.selection == Selection(2, 2)
    session.select_word(120_001)
    assert session.selection == Selection(2, 120_002) and session.copy() == "a" * 120_000
    session.move(2)
    session.delete_word_right()
    assert document.data == b"x ok" and session.selection == Selection(2, 2)
    assert session.undo() and document.data == data
    session.move(120_002)
    session.delete_word_left()
    assert document.data == b"x  ok" and session.selection == Selection(2, 2)
    assert session.undo() and document.data == data and session.selection == Selection(120_002, 120_002)


class _StopAfter:
    def __init__(self, reads):
        self.reads = reads
        self.document = None

    def __call__(self):
        return len(self.document.read_lengths) > self.reads


def test_cancelled_or_stale_scans_change_nothing():
    data = b"a" * 200_000 + b" ok"
    document = MemoryDocument(data)
    session = EditingSession(document)
    stop = _StopAfter(3)
    stop.document = document
    for action in (lambda: session.word_right(True, stop), lambda: session.delete_word_right(stop),
                   lambda: session.select_word(100_000, stop)):
        document.read_lengths.clear()
        with pytest.raises(InterruptedError):
            action()
        assert len(document.read_lengths) <= 6  # stopped after a few 16 KiB reads
        assert session.selection == Selection(0, 0) and document.data == data and not document._undo
    session.move(200_000)
    document.read_lengths.clear()
    with pytest.raises(InterruptedError):
        session.delete_word_left(stop)
    assert session.selection == Selection(200_000, 200_000) and document.data == data

    class Changing(MemoryDocument):
        def read(self, offset, length):
            if len(self.read_lengths) % 4 == 3:
                self.revision += 1  # another revision appears mid-scan
            return super().read(offset, length)

    changing = Changing(data)
    with pytest.raises(InterruptedError):
        word_right(changing, 0)
    with pytest.raises(InterruptedError):
        EditingSession(changing).delete_word_right()
    assert changing.data == data and not changing._undo


class _SlowDocument:
    """A native document whose reads are slowed once a test starts a scan."""

    def __init__(self, native):
        self._native = native
        self.delay = 0.0
        self.entered = threading.Event()

    def __getattr__(self, name):
        return getattr(self._native, name)

    def read(self, offset, length):
        if self.delay:
            self.entered.set()
            time.sleep(self.delay)
        return self._native.read(offset, length)


@pytest.mark.parametrize(("command", "at_end"), [
    ("word_right", False), ("word_left", True), ("delete_word_right", False), ("delete_word_left", True),
    ("select_word", False), ("paragraph_down", False), ("paragraph_up", True),
])
def test_close_stops_long_word_and_line_scans_without_applying_them(tmp_path, command, at_end):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    from gavi_desktop.edit_controller import EditController

    application = app()
    size = 8 * 1024 * 1024
    path = tmp_path / "one-word.txt"
    path.write_bytes(b"w" * size)  # one 8 MiB word and line
    documents = []

    def factory(name):
        documents.append(_SlowDocument(core.EditableDocument(str(name))))
        return documents[-1]

    controller = EditController(factory, path)
    updates, errors = [], []
    controller.updated.connect(lambda *args: updates.append(args))
    controller.failed.connect(errors.append)
    controller.start()
    try:
        wait_for(application, lambda: bool(updates) and controller.idle())
        if at_end:
            controller.command("document_end")
            wait_for(application, lambda: controller.idle() and updates[-1][1].caret == size)
        document = documents[0]
        revision = document.revision
        published = len(updates)
        # Unstopped, the scan takes 512 (16 KiB) or 128 (64 KiB) slowed reads.
        document.delay = 0.02
        assert controller.command(command, (0, revision) if command == "select_word" else True)
        assert document.entered.wait(5)
        started = time.monotonic()
        controller.close()
        controller.wait()
        elapsed = time.monotonic() - started
    finally:
        controller.close()
        controller.wait()
    application.processEvents()
    assert elapsed < 1.0
    assert not errors
    assert len(updates) == published  # no partial selection, move or deletion was applied
    assert document.revision == revision and document.size == size


def test_invalid_bytes_bom_and_empty_documents():
    data = b"\xef\xbb\xbfcaf\xe9 ok"
    document = MemoryDocument(data)
    assert word_left(document, 7, floor=3) == 3
    assert word_bounds(document, 4, floor=3) == (3, 7)
    assert word_right(document, 3) == 8
    session = EditingSession(document, start_offset=3)
    session.word_left()
    assert session.selection == Selection(3, 3)
    session.delete_word_left()
    assert document.data == data and not document._undo
    empty = MemoryDocument(b"")
    assert word_left(empty, 0) == word_right(empty, 0) == 0
    assert word_bounds(empty, 0) == (0, 0)


def test_session_word_delete_paragraph_and_selection():
    data = "alpha beta_1, 한글 😀x\r\nnext  line\rlast\n".encode()
    document = MemoryDocument(data)
    session = EditingSession(document)
    session.word_right()
    session.word_right(extend=True)
    session.word_right(extend=True)
    assert session.selection == Selection(6, 14)
    session.word_left(extend=True)
    assert session.selection == Selection(6, 12)
    session.word_left()
    assert session.selection == Selection(6, 6)
    assert document.revision == 0
    session.select_word(17)
    assert session.selection == Selection(14, 20) and session.copy() == "한글"
    session.move(21)
    session.delete_word_left()
    assert document.data == data.replace("한글 ".encode(), b"")
    assert session.selection == Selection(14, 14)
    assert session.undo() and document.data == data and session.selection == Selection(21, 21)
    session.move(6)
    session.delete_word_right()
    assert document.data == data.replace(b"beta_1", b"") and session.selection == Selection(6, 6)
    assert session.undo() and document.data == data
    session.select(0, 5)
    session.delete_word_right()  # a selection is deleted as it is
    assert document.data == data[5:]
    assert session.undo() and document.data == data
    session.move(26)
    session.delete_word_right()  # at a line end the step joins the next line
    assert document.data == data.replace(b"\r\n", b"")
    assert session.undo() and document.data == data

    session.move(8)
    session.paragraph(1)
    assert session.selection.caret == 28
    session.paragraph(1, extend=True)
    assert session.selection == Selection(28, 39)
    session.paragraph(1, extend=True)
    assert session.selection == Selection(28, 44)
    session.paragraph(1, extend=True)
    assert session.selection == Selection(28, 44)  # already at the end
    session.paragraph(-1)
    assert session.selection == Selection(39, 39)
    session.move(41)
    session.paragraph(-1)
    assert session.selection.caret == 39
    session.paragraph(-1)
    assert session.selection.caret == 28
    session.paragraph(-1)
    assert session.selection.caret == 0
    session.paragraph(-1)
    assert session.selection.caret == 0
    assert document.revision == 8  # four edits and their four undos


def close(window):
    window.close()
    window._registration_pool.shutdown(wait=True)
    for session in window._retired:
        session.pool.shutdown(wait=True)
        if session.edit_controller is not None:
            session.edit_controller.wait()
        for controller in session._retired_edit_controllers:
            controller.wait()


@pytest.fixture
def editor_window(monkeypatch):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    from gavi_desktop.app import EditorWindow

    application = app()
    window = EditorWindow()
    window.resize(1000, 700)
    window.show()
    window.activateWindow()
    try:
        yield application, window, warnings
    finally:
        close(window)


def open_for_edit(application, window, path):
    window.open_file(path)
    wait_for(application, lambda: window.current_session() is not None and window.current_session().first_page)
    pane = window.current_session()
    pane.viewer.setFocus()
    QTest.keyClick(pane.viewer, Qt.Key.Key_E, CTRL)
    wait_for(application, lambda: pane._edit_loaded and pane.edit_pending == 0 and pane.edit_canvas.hasFocus())
    return pane


def key(application, pane, code, modifiers=Qt.KeyboardModifier.NoModifier):
    """Press a key on the focused widget, through shortcuts like a keyboard."""
    QTest.keyClick(application.focusWidget(), code, modifiers)
    wait_for(application, lambda: pane.edit_pending == 0)
    return pane.edit_canvas.anchor, pane.edit_canvas.caret


LINE = "alpha beta_1, 한글 😀x"
TEXT = LINE + "\r\nnext  line\n"


def test_edit_canvas_ctrl_arrows_move_select_and_keep_content(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "words.txt"
    path.write_bytes(TEXT.encode())
    pane = open_for_edit(application, window, path)
    document = pane.edit_controller._session.document
    revision = document.revision
    assert key(application, pane, Qt.Key.Key_Home, CTRL) == (0, 0)
    right = [key(application, pane, Qt.Key.Key_Right, CTRL)[1] for _ in range(11)]
    assert right == [6, 12, 14, 21, 26, 28, 34, 38, 39, 39, 39]
    left = [key(application, pane, Qt.Key.Key_Left, CTRL)[1] for _ in range(10)]
    assert left == [38, 34, 28, 26, 21, 14, 12, 6, 0, 0]

    key(application, pane, Qt.Key.Key_Right, CTRL)
    key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT)
    assert key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT) == (6, 14)
    assert key(application, pane, Qt.Key.Key_Left, CTRL | SHIFT) == (6, 12)
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (6, 6)

    assert key(application, pane, Qt.Key.Key_Down, CTRL) == (28, 28)
    assert key(application, pane, Qt.Key.Key_Down, CTRL | SHIFT) == (28, 39)
    assert key(application, pane, Qt.Key.Key_Up, CTRL | SHIFT) == (28, 28)
    assert key(application, pane, Qt.Key.Key_Up, CTRL | SHIFT) == (28, 0)
    assert key(application, pane, Qt.Key.Key_Right) == (28, 28)  # plain arrows still collapse
    key(application, pane, Qt.Key.Key_Right)
    assert key(application, pane, Qt.Key.Key_Up, CTRL) == (28, 28)
    assert key(application, pane, Qt.Key.Key_End, CTRL | SHIFT) == (28, 39)
    assert key(application, pane, Qt.Key.Key_Home, CTRL) == (0, 0)

    assert document.revision == revision and not pane.edit_dirty
    assert path.read_bytes() == TEXT.encode()
    assert not warnings


def test_ctrl_backspace_delete_and_standard_shortcuts_from_focused_canvas(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "shortcuts.txt"
    path.write_bytes(TEXT.encode())
    pane = open_for_edit(application, window, path)
    document = pane.edit_controller._session.document
    original = TEXT.encode()
    for _ in range(4):
        key(application, pane, Qt.Key.Key_Right, CTRL)
    assert pane.edit_canvas.caret == 21
    assert key(application, pane, Qt.Key.Key_Backspace, CTRL) == (14, 14)
    assert document.read(0, document.size) == original.replace("한글 ".encode(), b"")
    assert key(application, pane, Qt.Key.Key_Z, CTRL) == (21, 21)  # the window's Undo action
    assert document.read(0, document.size) == original
    key(application, pane, Qt.Key.Key_Left, CTRL)
    key(application, pane, Qt.Key.Key_Left, CTRL)
    key(application, pane, Qt.Key.Key_Left, CTRL)
    assert key(application, pane, Qt.Key.Key_Delete, CTRL) == (6, 6)
    assert document.read(0, document.size) == original.replace(b"beta_1", b"")
    key(application, pane, Qt.Key.Key_Y, CTRL)  # the window's Redo action keeps working
    assert key(application, pane, Qt.Key.Key_Z, CTRL) == (6, 6)
    assert document.read(0, document.size) == original

    QApplication.clipboard().setText("")
    assert key(application, pane, Qt.Key.Key_A, CTRL) == (0, len(original))
    key(application, pane, Qt.Key.Key_C, CTRL)
    wait_for(application, lambda: QApplication.clipboard().text() == TEXT)
    key(application, pane, Qt.Key.Key_X, CTRL)
    assert document.size == 0
    key(application, pane, Qt.Key.Key_V, CTRL)
    assert document.read(0, document.size) == original
    key(application, pane, Qt.Key.Key_Home, CTRL)
    assert key(application, pane, Qt.Key.Key_Right, CTRL) == (6, 6)

    # Find opens its dialog from the canvas; word keys work again afterwards.
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_F, CTRL)
    wait_for(application, lambda: window._find_dialog is not None and window._find_dialog.isVisible())
    window._find_dialog.close()
    pane.edit_canvas.activateWindow()
    pane.edit_canvas.setFocus()
    wait_for(application, lambda: pane.edit_canvas.hasFocus())
    assert key(application, pane, Qt.Key.Key_Right, CTRL) == (12, 12)
    assert not warnings


def _char_point(canvas, line, row, column, fraction):
    """Viewport point inside ``line[column]``, ``fraction`` of its width from the left."""
    metrics = canvas.fontMetrics()
    option = canvas._tab_option
    left = text_advance(metrics, line[:column], option)
    right = text_advance(metrics, line[:column + 1], option)
    x = canvas.text_origin() - canvas.horizontalScrollBar().value() + left + (right - left) * fraction
    height = canvas.line_height()
    return QPoint(round(x), row * height + height // 2)


def test_edit_canvas_double_click_selects_word_under_pointer_and_copies(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "double.txt"
    long_line = "z" * 220 + "\tword1 word2 end"
    path.write_bytes((TEXT + long_line + "\r\n").encode())
    pane = open_for_edit(application, window, path)
    canvas = pane.edit_canvas
    viewport = canvas.viewport()
    revision = pane.edit_controller._session.document.revision

    def double_click(point):
        QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point)
        wait_for(application, lambda: pane.edit_pending == 0)
        return canvas.anchor, canvas.caret

    # Right half of a word's last character still selects that word.
    assert double_click(_char_point(canvas, LINE, 0, 15, 0.8)) == (14, 20)
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_C, CTRL)
    wait_for(application, lambda: QApplication.clipboard().text() == "한글")
    assert double_click(_char_point(canvas, LINE, 0, 4, 0.9)) == (0, 5)
    assert double_click(_char_point(canvas, LINE, 0, 11, 0.9)) == (6, 12)  # beta_1
    assert double_click(_char_point(canvas, LINE, 0, 12, 0.5)) == (12, 13)  # the comma
    assert double_click(_char_point(canvas, LINE, 0, 5, 0.5)) == (5, 6)  # a space run
    assert double_click(_char_point(canvas, LINE, 0, 17, 0.9)) == (21, 26)  # emoji and x
    past_end = _char_point(canvas, LINE, 0, len(LINE) - 1, 0.5) + QPoint(200, 0)
    assert double_click(past_end) == (21, 26)
    assert double_click(_char_point(canvas, "next  line", 1, 1, 0.5)) == (28, 32)

    # Single click, Shift+click and drag keep working around the word.
    assert double_click(_char_point(canvas, LINE, 0, 15, 0.2)) == (14, 20)
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, SHIFT, _char_point(canvas, LINE, 0, 4, 0.1))
    wait_for(application, lambda: pane.edit_pending == 0 and canvas.caret == 4)
    assert canvas.anchor == 14
    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     _char_point(canvas, LINE, 0, 1, 0.1))
    wait_for(application, lambda: pane.edit_pending == 0 and (canvas.anchor, canvas.caret) == (1, 1))
    QTest.mousePress(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                     _char_point(canvas, LINE, 0, 6, 0.1))
    QTest.mouseMove(viewport, _char_point(canvas, LINE, 0, 9, 0.1))
    QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                       _char_point(canvas, LINE, 0, 9, 0.1))
    wait_for(application, lambda: pane.edit_pending == 0 and (canvas.anchor, canvas.caret) == (6, 9))

    # A tab and a horizontally scrolled view hit the word that is drawn.
    bar = canvas.horizontalScrollBar()
    wait_for(application, lambda: bar.maximum() > 0)
    bar.setValue(text_advance(canvas.fontMetrics(), "z" * 200, canvas._tab_option))
    application.processEvents()
    start = len(TEXT.encode())
    column = long_line.index("word2")
    assert double_click(_char_point(canvas, long_line, 2, column + 4, 0.75)) == (start + column, start + column + 5)
    assert double_click(_char_point(canvas, long_line, 2, 220, 0.5)) == (start + 220, start + 221)  # the tab
    assert pane.edit_controller._session.document.revision == revision and not pane.edit_dirty
    assert not warnings


def test_double_click_and_word_keys_cross_display_fragments(tmp_path, editor_window):
    from gavi_desktop.edit_page import MAX_COLUMNS

    application, window, warnings = editor_window
    path = tmp_path / "fragments.txt"
    head = "a" * (MAX_COLUMNS - 6) + " "
    path.write_bytes((head + "boundaryword tail\n").encode())
    pane = open_for_edit(application, window, path)
    canvas = pane.edit_canvas
    wait_for(application, lambda: len(canvas.page.lines) >= 2 and canvas.page.lines[0].continued)
    second = canvas.page.lines[1].text
    assert second.startswith("aryword")
    QTest.mouseDClick(canvas.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                      _char_point(canvas, second, 1, 2, 0.6))
    wait_for(application, lambda: pane.edit_pending == 0 and canvas.caret != canvas.anchor)
    assert (canvas.anchor, canvas.caret) == (len(head), len(head) + 12)
    key(application, pane, Qt.Key.Key_Left)
    assert key(application, pane, Qt.Key.Key_Right, CTRL) == (len(head) + 13, len(head) + 13)
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (len(head), len(head))
    assert not warnings


def test_edit_window_long_word_keys_double_click_copy_delete_and_undo(tmp_path, editor_window):
    """The integration repro: b"a" * 98000 + b" ok" stopped at 65,536."""
    application, window, warnings = editor_window
    path = tmp_path / "long-word.txt"
    original = b"a" * 98_000 + b" ok\r\n"
    path.write_bytes(original)
    pane = open_for_edit(application, window, path)
    canvas = pane.edit_canvas
    document = pane.edit_controller._session.document
    assert key(application, pane, Qt.Key.Key_Right, CTRL) == (98_001, 98_001)
    assert key(application, pane, Qt.Key.Key_Left, CTRL) == (0, 0)
    assert key(application, pane, Qt.Key.Key_Right, CTRL | SHIFT) == (0, 98_001)
    assert key(application, pane, Qt.Key.Key_Left, CTRL | SHIFT) == (0, 0)
    assert key(application, pane, Qt.Key.Key_Delete, CTRL) == (0, 0)
    assert document.read(0, document.size) == b"ok\r\n"
    assert key(application, pane, Qt.Key.Key_Z, CTRL) == (0, 0)
    assert document.read(0, document.size) == original
    key(application, pane, Qt.Key.Key_Right, CTRL)
    assert key(application, pane, Qt.Key.Key_Left) == (98_000, 98_000)
    assert key(application, pane, Qt.Key.Key_Backspace, CTRL) == (0, 0)
    assert document.read(0, document.size) == b" ok\r\n"
    assert key(application, pane, Qt.Key.Key_Z, CTRL) == (98_000, 98_000)
    assert document.read(0, document.size) == original
    key(application, pane, Qt.Key.Key_Home, CTRL)

    bar = canvas.horizontalScrollBar()

    def double_click(offset, fraction):
        def shown_row():
            for row, line in enumerate(canvas.page.lines):
                if line.offsets[0] <= offset < line.offsets[-1]:
                    return row, line
            return None

        found = shown_row()
        if found is None:
            pane._edit_seek(offset)
            wait_for(application, lambda: pane.edit_pending == 0 and shown_row() is not None)
            found = shown_row()
        row, line = found
        column = offset - line.offsets[0]
        bar.setValue(max(0, text_advance(canvas.fontMetrics(), line.text[:column], canvas._tab_option) - 200))
        application.processEvents()
        QTest.mouseDClick(canvas.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
                          _char_point(canvas, line.text, row, column, fraction))
        wait_for(application, lambda: pane.edit_pending == 0)
        return canvas.anchor, canvas.caret

    assert double_click(0, 0.2) == (0, 98_000)  # first character
    assert double_click(97_999, 0.8) == (0, 98_000)  # right half of the last one
    assert double_click(50_000, 0.5) == (0, 98_000)
    QApplication.clipboard().setText("")
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_C, CTRL)
    wait_for(application, lambda: QApplication.clipboard().text() == "a" * 98_000)
    assert pane.edit_controller._session.document.revision == document.revision
    assert not warnings


def test_read_only_viewer_double_click_copies_word_without_changing_file(tmp_path, editor_window):
    application, window, warnings = editor_window
    path = tmp_path / "viewer.txt"
    lines = ["first line", "\t탭 단어 here_is, 😀ok", "z" * 250 + " far_word end"]
    original = "\r\n".join(lines).encode() + b"\r\n"
    path.write_bytes(original)
    window.open_file(path)
    wait_for(application, lambda: window.current_session() is not None and
             len(window.current_session().viewer.lines) >= 3)
    pane = window.current_session()
    viewer = pane.viewer
    viewport = viewer.viewport()

    def point(row, column, fraction):
        line = viewer.lines[row]
        left = text_advance(viewer._metrics, line[:column], viewer._tab_option)
        right = text_advance(viewer._metrics, line[:column + 1], viewer._tab_option)
        x = viewer.text_origin() - viewer.horizontalScrollBar().value() + left + (right - left) * fraction
        height = viewer.line_height()
        return QPoint(round(x), row * height + height // 2)

    def settled():
        return not pane._read_job_running and not pane._read_jobs

    def press(code, modifiers=Qt.KeyboardModifier.NoModifier):
        QTest.keyClick(application.focusWidget(), code, modifiers)
        wait_for(application, settled)

    QApplication.clipboard().setText("")
    QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point(1, 4, 0.8))
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_C, CTRL)
    # The word and the copy are read from the file on a worker, in order.
    wait_for(application, lambda: QApplication.clipboard().text() == "단어")
    assert viewer.hasFocus() and viewer.selected_text() == "단어"
    # The selection is painted behind the word, above its glyphs' top edge.
    image = viewport.grab().toImage()
    left, right = point(1, 3, 0.0).x(), point(1, 4, 1.0).x()
    selected = image.pixelColor((left + right) // 2, viewer.line_height())
    assert selected == viewer._theme.sel_bg_color
    assert image.pixelColor(point(1, 6, 0.5).x(), viewer.line_height()) != selected

    # Word and paragraph keys work in the read-only view too: they move and
    # extend the selection like the editor's; edit keys still change nothing.
    line1 = len(lines[0].encode()) + 2
    word = line1 + len("\t탭 ".encode())
    for code in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete, Qt.Key.Key_X, Qt.Key.Key_V):
        QTest.keyClick(application.focusWidget(), code, CTRL)
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_Delete)
    QTest.keyClicks(application.focusWidget(), "typed")
    wait_for(application, settled)
    assert viewer.selected_text() == "단어" and (viewer.anchor, viewer.caret) == (word, word + 6)
    press(Qt.Key.Key_Right, CTRL | SHIFT)
    assert viewer.selected_text() == "단어 "
    press(Qt.Key.Key_Left, CTRL)
    assert (viewer.anchor, viewer.caret) == (word, word)
    press(Qt.Key.Key_Up, CTRL)
    assert (viewer.anchor, viewer.caret) == (line1, line1)
    press(Qt.Key.Key_Down, CTRL | SHIFT)
    assert viewer.selected_text() == lines[1] + "\r\n"
    QApplication.clipboard().setText("")
    press(Qt.Key.Key_C, CTRL)
    wait_for(application, lambda: QApplication.clipboard().text() == lines[1] + "\r\n")
    assert pane.edit_controller is None and path.read_bytes() == original

    QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point(1, 12, 0.9))
    wait_for(application, lambda: viewer.selected_text() == "here_is")
    QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point(1, 16, 0.5))
    wait_for(application, lambda: viewer.selected_text() == "😀ok")

    bar = viewer.horizontalScrollBar()
    wait_for(application, lambda: bar.maximum() > 0)
    bar.setValue(text_advance(viewer._metrics, "z" * 240, viewer._tab_option))
    application.processEvents()
    QTest.mouseDClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point(2, 258, 0.9))
    wait_for(application, lambda: viewer.selected_text() == "far_word")
    viewer.grab()  # paints the selection
    bar.setValue(0)

    QTest.mouseClick(viewport, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, point(0, 1, 0.5))
    assert viewer.selected_text() == ""
    QApplication.clipboard().setText("kept")
    QTest.keyClick(application.focusWidget(), Qt.Key.Key_C, CTRL)
    wait_for(application, settled)
    assert QApplication.clipboard().text() == "kept"
    assert pane.edit_controller is None and path.read_bytes() == original
    assert not warnings
