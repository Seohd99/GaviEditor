"""Bounded, byte-oriented access independent of Qt and the Rust implementation."""
import re
import threading
import time
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass

from .i18n import tr

CHUNK = 256 * 1024
MAX_READ = 1024 * 1024
_NEWLINE = re.compile(rb'\r\n|\r|\n')


class CachedReader:
    """Keep a small number of bounded windows for adjacent viewport reads."""
    def __init__(self, reader, monitor=None):
        self.reader = reader
        self.size = reader.size
        self.monitor = monitor
        self._windows = OrderedDict()
        self._lock = threading.Lock()

    def __getattr__(self, name):
        return getattr(self.reader, name)

    def read_window(self, offset, length):
        key = (offset, length)
        with self._lock:
            cached = self._windows.get(key)
            if cached is not None:
                self._windows.move_to_end(key)
                if self.monitor is not None and self.monitor.enabled:
                    self.monitor.increment('cache_hits')
                return cached
        measured = self.monitor is not None and self.monitor.enabled
        if measured:
            self.monitor.increment('cache_misses')
        if hasattr(self.reader, 'read_window'):
            start = time.perf_counter() if measured else 0
            result = self.reader.read_window(offset, length)
            if measured:
                self.monitor.record('rust_query_ms', (time.perf_counter() - start) * 1000)
        else:
            data = self.reader.read(offset, length)
            result = (data, list(starts(data)))
        with self._lock:
            if len(result[1]) <= 16384:
                self._windows[key] = result
                while len(self._windows) > 2:
                    self._windows.popitem(last=False)
        return result


def checked_read(reader, offset, length):
    if not reader.check_unchanged():
        raise OSError(tr("파일이 외부에서 변경되었습니다. 다시 여세요."))
    data = reader.read(offset, min(length, MAX_READ))
    if not reader.check_unchanged():
        raise OSError(tr("파일이 외부에서 변경되었습니다. 다시 여세요."))
    return data


def starts(data):
    """Yield offsets following LF, CRLF or CR, including a trailing terminator."""
    return (match.end() for match in _NEWLINE.finditer(data))


def checked_window(reader, offset, length):
    if not reader.check_unchanged():
        raise OSError(tr("파일이 외부에서 변경되었습니다. 다시 여세요."))
    if hasattr(reader, 'read_window'):
        result = reader.read_window(offset, min(length, MAX_READ))
    else:
        data = reader.read(offset, min(length, MAX_READ))
        result = (data, list(starts(data)))
    if not reader.check_unchanged():
        raise OSError(tr("파일이 외부에서 변경되었습니다. 다시 여세요."))
    return result


@dataclass(frozen=True)
class Page:
    offset: int
    lines: tuple[str, ...]
    next_offset: int
    truncated: bool
    at_end: bool = False
    boundary_uncertain: bool = False


