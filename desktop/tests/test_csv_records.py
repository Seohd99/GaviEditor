import csv
import io
import random

import pytest
from gavi_desktop import csv_records as model
from gavi_desktop.csv_filter import CsvFilterIndex, CsvFilterQuery
from gavi_desktop.csv_sort import CsvSortIndex, CsvSortQuery
from gavi_desktop.editing import EditingSession


class Reader:
    def __init__(self, data):
        self.data = data
        self.revision = 0
        self.requests = []

    @property
    def size(self):
        return len(self.data)

    def read(self, offset, length):
        self.requests.append(length)
        return self.data[offset:offset + length]

    def check_unchanged(self):
        return True


def test_native_filter_index_is_interruptible_and_rejects_stale_document(tmp_path):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "CsvColumnScanner"):
        pytest.skip("native CSV filter extension not built")
    path = tmp_path / "rows.tsv"
    header, row = b"id\tstatus\r\n", 'a\t"한글\t값"\r\n'.encode()
    path.write_bytes(header + row * (core.CsvColumnScanner.CHUNK_BYTES // len(row) + 8))
    document = core.EditableDocument(path)
    index = CsvFilterIndex(document, b"\t", CsvFilterQuery(1, "글\t값", True))
    try:
        index.advance(lambda: False)
        assert not index.complete and index.count >= 3
        assert index.offsets(1, 2) == (len(header) + len(row), len(header) + 2 * len(row))
        scanned, count = index.scanned, index.count
        with pytest.raises(InterruptedError):
            index.advance(lambda: True)
        assert (index.scanned, index.count) == (scanned, count)
        document.replace(0, 1, b"x")
        with pytest.raises(OSError, match="changed"):
            index.advance(lambda: False)
        assert (index.scanned, index.count) == (scanned, count)
    finally:
        index.close()


@pytest.mark.parametrize(("integers", "descending", "expected"), [
    (True, False, (b"negative", b"first", b"second", b"ten", b"invalid", b"missing")),
    (True, True, (b"ten", b"first", b"second", b"negative", b"invalid", b"missing")),
    (False, False, (b"negative", b"ten", b"first", b"second", b"invalid", b"missing")),
    (False, True, (b"invalid", b"first", b"second", b"ten", b"negative", b"missing")),
])
def test_native_sort_orders_quoted_cells_and_preserves_ties(tmp_path, integers, descending, expected):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "CsvColumnSorter"):
        pytest.skip("native CSV sort extension not built")
    path = tmp_path / "rows.csv"
    rows = (b'ten,"10",keep\r\n', b'first,2,"keep,\r\nquoted"\n', b'second,"2",keep\r',
            b'negative,-3,keep\n', b'invalid,"bad,\nvalue",keep\n', b'missing')
    raw = b"\xef\xbb\xbfid,value,status\r\n" + b"".join(rows)
    path.write_bytes(raw)
    index = CsvSortIndex(core.EditableDocument(path), b",", CsvSortQuery(1, descending, integers))
    scratch = index._path.parent
    try:
        with pytest.raises(InterruptedError):
            index.advance(lambda: True)
        index.advance(lambda: False)
        assert index.complete and index.count == len(expected)
        assert index.offsets(0, len(expected)) == tuple(raw.index(row) for row in expected)
        assert list(scratch.iterdir()) == [index._path]
    finally:
        index.close()
    assert not scratch.exists()


def test_native_sort_publishes_ordered_prefix_while_merging(tmp_path):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "CsvColumnSorter"):
        pytest.skip("native CSV sort extension not built")
    path = tmp_path / "runs.csv"
    header, width = b"value\n", 5
    pairs = 330_000
    path.write_bytes(header + b"0002\n0001\n" * pairs)
    index = CsvSortIndex(core.EditableDocument(path), b",", CsvSortQuery(0, False, True))
    try:
        while index.scanned < index.size:
            index.advance(lambda: False)
        assert not index.complete and index.count == 0
        assert len(list(index._path.parent.glob("run-*.bin"))) > 1
        index.advance(lambda: False)
        assert index.offsets(0, 2) == (len(header) + width, len(header) + 3 * width)
        assert 2 <= index.count < pairs * 2
        while not index.complete:
            index.advance(lambda: False)
        assert index.count == pairs * 2
        assert index.offsets(pairs - 1, 2) == (len(header) + (pairs * 2 - 1) * width, len(header))
        assert list(index._path.parent.iterdir()) == [index._path]
    finally:
        index.close()


