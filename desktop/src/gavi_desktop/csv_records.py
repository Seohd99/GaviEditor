"""Bounded CSV/TSV logical records with source byte ranges.

Read in a worker: parsing and source I/O can take time. UTF-8 is the only
supported table encoding until the document engine supports other encodings.
"""

import codecs
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass

from .csv_filter import CsvFilterIndex
from .csv_sort import CsvSortIndex
from .i18n import tr

CHUNK = 64 * 1024
MAX_RECORD = 1024 * 1024
MAX_FIELDS = 4096
MAX_PAGE_ROWS = 64
MAX_PAGE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class Field:
    value: str
    start: int
    end: int
    valid_utf8: bool
    truncated: bool = False


@dataclass(frozen=True)
class Record:
    number: int
    start: int
    next_offset: int
    fields: tuple[Field, ...]


class CsvFormatError(ValueError):
    pass


class CsvCancelled(Exception):
    pass


class _Parser:
    def __init__(self, separator, offset, number):
        if not isinstance(separator, bytes) or len(separator) != 1 or separator[0] in (0, 10, 13, 34) or separator[0] > 127:
            raise ValueError("separator must be one non-quote ASCII byte")
        self.separator = separator[0]
        self.record_start = self.field_start = offset
        self.number = number
        self.state = "start"
        self.data = bytearray()
        self.preview_remaining = MAX_RECORD
        self.truncated = False
        self.fields = []
        self.pending_cr = False
        self.seen = False

    def _field(self, end):
        if len(self.fields) >= MAX_FIELDS:
            raise CsvFormatError("record has too many fields")
        try:
            text = self.data.decode("utf-8", errors="strict")
            valid = not self.truncated
        except UnicodeDecodeError:
            text = self.data.decode("utf-8", errors="replace")
            valid = False
        self.fields.append(Field(text, self.field_start, end, valid, self.truncated))
        self.data.clear()
        self.truncated = False

    def _append(self, byte):
        if self.preview_remaining:
            self.data.append(byte)
            self.preview_remaining -= 1
        else:
            self.truncated = True

    def _record(self, next_offset):
        row = Record(self.number, self.record_start, next_offset, tuple(self.fields))
        self.number += 1
        self.record_start = self.field_start = next_offset
        self.fields = []
        self.preview_remaining = MAX_RECORD
        self.state = "start"
        self.seen = False
        return row

    def feed(self, block, base):
        for i, byte in enumerate(block):
            pos = base + i
            if self.pending_cr:
                self.pending_cr = False
                if byte == 10:
                    yield self._record(pos + 1)
                    continue
                yield self._record(pos)
            self.seen = True
            if self.state == "quoted":
                if byte == 34:
                    self.state = "quote"
                else:
                    self._append(byte)
                continue
            if self.state == "quote":
                if byte == 34:
                    self._append(34)
                    self.state = "quoted"
                    continue
                if byte != self.separator and byte not in (10, 13):
                    raise CsvFormatError("unexpected byte after closing quote")
            elif self.state == "start" and byte == 34:
                self.state = "quoted"
                continue
            elif byte == 34:
                raise CsvFormatError("quote in an unquoted field")
            if byte == self.separator:
                self._field(pos)
                self.field_start = pos + 1
                self.state = "start"
            elif byte in (10, 13):
                self._field(pos)
                if byte == 13:
                    self.pending_cr = True
                else:
                    yield self._record(pos + 1)
            else:
                self._append(byte)
                self.state = "plain"

    def finish(self, offset):
        if self.pending_cr:
            self.pending_cr = False
            yield self._record(offset)
        elif self.state == "quoted":
            raise CsvFormatError("unterminated quoted field")
        elif self.seen or self.fields:
            self._field(offset)
            yield self._record(offset)


def iter_records(reader, separator=b",", *, offset=0, number=0, cancelled=lambda: False):
    """Yield logical records with bounded preview memory and bounded reads."""
    size = reader.size
    revision = getattr(reader, "revision", None)
    if not 0 <= offset <= size or number < 0:
        raise ValueError("invalid starting position")

    def check():
        if cancelled():
            raise CsvCancelled()
        if reader.size != size or not reader.check_unchanged():
            raise OSError("document changed during CSV read")
        if revision is not None and reader.revision != revision:
            raise OSError("document revision changed during CSV read")

    check()
    if offset == 0 and size >= 3 and reader.read(0, 3) == b"\xef\xbb\xbf":
        offset = 3
        check()
    parser = _Parser(separator, offset, number)
    while offset < size:
        check()
        length = min(CHUNK, size - offset)
        block = reader.read(offset, length)
        if len(block) != length:
            raise OSError("document read truncated")
        check()
        for record in parser.feed(block, offset):
            if revision is not None and reader.revision != revision:
                raise OSError("document revision changed during CSV read")
            yield record
        offset += length
    check()
    yield from parser.finish(offset)


