import codecs

import pytest
from gavi_desktop.newline_scan import NewlineScanner
from test_position import Document


@pytest.mark.parametrize("encoding,bom", [
    ("utf-8", b""), ("cp949", b""), ("euc-kr", b""),
    ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE),
])
@pytest.mark.parametrize("text,expected", [
    ("가\r\n나\r\n", "CRLF"), ("가\n나\n", "LF"), ("가\r나\r", "CR"),
    ("가\r\n나\n", "혼합"), ("가나다", "없음"),
])
def test_complete_newline_scan_handles_chunk_boundaries(encoding, bom, text, expected):
    document = Document(bom + text.encode(encoding))
    scanner = NewlineScanner(document, encoding, revision=0, chunk_size=2)
    assert scanner.scan() == expected
    assert scanner.complete
    assert max(document.read_lengths) <= 2


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_utf16_does_not_mistake_unaligned_bytes_for_newlines(encoding):
    document = Document("ഀ\u0001가".encode(encoding))
    assert NewlineScanner(document, encoding, revision=0, chunk_size=2).scan() == "없음"


def test_newline_scan_resumes_after_cancel_and_resets_on_revision_change():
    document = Document(b"a\r\nb\r\nc\n")
    scanner = NewlineScanner(document, revision=0, chunk_size=2)
    cancelled = False

    def progress(done, _total, _kinds):
        nonlocal cancelled
        cancelled = done >= 2

    with pytest.raises(InterruptedError):
        scanner.scan(cancelled=lambda: cancelled, progress=progress)
    assert scanner.offset == 2 and scanner.pending == b"\r"
    assert scanner.scan() == "혼합"
    document.revision = 1
    with pytest.raises(OSError, match="changed"):
        scanner.scan()


def test_mixed_format_is_conclusive_before_end():
    document = Document(b"a\rb\n" + b"x" * 100000)
    scanner = NewlineScanner(document, revision=0, chunk_size=4)
    assert scanner.scan() == "혼합"
    assert scanner.complete and scanner.offset < document.size
