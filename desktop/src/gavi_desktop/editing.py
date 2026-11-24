"""Byte-safe UTF-8 editing operations for a bounded native document.

Call these operations off the UI thread: a reader can block on storage. Invalid
UTF-8 bytes are individual units; untouched bytes are never re-encoded.
"""

import codecs
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .i18n import error_text, tr
from .model import MAX_READ

SCAN_CHUNK = 64 * 1024
MAX_CLIPBOARD_BYTES = 64 * 1024 * 1024
_NEWLINE = re.compile(b"\r\n|\r|\n")


def preferred_newline(document, offset, radius=SCAN_CHUNK):
    """Choose the nearest complete newline in a bounded window around a caret."""
    if not 0 <= offset <= document.size or not 1 <= radius <= SCAN_CHUNK:
        raise ValueError("invalid newline search range")
    lower, upper = max(0, offset - radius), min(document.size, offset + radius)
    start, end = max(0, lower - 1), min(document.size, upper + 1)
    data = document.read(start, end - start)
    if len(data) != end - start:
        raise OSError("document read truncated")
    nearest = None
    for match in _NEWLINE.finditer(data):
        begin, finish = start + match.start(), start + match.end()
        if begin < lower or finish > upper:
            continue
        distance = min(abs(offset - begin), abs(offset - finish))
        if nearest is None or distance < nearest[0]:
            nearest = (distance, match.group())
    return nearest[1].decode("ascii") if nearest is not None else "\r\n"


def _unit_length(data, index):
    first = data[index]
    if first == 13 and index + 1 < len(data) and data[index + 1] == 10:
        return 2
    length = 1 if first < 128 else (2 if 0xC2 <= first <= 0xDF else
                                   3 if 0xE0 <= first <= 0xEF else
                                   4 if 0xF0 <= first <= 0xF4 else 1)
    if length > 1:
        part = data[index:index + length]
        try:
            if len(part) == length and len(part.decode("utf-8")) == 1:
                return length
        except UnicodeDecodeError:
            pass
    return 1


def is_boundary(document, offset):
    """Allow malformed bytes as separate units, keeping CRLF together."""
    if not 0 <= offset <= document.size:
        return False
    start = max(0, offset - 3)
    raw = document.read(start, min(7, document.size - start))
    relative = offset - start
    return not any(i < relative < i + _unit_length(raw, i) for i in range(relative))


def next_offset(document, offset):
    if not is_boundary(document, offset):
        raise ValueError("not a character boundary")
    if offset == document.size:
        return offset
    raw = document.read(offset, min(4, document.size - offset))
    return offset + _unit_length(raw, 0)


def previous_offset(document, offset):
    if not is_boundary(document, offset):
        raise ValueError("not a character boundary")
    if offset == 0:
        return 0
    start = max(0, offset - 4)
    raw = document.read(start, offset - start)
    for i in range(len(raw)):
        if i + _unit_length(raw, i) == len(raw):
            return start + i
    raise AssertionError("no preceding unit")


def line_start(document, offset, cancelled=lambda: False):
    if not is_boundary(document, offset):
        raise ValueError("not a character boundary")
    end = offset
    while end:
        if cancelled():
            raise InterruptedError("line scan cancelled")
        start = max(0, end - SCAN_CHUNK)
        data = document.read(start, end - start)
        if len(data) != end - start:
            raise OSError("document read truncated")
        found = max(data.rfind(b"\r"), data.rfind(b"\n"))
        if found >= 0:
            return start + found + 1
        end = start
    return 0


def line_end(document, offset, cancelled=lambda: False):
    if not is_boundary(document, offset):
        raise ValueError("not a character boundary")
    pos = offset
    while pos < document.size:
        if cancelled():
            raise InterruptedError("line scan cancelled")
        data = document.read(pos, min(SCAN_CHUNK, document.size - pos))
        if not data:
            raise OSError("document read truncated")
        ends = [i for i in (data.find(b"\r"), data.find(b"\n")) if i >= 0]
        if ends:
            return pos + min(ends)
        pos += len(data)
    return pos


def _column_offset(document, start, end, column=None, cancelled=lambda: False):
    """Count UTF-8 units or find a column without materializing the line."""
    pos = start
    count = 0
    while pos < end and (column is None or count < column):
        if cancelled():
            raise InterruptedError("line scan cancelled")
        block = min(SCAN_CHUNK, end - pos)
        raw = document.read(pos, min(block + 3, document.size - pos))
        if len(raw) < block:
            raise OSError("document read truncated")
        i = 0
        while i < block and pos + i < end and (column is None or count < column):
            i += _unit_length(raw, i)
            count += 1
        pos += i
    return (pos, count)


