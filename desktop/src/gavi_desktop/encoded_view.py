"""Bounded read-only pages in source byte offsets for supported encodings."""

import codecs
import re
from bisect import bisect_left, bisect_right
from dataclasses import replace

from .i18n import tr
from .model import CHUNK, MAX_READ, Page, ScrollCancelled, checked_read

_UTF16 = {"utf-16-le", "utf-16-be"}
_SUPPORTED = _UTF16 | {"cp949", "euc-kr", "ascii", "utf-8"}
_MARKS = {"utf-8": codecs.BOM_UTF8, "utf-16-le": codecs.BOM_UTF16_LE,
          "utf-16-be": codecs.BOM_UTF16_BE}
_SINGLE = re.compile(rb"\r\n|\r|\n")
_LE = re.compile(rb"(?=(\r\x00\n\x00|\r\x00|\n\x00))")
_BE = re.compile(rb"(?=(\x00\r\x00\n|\x00\r|\x00\n))")
_CP949_ANCHORS = bytes(1 if byte <= 0x40 or 0x5B <= byte <= 0x60 or 0x7B <= byte <= 0x7F else 0
                       for byte in range(256))
_EUC_KR_ANCHORS = bytes(1 if byte <= 0x7F else 0 for byte in range(256))


def _utf16_newlines(data, encoding):
    """Yield (end, terminator) for newlines aligned to UTF-16 code units."""
    last = 0
    pattern = _LE if encoding == "utf-16-le" else _BE
    for match in pattern.finditer(data):
        if match.start() % 2 or match.start() < last:
            continue
        value = match.group(1)
        last = match.start() + len(value)
        yield last, value


def _newlines(data, encoding):
    """Yield (end, terminator) for each newline in the encoding's code units."""
    if encoding in _UTF16:
        return _utf16_newlines(data, encoding)
    return ((match.end(), match.group()) for match in _SINGLE.finditer(data))


def _breaks(data, encoding):
    if encoding not in _UTF16:
        return [match.end() for match in _SINGLE.finditer(data)]
    return [end for end, _ in _utf16_newlines(data, encoding)]


