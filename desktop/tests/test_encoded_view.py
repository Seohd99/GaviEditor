import codecs
import re
import weakref

import pytest
from gavi_desktop import encoded_view
from gavi_desktop.model import MAX_READ, ScrollCancelled


class Reader:
    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.requests = []

    def read(self, offset, length):
        self.requests.append(length)
        return self.data[offset:offset + length]

    def check_unchanged(self):
        return True


class SpanReader(Reader):
    """Record (offset, length) of each read and allow simulating an external change."""

    def __init__(self, data):
        super().__init__(data)
        self.spans = []
        self.unchanged = True

    def read(self, offset, length):
        self.spans.append((offset, length))
        return super().read(offset, length)

    def check_unchanged(self):
        return self.unchanged


def kinds_of(text):
    return frozenset({"\r\n": "CRLF", "\r": "CR", "\n": "LF"}[match.group()]
                     for match in re.finditer("\r\n|\r|\n", text))


def ignore(*_args):
    return None


# UTF-16 code units U+0D00, U+0A00, U+4100 and U+0A41 put CR/LF/CRLF byte
# patterns at odd offsets in both byte orders; only the final LF is real.
MISALIGNED = "".join(map(chr, (0x61, 0x0D00, 0x0A00, 0x0A00, 0x62, 0x4100, 0x0D00, 0x0A41, 0x63, 0x0A)))
NEWLINE_TEXTS = ("", "abc", "a\nb\n", "a\r\nb", "a\rb", "a\nb\r", "a\r\nb\rc\nd\r", "가\r\n나\r\n",
                 "\r", "\r\n", MISALIGNED)


@pytest.mark.parametrize("encoding,bom", [
    ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE),
    ("cp949", b""), ("euc-kr", b""),
])
def test_read_mixed_endings_and_navigate_in_source_bytes(encoding, bom):
    raw = bom + "가\r\n나\r다\n끝".encode(encoding)
    reader = Reader(raw)
    page = encoded_view.read_page(reader, 0, 10, encoding)
    assert page.lines == ("가", "나", "다", "끝")
    first = len(bom + "가\r\n".encode(encoding))
    second = len(bom + "가\r\n나\r".encode(encoding))
    assert encoded_view.move_lines(reader, 0, 1, encoding) == first
    assert encoded_view.move_lines(reader, first, 1, encoding) == second
    assert encoded_view.move_lines(reader, second, -1, encoding) == first
    assert max(reader.requests) <= MAX_READ


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_utf16_alignment_and_crlf_at_window_boundary(encoding):
    reader = Reader("a\r\nb".encode(encoding))
    first = encoded_view.read_page(reader, 0, 2, encoding, limit=4)
    assert first.lines == ("a",)
    assert first.next_offset == 6
    second = encoded_view.read_page(reader, first.next_offset, 2, encoding, limit=4)
    assert second.lines[0] == "b"
    assert encoded_view.read_page(Reader("가\n나".encode(encoding)), 1, 3, encoding).lines == ("가", "나")


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_utf16_surrogate_and_misaligned_false_newline(encoding):
    reader = Reader("x😀\u0a00y\nend".encode(encoding))
    page = encoded_view.read_page(reader, 3, 5, encoding)
    assert page.lines == ("x😀\u0a00y", "end")
    assert encoded_view.move_lines(reader, 0, 1, encoding) == len("x😀\u0a00y\n".encode(encoding))


