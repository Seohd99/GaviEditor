"""Search-match marks shared by the read and edit viewports.

Only matches near the painted horizontal range are searched, and their edges
come from one reused QTextLayout per line instead of one prefix measurement per
edge. Lines longer than ``SEGMENT`` keep sparse x checkpoints from a temporary
layout and lay out just the painted part, so a million-character line holds
neither a list of all its matches nor a layout of the whole line.

Right-to-left text is cut only where pieces keep their bidi levels; a long
bidirectional line without such a cut (Arabic without spaces, explicit
embeddings, right-to-left text with tabs) uses one whole-line layout from the
bounded cache and checks all of its matches. Marks on lines with right-to-left
text cover the matched characters' glyphs, one mark per visual piece; a cursor
position at the edge of an embedded run lies on the neighbouring run instead.
"""

import math
import re
from bisect import bisect_left, bisect_right
from collections import OrderedDict

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QGlyphRun, QTextLayout, QTextLine, QTextOption

from .search import insensitive_pattern

# Lines up to this many characters get one cached layout; longer lines get a
# checkpoint every SEGMENT characters.
SEGMENT = 4096
CACHE_CHARS = 1024 * 1024
CACHE_LINES = 512
CACHE_LONG_LINES = 32
_RESUME_STEPS = 16
_ASTRAL = re.compile("[\U00010000-\U0010ffff]")
# Hebrew, Arabic, Syriac, Thaana, NKo, ... and their presentation forms.
_RTL_RANGES = "\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc\U00010800-\U00010fff\U0001e800-\U0001efff"
_RTL = re.compile(f"[{_RTL_RANGES}]")
# Arabic-script letters change shape with their neighbours.
_JOINING_RANGES = "\u0600-\u08ff\ufb50-\ufdff\ufe70-\ufefc"
_JOINING = re.compile(f"[{_JOINING_RANGES}]")
# Qt leaves out a glyph run without glyph data.
_GLYPH_RUNS = QTextLayout.GlyphRunRetrievalFlag.RetrieveGlyphIndexes
_CLUSTER_RUNS = _GLYPH_RUNS | QTextLayout.GlyphRunRetrievalFlag.RetrieveStringIndexes
_RIGHT_TO_LEFT_RUN = QGlyphRun.GlyphRunFlag.RightToLeft
# Explicit embeddings, overrides and isolates span arbitrary text.
_BIDI_CONTROLS = re.compile("[\u202a-\u202e\u2066-\u2069]")
_ON_CHARACTER = QTextLine.CursorPosition.CursorOnCharacter
_LETTER = re.compile(r"[^\W\d_]")
# A letter that follows whitespace, searched in reversed text.
_WORD_START_REVERSED = re.compile(r"[^\W\d_](?=\s)")


def _bidi_cut_patterns(rtl):
    """Safe cuts of a bidirectional line, as matches in reversed text.

    Between two letters of the paragraph direction (or whitespace between
    them) every character keeps its embedding level, so each piece is one
    visual block that lays out alone as it does in the line. Joining letters
    are cut only at whitespace.
    """
    letter = rf"(?=[{_RTL_RANGES}])[^\W\d_]" if rtl else rf"(?![{_RTL_RANGES}])[^\W\d_]"
    plain = rf"(?![{_JOINING_RANGES}]){letter}"
    return re.compile(rf"{letter}(?=\s+{letter})"), re.compile(rf"{plain}(?={plain})")


_BIDI_CUTS = {rtl: _bidi_cut_patterns(rtl) for rtl in (False, True)}


