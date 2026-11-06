import codecs
import sys
import time

import pytest
from gavi_desktop import view_line
from gavi_desktop.encoded_view import _breaks

try:
    import gavi_core as native_core
except ImportError:
    native_core = None


class Reader:
    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.requests = []
        self.unchanged = True

    def read(self, offset, length):
        self.requests.append(length)
        return self.data[offset:offset + length]

    def check_unchanged(self):
        return self.unchanged


@pytest.mark.parametrize("encoding,bom", [
    ("utf-8", b""), ("cp949", b""), ("euc-kr", b""),
    ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE),
])
def test_line_lookup_mixed_breaks_and_all_byte_offsets(monkeypatch, encoding, bom):
    monkeypatch.setattr(view_line, "CHUNK", 4)
    data = bom + "가\r\n나\r끝\n".encode(encoding)
    reader = Reader(data)
    breaks = _breaks(data, encoding)
    for offset in range(len(data) + 1):
        assert view_line.line_at(reader, offset, encoding, (0, 0)) == 1 + sum(end <= offset for end in breaks)
    assert max(reader.requests) <= 4


def test_line_lookup_uses_checkpoint_and_checks_cancellation():
    reader = Reader(b"a\nb\r\nc\n")
    assert view_line.line_at(reader, 6, "utf-8", (2, 5)) == 3
    with pytest.raises(InterruptedError):
        view_line.line_at(reader, 6, "utf-8", (0, 0), cancelled=lambda: True)
    reader.unchanged = False
    with pytest.raises(OSError):
        view_line.line_at(reader, 6, "utf-8", (0, 0))


def test_long_line_lookup_is_bounded_and_interruptible():
    data = b"x" * (view_line.CHUNK * 3) + b"\r\nend"
    reader = Reader(data)
    with pytest.raises(InterruptedError):
        view_line.line_at(reader, len(data), "utf-8", (0, 0),
                          cancelled=lambda: len(reader.requests) >= 2)
    assert max(reader.requests) <= view_line.CHUNK
    assert len(reader.requests) == 2
    assert view_line.line_at(reader, len(data), "utf-8", (0, 0)) == 2


def test_native_checkpoint_only_exposes_indexed_prefix(tmp_path, monkeypatch):
    if native_core is None or not hasattr(native_core.FileReader, "line_checkpoint"):
        pytest.skip("native line checkpoint API not built")
    monkeypatch.setitem(sys.modules, "gavi_core", native_core)
    path = tmp_path / "lines.txt"
    path.write_bytes(b"line\n" * 4000)
    reader = native_core.FileReader(str(path))
    assert reader.line_checkpoint(0) == (0, 0)
    assert reader.line_checkpoint(5000) is None
    assert reader.start_indexing()
    deadline = time.monotonic() + 5
    while not reader.index_status()["complete"] and time.monotonic() < deadline:
        time.sleep(0.005)
    assert reader.index_status()["complete"]
    assert reader.line_checkpoint(6000) == (1024, 5120)
    assert view_line.line_at(reader, 6000, "utf-8", reader.line_checkpoint(6000)) == 1201
    with pytest.raises(ValueError):
        reader.line_checkpoint(reader.size + 1)
