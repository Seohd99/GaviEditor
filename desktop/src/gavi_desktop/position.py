"""Cancellable sparse cursor positions in the UTF-8 edit document."""

import re
from bisect import bisect_right

from .editing import _unit_length, is_boundary
from .i18n import N_

CHUNK = 64 * 1024
_NEWLINES = re.compile(rb"\r\n|\r|\n")


def sample_newlines(document, revision, cancelled=lambda: False, limit=64 * 1024):
    """Describe a bounded prefix, without claiming it describes the whole file."""
    if limit < 1 or limit >= 1024 * 1024:
        raise ValueError("invalid newline sample size")
    if cancelled():
        raise InterruptedError("newline sample cancelled")
    if document.revision != revision or not document.check_unchanged():
        raise OSError("document changed during newline sample")
    size = document.size
    length = min(size, limit + 1)
    data = document.read(0, length)
    if len(data) != length:
        raise OSError("document read truncated")
    if cancelled():
        raise InterruptedError("newline sample cancelled")
    if document.revision != revision or not document.check_unchanged():
        raise OSError("document changed during newline sample")
    found = {match.group() for match in _NEWLINES.finditer(data) if match.start() < limit}
    names = {b"\n": "LF", b"\r\n": "CRLF", b"\r": "CR"}
    if len(found) > 1:
        result = N_("혼합")
    elif found:
        result = names[found.pop()]
    else:
        result = N_("없음") if size <= limit else N_("미확인")
    return result, size <= limit


def _units(data):
    if data.isascii():
        return len(data)
    count = 0
    offset = 0
    while offset < len(data):
        offset += _unit_length(data, offset)
        count += 1
    return count


class PositionIndex:
    """Cache bounded checkpoints for one immutable document revision."""

    def __init__(self, stride=256 * 1024, max_points=8192, *, skip_bom=False):
        if stride < 1 or max_points < 2:
            raise ValueError("invalid position index settings")
        self.initial_stride = stride
        self.max_points = max_points
        self.revision = None
        self.points = [(0, 1, 1)]
        self.stride = stride
        self.skip_bom = skip_bom

    def locate(self, document, revision, target, cancelled=lambda: False, *, origin=None):
        if self.revision != revision:
            self.revision = revision
            self.points = [(0, 1, 1)]
            self.stride = self.initial_stride

        def check():
            if cancelled():
                raise InterruptedError("position calculation cancelled")
            if document.revision != revision or not document.check_unchanged():
                raise OSError("document changed during position calculation")

        check()
        if not 0 <= target <= document.size or not is_boundary(document, target):
            raise ValueError("invalid cursor position")
        index = bisect_right(self.points, (target, 2**64, 2**64)) - 1
        offset, line, column = self.points[index]
        # The viewport can provide a verified position in an unchanged prefix.
        if origin is not None and offset < origin[0] <= target:
            offset, line, column = origin
        while offset < target:
            check()
            end = min(target, offset + CHUNK)
            while end > offset and not is_boundary(document, end):
                end -= 1
            if end == offset:
                raise OSError("position scan could not advance")
            data = document.read(offset, end - offset)
            if len(data) != end - offset:
                raise OSError("document read truncated")
            if offset == 0 and self.skip_bom and data.startswith(b"\xef\xbb\xbf"):
                data = data[3:]
            last = 0
            newlines = 0
            for match in _NEWLINES.finditer(data):
                last = match.end()
                newlines += 1
            if newlines:
                line += newlines
                column = 1 + _units(data[last:])
            else:
                column += _units(data)
            offset = end
            check()
            if offset - self.points[-1][0] >= self.stride:
                self.points.append((offset, line, column))
                if len(self.points) > self.max_points:
                    self.points = self.points[::2]
                    self.stride *= 2
        check()
        return line, column
