import codecs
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