class MatchFinder:
    """Literal matches as a left-to-right, non-overlapping scan from the line start finds them."""

    def __init__(self, pattern, case_sensitive=True):
        self.pattern = pattern
        self.case_sensitive = case_sensitive
        self._regex = None if case_sensitive else insensitive_pattern(pattern)
        self._replay = None

    def _search(self, text, start, end):
        """Span of the first match that fits in text[start:end], or None."""
        if self._regex is None:
            found = text.find(self.pattern, start, end)
            return None if found < 0 else (found, found + len(self.pattern))
        match = self._regex.search(text, start, end)
        return None if match is None else match.span()

    def _resume(self, text, first):
        """A position from which a scan finds the same matches ending after ``first`` as a scan from 0."""
        length = len(self.pattern)
        position = first
        # No match of the full scan straddles a position where no occurrence
        # starts in the preceding length - 1 characters; walk back over
        # overlapping occurrences ("aba" in "ababa") until one is found.
        for _ in range(_RESUME_STEPS):
            if position <= 0:
                return 0
            span = self._search(text, max(0, position - length + 1), position + length - 1)
            if span is None:
                return position
            position = span[0]
        # A long overlapping run such as "aaaa..." for "aa": replay the scan
        # up to ``first`` inside the regex engine, without per-match objects.
        if self._replay is None:
            flags = 0 if self.case_sensitive else re.IGNORECASE
            self._replay = re.compile(f"(?:({re.escape(self.pattern)})|(?s:.))*+", flags)
        match = self._replay.match(text, 0, first)
        return 0 if match.group(1) is None else match.end(1)

    def spans(self, text, first=0, last=None):
        """Yield (start, end) of the matches that intersect text[first:last]."""
        last = len(text) if last is None else min(len(text), last)
        first = max(0, first)
        if not self.pattern or first >= last:
            return
        position = self._resume(text, first)
        limit = last + len(self.pattern) - 1
        while (span := self._search(text, position, limit)) is not None:
            if span[1] > first:
                yield span
            position = span[1]


class _Units:
    """Python string index <-> UTF-16 position, which QTextLine uses."""

    __slots__ = ("_astral", "_units", "bidi", "run_edges")

    def __init__(self, text):
        ascii_text = text.isascii()
        self.bidi = not ascii_text and _RTL.search(text) is not None
        # Filled by _run_edges() for the layout kept with these units.
        self.run_edges = None
        self._astral = None
        if not ascii_text and _ASTRAL.search(text) is not None:
            self._astral = [match.start() for match in _ASTRAL.finditer(text)]
            self._units = [index + count for count, index in enumerate(self._astral)]

    def to_units(self, index):
        return index if self._astral is None else index + bisect_left(self._astral, index)

    def to_index(self, position):
        # A position inside a surrogate pair rounds up to the next character.
        return position if self._astral is None else position - bisect_left(self._units, position - 1)


def _line_layout(text, font, device, option):
    layout = QTextLayout(text, font, device)
    layout.setTextOption(option)
    layout.beginLayout()
    line = layout.createLine()
    if line.isValid():
        line.setLineWidth(1_000_000_000)
    layout.endLayout()
    return layout


def _piece_start(text, low, index):
    """A position in text[low:index + 1], near ``index``, to lay out a piece from.

    Spaces, digits, punctuation and marks take their script, and with it their
    font, from the preceding letter, which a piece starting at them lacks. So a
    piece starts at a letter, preferably one after whitespace, which also
    avoids ligatures across the cut.
    """
    window = text[low:index + 1][::-1]
    for pattern in (_WORD_START_REVERSED, _LETTER):
        match = pattern.search(window)
        if match is not None:
            return index - match.start()
    return index


def _bidi_cut(text, low, index, rtl):
    """A safe cut (see _bidi_cut_patterns) in text[low:index + 1] near ``index``, or None."""
    window = text[low:index + 1][::-1]
    for pattern in _BIDI_CUTS[rtl]:
        match = pattern.search(window)
        if match is not None:
            return index - match.start()
    return None


def _in_ligature(text, line, units, position):
    """Whether one glyph covers the characters on both sides of a cursor position, as lam-alef does."""
    index = units.to_index(position)
    if not (0 < index < len(text) and _JOINING.match(text, index - 1) and _JOINING.match(text, index)):
        return False
    # Each glyph run lists the string position where each of its glyph clusters starts.
    return not any(position in run.stringIndexes() for run in line.glyphRuns(position - 1, 2, _CLUSTER_RUNS))


