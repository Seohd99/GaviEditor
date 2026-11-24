"""Syntax colours for small source files and the Markdown preview limit.

The native engine colours the whole file in one background pass and returns
byte ranges. Only colours change: bold or italic would change glyph widths
and break the plain-text measurements used for scrolling and search marks.
"""

import sys
from array import array
from bisect import bisect_right
from pathlib import PurePath

from PySide6.QtGui import QColor, QTextCharFormat

SYNTAX_LIMIT = 4 * 1024 * 1024
MARKDOWN_PREVIEW_LIMIT = 1024 * 1024
# Longer display lines are drawn plain like the existing long-line path.
MAX_COLOURED_LINE = 4096

KEYWORD, STRING, COMMENT, NUMBER, FUNCTION, TAG, ATTRIBUTE, HEADING, EMPHASIS, CODE, LINK = range(1, 12)

_EXTENSIONS = {
    ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript", ".jsx": "javascript",
    ".ts": "typescript", ".mts": "typescript", ".cts": "typescript", ".tsx": "typescript",
    ".json": "json", ".jsonc": "json",
    ".html": "html", ".htm": "html", ".xhtml": "html", ".xml": "html", ".svg": "html",
    ".css": "css",
    ".md": "markdown", ".markdown": "markdown", ".mdown": "markdown", ".mkd": "markdown",
}

LANGUAGE_LABELS = {
    "javascript": "JavaScript", "typescript": "TypeScript", "json": "JSON",
    "html": "HTML/XML", "css": "CSS", "markdown": "Markdown",
}

_LIGHT = {
    KEYWORD: "#a626a4", STRING: "#50a14f", COMMENT: "#8a8f98", NUMBER: "#b76b01",
    FUNCTION: "#4078f2", TAG: "#c8333d", ATTRIBUTE: "#986801", HEADING: "#0b62c4",
    EMPHASIS: "#b23a8e", CODE: "#2e7d6b", LINK: "#0a6fc2",
}
_DARK = {
    KEYWORD: "#c792ea", STRING: "#a5d6a7", COMMENT: "#7f8792", NUMBER: "#f7b267",
    FUNCTION: "#82aaff", TAG: "#f07178", ATTRIBUTE: "#ffcb6b", HEADING: "#7cc4ff",
    EMPHASIS: "#f5a3d0", CODE: "#7fd1b9", LINK: "#6cb6ff",
}


def language_for_path(path):
    if not path:
        return None
    return _EXTENSIONS.get(PurePath(str(path)).suffix.lower())


def language_label(language):
    return LANGUAGE_LABELS.get(language, language)


def syntax_formats(theme):
    palette = _DARK if theme is not None and theme.is_dark else _LIGHT
    formats = {}
    for kind, colour in palette.items():
        item = QTextCharFormat()
        item.setForeground(QColor(colour))
        formats[kind] = item
    return formats


def _utf16_units(encoded, position):
    return len(encoded[:position].decode("utf-8", "ignore").encode("utf-16-le")) // 2


class SyntaxSpans:
    """Sorted, non-overlapping byte ranges ``[start, end)`` with a kind."""

    def __init__(self, starts, ends, kinds):
        self.starts = array("I")
        self.ends = array("I")
        if self.starts.itemsize != 4:  # pragma: no cover - every supported platform
            raise RuntimeError("array('I') must be 32-bit")
        self.starts.frombytes(starts)
        self.ends.frombytes(ends)
        if sys.byteorder == "big":  # pragma: no cover - Windows is little-endian
            self.starts.byteswap()
            self.ends.byteswap()
        self.kinds = bytes(kinds)
        if not len(self.starts) == len(self.ends) == len(self.kinds):
            raise ValueError("span arrays differ in length")

    def __len__(self):
        return len(self.kinds)

    @property
    def nbytes(self):
        return len(self.kinds) * 9

    def line_ranges(self, byte_start, text):
        """(UTF-16 start, UTF-16 length, kind) for a display line.

        ``text`` must be the exact UTF-8 decoding of the bytes starting at
        ``byte_start``; the line break itself is not part of it.
        """
        encoded = text.encode("utf-8")
        byte_end = byte_start + len(encoded)
        index = bisect_right(self.ends, byte_start)
        ascii_only = len(encoded) == len(text)
        result = []
        while index < len(self.kinds):
            start = self.starts[index]
            if start >= byte_end:
                break
            left = max(start, byte_start) - byte_start
            right = min(self.ends[index], byte_end) - byte_start
            if not ascii_only:
                left, right = _utf16_units(encoded, left), _utf16_units(encoded, right)
            if right > left:
                result.append((left, right - left, self.kinds[index]))
            index += 1
        return result



class EditSyntax:
    """Spans of one edit revision, followed across later single replacements.

    Lines before a replacement keep their byte positions and lines after it
    move by the size change. A line that contains a replacement is drawn
    plain until spans of the new revision arrive. Undo, redo and other
    changes without a recorded replacement break the chain.
    """

    MAX_EDITS = 256

    def __init__(self, spans, revision):
        self.spans = spans
        self.revision = revision
        self.current = revision
        self.edits = []
        self.valid = True

    def follow(self, revision, edit):
        """Move to ``revision``; ``edit`` is (previous revision, start, size change)."""
        if revision == self.current:
            return
        if (self.valid and edit is not None and edit[0] == self.current
                and len(self.edits) < self.MAX_EDITS):
            self.edits.append((edit[1], edit[2]))
        else:
            self.valid = False
        self.current = revision

    def line_ranges(self, start, text):
        if not self.valid:
            return None
        end = start + len(text.encode("utf-8"))
        for edit_start, delta in reversed(self.edits):
            if end <= edit_start:
                continue
            if start > edit_start:
                start -= delta
                end -= delta
                continue
            return None
        return self.spans.line_ranges(start, text)
