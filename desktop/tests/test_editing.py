import random

import pytest
from gavi_desktop.editing import (
    SCAN_CHUNK,
    EditingSession,
    Selection,
    is_boundary,
    line_end,
    line_start,
    next_offset,
    preferred_newline,
    previous_offset,
)


class MemoryDocument:
    def __init__(self, data):
        self.data = data
        self.undo_stack = []
        self.redo_stack = []
        self.read_lengths = []

    @property
    def size(self):
        return len(self.data)

    def read(self, offset, length):
        self.read_lengths.append(length)
        return self.data[offset:offset + length]

    def replace(self, offset, length, data):
        self.undo_stack.append(self.data)
        self.redo_stack.clear()
        self.data = self.data[:offset] + data + self.data[offset + length:]

    def undo(self):
        if not self.undo_stack:
            return False
        self.redo_stack.append(self.data)
        self.data = self.undo_stack.pop()
        return True

    def redo(self):
        if not self.redo_stack:
            return False
        self.undo_stack.append(self.data)
        self.data = self.redo_stack.pop()
        return True


@pytest.mark.parametrize("data,offset,expected", [
    (b"one\ntwo", 0, "\n"),
    (b"one\rtwo", 0, "\r"),
    (b"one\r\ntwo", 0, "\r\n"),
    (b"one\r\ntwo\nthree\rfour", 9, "\n"),
    (b"plain", 0, "\r\n"),
])
def test_newline_choice_uses_nearest_complete_separator(data, offset, expected):
    assert preferred_newline(MemoryDocument(data), offset) == expected


def test_newline_choice_handles_window_boundary_and_bounded_reads():
    data = b"x" * (SCAN_CHUNK - 1) + b"\r\n" + b"y" * SCAN_CHUNK
    document = MemoryDocument(data)
    assert preferred_newline(document, SCAN_CHUNK + 1) == "\r\n"
    assert max(document.read_lengths) <= SCAN_CHUNK * 2 + 2

def test_unicode_crlf_and_malformed_boundaries():
    document = MemoryDocument("가😀\r\n".encode() + b"\xff\x80x")
    boundaries = [0, 3, 7, 9, 10, 11, 12]
    assert [offset for offset in range(document.size + 1) if is_boundary(document, offset)] == boundaries
    assert [next_offset(document, offset) for offset in boundaries[:-1]] == boundaries[1:]
    assert [previous_offset(document, offset) for offset in boundaries[1:]] == boundaries[:-1]
    with pytest.raises(ValueError):
        next_offset(document, 1)
    with pytest.raises(ValueError):
        previous_offset(document, 8)


def test_replace_delete_selection_undo_and_redo():
    document = MemoryDocument("가\r\n나".encode() + b"\xff")
    session = EditingSession(document)
    session.move(3)
    session.delete()
    assert document.data == "가나".encode() + b"\xff"
    assert session.selection == Selection(3, 3)
    assert session.undo()
    assert session.selection == Selection(3, 3)
    assert document.data == "가\r\n나".encode() + b"\xff"
    assert session.redo()
    session.left(extend=True)
    assert session.copy() == "가"
    session.replace("😀")
    assert document.data == "😀나".encode() + b"\xff"
    assert session.undo()
    assert session.selection == Selection(3, 0)
    assert session.redo()
    session.backspace()
    assert document.data == "나".encode() + b"\xff"
    assert session.undo()
    assert session.selection == Selection(4, 4)
    assert document.data.endswith(b"\xff")


def test_line_navigation_and_interruptible_long_line():
    data = b"a" * (SCAN_CHUNK * 2 + 4) + b"\r\n" + b"last\r"
    document = MemoryDocument(data)
    offset = SCAN_CHUNK + 4
    assert line_start(document, offset) == 0
    assert line_end(document, offset) == SCAN_CHUNK * 2 + 4
    after_crlf = SCAN_CHUNK * 2 + 6
    assert line_start(document, after_crlf) == after_crlf
    assert line_end(document, after_crlf) == after_crlf + 4
    assert line_start(document, document.size) == document.size
    assert max(document.read_lengths) <= SCAN_CHUNK
    with pytest.raises(InterruptedError):
        line_end(document, 0, lambda: True)


def test_invalid_selection_cannot_silently_decode_for_clipboard():
    session = EditingSession(MemoryDocument(b"a\xffb"))
    session.select_all()
    with pytest.raises(UnicodeDecodeError):
        session.copy()
    assert session.document.data == b"a\xffb"


def test_random_malformed_bytes_can_be_traversed_in_both_directions():
    generator = random.Random(42)
    for _ in range(100):
        raw = bytes(generator.randrange(256) for _ in range(100))
        document = MemoryDocument(raw)
        positions = [0]
        while positions[-1] < len(raw):
            positions.append(next_offset(document, positions[-1]))
        reverse = [len(raw)]
        while reverse[-1]:
            reverse.append(previous_offset(document, reverse[-1]))
        assert reverse == positions[::-1]
        assert all(is_boundary(document, position) for position in positions)


def test_vertical_movement_preserves_column_over_short_lines():
    raw = "가😀abc\r\nx\n1234567".encode()
    session = EditingSession(MemoryDocument(raw))
    session.move(len("가😀a".encode()))
    session.vertical(1)
    assert session.selection.caret == raw.index(b"x") + 1
    session.vertical(1, extend=True)
    assert session.selection.caret == raw.index(b"123") + 3
    assert session.selection.anchor == raw.index(b"x") + 1
    session.vertical(-1)
    session.vertical(-1)
    assert session.selection.caret == len("가😀a".encode())


def test_vertical_scan_handles_utf8_across_chunk_boundary():
    first = b"a" * (SCAN_CHUNK - 1) + "😀b".encode()
    raw = first + b"\n" + b"x" * (SCAN_CHUNK + 3)
    document = MemoryDocument(raw)
    session = EditingSession(document)
    session.move(len(first))
    session.vertical(1)
    assert session.selection.caret == len(first) + 1 + SCAN_CHUNK + 1
    assert max(document.read_lengths) <= SCAN_CHUNK + 3


def test_cut_with_invalid_bytes_leaves_document_untouched():
    session = EditingSession(MemoryDocument(b"x\xff"))
    session.select_all()
    with pytest.raises(UnicodeDecodeError):
        session.cut()
    assert session.document.data == b"x\xff"
    assert session.selection == Selection(0, 2)