def read_cell_page(reader, start, end, cursor, revision, page_size=CHUNK):
    """Read one bounded UTF-8 cell page, decoding CSV quote escapes."""
    if not 4 <= page_size <= CHUNK or not 0 <= start <= end <= reader.size:
        raise ValueError("invalid cell page range")

    def check():
        if not reader.check_unchanged() or reader.revision != revision:
            raise OSError(tr("문서가 변경되어 셀을 다시 열어야 합니다."))

    def read(offset, length):
        data = reader.read(offset, length)
        if len(data) != length:
            raise OSError(tr("셀 읽기가 중단되었습니다."))
        return data

    check()
    quoted = start < end and read(start, 1) == b'"'
    if quoted and (end - start < 2 or read(end - 1, 1) != b'"'):
        raise CsvFormatError(tr("셀의 따옴표가 올바르지 않습니다."))
    first, last = (start + 1, end - 1) if quoted else (start, end)
    offset = first if cursor is None else cursor
    if not first <= offset <= last:
        raise ValueError("invalid cell page cursor")
    raw = read(offset, min(page_size, last - offset))
    if quoted and offset + len(raw) < last:
        trailing = len(raw) - len(raw.rstrip(b'"'))
        if trailing % 2:
            raw = raw[:-1]
    consumed = len(raw)
    if quoted:
        raw = raw.replace(b'""', b'"')
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    text = decoder.decode(raw, final=offset + consumed == last)
    consumed -= len(decoder.getstate()[0])
    next_cursor = offset + consumed
    if next_cursor == offset and offset < last:
        raise OSError(tr("셀 페이지가 진행되지 않았습니다."))
    check()
    return text, next_cursor, next_cursor == last


def serialize_field(value, separator=b","):
    if not isinstance(value, str):
        raise TypeError("field must be text")
    if not isinstance(separator, bytes) or len(separator) != 1 or separator[0] in (0, 10, 13, 34) or separator[0] > 127:
        raise ValueError("invalid separator")
    raw = value.encode("utf-8", errors="strict")
    if len(raw) > MAX_RECORD:
        raise CsvFormatError("field exceeds size limit")
    if separator in raw or b'"' in raw or b"\r" in raw or b"\n" in raw:
        raw = b'"' + raw.replace(b'"', b'""') + b'"'
    if len(raw) > MAX_RECORD:
        raise CsvFormatError("serialized field exceeds size limit")
    return raw


def detect_separator(reader, limit=64 * 1024):
    """Choose comma or tab from a bounded prefix, rejecting ambiguous samples."""
    if not 1 <= limit <= 64 * 1024:
        raise ValueError("invalid sample limit")

    class Prefix:
        size = min(reader.size, limit)

        @property
        def revision(self):
            return getattr(reader, "revision", None)

        def read(self, offset, length):
            return reader.read(offset, min(length, self.size - offset))

        def check_unchanged(self):
            return reader.check_unchanged()

    prefix = Prefix()
    truncated = prefix.size < reader.size
    scores = []
    for separator in (b",", b"\t"):
        widths = []
        try:
            for record in iter_records(prefix, separator):
                if truncated and record.next_offset == prefix.size:
                    break
                widths.append(len(record.fields))
                if len(widths) == 8:
                    break
        except CsvFormatError:
            pass
        if widths:
            width, count = Counter(widths).most_common(1)[0]
            if width > 1 and count * 4 >= len(widths) * 3:
                scores.append(((count / len(widths), width), separator))
    scores.sort(reverse=True)
    if not scores or (len(scores) > 1 and scores[0][0] == scores[1][0]):
        raise CsvFormatError(tr("구분자를 결정할 수 없습니다. CSV 또는 TSV를 선택하세요."))
    return scores[0][1]


class SparseRecordIndex:
    """Sparse monotonically built checkpoints; no row values are retained."""

    def __init__(self, stride=1024, max_points=65536):
        if stride < 1 or max_points < 2:
            raise ValueError("invalid index settings")
        self.stride = stride
        self.max_points = max_points
        self.points = [(0, 0)]
        self.records = 0
        self.scanned_bytes = 0
        self.complete = False

    def add(self, record):
        if record.number != self.records or record.next_offset < self.scanned_bytes:
            raise ValueError("records must be added in order")
        self.records += 1
        self.scanned_bytes = record.next_offset
        if self.records % self.stride == 0:
            self.points.append((self.records, self.scanned_bytes))
        if len(self.points) > self.max_points:
            self.points = self.points[::2]
            self.stride *= 2

    def checkpoint(self, number):
        if not 0 <= number <= self.records:
            raise ValueError("record has not been indexed")
        return self.points[bisect_right(self.points, (number, 2**64)) - 1]

    def truncate(self, number):
        if number < 0:
            raise ValueError("invalid record number")
        keep = bisect_right(self.points, (number, 2**64))
        self.points = self.points[:max(1, keep)]
        self.records, self.scanned_bytes = self.points[-1]
        self.complete = False


