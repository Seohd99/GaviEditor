"""Read-only caret, selection and copy for the read view, in source byte offsets.

The read view keeps an anchor and a caret as byte offsets into the opened file
in its view encoding; it never builds an edit model or changes the file, so a
whole-file selection is just two offsets. Word, paragraph and copy steps run on
a worker thread and read bounded windows that fail when the file changed.

UTF-8 steps are the edit model's own (``EditingSession`` over a read-only
document), so read and edit modes stop at the same positions. Other encodings
step over the decoded text of a bounded read page. Copy decodes the selected
bytes the way the view shows them (an invalid byte sequence becomes U+FFFD)
and is capped like the editor's clipboard.
"""

import codecs
import threading
from bisect import bisect_right

from .editing import MAX_CLIPBOARD_BYTES, EditingSession, Selection
from .i18n import tr
from .model import MAX_READ, checked_read
from .words import SPACE, char_class, word_span

COMMANDS = ("word_left", "word_right", "paragraph_up", "paragraph_down")
_UTF16 = ("utf-16-le", "utf-16-be")
# How far back a word step looks inside a line longer than one read window.
_LONG_LINE_STEP = 64 * 1024
_RECORD = "gavi-read-selection-record"
_local = threading.local()


def _record_error(error):
    if not isinstance(error, UnicodeDecodeError):
        raise error
    spans = getattr(_local, "spans", None)
    if spans is not None:
        spans.append((error.start, error.end))
    return "\ufffd", error.end


codecs.register_error(_RECORD, _record_error)


def _decode(raw, encoding):
    """(text, replaced byte spans) decoded exactly like the view's ``errors="replace"``."""
    try:
        return raw.decode(encoding), ()
    except UnicodeDecodeError:
        pass
    _local.spans = spans = []
    try:
        text = raw.decode(encoding, errors=_RECORD)
    finally:
        _local.spans = None
    return text, spans


def _newlines(encoding):
    return tuple(ending.encode(encoding) for ending in ("\r\n", "\r", "\n"))


def _text_end(raw, start, end, encoding):
    """End of ``raw[start:end]`` without one trailing newline."""
    for ending in _newlines(encoding):
        if end - start >= len(ending) and raw.endswith(ending, start, end):
            return end - len(ending)
    return end


def line_bounds(page, row):
    """(first byte, text end) of a shown row, relative to ``page.raw``."""
    starts = page.line_starts
    begin = starts[row] - starts[0]
    end = starts[row + 1] - starts[0] if row + 1 < len(starts) else len(page.raw)
    return begin, _text_end(page.raw, begin, end, page.encoding)


def page_row(page, offset, size=None):
    """Row of a read page that shows the cursor position ``offset``, or None.

    A file that ends with a newline has an empty last line that a page starting
    above it does not list; when ``size`` is the file size, a cursor at the end
    of such a file maps to ``len(page.lines)``, the row after the last one.
    """
    starts = page.line_starts
    if not starts or not page.lines or offset < starts[0]:
        return None
    row = min(bisect_right(starts, offset), len(page.lines)) - 1
    end = line_bounds(page, row)[1]
    if offset <= starts[0] + end:
        return row
    if (size is not None and offset == size == page.next_offset and row == len(page.lines) - 1
            and starts[0] + len(page.raw) == size and end < len(page.raw)):
        return len(page.lines)
    return None


class LineMap:
    """Columns of one shown line <-> its source byte offsets.

    ``raw`` holds the line's bytes without its newline. A replaced byte run is
    one column, as the view decoded it; an offset inside such a run maps to the
    column after it.
    """

    __slots__ = ("_ascii", "_columns", "_offsets", "_valid", "encoding", "raw", "start", "text")

    def __init__(self, start, raw, encoding):
        self.start, self.raw, self.encoding = start, raw, encoding
        self._ascii = raw.isascii() and encoding not in _UTF16
        self.text, errors = (raw.decode("ascii"), ()) if self._ascii else _decode(raw, encoding)
        columns, offsets, valid = [], [], []
        column = position = 0
        for begin, end in errors:
            if begin > position:
                columns.append(column)
                offsets.append(position)
                valid.append(True)
                column += len(raw[position:begin].decode(encoding, errors="replace"))
            columns.append(column)
            offsets.append(begin)
            valid.append(False)
            column += 1
            position = end
        if position < len(raw) or not columns:
            columns.append(column)
            offsets.append(position)
            valid.append(True)
        self._columns, self._offsets, self._valid = columns, offsets, valid

    @property
    def end(self):
        return self.start + len(self.raw)

    def offset(self, column):
        """Byte offset of the cursor position before ``text[column]``."""
        column = max(0, min(column, len(self.text)))
        if self._ascii:
            return self.start + column
        index = bisect_right(self._columns, column) - 1
        first = self._columns[index]
        if not self._valid[index]:
            if column == first:
                return self.start + self._offsets[index]
            return self.start + (self._offsets[index + 1] if index + 1 < len(self._offsets) else len(self.raw))
        return self.start + self._offsets[index] + len(self.text[first:column].encode(self.encoding,
                                                                                       errors="replace"))

    def column(self, offset):
        """Column of the cursor position at byte ``offset`` (clamped to the line)."""
        relative = max(0, min(offset - self.start, len(self.raw)))
        if self._ascii:
            return relative
        index = bisect_right(self._offsets, relative) - 1
        first = self._offsets[index]
        if not self._valid[index]:
            return self._columns[index] + (relative != first)
        return self._columns[index] + len(self.raw[first:relative].decode(self.encoding, errors="replace"))