def _merged(ranges):
    ranges.sort()
    merged = []
    for x1, x2 in ranges:
        if merged and x1 <= merged[-1][1] + 0.01:
            merged[-1] = (merged[-1][0], max(merged[-1][1], x2))
        else:
            merged.append((x1, x2))
    return merged


def _run_edges(text, layout, units):
    """Sorted UTF-16 positions inside the line where a glyph run or a tab starts or ends."""
    if units.run_edges is None:
        line = layout.lineAt(0)
        edges = {min(starts) for run in line.glyphRuns(-1, -1, _CLUSTER_RUNS) if (starts := run.stringIndexes())}
        for match in re.finditer("\t", text):
            position = units.to_units(match.start())
            edges.update((position, position + 1))
        size = units.to_units(len(text))
        units.run_edges = sorted(edge for edge in edges if 0 < edge < size)
    return units.run_edges


def _visual_ranges(text, layout, units, start, end):
    """x ranges of the glyphs of text[start:end] in a bidirectional single-line layout, one per visual piece.

    Inside one glyph run cursor positions place the glyphs, ligature parts
    included. At the edge of an embedded run a cursor sits on the neighbouring
    run, so a match that touches a run edge takes its pieces from glyph runs.
    Glyph runs leave out tabs and misplace part of a right-to-left ligature,
    where cursor positions are unambiguous.
    """
    line = layout.lineAt(0)
    first, last = units.to_units(start), units.to_units(end)
    # Whole graphemes, so a match that ends between a letter and its marks covers both.
    if not layout.isValidCursorPosition(first):
        first = layout.previousCursorPosition(first)
    if not layout.isValidCursorPosition(last):
        last = layout.nextCursorPosition(last)
    edges = _run_edges(text, layout, units)
    edge = bisect_left(edges, first)
    if edge == len(edges) or edges[edge] > last:
        x1, x2 = line.cursorToX(first)[0], line.cursorToX(last)[0]
        return [(min(x1, x2), max(x1, x2))]
    low, high = first, last
    while _in_ligature(text, line, units, low):
        low = layout.previousCursorPosition(low)
    while _in_ligature(text, line, units, high):
        high = layout.nextCursorPosition(high)
    cut_low = line.cursorToX(first)[0] if low < first else None
    cut_high = line.cursorToX(last)[0] if last < high else None
    ranges = []
    for run in line.glyphRuns(low, high - low, _GLYPH_RUNS):
        rect = run.boundingRect()
        x1, x2 = sorted((rect.left(), rect.right()))
        rtl = bool(run.flags() & _RIGHT_TO_LEFT_RUN)
        # Keep only the matched part of a ligature; a run's text starts on its right when right to left.
        if cut_low is not None and x1 < cut_low < x2:
            x1, x2 = (x1, cut_low) if rtl else (cut_low, x2)
        if cut_high is not None and x1 < cut_high < x2:
            x1, x2 = (cut_high, x2) if rtl else (x1, cut_high)
        ranges.append((x1, x2))
    stop = units.to_index(last)
    tab = text.find("\t", units.to_index(first), stop)
    while tab >= 0:
        # Tabs take the paragraph direction and have no glyph run.
        position = units.to_units(tab)
        x1, x2 = line.cursorToX(position)[0], line.cursorToX(position + 1)[0]
        ranges.append((min(x1, x2), max(x1, x2)))
        tab = text.find("\t", tab + 1, stop)
    if not ranges:
        # Nothing drawn, such as a lone bidi control: keep the cursor positions.
        x1, x2 = line.cursorToX(first)[0], line.cursorToX(last)[0]
        return [(min(x1, x2), max(x1, x2))]
    return _merged(ranges)


def _layout_spans(text, layout, units, finder, left, right):
    """Match spans placed by a whole-line layout of ``text``."""
    if layout.lineCount() == 0:
        return []
    if units.bidi:
        # Right-to-left runs make x positions non-monotonic in the text.
        return [span for start, end in finder.spans(text) for span in _visual_ranges(text, layout, units, start, end)
                if span[1] > left and span[0] < right]
    line = layout.lineAt(0)
    first = units.to_index(line.xToCursor(max(0.0, left), _ON_CHARACTER))
    last = units.to_index(line.xToCursor(right, _ON_CHARACTER)) + 2
    spans = []
    for start, end in finder.spans(text, first, last):
        x1 = line.cursorToX(units.to_units(start))[0]
        x2 = line.cursorToX(units.to_units(end))[0]
        if x2 < x1:
            x1, x2 = x2, x1
        if x2 > left and x1 < right:
            spans.append((x1, x2))
    return spans


