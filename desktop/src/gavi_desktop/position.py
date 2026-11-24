"""Cancellable sparse cursor positions in the UTF-8 edit document."""

import re
from bisect import bisect_right
from typing import NamedTuple

from .editing import is_boundary
from .i18n import N_

CHUNK = 64 * 1024
# Rows further apart than this are left to the background index.
MAX_SHIFT_BYTES = 1024 * 1024
_NEWLINES = re.compile(rb"\r\n|\r|\n")


class TopShift(NamedTuple):
    """How the first shown row moved from a previously published one.

    The new position is (line + lines, column + column) when relative,
    otherwise (line + lines, column). column None means it is unknown
    without scanning back to the start of a long logical line.
    """

    revision: int
    offset: int
    lines: int
    column: int | None
    relative: bool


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
    """Columns in data without line breaks, counted as _unit_length does.

    surrogateescape keeps every malformed byte as one character, so the
    decoder in C matches the per-unit Python walk.
    """
    if data.isascii():
        return len(data)
    return len(data.decode("utf-8", "surrogateescape"))


def measure_shift(document, old, new, *, first=0):
    """(lines, column, relative) moving from row start old to row start new.

    Reads only the bytes between the two rows, so it suits a view that
    moved by a few screens. Returns None when they are further apart than
    MAX_SHIFT_BYTES or the range touches the hidden UTF-8 signature.
    first is the first visible offset of the document (3 after a BOM).
    """
    low, high = min(old, new), max(old, new)
    if high - low > MAX_SHIFT_BYTES or low < first:
        return None
    data = document.read(low, high - low)
    if len(data) != high - low:
        raise OSError("document read truncated")
    count = data.count(b"\n") + data.count(b"\r") - data.count(b"\r\n")
    if new >= old:
        if count:
            last = max(data.rfind(b"\n"), data.rfind(b"\r")) + 1
            return count, 1 + _units(data[last:]), False
        return 0, _units(data), True
    if new == first or document.read(new - 1, 1) in (b"\r", b"\n"):
        return -count, 1, False
    if count:
        # A fragment inside an earlier long line: its column needs the line start.
        return -count, None, False
    return 0, -_units(data), True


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

    def locate(self, document, revision, target, cancelled=lambda: False, *, origin=None, unchanged=None):
        """(line, column) at target, scanning on from the nearest checkpoint.

        unchanged(old, new) returns how many leading bytes the two revisions
        share, or None if unknown; checkpoints in that prefix stay valid.
        """
        if self.revision != revision:
            prefix = None
            if unchanged is not None and self.revision is not None:
                prefix = unchanged(self.revision, revision)
            if prefix is None:
                self.points = [(0, 1, 1)]
                self.stride = self.initial_stride
            else:
                # A checkpoint depends only on the bytes before it.
                self.points = [point for point in self.points if point[0] < prefix] or [(0, 1, 1)]
            self.revision = revision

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