def test_long_lines_are_bounded_and_cancellable():
    reader = Reader(("가" * (MAX_READ // 2 + 100)).encode("utf-16-le"))
    page = encoded_view.read_page(reader, MAX_READ, 4, "utf-16-le")
    assert page.truncated or page.next_offset == reader.size
    assert max(reader.requests) <= MAX_READ
    with pytest.raises(ScrollCancelled):
        encoded_view.move_lines(reader, 0, 1, "utf-16-le", lambda: True)


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "cp949"])
def test_index_handles_crlf_between_chunks(monkeypatch, encoding):
    monkeypatch.setattr(encoded_view, "CHUNK", 4 if encoding.startswith("utf-16") else 2)
    raw = "a\r\nb\rc\nd\r".encode(encoding)
    reader = Reader(raw)
    points, lines = encoded_view.build_index(reader, encoding, lambda: False, lambda *_: None, stride=1)
    expected = [len(value.encode(encoding)) for value in ("", "a\r\n", "a\r\nb\r", "a\r\nb\rc\n", "a\r\nb\rc\nd\r")]
    assert points == list(enumerate(expected))
    assert lines == 5


@pytest.mark.parametrize("encoding", ["cp949", "euc-kr"])
def test_multibyte_character_crossing_page_boundary_is_not_replaced(encoding):
    reader = Reader("abc가x".encode(encoding))
    first = encoded_view.read_page(reader, 0, 2, encoding, limit=4)
    assert first.lines == ("abc",)
    assert first.next_offset == 3
    second = encoded_view.read_page(reader, first.next_offset, 2, encoding, limit=4)
    assert second.lines[0].startswith("가")


@pytest.mark.parametrize("encoding", ["cp949", "euc-kr"])
def test_seek_inside_multibyte_character_in_long_line_uses_prior_safe_boundary(encoding):
    raw = "가".encode(encoding) * 260_000 + b" " + "가".encode(encoding) * 400_000
    reader = Reader(raw)
    requested = 1_000_000
    page = encoded_view.read_page(reader, requested, 1, encoding)
    assert page.offset == requested - 1
    assert page.lines[0].startswith("가가")
    assert not page.boundary_uncertain
    assert max(reader.requests) <= MAX_READ


def test_cp949_ascii_trail_byte_is_not_treated_as_safe_boundary():
    character = b"\x81A".decode("cp949")
    raw = "가".encode("cp949") * 260_000 + b" " + b"\x81A" * 400_000
    reader = Reader(raw)
    page = encoded_view.read_page(reader, 1_000_000, 1, "cp949")
    assert page.offset == 999_999
    assert page.lines[0].startswith(character * 2)
    assert max(reader.requests) <= MAX_READ


def test_euc_kr_composed_hangul_is_not_split_at_seek():
    character = "갂"
    encoded = character.encode("euc-kr")
    assert len(encoded) == 8
    raw = "가".encode("euc-kr") * 260_000 + b" " + encoded * 100_000
    reader = Reader(raw)
    page = encoded_view.read_page(reader, 1_000_005, 1, "euc-kr")
    assert page.offset == 1_000_001
    assert page.lines[0].startswith(character * 2)
    assert max(reader.requests) <= MAX_READ


@pytest.mark.parametrize("encoding", ["cp949", "euc-kr"])
def test_ambiguous_long_line_boundary_is_marked(encoding):
    reader = Reader("가".encode(encoding) * 700_000)
    page = encoded_view.read_page(reader, 1_000_001, 1, encoding)
    assert page.boundary_uncertain
    assert max(reader.requests) <= MAX_READ


@pytest.mark.parametrize("encoding", ["cp949", "euc-kr"])
def test_boundary_index_recovers_ambiguous_long_line_without_unbounded_reads(encoding):
    from gavi_desktop.encoded_boundaries import BoundaryIndex

    raw = b"x" + "가".encode(encoding) * 700_000
    reader = Reader(raw)
    index = BoundaryIndex(reader, encoding, chunk_size=65_535)
    reader.boundary_index = index
    requested = 1_000_000
    assert encoded_view.read_page(reader, requested, 1, encoding).boundary_uncertain
    index.build()
    page = encoded_view.read_page(reader, requested, 1, encoding)
    assert page.offset == requested - 1
    assert page.lines[0].startswith("가가")
    assert not page.boundary_uncertain
    assert max(reader.requests) <= MAX_READ


def test_boundary_index_is_bounded_and_cancellable():
    from gavi_desktop.encoded_boundaries import BoundaryIndex

    reader = Reader("가".encode("cp949") * 5000)
    index = BoundaryIndex(reader, "cp949", chunk_size=101, max_checkpoints=4)
    index.build()
    assert len(index._points) <= 4
    assert index.nearest(reader.size) <= reader.size
    with pytest.raises(InterruptedError):
        BoundaryIndex(reader, "cp949").build(lambda: True)


def test_boundary_index_does_not_keep_closed_reader_alive():
    from gavi_desktop.encoded_boundaries import BoundaryIndex

    reader = Reader(b"text")
    reader.boundary_index = BoundaryIndex(reader, "cp949")
    index = reader.boundary_index
    reference = weakref.ref(reader)
    del reader
    assert reference() is None
    assert index.nearest(0) == 0
    with pytest.raises(OSError, match="no longer available"):
        index.build()


def test_boundary_index_handles_cp949_ascii_trails_and_invalid_leads():
    from gavi_desktop.encoded_boundaries import BoundaryIndex

    pair = b"\x81A"
    reader = Reader(b"\x81 " + pair * 700_000)
    reader.boundary_index = BoundaryIndex(reader, "cp949", chunk_size=65_535)
    reader.boundary_index.build()
    page = encoded_view.read_page(reader, 1_000_001, 1, "cp949")
    assert page.offset == 1_000_000
    assert page.lines[0].startswith(pair.decode("cp949") * 2)
    assert not page.boundary_uncertain


def test_invalid_lead_before_safe_ascii_does_not_shift_boundary():
    reader = Reader(b"x" * 999_998 + b"\x81 X")
    page = encoded_view.read_page(reader, 999_999, 1, "cp949")
    assert page.offset == 999_999
    assert page.lines[0].startswith(" X")
    assert not page.boundary_uncertain


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("prefix", [0, 1])
def test_utf16_long_line_pages_follow_next_offset_without_loss(encoding, prefix):
    text = "x" * prefix + "😀가" * 400_000 + "\r\nend"
    reader = Reader(text.encode(encoding))
    parts, offset, pages = [], 0, 0
    while offset < reader.size:
        page = encoded_view.read_page(reader, offset, 1, encoding)
        assert (page.offset, page.next_offset > offset) == (offset, True)
        parts.append(page.lines[0] + ("" if page.truncated else "\n"))
        offset, pages = page.next_offset, pages + 1
    assert "".join(parts) == text.replace("\r\n", "\n") + "\n"
    assert pages > 3
    assert max(reader.requests) <= MAX_READ


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "cp949", "euc-kr"])
@pytest.mark.parametrize("units", [1, 2, None])
def test_index_reports_newline_kinds_from_the_same_pass(monkeypatch, encoding, units):
    unit = 2 if encoding.startswith("utf-16") else 1
    chunk = unit * units if units else encoded_view.CHUNK
    monkeypatch.setattr(encoded_view, "CHUNK", chunk)
    for text in NEWLINE_TEXTS:
        try:
            raw = text.encode(encoding)
        except UnicodeEncodeError:
            continue
        reader = SpanReader(raw)
        calls = []
        result = encoded_view.build_index(reader, encoding, lambda: False, ignore, stride=1,
                                          newline_progress=calls.append)
        assert result == encoded_view.build_index(Reader(raw), encoding, lambda: False, ignore, stride=1)
        assert result[1] == len(re.findall("\r\n|\r|\n", text)) + 1
        expected = kinds_of(text)
        assert calls[-1] == expected, text
        assert all(type(kinds) is frozenset and kinds <= expected for kinds in calls)
        updates = calls[:-1]
        assert all(old < new for old, new in zip([frozenset()] + updates, updates))
        # One sequential pass: each byte is requested exactly once.
        assert reader.spans == [(offset, min(chunk, len(raw) - offset)) for offset in range(0, len(raw), chunk)]