def page_line(page, row):
    """LineMap of a shown row of a read page with byte positions."""
    begin, end = line_bounds(page, row)
    return LineMap(page.line_starts[0] + begin, page.raw[begin:end], page.encoding)


class ReadOnlyDocument:
    """The edit model's document protocol over a reader: bounded reads only.

    Every read fails when the file changed after it was opened, and there is no
    write method, so editing code run over it cannot modify anything.
    """

    def __init__(self, reader, cancelled=lambda: False):
        self._reader = reader
        self._cancelled = cancelled
        self.size = reader.size

    def read(self, offset, length):
        if self._cancelled():
            raise InterruptedError("read selection cancelled")
        return checked_read(self._reader, offset, length)


def _text_word_right(text, column):
    """Qt's SkipWords step to the right inside one line (see words)."""
    end = len(text)
    kind = char_class(text[column])
    if kind != SPACE:
        while column < end and char_class(text[column]) == kind:
            column += 1
    while column < end and char_class(text[column]) == SPACE:
        column += 1
    return column


def _text_word_left(text, column):
    while column and char_class(text[column - 1]) == SPACE:
        column -= 1
    if column:
        kind = char_class(text[column - 1])
        while column and char_class(text[column - 1]) == kind:
            column -= 1
    return column


def _encoded_page(reader, offset, count, encoding):
    from .encoded_view import read_page

    return read_page(reader, offset, count, encoding)


def _newline_before(reader, encoding, offset):
    """Byte length of a newline that ends right before ``offset``, or 0."""
    unit = 2 if encoding in _UTF16 else 1
    start = max(0, offset - 2 * unit)
    data = checked_read(reader, start, offset - start)
    return next((len(ending) for ending in _newlines(encoding) if data.endswith(ending)), 0)


def _encoded_word_right(reader, encoding, caret):
    page = _encoded_page(reader, caret, 2, encoding)
    line = page_line(page, 0)
    column = line.column(caret)
    if column < len(line.text):
        return line.offset(_text_word_right(line.text, column))
    if len(page.line_starts) > 1:
        return page.line_starts[1]  # across the newline, like Qt
    return caret if page.truncated else page.next_offset


def _encoded_word_left(reader, encoding, floor, caret):
    page = _encoded_page(reader, caret, 1, encoding)
    line = page_line(page, 0)
    column = line.column(caret)
    if not column:
        newline = _newline_before(reader, encoding, caret)
        if newline:
            return caret - newline  # to the end of the previous line, like Qt
        # The page starts at the caret inside a line longer than its window.
        unit = 2 if encoding in _UTF16 else 1
        start = max(floor, caret - _LONG_LINE_STEP)
        start -= (start - floor) % unit
        page = _encoded_page(reader, start, 1, encoding)
        line = page_line(page, 0)
        column = line.column(caret)
    return line.offset(_text_word_left(line.text, column))


def _encoded_word_bounds(reader, encoding, offset):
    page = _encoded_page(reader, offset, 1, encoding)
    line = page_line(page, 0)
    column = line.column(offset)
    if column >= len(line.text):
        return offset, offset
    start, end = word_span(line.text, column)
    return line.offset(start), line.offset(end)


def step(reader, encoding, floor, anchor, caret, command, extend, cancelled=lambda: False):
    """(anchor, caret) after Ctrl+Left/Right/Up/Down; ``extend`` keeps the anchor (Shift).

    ``floor`` is the first text byte (after a byte order mark).
    """
    if command not in COMMANDS:
        raise ValueError("unknown read selection command")
    anchor, caret = max(floor, anchor), max(floor, caret)
    if encoding == "utf-8":
        session = EditingSession(ReadOnlyDocument(reader, cancelled), floor)
        session.selection = Selection(anchor, caret)
        if command in ("word_left", "word_right"):
            getattr(session, command)(extend, cancelled)
        else:
            session.paragraph(-1 if command == "paragraph_up" else 1, extend, cancelled)
        return session.selection.anchor, session.selection.caret
    if cancelled():
        raise InterruptedError("read selection cancelled")
    if command == "word_left":
        target = caret if caret <= floor else _encoded_word_left(reader, encoding, floor, caret)
    elif command == "word_right":
        target = _encoded_word_right(reader, encoding, caret)
    else:
        from .encoded_view import move_lines

        target = move_lines(reader, caret, -1 if command == "paragraph_up" else 1, encoding, cancelled)
    target = max(floor, target)
    return (anchor if extend else target), target