def _page_window(reader, offset, limit):
    size = reader.size
    offset = max(0, min(offset, size))
    begin = max(0, offset - min(offset, limit // 2))
    if limit >= 128 * 1024 and begin:
        # Include one byte before the aligned boundary so a CRLF crossing it
        # is recognized as a single newline.
        begin = max(0, begin // (64 * 1024) * (64 * 1024) - 1)
    raw, breaks = checked_window(reader, begin, min(limit, size - begin))
    relative = offset - begin
    previous = bisect_right(breaks, relative)
    pos = breaks[previous - 1] if previous else 0
    if begin and pos == 0:
        pos = relative
        while pos < len(raw) and raw[pos] & 0xC0 == 0x80:
            pos += 1
    return offset, begin, raw, breaks, pos


def read_page(reader, offset, count, limit=MAX_READ):
    """Read a bounded window; align arbitrary offsets to a UTF-8 line fragment."""
    offset, begin, raw, breaks, pos = _page_window(reader, offset, limit)
    end_index = bisect_right(breaks, pos) + count - 1
    end = breaks[end_index] if count > 0 and end_index < len(breaks) else len(raw)
    content = raw[pos:end]
    monitor = getattr(reader, 'monitor', None)
    measured = monitor is not None and monitor.enabled
    started = time.perf_counter() if measured else 0
    lines = re.split(r'\r\n|\r|\n', content.decode('utf-8', errors='replace'))
    if measured:
        monitor.record('decode_ms', (time.perf_counter() - started) * 1000)
    if content.endswith((b'\r', b'\n')):
        lines.pop()
    if not lines and offset == reader.size:
        lines = ['']
    truncated = end == len(raw) and begin + end < reader.size and (not content.endswith((b'\r', b'\n')))
    return Page(begin + pos, tuple(lines[:count]), begin + end, truncated)


def read_viewport(reader, offset, count):
    """Keep a full final viewport visible when approaching the end of a file."""
    page = read_page(reader, offset, count)
    if page.next_offset != reader.size or page.truncated or not reader.size:
        return page
    clamped = False
    if len(page.lines) < count:
        _, begin, _, breaks, pos = _page_window(reader, page.offset, MAX_READ)
        previous = bisect_left(breaks, pos)
        visible = 0 if page.offset == reader.size and page.lines == ('',) else len(page.lines)
        missing = count - visible
        if previous >= missing:
            page = read_page(reader, begin + breaks[previous - missing], count)
            clamped = True
        elif begin == 0 and previous + 1 >= missing:
            page = read_page(reader, 0, count)
            clamped = True
    at_end = clamped or len(page.lines) >= count or offset >= reader.size
    return Page(page.offset, page.lines, page.next_offset, page.truncated, at_end)


class ScrollCancelled(Exception):
    pass


def move_lines(reader, offset, lines, cancelled=None):
    """Move over logical lines in bounded, interruptible windows."""
    def check_cancelled():
        if cancelled is not None and cancelled():
            raise ScrollCancelled()

    offset = max(0, min(offset, reader.size))
    if lines > 0:
        _, begin, raw, breaks, pos = _page_window(reader, offset, MAX_READ)
        first = bisect_right(breaks, pos)
        while True:
            check_cancelled()
            available = len(breaks) - first
            if lines <= available:
                end = begin + breaks[first + lines - 1]
                if (end == begin + len(raw) and raw.endswith(b'\r') and end < reader.size
                        and checked_read(reader, end, 1) == b'\n'):
                    end += 1
                return end
            lines -= available
            end = begin + len(raw)
            if end >= reader.size:
                return reader.size
            if raw.endswith(b'\r') and checked_read(reader, end, 1) == b'\n':
                end += 1
            begin = end
            raw, breaks = checked_window(reader, begin, min(MAX_READ, reader.size - begin))
            if not raw:
                raise OSError(tr("파일을 끝까지 읽지 못했습니다."))
            first = 0
    if lines < 0 and offset:
        check_cancelled()
        _, begin, raw, breaks, _ = _page_window(reader, offset, MAX_READ)
        previous = bisect_left(breaks, offset - begin)
        index = previous + lines
        if index >= 0:
            return begin + breaks[index]
        if begin == 0:
            return 0
        remaining = -lines
        end = offset
        while end:
            check_cancelled()
            begin = max(0, end - (MAX_READ - 1))
            start = max(0, begin - 1)
            _, breaks = checked_window(reader, start, end - start)
            count = bisect_left(breaks, end - start)
            if count >= remaining:
                return start + breaks[count - remaining]
            remaining -= count
            end = begin
        return 0
    return offset


def build_index(reader, cancelled, progress, stride=1024):
    """Sparse line checkpoints, with CRLF handled across chunk boundaries."""
    checkpoints = [(0, 0)]
    offset = line = 0
    pending_cr = False
    while offset < reader.size and not cancelled():
        data = checked_read(reader, offset, min(CHUNK, reader.size - offset))
        if not data:
            raise OSError(tr("파일을 끝까지 읽지 못했습니다."))
        for i, b in enumerate(data):
            absolute = offset + i
            if pending_cr:
                pending_cr = False
                if b == 10:
                    line += 1
                    if line % stride == 0:
                        checkpoints.append((line, absolute + 1))
                    continue
                line += 1
                if line % stride == 0:
                    checkpoints.append((line, absolute))
            if b == 13:
                pending_cr = True
            elif b == 10:
                line += 1
                if line % stride == 0:
                    checkpoints.append((line, absolute + 1))
        offset += len(data)
        if len(checkpoints) > 65536:
            checkpoints = checkpoints[::2]
            stride *= 2
        progress(offset, reader.size)
    if pending_cr and not cancelled():
        line += 1
        if line % stride == 0:
            checkpoints.append((line, offset))
    return checkpoints, line + 1
