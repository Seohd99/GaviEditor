import pytest
from gavi_desktop.search import CHUNK, MAX_PATTERN, find_utf8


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