def _window(reader, offset, encoding, limit):
    if encoding not in _SUPPORTED or not 4 <= limit <= MAX_READ:
        raise ValueError("invalid encoding or read limit")
    unit = 2 if encoding in _UTF16 else 1
    offset = max(0, min(offset, reader.size))
    if unit == 2 and offset < reader.size:
        offset -= offset % 2
    begin = max(0, offset - min(offset, limit // 2))
    begin -= begin % unit
    raw = checked_read(reader, begin, min(limit, reader.size - begin))
    if len(raw) != min(limit, reader.size - begin):
        raise OSError(tr("파일을 끝까지 읽지 못했습니다."))
    if unit == 2 and begin + len(raw) < reader.size and len(raw) % 2:
        raw = raw[:-1]
    breaks = _breaks(raw, encoding)
    relative = offset - begin
    previous = bisect_right(breaks, relative)
    pos = breaks[previous - 1] if previous else 0
    uncertain = False
    if begin and pos == 0:
        pos = min(relative, len(raw))
        pos -= pos % unit
        if encoding in ("cp949", "euc-kr") and pos:
            anchors = _CP949_ANCHORS if encoding == "cp949" else _EUC_KR_ANCHORS
            anchor = raw[:pos].translate(anchors).rfind(b"\x01")
            if anchor >= 0:
                decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
                decoder.decode(raw[anchor + 1:pos], final=False)
                pending, _ = decoder.getstate()
                if pos >= len(raw) or not anchors[raw[pos]]:
                    pos -= len(pending)
            elif pos >= len(raw) or not anchors[raw[pos]]:
                index = getattr(reader, "boundary_index", None)
                checkpoint = index.nearest(begin + pos) if index is not None else None
                if checkpoint is None or checkpoint < begin:
                    uncertain = True
                else:
                    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
                    decoder.decode(raw[checkpoint - begin:pos], final=False)
                    pending, _ = decoder.getstate()
                    pos -= len(pending)
    if begin == 0 and pos == 0:
        bom = _MARKS.get(encoding, b"")
        if bom and raw.startswith(bom):
            pos = len(bom)
    if unit == 2 and pos >= 2 and pos + 2 <= len(raw):
        order = "little" if encoding == "utf-16-le" else "big"
        current = int.from_bytes(raw[pos:pos + 2], order)
        previous_unit = int.from_bytes(raw[pos - 2:pos], order)
        if 0xDC00 <= current <= 0xDFFF and 0xD800 <= previous_unit <= 0xDBFF:
            pos -= 2
    return offset, begin, raw, breaks, pos, uncertain


def read_page(reader, offset, count, encoding, limit=MAX_READ):
    offset, begin, raw, breaks, pos, uncertain = _window(reader, offset, encoding, limit)
    end_index = bisect_right(breaks, pos) + count - 1
    end = breaks[end_index] if count > 0 and end_index < len(breaks) else len(raw)
    unit = 2 if encoding in _UTF16 else 1
    if unit == 2 and begin + end < reader.size and end >= 2:
        order = "little" if encoding == "utf-16-le" else "big"
        if 0xD800 <= int.from_bytes(raw[end - 2:end], order) <= 0xDBFF:
            end -= 2
    content = raw[pos:end]
    decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
    decoded = decoder.decode(content, final=begin + end >= reader.size)
    pending, _ = decoder.getstate()
    if pending and begin + end < reader.size:
        end -= len(pending)
        content = content[:len(content) - len(pending)]
    lines = re.split(r"\r\n|\r|\n", decoded)
    if decoded.endswith(("\r", "\n")):
        lines.pop()
    if not lines and offset == reader.size:
        lines = [""]
    break_index = bisect_left(breaks, end)
    ends_with_break = break_index < len(breaks) and breaks[break_index] == end
    truncated = begin + end < reader.size and not ends_with_break
    next_offset = begin + end
    if (end == len(raw) and next_offset < reader.size and raw.endswith("\r".encode(encoding)) and
            checked_read(reader, next_offset, unit) == "\n".encode(encoding)):
        next_offset += unit
    lines = tuple(lines[:count])
    first_break = bisect_right(breaks, pos)
    line_starts = (begin + pos, *(begin + item for item in breaks[first_break:first_break + len(lines) - 1]))
    return Page(begin + pos, lines, next_offset, truncated, boundary_uncertain=uncertain,
                line_starts=line_starts[:len(lines)], raw=content, encoding=encoding)


def read_viewport(reader, offset, count, encoding):
    page = read_page(reader, offset, count, encoding)
    if page.next_offset != reader.size or page.truncated or not reader.size:
        return page
    clamped = False
    if len(page.lines) < count:
        _, begin, _, breaks, pos, _ = _window(reader, page.offset, encoding, MAX_READ)
        previous = bisect_left(breaks, pos)
        visible = 0 if page.offset == reader.size and page.lines == ("",) else len(page.lines)
        missing = count - visible
        if previous >= missing:
            page = read_page(reader, begin + breaks[previous - missing], count, encoding)
            clamped = True
        elif begin == 0 and previous + 1 >= missing:
            page = read_page(reader, 0, count, encoding)
            clamped = True
    return replace(page, at_end=clamped or len(page.lines) >= count or offset >= reader.size)


def move_lines(reader, offset, lines, encoding, cancelled=None):
    def check():
        if cancelled is not None and cancelled():
            raise ScrollCancelled()

    unit = 2 if encoding in _UTF16 else 1
    cr = "\r".encode(encoding)
    lf = "\n".encode(encoding)
    offset = max(0, min(offset, reader.size))
    if unit == 2 and offset < reader.size:
        offset -= offset % 2
    if lines > 0:
        _, begin, raw, breaks, pos, _ = _window(reader, offset, encoding, MAX_READ)
        first = bisect_right(breaks, pos)
        while True:
            check()
            available = len(breaks) - first
            if lines <= available:
                end = begin + breaks[first + lines - 1]
                if (end == begin + len(raw) and raw.endswith(cr) and end < reader.size and
                        checked_read(reader, end, unit) == lf):
                    end += unit
                return end
            lines -= available
            end = begin + len(raw)
            if end >= reader.size:
                return reader.size
            if raw.endswith(cr) and checked_read(reader, end, unit) == lf:
                end += unit
            begin = end
            raw = checked_read(reader, begin, min(MAX_READ, reader.size - begin))
            if not raw:
                raise OSError(tr("파일을 끝까지 읽지 못했습니다."))
            if unit == 2 and begin + len(raw) < reader.size and len(raw) % 2:
                raw = raw[:-1]
            breaks = _breaks(raw, encoding)
            first = 0
    if lines < 0 and offset:
        remaining = -lines
        end = offset
        while end:
            check()
            begin = max(0, end - (MAX_READ - unit))
            begin -= begin % unit
            start = max(0, begin - unit)
            raw = checked_read(reader, start, end - start)
            breaks = _breaks(raw, encoding)
            count = bisect_left(breaks, end - start)
            if count >= remaining:
                return start + breaks[count - remaining]
            remaining -= count
            end = begin
        return 0
    return offset


def build_index(reader, encoding, cancelled, progress, stride=1024, *, newline_progress=None):
    """Build bounded sparse checkpoints with CRLF spanning chunks.

    ``newline_progress``, when given, receives a frozenset of the line-ending
    kinds ("LF", "CR", "CRLF") found by this same pass whenever a kind is
    added, and the final set once the whole file was read without
    cancellation (an empty set for a file without line endings).
    """
    if encoding not in _SUPPORTED:
        raise ValueError("invalid encoding")
    checkpoints = [(0, 0)]
    offset = line = 0
    pending = b""
    cr = "\r".encode(encoding)
    names = {"\n".encode(encoding): "LF", cr: "CR", "\r\n".encode(encoding): "CRLF"}
    found = set()
    reported = frozenset()
    while offset < reader.size and not cancelled():
        length = min(CHUNK, reader.size - offset)
        block = checked_read(reader, offset, length)
        if len(block) != length:
            raise OSError(tr("파일을 끝까지 읽지 못했습니다."))
        base = offset - len(pending)
        raw = pending + block
        pending = b""
        if offset + length < reader.size and raw.endswith(cr):
            pending, raw = cr, raw[:-len(cr)]
        for end, value in _newlines(raw, encoding):
            line += 1
            found.add(value)
            if line % stride == 0:
                checkpoints.append((line, base + end))
        offset += length
        if len(checkpoints) > 65536:
            checkpoints = checkpoints[::2]
            stride *= 2
        if newline_progress is not None and len(found) != len(reported):
            reported = frozenset(names[value] for value in found)
            newline_progress(reported)
        progress(offset, reader.size)
    complete = offset >= reader.size and not cancelled()
    if pending and complete:
        found.add(cr)
        line += 1
        if line % stride == 0:
            checkpoints.append((line, offset))
    if complete and newline_progress is not None:
        newline_progress(frozenset(names[value] for value in found))
    return checkpoints, line + 1