@dataclass(frozen=True)
class Selection:
    anchor: int
    caret: int

    @property
    def bounds(self):
        return min(self.anchor, self.caret), max(self.anchor, self.caret)


class EditingSession:
    """Own selection and caret history for one native editable document."""

    def __init__(self, document, start_offset=0):
        self.document = document
        self.last_replacement = None
        self.start_offset = start_offset
        self.selection = Selection(start_offset, start_offset)
        self._undo = []
        self._redo = []
        self._preferred_column = None

    def select(self, anchor, caret):
        anchor = max(self.start_offset, anchor)
        caret = max(self.start_offset, caret)
        if not is_boundary(self.document, anchor) or not is_boundary(self.document, caret):
            raise ValueError("not a character boundary")
        self.selection = Selection(anchor, caret)
        self._preferred_column = None

    def select_all(self):
        self.selection = Selection(self.start_offset, self.document.size)
        self._preferred_column = None

    def move(self, offset, extend=False):
        self.select(self.selection.anchor if extend else offset, offset)

    def left(self, extend=False):
        start, end = self.selection.bounds
        offset = max(self.start_offset, previous_offset(self.document, self.selection.caret)) if extend or start == end else start
        self.move(offset, extend)

    def right(self, extend=False):
        start, end = self.selection.bounds
        offset = next_offset(self.document, self.selection.caret) if extend or start == end else end
        self.move(offset, extend)

    def home(self, extend=False, cancelled=lambda: False):
        self.move(max(self.start_offset, line_start(self.document, self.selection.caret, cancelled)), extend)

    def end(self, extend=False, cancelled=lambda: False):
        self.move(line_end(self.document, self.selection.caret, cancelled), extend)

    def vertical(self, direction, extend=False, cancelled=lambda: False):
        if direction not in (-1, 1):
            raise ValueError("direction must be -1 or 1")
        caret = self.selection.caret
        start = max(self.start_offset, line_start(self.document, caret, cancelled))
        column = self._preferred_column
        if column is None:
            _, column = _column_offset(self.document, start, caret, cancelled=cancelled)
        if direction < 0:
            if start == self.start_offset:
                return
            previous_end = previous_offset(self.document, start)
            target_start = max(self.start_offset, line_start(self.document, previous_end, cancelled))
        else:
            end = line_end(self.document, caret, cancelled)
            if end == self.document.size:
                return
            target_start = next_offset(self.document, end)
        target_end = line_end(self.document, target_start, cancelled)
        target, _ = _column_offset(self.document, target_start, target_end, column, cancelled)
        self.move(target, extend)
        self._preferred_column = column

    def replace(self, text):
        start, end = self.selection.bounds
        return self._replace_range(start, end, text)

    def _replace_range(self, start, end, text):
        before = self.selection
        if start == end and not text:
            return
        revision = getattr(self.document, "revision", None)
        if len(text) <= MAX_READ // 4:
            data = text.encode("utf-8", errors="strict")
            self.document.replace(start, end - start, data)
            self._record_replacement(before, start + len(data), start, revision)
        else:
            committed = False
            directory = None
            try:
                with tempfile.TemporaryDirectory(prefix="gavi-paste-") as directory:
                    path = Path(directory) / "paste.utf8"
                    length = 0
                    with path.open("wb") as stream:
                        for offset in range(0, len(text), SCAN_CHUNK):
                            data = text[offset:offset + SCAN_CHUNK].encode("utf-8", errors="strict")
                            length += len(data)
                            stream.write(data)
                    self.document.replace_range_from_file(start, end - start, path, self.document.revision)
                    self._record_replacement(before, start + length, start, revision)
                    committed = True
            except OSError as exc:
                if not committed:
                    raise
                return tr("편집은 적용했지만 임시 파일을 정리하지 못했습니다: {path}: {error}", path=directory, error=error_text(exc))
        return None

    def _record_replacement(self, before, position, start, revision):
        if revision is not None:
            self.last_replacement = (revision, self.document.revision, start)
        self.selection = Selection(position, position)
        self._preferred_column = None
        self._undo.append((before, self.selection))
        self._redo.clear()

    def replace_all_from_file(self, path, revision, control):
        before = self.selection
        self.document.replace_all_from_file(path, revision, control)
        self.selection = Selection(self.start_offset, self.start_offset)
        self._preferred_column = None
        self._undo.append((before, self.selection))
        self._redo.clear()

    def ime_replace(self, text, relative_start, length, revision, anchor, caret):
        """Apply an IME replacement in UTF-16 units as one bounded undo edit."""
        if self.document.revision != revision or self.selection != Selection(anchor, caret):
            raise ValueError(tr("입력 위치가 변경되어 IME 교체를 적용하지 않았습니다."))
        if not isinstance(text, str) or not -4096 <= relative_start <= 4096 or not 0 <= length <= 4096:
            raise ValueError(tr("IME 교체 범위가 너무 큽니다."))
        first, last = self.selection.bounds
        left = max(self.start_offset, first - 16384)
        right = min(self.document.size, last + 16384)
        while left < first and not is_boundary(self.document, left):
            left += 1
        while right > last and not is_boundary(self.document, right):
            right -= 1
        prefix = self.document.read(left, first - left)
        suffix = self.document.read(last, right - last)
        if len(prefix) != first - left or len(suffix) != right - last:
            raise OSError(tr("IME 주변 텍스트를 읽지 못했습니다."))
        before = prefix.decode("utf-8", errors="strict")
        after = suffix.decode("utf-8", errors="strict")
        context = before + after
        base_units = len(before.encode("utf-16-le")) // 2
        wanted = (base_units + relative_start, base_units + relative_start + length)
        byte_at = {0: 0}
        units = byte_count = 0
        for character in context:
            units += 2 if ord(character) > 0xFFFF else 1
            byte_count += len(character.encode("utf-8"))
            if units in wanted:
                byte_at[units] = byte_count
        if any(index not in byte_at for index in wanted):
            raise ValueError(tr("IME 교체 범위가 문자 경계 또는 주변 범위를 벗어났습니다."))
        replace_start, replace_end = (byte_at[index] for index in wanted)
        join = len(prefix)
        for index in (replace_start, replace_end):
            position = left + index if index < join else last + index - join
            if index != join and not is_boundary(self.document, position):
                raise ValueError(tr("IME 교체 범위가 줄바꿈 경계를 나눕니다."))
        start = left + min(replace_start, join)
        end = last + max(0, replace_end - join)
        virtual = prefix + suffix
        preceding = virtual[min(replace_start, join):replace_start]
        following = virtual[replace_end:max(replace_end, join)]
        inserted = preceding + text.encode("utf-8", errors="strict") + following
        if len(inserted) > MAX_READ:
            raise ValueError(tr("IME 입력이 너무 깁니다."))
        if start == end and not inserted:
            return
        old_selection = self.selection
        self.document.replace(start, end - start, inserted)
        position = start + len(preceding) + len(text.encode("utf-8"))
        self._record_replacement(old_selection, position, start, revision)

    def backspace(self):
        start, end = self.selection.bounds
        if start == end:
            start = max(self.start_offset, previous_offset(self.document, start))
        self._replace_range(start, end, "")

    def delete(self):
        start, end = self.selection.bounds
        if start == end:
            end = next_offset(self.document, end)
        self._replace_range(start, end, "")

    def copy(self):
        start, end = self.selection.bounds
        if end - start > MAX_CLIPBOARD_BYTES:
            raise ValueError(tr("클립보드 복사는 64 MiB까지 지원합니다."))
        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        parts = []
        while start < end:
            count = min(SCAN_CHUNK, end - start)
            data = self.document.read(start, count)
            if len(data) != count:
                raise OSError(tr("클립보드 복사 중 읽기가 중단되었습니다."))
            start += count
            parts.append(decoder.decode(data, final=start == end))
        return "".join(parts)

    def cut(self):
        text = self.copy()
        self.replace("")
        return text

    def undo(self):
        if not self._undo:
            return False
        if not self.document.undo():
            raise RuntimeError("document undo history changed")
        before, after = self._undo.pop()
        self.selection = before
        self._preferred_column = None
        self._redo.append((before, after))
        return True

    def redo(self):
        if not self._redo:
            return False
        if not self.document.redo():
            raise RuntimeError("document redo history changed")
        before, after = self._redo.pop()
        self.selection = after
        self._preferred_column = None
        self._undo.append((before, after))
        return True
