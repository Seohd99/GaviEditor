"""Bounded, cancellable UTF-8 literal search over a document reader."""

from .editing import is_boundary

CHUNK = 256 * 1024
MAX_PATTERN = 4096


def find_utf8(reader, text, start=0, cancelled=lambda: False):
    """Return the next byte range, or None, without materializing the file."""
    needle = text.encode("utf-8", errors="strict")
    if not needle or len(needle) > MAX_PATTERN:
        raise ValueError("검색어는 UTF-8 기준 1~4096바이트여야 합니다.")
    size = reader.size
    revision = getattr(reader, "revision", None)
    if not 0 <= start <= size:
        raise ValueError("invalid search offset")

    def check():
        if cancelled():
            raise InterruptedError("검색이 취소되었습니다.")
        if reader.size != size or not reader.check_unchanged():
            raise OSError("검색 중 문서가 변경되었습니다.")
        if revision is not None and reader.revision != revision:
            raise OSError("검색 중 문서가 변경되었습니다.")

    offset = start
    tail = b""
    check()
    while offset < size:
        check()
        count = min(CHUNK, size - offset)
        block = reader.read(offset, count)
        if len(block) != count:
            raise OSError("검색 중 파일 읽기가 중단되었습니다.")
        check()
        data = tail + block
        found = data.find(needle)
        while found >= 0:
            check()
            match = offset - len(tail) + found
            if is_boundary(reader, match) and is_boundary(reader, match + len(needle)):
                check()
                return match, match + len(needle)
            found = data.find(needle, found + 1)
        tail = data[-(len(needle) - 1):] if len(needle) > 1 else b""
        offset += count
    check()
    return None