@dataclass(frozen=True)
class CsvPage:
    start: int
    header: tuple[str, ...]
    rows: tuple[Record, ...]
    complete: bool
    revision: int


@dataclass(frozen=True)
class CsvFilterProgress:
    header: tuple[str, ...]
    revision: int
    count: int
    scanned: int
    size: int
    complete: bool


def _header(record):
    return tuple(field.value + (tr("… [앞부분만 표시]") if field.truncated else "")
                 for field in record.fields)


class CsvPageStore:
    """Worker-owned lazy pages over an EditingSession; first record is header."""

    def __init__(self, session, separator=b",", query=None, sort=None):
        _Parser(separator, 0, 0)  # validate before starting work
        self.session = session
        self.separator = separator
        self._revision = session.document.revision
        self.index = SparseRecordIndex()
        self.header = ()
        self.query = query
        self.sort = sort
        self.row_index = None

    @property
    def indexed(self):
        return self.query is not None or self.sort is not None

    def close(self):
        if self.row_index is not None:
            index, self.row_index = self.row_index, None
            index.close()

    def _refresh(self):
        revision = self.session.document.revision
        if revision != self._revision:
            self.close()
            self.index = SparseRecordIndex()
            self.header = ()
            self._revision = revision

    def page(self, start, count=MAX_PAGE_ROWS, cancelled=lambda: False):
        if start < 0 or not 1 <= count <= MAX_PAGE_ROWS:
            raise ValueError("invalid page range")
        self._refresh()
        if self.indexed:
            return self._indexed_page(start, count, cancelled)
        record_number = start + 1
        checkpoint = self.index.checkpoint(min(record_number, self.index.records))
        rows = []
        used = 0
        complete = False
        iterator = iter_records(self.session.document, self.separator,
                                number=checkpoint[0], offset=checkpoint[1], cancelled=cancelled)
        for record in iterator:
            if record.number == 0:
                self.header = _header(record)
            weight = record.next_offset - record.start
            if record.number >= record_number and rows and used + weight > MAX_PAGE_BYTES:
                break
            if record.number == self.index.records:
                self.index.add(record)
            if record.number >= record_number:
                rows.append(record)
                used += weight
                if len(rows) == count:
                    break
        else:
            self.index.complete = True
            complete = True
        return CsvPage(start, self.header, tuple(rows), complete, self._revision)

    def advance_filter(self, cancelled):
        self._refresh()
        if self.row_index is None:
            document = self.session.document
            header = next(iter_records(document, self.separator, cancelled=cancelled), None)
            self.header = _header(header) if header is not None else ()
            self.row_index = (CsvFilterIndex(document, self.separator, self.query) if self.sort is None else
                              CsvSortIndex(document, self.separator, self.sort, self.query))
        index = self.row_index
        index.advance(cancelled)
        return CsvFilterProgress(self.header, index.revision, index.count, index.scanned, index.size, index.complete)

    def _indexed_page(self, start, count, cancelled):
        index = self.row_index
        if index is None:
            return CsvPage(start, self.header, (), False, self._revision)
        rows = []
        used = 0
        for number, offset in enumerate(index.offsets(start, count), start + 1):
            record = next(iter_records(self.session.document, self.separator, offset=offset,
                                       number=number, cancelled=cancelled))
            used += record.next_offset - record.start
            if rows and used > MAX_PAGE_BYTES:
                break
            rows.append(record)
        return CsvPage(start, self.header, tuple(rows), index.complete, self._revision)

    def replace_cell(self, row, column, value, cancelled=lambda: False):
        if row < 0 or column < 0:
            raise ValueError("invalid cell")
        page = self.page(row, 1, cancelled)
        if not page.rows or column >= len(page.rows[0].fields):
            raise ValueError("cell does not exist")
        record = page.rows[0]
        field = record.fields[column]
        if not field.valid_utf8:
            raise UnicodeError("cell contains invalid UTF-8")
        serialized = serialize_field(value, self.separator)
        if record.next_offset - record.start - (field.end - field.start) + len(serialized) > MAX_RECORD:
            raise CsvFormatError("edited record exceeds size limit")
        if cancelled():
            raise CsvCancelled()
        self.session.select(field.start, field.end)
        self.session.replace(serialized.decode("utf-8"))
        if not self.indexed:
            self.index.truncate(record.number)
            self._revision = self.session.document.revision
        else:
            self._refresh()
