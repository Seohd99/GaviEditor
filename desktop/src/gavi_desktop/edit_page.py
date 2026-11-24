"""Bounded editable viewport with an exact mapping back to source bytes."""

import codecs
from collections import deque
from dataclasses import dataclass
from itertools import accumulate

from .editing import _unit_length, is_boundary

PAGE_BYTES = 256 * 1024
MAX_COLUMNS = 4096


def previous_display_row(document, offset, *, skip_bom=False, cancelled=lambda: False):
    """Find a nearby preceding fragment without scanning an entire long line."""
    if cancelled():
        raise InterruptedError("display row lookup cancelled")
    start = max(0, offset - (MAX_COLUMNS * 4 + 4))
    while start < offset and not is_boundary(document, start):
        start += 1
    raw = document.read(start, offset - start)
    if len(raw) != offset - start:
        raise OSError("document read truncated")
    end = len(raw)
    if raw.endswith(b"\r\n"):
        end -= 2
    elif raw.endswith((b"\r", b"\n")):
        end -= 1
    begin = max(raw.rfind(b"\r", 0, end), raw.rfind(b"\n", 0, end)) + 1
    if skip_bom and start == 0 and begin == 0 and raw.startswith(b"\xef\xbb\xbf"):
        begin = 3
    offsets = deque(maxlen=MAX_COLUMNS)
    pos = begin
    while pos < end:
        if pos % 256 == 0 and cancelled():
            raise InterruptedError("display row lookup cancelled")
        offsets.append(pos)
        pos += _unit_length(raw, pos)
    if cancelled():
        raise InterruptedError("display row lookup cancelled")
    if pos != end:
        raise OSError("display row ended inside a character")
    result = start + (offsets[0] if offsets else begin)
    return 0 if skip_bom and result == 3 else result


@dataclass(frozen=True)
class EditLine:
    text: str
    offsets: tuple[int, ...]
    continued: bool


@dataclass(frozen=True)
class EditPage:
    revision: int
    lines: tuple[EditLine, ...]
    next_offset: int
    at_end: bool
    start_offset: int = 0
    trailing_empty_unshown: bool = False
    stable_start_revision: int | None = None
    # (previous revision, start byte, size change) when exactly one
    # replacement separates this page from the previously published one.
    edit: tuple[int, int, int] | None = None
    # position.TopShift from the first row of the previously published page
    # when the bytes between them are known, so line numbers need no rescan.
    top_shift: object | None = None
    # False when the view must stay put although the selection changed
    # (select all): the canvas then does not scroll sideways to the caret.
    follow_caret: bool = True


def caret_row(lines, caret):
    """Row that shows caret, as the canvas draws it, or None.

    A continued row's last offset is also the next row's first offset; that
    shared position belongs to the next row when it is present.
    """
    for row, line in enumerate(lines):
        if (row + 1 < len(lines) and line.continued and
                line.offsets[-1] == caret == lines[row + 1].offsets[0]):
            continue
        if line.offsets[0] <= caret <= line.offsets[-1]:
            return row
    return None


def read_edit_page(document, offset, count, *, skip_bom=False):
    """Read a page in a worker, never decoding away the original bytes.

    Long logical lines are split into visual fragments. offsets maps Unicode
    scalar positions to byte positions, including isolated invalid bytes.
    """
    if count < 1 or not is_boundary(document, offset):
        raise ValueError("invalid page request")
    if hasattr(document, "read_versioned"):
        revision, raw = document.read_versioned(offset, min(PAGE_BYTES + 4, document.size - offset))
    else:
        revision = 0
        raw = document.read(offset, min(PAGE_BYTES + 4, document.size - offset))
    if not raw and offset != document.size:
        raise OSError("document read truncated")
    rows = []
    start = 3 if skip_bom and offset == 0 and raw.startswith(b"\xef\xbb\xbf") else 0
    index = start
    text = []
    offsets = [offset + start]
    while (index < len(raw) and len(rows) < count and
           (index < PAGE_BYTES or (text and raw[index] in (10, 13)))):
        # Build a full ASCII fragment in C instead of decoding every byte in Python.
        limit = index + MAX_COLUMNS
        if not text and limit < len(raw) and limit <= PAGE_BYTES:
            fragment = raw[index:limit]
            if (fragment.isascii() and b"\r" not in fragment and b"\n" not in fragment and
                    raw[limit] not in (10, 13)):
                rows.append(EditLine(fragment.decode("ascii"),
                                     tuple(range(offset + index, offset + limit + 1)), True))
                index = start = limit
                offsets = [offset + index]
                continue
        if not text and raw[index] >= 128:
            # Decode a bounded valid UTF-8 block at once, retaining byte offsets.
            block = raw[index:min(len(raw), PAGE_BYTES, index + MAX_COLUMNS * 4 + 4)]
            try:
                decoded, _ = codecs.utf_8_decode(block, "strict", False)
            except UnicodeDecodeError:
                decoded = ""
            fragment = decoded[:MAX_COLUMNS]
            if len(fragment) == MAX_COLUMNS and "\r" not in fragment and "\n" not in fragment:
                lengths = (1 if ord(char) < 0x80 else 2 if ord(char) < 0x800 else
                           3 if ord(char) < 0x10000 else 4 for char in fragment)
                positions = tuple(accumulate(lengths, initial=offset + index))
                limit = positions[-1] - offset
                if limit < len(raw) and raw[limit] not in (10, 13):
                    rows.append(EditLine(fragment, positions, True))
                    index = start = limit
                    offsets = [offset + index]
                    continue
        byte = raw[index]
        if byte in (10, 13):
            unit = _unit_length(raw, index)
            index += unit
            rows.append(EditLine("".join(text), tuple(offsets), False))
            start = index
            text = []
            offsets = [offset + index]
            continue
        unit = _unit_length(raw, index)
        part = raw[index:index + unit]
        text.append(part.decode("utf-8", errors="replace"))
        index += unit
        offsets.append(offset + index)
        if (len(text) == MAX_COLUMNS and offset + index < document.size and
                index < len(raw) and raw[index] not in (10, 13)):
            rows.append(EditLine("".join(text), tuple(offsets), True))
            start = index
            text = []
            offsets = [offset + index]
    at_end = offset + index == document.size
    trailing_empty_unshown = at_end and raw.endswith((b"\r", b"\n")) and len(rows) >= count
    if len(rows) < count and (start != index or not rows or (at_end and raw.endswith((b"\r", b"\n")))):
        rows.append(EditLine("".join(text), tuple(offsets), not at_end))
    return EditPage(revision, tuple(rows), offset + index, at_end, offset, trailing_empty_unshown)