@pytest.mark.parametrize("encoding,pattern", [("utf-16-le", b"\r\x00\n\x00"), ("utf-16-be", b"\x00\r\x00\n")])
def test_index_newline_kinds_ignore_misaligned_utf16_bytes(encoding, pattern):
    raw = MISALIGNED.encode(encoding)
    assert raw.find(pattern) % 2 == 1
    calls = []
    _, lines = encoded_view.build_index(Reader(raw), encoding, lambda: False, ignore, stride=1,
                                        newline_progress=calls.append)
    assert (calls, lines) == ([frozenset({"LF"})] * 2, 2)


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_index_utf16_crlf_between_chunks_and_final_cr(monkeypatch, encoding):
    monkeypatch.setattr(encoded_view, "CHUNK", 4)
    calls = []
    raw = "가\r\n나\r".encode(encoding)  # the first CRLF is split by the 4-byte chunk boundary
    points, lines = encoded_view.build_index(Reader(raw), encoding, lambda: False, ignore, stride=1,
                                             newline_progress=calls.append)
    assert calls == [frozenset({"CRLF"}), frozenset({"CRLF", "CR"}), frozenset({"CRLF", "CR"})]
    assert (points, lines) == ([(0, 0), (1, 6), (2, 10)], 3)


@pytest.mark.parametrize("encoding", ["utf-16-le", "cp949"])
def test_index_newline_progress_has_no_final_set_after_cancel_or_change(monkeypatch, encoding):
    unit = 2 if encoding.startswith("utf-16") else 1
    monkeypatch.setattr(encoded_view, "CHUNK", 2 * unit)
    raw = "a\nb\r\nc\rd".encode(encoding)
    reader = SpanReader(raw)
    calls, done = [], []
    encoded_view.build_index(reader, encoding, lambda: bool(done), lambda offset, _total: done.append(offset),
                             newline_progress=calls.append)
    assert calls == [frozenset({"LF"})]
    assert reader.spans == [(0, 2 * unit)]

    reader = SpanReader(raw)
    calls = []

    def change(_offset, _total):
        reader.unchanged = False

    with pytest.raises(OSError):
        encoded_view.build_index(reader, encoding, lambda: False, change, newline_progress=calls.append)
    assert calls == [frozenset({"LF"})]