@pytest.mark.parametrize("chunk", [1, 2, 3, 7, 64])
def test_quoted_newlines_delimiters_and_escapes_across_chunks(monkeypatch, chunk):
    monkeypatch.setattr(model, "CHUNK", chunk)
    raw = b'\xef\xbb\xbfname,value\r\n"a,b","one\r\ntwo ""quoted"""\rc,d\n'
    reader = Reader(raw)
    rows = list(model.iter_records(reader))
    assert [[f.value for f in row.fields] for row in rows] == [
        ["name", "value"], ["a,b", 'one\r\ntwo "quoted"'], ["c", "d"]
    ]
    for row in rows:
        for field in row.fields:
            assert row.start <= field.start <= field.end <= row.next_offset
    assert raw[rows[1].fields[0].start:rows[1].fields[0].end] == b'"a,b"'
    assert rows[-1].next_offset == len(raw)
    assert max(reader.requests) <= max(chunk, 3)


def test_tsv_and_invalid_utf8_preserve_ranges():
    raw = b"a\tb\r\n\xff\t\"c\td\""
    rows = list(model.iter_records(Reader(raw), b"\t"))
    assert [[f.value for f in row.fields] for row in rows] == [["a", "b"], ["�", "c\td"]]
    assert not rows[1].fields[0].valid_utf8
    field = rows[1].fields[1]
    assert raw[field.start:field.end] == b'"c\td"'


def test_utf8_bom_before_quoted_header_preserves_offsets_and_delimiter():
    raw = b'\xef\xbb\xbf"name, label",value\n"a,b",second\n'
    reader = Reader(raw)
    assert model.detect_separator(reader) == b","
    rows = list(model.iter_records(reader))
    assert [field.value for field in rows[0].fields] == ["name, label", "value"]
    assert raw[rows[0].fields[0].start:rows[0].fields[0].end] == b'"name, label"'
    assert rows[0].fields[0].start == 3


@pytest.mark.parametrize("bad", [b'"unterminated', b'"closed"x', b'un"quoted'])
def test_invalid_syntax_is_rejected(bad):
    with pytest.raises(model.CsvFormatError):
        list(model.iter_records(Reader(bad)))


def test_record_preview_and_field_count_limits(monkeypatch):
    monkeypatch.setattr(model, "MAX_RECORD", 8)
    rows = list(model.iter_records(Reader(b'"xxxx,xxxx\ny",z\nnext,ok\n')))
    assert len(rows) == 2
    assert rows[0].fields[0].value == "xxxx,xxx"
    assert rows[0].fields[0].truncated
    assert not rows[0].fields[0].valid_utf8
    assert rows[0].fields[1].truncated
    assert rows[1].fields[0].value == "next"
    monkeypatch.setattr(model, "MAX_FIELDS", 2)
    with pytest.raises(model.CsvFormatError, match="fields"):
        list(model.iter_records(Reader(b",,")))


def test_sparse_index_can_resume_and_remains_bounded():
    raw = b"".join(f"row{i},value\r\n".encode() for i in range(100))
    reader = Reader(raw)
    index = model.SparseRecordIndex(stride=1, max_points=5)
    for record in model.iter_records(reader):
        index.add(record)
    assert index.records == 100
    assert len(index.points) <= 5
    number, offset = index.checkpoint(73)
    rows = model.iter_records(reader, offset=offset, number=number)
    row = next(row for row in rows if row.number == 73)
    assert row.fields[0].value == "row73"
    index.truncate(73)
    assert index.records <= 73
    assert index.checkpoint(index.records) == index.points[-1]


def test_serialized_fields_roundtrip_against_python_csv():
    randomizer = random.Random(412)
    alphabet = "abc가,\r\n\""
    for _ in range(100):
        values = ["".join(randomizer.choice(alphabet) for _ in range(randomizer.randrange(15))) for _ in range(5)]
        raw = b",".join(model.serialize_field(value) for value in values) + b"\r\n"
        rows = list(model.iter_records(Reader(raw)))
        assert [field.value for field in rows[0].fields] == values
        assert next(csv.reader(io.StringIO(raw.decode(), newline=""))) == values


def test_cancel_and_revision_change_are_detected():
    reader = Reader(b"a\nb\n")
    with pytest.raises(model.CsvCancelled):
        list(model.iter_records(reader, cancelled=lambda: True))
    records = model.iter_records(reader)
    assert next(records).fields[0].value == "a"
    reader.revision += 1
    with pytest.raises(OSError, match="revision"):
        next(records)


