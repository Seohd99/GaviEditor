import pytest
from gavi_desktop.editing import next_offset
from gavi_desktop.position import CHUNK, PositionIndex, sample_newlines
from test_editing import MemoryDocument


class Document(MemoryDocument):
    def __init__(self, data):
        super().__init__(data)
        self.revision = 0

    def check_unchanged(self):
        return True


def test_positions_match_mixed_newlines_unicode_and_invalid_bytes():
    data = "가😀\r\n나\r끝\n".encode() + b"\xff\xe1\x80x"
    document = Document(data)
    index = PositionIndex(stride=3, max_points=4)
    offset = 0
    line = column = 1
    while True:
        assert index.locate(document, 0, offset) == (line, column)
        if offset == len(data):
            break
        end = next_offset(document, offset)
        unit = data[offset:end]
        if unit in (b"\r", b"\n", b"\r\n"):
            line, column = line + 1, 1
        else:
            column += 1
        offset = end
    assert len(index.points) <= 4


def test_positions_cross_chunks_reuse_checkpoints_and_reset_on_revision():
    data = b"x" * (CHUNK - 1) + "가\r\n나".encode() + b"z" * CHUNK
    document = Document(data)
    index = PositionIndex(stride=CHUNK, max_points=4)
    assert index.locate(document, 0, len(data)) == (2, CHUNK + 2)
    first_reads = len(document.read_lengths)
    assert index.locate(document, 0, len(data)) == (2, CHUNK + 2)
    assert len(document.read_lengths) - first_reads < first_reads
    document.data = b"new\ntext"
    document.revision = 1
    assert index.locate(document, 1, document.size) == (2, 5)
    assert index.points[0] == (0, 1, 1)


def test_position_rejects_cancel_stale_revision_and_invalid_boundary():
    document = Document("가\r\n".encode())
    index = PositionIndex()
    with pytest.raises(InterruptedError):
        index.locate(document, 0, document.size, cancelled=lambda: True)
    with pytest.raises(ValueError):
        index.locate(document, 0, 1)
    document.revision = 1
    with pytest.raises(OSError, match="changed"):
        index.locate(document, 0, 0)


def test_utf8_signature_does_not_add_a_visible_column():
    document = Document(b"\xef\xbb\xbfa")
    index = PositionIndex(skip_bom=True)
    assert index.locate(document, 0, 3) == (1, 1)
    assert index.locate(document, 0, 4) == (1, 2)
    assert PositionIndex(skip_bom=False).locate(document, 0, 3) == (1, 2)


@pytest.mark.parametrize("data,limit,expected", [
    (b"a\r\nb\r\n", 20, ("CRLF", True)),
    (b"a\rb\n", 20, ("혼합", True)),
    (b"abc", 20, ("없음", True)),
    (b"abcd\r\nnext\n", 5, ("CRLF", False)),
    (b"abcdefgh\n", 4, ("미확인", False)),
])
def test_newline_sample_reports_scope_and_crlf_boundary(data, limit, expected):
    assert sample_newlines(Document(data), 0, limit=limit) == expected
