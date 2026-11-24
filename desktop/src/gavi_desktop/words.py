"""Word classes and pointer hit tests shared by the read and edit views.

Word movement follows Qt's QTextLayout ``SkipWords`` rule, which QLineEdit and
QPlainTextEdit use for Ctrl+Left/Right on Windows: one step crosses either a
run of separators or a run of other non-space characters, and then the
whitespace after it. Whitespace is what ``QChar::isSpace`` accepts. Separators
are Qt's ASCII list (all ASCII punctuation and symbols except ``_``) plus
Unicode punctuation (general category P* except connector punctuation), so CJK
and typographic punctuation such as ``。`` ``“`` ``…`` also end a word, as in
UAX #29. Letters, digits, ``_``, emoji, joiners and combining marks are word
characters; so is an invalid UTF-8 byte.

Double-click selects the run of one class around the character drawn under
the pointer, not around the nearest cursor boundary, so a click on the right
half of a word's last character still selects that word.
"""

import functools
import re
import unicodedata
from bisect import bisect_left

SPACE, SEPARATOR, WORD = 0, 1, 2

_QT_SEPARATORS = ".,?!@#$:;-<>[](){}=/+%&^*'\"`~|\\"
_ASCII = tuple(SPACE if 9 <= code <= 13 or code == 32 else
               SEPARATOR if chr(code) in _QT_SEPARATORS else WORD for code in range(128))
_ASTRAL = re.compile("[\U00010000-\U0010ffff]")


def char_class(char):
    """SPACE, SEPARATOR or WORD for one character."""
    code = ord(char)
    if code < 128:
        return _ASCII[code]
    if code in (0x85, 0xA0):
        return SPACE
    category = unicodedata.category(char)
    if category in ("Zs", "Zl", "Zp"):
        return SPACE
    if category[0] == "P" and category != "Pc":
        return SEPARATOR
    return WORD


def _class_text(codes):
    """A regex character class body for sorted code points."""
    ranges = []
    for code in codes:
        if ranges and ranges[-1][1] == code - 1:
            ranges[-1][1] = code
        else:
            ranges.append([code, code])
    return "".join(re.escape(chr(low)) if low == high else f"{re.escape(chr(low))}-{re.escape(chr(high))}"
                   for low, high in ranges)


@functools.cache
def _run_patterns():
    # One pass over the code points (about 0.1 s, once per process) builds
    # char_class() as regexes so that long runs are matched in C. The classes
    # list only BMP characters, which re checks with a bitmap; a class with
    # astral members would be checked range by range for every character.
    space = [9, 11, 12, 32]
    separator = [ord(char) for char in _QT_SEPARATORS]
    for code in range(128, 0x10000):
        category = unicodedata.category(chr(code))
        if category in ("Zs", "Zl", "Zp") or code == 0x85:
            space.append(code)
        elif category[0] == "P" and category != "Pc":
            separator.append(code)
    space_text = _class_text(sorted(space))
    separator_text = _class_text(sorted(separator))
    return {
        SPACE: re.compile(f"[{space_text}]*"),
        SEPARATOR: re.compile(f"[{separator_text}]*"),
        # Also matches every astral character; run_end() checks those.
        WORD: re.compile(f"[^{space_text}{separator_text}\n\r]*"),
    }


def run_end(text, pos, kind):
    """End of the run of ``kind`` characters in ``text`` from ``pos``.

    CR and LF end every run. Astral characters (emoji, rare scripts) are
    classified one by one with char_class().
    """
    pattern = _run_patterns()[kind]
    end = pattern.match(text, pos).end()
    if kind == WORD:
        for match in _ASTRAL.finditer(text, pos, end):
            if char_class(match.group()) != WORD:
                return match.start()
        return end
    while end < len(text) and ord(text[end]) > 0xFFFF and char_class(text[end]) == kind:
        end = pattern.match(text, end + 1).end()
    return end


def run_start(text, kind):
    """Start of the run of ``kind`` characters that ends ``text``."""
    return len(text) - run_end(text[::-1], 0, kind)


def word_span(text, index):
    """(start, end) of the same-class run around ``text[index]``.

    ``text`` holds one line without its line break; an index outside it gives
    an empty span at the nearest end. The whole run is found with one regex
    match each way, so a very long word in a long line stays fast.
    """
    if not 0 <= index < len(text):
        index = max(0, min(index, len(text)))
        return index, index
    kind = char_class(text[index])
    end = max(index + 1, run_end(text, index, kind))
    start = min(index, run_start(text[:index + 1], kind))
    return start, end


class _LineUnits:
    """Python string index <-> UTF-16 position, which QTextLine uses."""

    def __init__(self, text):
        self._astral = None if text.isascii() else [match.start() for match in _ASTRAL.finditer(text)] or None
        # UTF-16 position of each astral character: two units each.
        self._starts = None if self._astral is None else [index + count for count, index in enumerate(self._astral)]

    def to_units(self, index):
        return index if self._astral is None else index + bisect_left(self._astral, index)

    def to_index(self, position):
        return position if self._astral is None else position - bisect_left(self._starts, position)


def _layout(text, font, device, option):
    from PySide6.QtGui import QTextLayout

    layout = QTextLayout(text, font, device)
    layout.setTextOption(option)
    layout.beginLayout()
    line = layout.createLine()
    if line.isValid():
        line.setLineWidth(1_000_000_000)
    layout.endLayout()
    return layout


def _char_at_x(text, line, units, x):
    from PySide6.QtGui import QTextLine

    left, right = sorted((line.cursorToX(0)[0], line.cursorToX(units.to_units(len(text)))[0]))
    if not left <= x < right:
        return len(text) if x >= right else 0
    position = line.xToCursor(x, QTextLine.CursorPosition.CursorOnCharacter)
    return min(len(text) - 1, units.to_index(position))


def _x_range(line, units, start, end):
    first = line.cursorToX(units.to_units(start))[0]
    last = line.cursorToX(units.to_units(end))[0]
    return min(first, last), max(first, last)


def char_at_x(text, x, font, device, option):
    """Index of the character drawn under ``x`` (line coordinates).

    Left of the text gives 0 and right of it ``len(text)``. A position inside
    a character, including its right half, gives that character, not the
    nearest cursor position.
    """
    if not text or x < 0:
        return 0
    layout = _layout(text, font, device, option)
    line = layout.lineAt(0)  # owned by layout, which must stay referenced
    return _char_at_x(text, line, _LineUnits(text), x) if line.isValid() else 0


def word_at_x(text, x, font, device, option):
    """(start, end, left, right) of the word under ``x``, or None for an empty line.

    Right of the text the last character counts. ``left`` and ``right`` are
    the line coordinates of the selected run, from the same layout.
    """
    if not text:
        return None
    layout = _layout(text, font, device, option)
    line = layout.lineAt(0)  # owned by layout, which must stay referenced
    if not line.isValid():
        return None
    units = _LineUnits(text)
    column = 0 if x < 0 else min(len(text) - 1, _char_at_x(text, line, units, x))
    start, end = word_span(text, column)
    return (start, end, *_x_range(line, units, start, end))


def x_range(text, start, end, font, device, option):
    """(left, right) line coordinates of ``text[start:end]`` as one span."""
    layout = _layout(text, font, device, option)
    line = layout.lineAt(0)  # owned by layout, which must stay referenced
    if not line.isValid():
        return 0.0, 0.0
    return _x_range(line, _LineUnits(text), start, end)