def test_index_positional_arguments_and_progress_are_unchanged():
    progress = []
    raw = "a\nb\r\nc".encode("utf-16-le")
    result = encoded_view.build_index(Reader(raw), "utf-16-le", lambda: False,
                                      lambda *args: progress.append(args), 1)
    assert result == ([(0, 0), (1, 4), (2, 10)], 3)
    assert progress == [(12, 12)]


def test_index_sparse_checkpoints_are_unchanged_by_newline_progress(monkeypatch):
    monkeypatch.setattr(encoded_view, "CHUNK", 4096)
    text = "\n" * 40_000 + "\r\n" * 20_000 + "\r" * 10_000 + "x"
    raw = text.encode("utf-16-le")
    reader = SpanReader(raw)
    calls = []
    points, lines = encoded_view.build_index(reader, "utf-16-le", lambda: False, ignore, stride=1,
                                             newline_progress=calls.append)
    assert (points, lines) == encoded_view.build_index(Reader(raw), "utf-16-le", lambda: False, ignore, stride=1)
    assert lines == 70_001
    assert len(points) <= 65_536
    stride = points[1][0]
    assert stride > 1
    line_starts = [0, *(2 * match.end() for match in re.finditer("\r\n|\r|\n", text))]
    assert all(line % stride == 0 and line_starts[line] == offset for line, offset in points)
    assert calls == [frozenset({"LF"}), frozenset({"LF", "CRLF"}), frozenset({"LF", "CRLF", "CR"}),
                     frozenset({"LF", "CRLF", "CR"})]
    assert reader.spans == [(offset, min(4096, len(raw) - offset)) for offset in range(0, len(raw), 4096)]