def _qround(value):
    return math.floor(value + 0.5)


def paint_marks(painter, spans, x, y, height, brush, border=None, minimum=1):
    """Fill (and outline) match spans from MarkLayouts.spans() drawn at ``x``."""
    for x1, x2 in spans:
        left = x + _qround(x1)
        rect = QRect(left, y, max(minimum, x + _qround(x2) - left), height)
        painter.fillRect(rect, brush)
        if border is not None:
            painter.setPen(border)
            painter.drawRect(rect.adjusted(0, 0, -1, -1))


class MarkLayouts:
    """Bounded per-viewport layouts that place search marks between two x positions.

    Clear it whenever the font or tab stops change.
    """

    def __init__(self, device):
        self._device = device
        self._lines = OrderedDict()
        self._chars = 0
        self._long = OrderedDict()
        self._tab_distance = None
        self._finder = None

    def clear(self):
        self._lines.clear()
        self._chars = 0
        self._long.clear()
        self._tab_distance = None

    def finder(self, pattern, case_sensitive=True):
        if not pattern:
            return None
        if (self._finder is None or self._finder.pattern != pattern
                or self._finder.case_sensitive != case_sensitive):
            self._finder = MatchFinder(pattern, case_sensitive)
        return self._finder

    def spans(self, text, finder, left, right, font, option, layout=None):
        """x ranges (line coordinates) of the matches that can show between ``left`` and ``right``.

        ``layout`` may be an existing single-line layout of ``text`` with the
        same font and tab stops, such as a syntax-coloured one.
        """
        if finder is None or not text or right <= left:
            return []
        if layout is not None:
            return _layout_spans(text, layout, _Units(text), finder, left, right)
        if len(text) > SEGMENT:
            return self._long_spans(text, finder, left, right, font, option)
        return _layout_spans(text, *self._short(text, font, option), finder, left, right)

    def _short(self, text, font, option):
        entry = self._lines.get(text)
        if entry is not None:
            self._lines.move_to_end(text)
            return entry
        entry = (_line_layout(text, font, self._device, option), _Units(text))
        self._lines[text] = entry
        self._chars += len(text)
        while len(self._lines) > CACHE_LINES or self._chars > CACHE_CHARS:
            old, _ = self._lines.popitem(last=False)
            self._chars -= len(old)
        return entry

    def _checkpoints(self, text, font, option):
        """Pieces of a long line that lay out alone as in the whole line.

        Returns (indexes, xs, rtl, bidi): piece boundaries from 0 to len(text),
        the cursor x at each from one temporary whole-line layout (decreasing
        in a right-to-left paragraph), the paragraph direction and whether the
        line has right-to-left text.
        """
        entry = self._long.get(text)
        if entry is not None:
            self._long.move_to_end(text)
            return entry
        # Keep the layout referenced: a QTextLine does not own it.
        layout = _line_layout(text, font, self._device, option)
        line = layout.lineAt(0)
        units = _Units(text)
        start_x = line.cursorToX(0)[0]
        end_x = line.cursorToX(units.to_units(len(text)))[0]
        rtl = start_x > end_x
        bidi = units.bidi
        # Right-to-left tab stops are rebased and embeddings span any cut.
        cuttable = not bidi or not (_BIDI_CONTROLS.search(text) or (rtl and "\t" in text))
        indexes, xs = [0], [start_x]
        index = SEGMENT
        while cuttable and index < len(text):
            low = max(indexes[-1] + 1, index - SEGMENT // 2)
            cut = _bidi_cut(text, low, index, rtl) if bidi else _piece_start(text, low, index)
            if cut is not None:
                x, position = line.cursorToX(units.to_units(cut))
                snapped = units.to_index(position)
                if ((snapped == cut or not bidi) and snapped > indexes[-1]
                        and (x <= xs[-1] if rtl else x >= xs[-1])):
                    indexes.append(snapped)
                    xs.append(x)
            index = max(index, indexes[-1]) + SEGMENT
        indexes.append(len(text))
        xs.append(end_x)
        entry = (indexes, xs, rtl, bidi)
        self._long[text] = entry
        if len(self._long) > CACHE_LONG_LINES:
            self._long.popitem(last=False)
        return entry

    def _effective_tab_distance(self, font, option):
        # Qt rounds the distance to 26.6 fixed point and scales it for the font DPI.
        if self._tab_distance is None:
            layout = _line_layout("\tx", font, self._device, option)
            self._tab_distance = layout.lineAt(0).cursorToX(1)[0]
        return self._tab_distance

    def _piece_option(self, font, option, origin, right):
        """``option`` with tab stops where the whole line has them, for a piece drawn from ``origin``."""
        distance = self._effective_tab_distance(font, option)
        if distance <= 0:
            return option
        nominal = round(option.tabStopDistance() * 64) / 64
        # Qt multiplies tab array positions by the same DPI scale as the distance.
        scale = distance / nominal if nominal > 0 else 1.0
        first = math.floor(origin / distance) + 1
        last = math.floor(max(origin, right) / distance) + 2
        positioned = QTextOption(option)
        positioned.setTabArray([(k * distance - origin) / scale for k in range(first, last + 1)])
        return positioned

    def _long_spans(self, text, finder, left, right, font, option):
        indexes, xs, rtl, bidi = self._checkpoints(text, font, option)
        if bidi and len(indexes) == 2:
            # No safe cut: use the bounded cache's whole-line layout.
            return _layout_spans(text, *self._short(text, font, option), finder, left, right)
        # Pieces run right to left in a right-to-left paragraph; mirror x to bisect.
        keys, low, high = ([-x for x in xs], -right, -left) if rtl else (xs, left, right)
        k = max(0, bisect_right(keys, low) - 1)
        m = min(len(keys) - 1, bisect_left(keys, high, k + 1))
        start, stop = indexes[k], indexes[m]
        if start >= stop:
            return []
        # The piece's left edge: its first character, or its last when right to left.
        origin = xs[m] if rtl else xs[k]
        piece = text[start:stop]
        piece_option = self._piece_option(font, option, origin, right) if "\t" in piece else option
        if bidi:
            piece_option = QTextOption(piece_option)
            piece_option.setTextDirection(Qt.LayoutDirection.RightToLeft if rtl else Qt.LayoutDirection.LeftToRight)
        layout = _line_layout(piece, font, self._device, piece_option)
        line = layout.lineAt(0)
        units = _Units(piece)
        if units.bidi:
            first, last = start, stop
        else:
            first = start + units.to_index(line.xToCursor(max(0.0, left - origin), _ON_CHARACTER))
            last = start + units.to_index(line.xToCursor(right - origin, _ON_CHARACTER)) + 2
        # Edges outside the piece lie beyond [left, right]; keep them off screen.
        before, after = (right + 2, left - 2) if rtl else (left - 2, right + 2)
        spans = []
        for begin, end in finder.spans(text, first, last):
            if units.bidi:
                ranges = [(origin + x1, origin + x2) for x1, x2 in
                          _visual_ranges(piece, layout, units, max(begin, start) - start, min(end, stop) - start)]
                # A cut lies between letters of the paragraph direction, at the piece's edge.
                if begin < start:
                    ranges.append(tuple(sorted((xs[k], before))))
                if end > stop:
                    ranges.append(tuple(sorted((xs[m], after))))
                spans.extend(span for span in _merged(ranges) if span[1] > left and span[0] < right)
                continue
            x1 = origin + line.cursorToX(units.to_units(begin - start))[0] if begin >= start else before
            x2 = origin + line.cursorToX(units.to_units(end - start))[0] if end <= stop else after
            if x2 < x1:
                x1, x2 = x2, x1
            if x2 > left and x1 < right:
                spans.append((x1, x2))
        return spans