def select_word(reader, encoding, floor, offset, cancelled=lambda: False):
    """(anchor, caret) around the word, separator or space run at character ``offset``."""
    offset = max(floor, offset)
    if encoding == "utf-8":
        session = EditingSession(ReadOnlyDocument(reader, cancelled), floor)
        session.select_word(offset, cancelled)
        return session.selection.anchor, session.selection.caret
    start, end = _encoded_word_bounds(reader, encoding, offset)
    return max(floor, start), max(floor, end)


def copy_text(reader, encoding, start, end, cancelled=lambda: False):
    """Text of ``[start, end)`` as the read view shows it, at most MAX_CLIPBOARD_BYTES source bytes."""
    if not 0 <= start <= end <= reader.size:
        raise ValueError("invalid read selection")
    if end - start > MAX_CLIPBOARD_BYTES:
        raise ValueError(tr("클립보드 복사는 64 MiB까지 지원합니다."))
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    parts = []
    position = start
    while position < end:
        if cancelled():
            raise InterruptedError("read selection cancelled")
        count = min(MAX_READ, end - position)
        data = checked_read(reader, position, count)
        if len(data) != count:
            raise OSError(tr("클립보드 복사 중 읽기가 중단되었습니다."))
        position += count
        parts.append(decoder.decode(data, final=position == end))
    return "".join(parts)


def reveal_page(page, caret, rows, size, read, move):
    """A read page showing ``caret`` within ``rows`` full rows, or None if ``page`` does.

    ``read(offset, count)`` reads a viewport and ``move(offset, lines)`` moves
    over lines, both bounded. Below the screen the caret's row becomes the last
    full row; above it, or far away, the caret's line starts the page.
    """
    count = rows + 1

    def shows(candidate):
        # At the file end the view shows its last line on the partial row.
        row = page_row(candidate, caret, size)
        return row is not None and (row < rows or row == rows and candidate.at_end)

    if page is not None and shows(page):
        return None
    row = None if page is None else page_row(page, caret, size)
    if row is not None:
        # Below the full rows: the row ``rows - 1`` above the caret's starts the page.
        top = row - rows + 1
        candidate = read(page.line_starts[top] if top < len(page.line_starts) else caret, count)
        if shows(candidate):
            return candidate
    elif page is not None and page.line_starts and caret > page.line_starts[0]:
        line = read(caret, 1).offset
        candidate = read(move(line, -(rows - 1)) if rows > 1 else line, count)
        if shows(candidate):
            return candidate
    return read(caret, count)


# --- Qt geometry -------------------------------------------------------------


def _layout(text, font, device, option):
    from PySide6.QtGui import QTextLayout

    layout = QTextLayout(text, font, device)
    layout.setTextOption(option)
    layout.beginLayout()
    line = layout.createLine()
    if line.isValid():
        line.setLineWidth(1_000_000_000)
    layout.endLayout()
    return layout


def _units(text, column):
    """UTF-16 position (QTextLine's) of Python index ``column``."""
    return column if text.isascii() else len(text[:column].encode("utf-16-le", "surrogatepass")) // 2


def _index(text, position):
    if text.isascii():
        return position
    data = text.encode("utf-16-le", "surrogatepass")[:position * 2]
    return len(data.decode("utf-16-le", "ignore"))


def cursor_xs(text, columns, font, device, option):
    """Line x of the cursor before each ``text[column]`` from one layout."""
    if not text:
        return [0.0 for _ in columns]
    layout = _layout(text, font, device, option)
    line = layout.lineAt(0)  # owned by layout, which must stay referenced
    if not line.isValid():
        return [0.0 for _ in columns]
    return [line.cursorToX(_units(text, max(0, min(column, len(text)))))[0] for column in columns]


def cursor_at_x(text, x, font, device, option):
    """Column of the cursor position nearest to line x."""
    if not text or x <= 0:
        return 0
    from PySide6.QtGui import QTextLine

    layout = _layout(text, font, device, option)
    line = layout.lineAt(0)  # owned by layout, which must stay referenced
    if not line.isValid():
        return 0
    position = line.xToCursor(x, QTextLine.CursorPosition.CursorBetweenCharacters)
    return max(0, min(len(text), _index(text, position)))