def test_lazy_page_edit_and_undo_use_the_same_document(tmp_path):
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    path = tmp_path / "table.csv"
    original = b'\xef\xbb\xbfhead,value\r\n"a,b","old\r\nvalue"\nlast,field\n'
    path.write_bytes(original)
    document = core.EditableDocument(path)
    session = EditingSession(document)
    store = model.CsvPageStore(session)
    page = store.page(0, 1)
    assert page.header == ("head", "value")
    assert [field.value for field in page.rows[0].fields] == ["a,b", "old\r\nvalue"]
    store.replace_cell(0, 1, 'new,"quoted"\nline')
    changed = document.read(0, document.size)
    assert changed == b'\xef\xbb\xbfhead,value\r\n"a,b","new,""quoted""\nline"\nlast,field\n'
    assert session.undo()
    assert document.read(0, document.size) == original
    assert store.page(1, 1).rows[0].fields[0].value == "last"
    assert path.read_bytes() == original


def test_page_store_bounds_total_page_bytes(monkeypatch):
    class Session:
        document = Reader(b"header\n" + b"1234\n" * 6)

    monkeypatch.setattr(model, "MAX_PAGE_BYTES", 10)
    store = model.CsvPageStore(Session())
    first = store.page(0, 6)
    assert len(first.rows) == 2
    second = store.page(2, 6)
    assert [row.number for row in second.rows] == [3, 4]


def test_delimiter_detection_handles_quoted_content_and_ambiguity():
    csv_reader = Reader(b'head,value\r\n"with\ttab","two\nlines"\r\n')
    assert model.detect_separator(csv_reader) == b","
    tsv_reader = Reader(b'head\tvalue\n"with,comma"\tdata\n')
    assert model.detect_separator(tsv_reader) == b"\t"
    with pytest.raises(model.CsvFormatError):
        model.detect_separator(Reader(b"just one column\n"))
    assert max(csv_reader.requests) <= model.CHUNK


def test_delimiter_detection_does_not_scan_past_prefix():
    reader = Reader(b"a,b\n" * 20000)
    assert model.detect_separator(reader, limit=1024) == b","
    assert max(reader.requests) <= 1024


def test_large_multiline_record_is_read_in_bounded_chunks():
    value = b"x" * (model.MAX_RECORD - 30) + b"\r\nend"
    raw = b'h\n"' + value + b'"\n'
    reader = Reader(raw)
    records = list(model.iter_records(reader))
    assert len(records) == 2
    assert records[1].fields[0].value == value.decode()
    assert records[1].next_offset == len(raw)
    assert max(reader.requests) <= model.CHUNK


def test_single_invalid_preview_larger_than_cache_budget_stays_available():
    from gavi_desktop.csv_table import CsvTableModel
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    raw = b"h\n" + b"\xff" * (model.MAX_RECORD + 5) + b"\n"
    records = list(model.iter_records(Reader(raw)))
    table = CsvTableModel(1)
    page = model.CsvPage(0, ("h",), (records[1],), True, 0)
    table.receive_page((1, 0, 0, True), page)
    assert table.data(table.index(0, 0)).endswith("[앞부분만 표시]")
    assert len(table.cache) == 1
    app.processEvents()


@pytest.mark.parametrize("size", [4, 5, 7, 64])
@pytest.mark.parametrize("value", ['a"한😀\r\n"b', '""""abc가끝', "", "plain 한글"])
def test_cell_pages_decode_exact_contents_across_boundaries(size, value):
    serialized = model.serialize_field(value)
    reader = Reader(serialized)
    cursor = None
    pieces = []
    while True:
        text, cursor, done = model.read_cell_page(reader, 0, reader.size, cursor, 0, page_size=size)
        pieces.append(text)
        if done:
            break
    assert "".join(pieces) == value
    assert max(reader.requests, default=0) <= size


def test_cell_pages_reject_changed_document():
    reader = Reader(b"original")
    reader.revision = 1
    with pytest.raises(OSError, match="변경"):
        model.read_cell_page(reader, 0, reader.size, None, 0)


def test_cell_pages_replace_invalid_utf8_consistently():
    data = b'"a\xf0\x9f\xff""\x80z"'
    reader = Reader(data)
    cursor = None
    parts = []
    while True:
        text, cursor, done = model.read_cell_page(reader, 0, reader.size, cursor, 0, page_size=4)
        parts.append(text)
        if done:
            break
    assert "".join(parts) == b'a\xf0\x9f\xff"\x80z'.decode(errors="replace")
