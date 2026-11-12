import io

import pytest
from gavi_desktop.search import (
    CHUNK,
    MAX_PATTERN,
    count_utf8,
    find_utf8,
    replace_all_utf8,
)


class Reader:
    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.revision = 0
        self.requests = []

    def read(self, offset, length):
        self.requests.append(length)
        return self.data[offset:offset + length]

    def check_unchanged(self):
        return True


def test_search_crosses_chunk_and_moves_forward():
    data = b"a" * (CHUNK - 1) + "한글".encode() + b" / " + "한글".encode()
    reader = Reader(data)
    first = find_utf8(reader, "한글")
    assert first == (CHUNK - 1, CHUNK + 5)
    assert find_utf8(reader, "한글", first[1]) == (CHUNK + 8, CHUNK + 14)
    assert find_utf8(reader, "missing") is None
    assert max(reader.requests) <= CHUNK


def test_search_cancellation_boundaries_and_limits():
    reader = Reader(b"a\r\nb\n")
    assert find_utf8(reader, "\n") == (4, 5)
    with pytest.raises(InterruptedError):
        find_utf8(reader, "a", cancelled=lambda: True)
    with pytest.raises(ValueError):
        find_utf8(reader, "")
    with pytest.raises(ValueError):
        find_utf8(reader, "x" * (MAX_PATTERN + 1))


def test_search_detects_revision_change():
    reader = Reader(b"a" * (CHUNK + 1))
    original = reader.read

    def mutate(offset, length):
        data = original(offset, length)
        reader.revision += 1
        return data

    reader.read = mutate
    with pytest.raises(OSError, match="변경"):
        find_utf8(reader, "z")


def test_count_utf8_crosses_chunk_and_checks_boundaries():
    data = b"a" * (CHUNK - 1) + "한글".encode() + b" / " + "한글".encode() + b"\r\n"
    reader = Reader(data)
    count, first = count_utf8(reader, "한글")
    assert count == 2
    assert first == (CHUNK - 1, CHUNK + 5)
    assert max(reader.requests) <= CHUNK

    # A bare '\n' inside '\r\n' is not a valid match boundary.
    assert count_utf8(Reader(b"a\r\nb\n"), "\n") == (1, (4, 5))


def test_replace_all_utf8_streams_across_chunks_and_preserves_bom():
    prefix = b"\xef\xbb\xbf"
    body = b"x" * (CHUNK - 2) + "한글".encode() + b" mid " + "한글".encode() + b"\r\ntail\n"
    reader = Reader(prefix + body)
    output = io.BytesIO()
    count = replace_all_utf8(reader, "한글", "KOR", output, start=len(prefix))
    assert count == 2
    assert output.getvalue() == prefix + b"x" * (CHUNK - 2) + b"KOR mid KOR\r\ntail\n"
    assert max(reader.requests) <= CHUNK

    # Does not split CRLF when replacing '\n'.
    crlf_reader = Reader(b"a\r\nb\n")
    crlf_out = io.BytesIO()
    assert replace_all_utf8(crlf_reader, "\n", "<LF>", crlf_out) == 1
    assert crlf_out.getvalue() == b"a\r\nb<LF>"
