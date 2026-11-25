"""Search marks: windowed matching, one layout per line and visible-only painting."""

import math
import os
import re
from itertools import accumulate

import pytest
from gavi_desktop import app as app_module
from gavi_desktop import edit_canvas as canvas_module
from gavi_desktop import match_marks
from gavi_desktop.app import Viewer
from gavi_desktop.edit_canvas import EditCanvas
from gavi_desktop.edit_page import EditLine, EditPage
from gavi_desktop.editing import Selection
from gavi_desktop.match_marks import MarkLayouts, MatchFinder
from gavi_desktop.model import Page
from gavi_desktop.syntax import KEYWORD
from gavi_desktop.text_geometry import tab_text_option
from gavi_desktop.theme import get_theme
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QImage,
    QInputMethodEvent,
    QPainter,
    QTextCharFormat,
    QTextLayout,
)
from PySide6.QtWidgets import QApplication, QWidget

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def qt_app():
    return QApplication.instance() or QApplication([])


def full_scan(text, pattern, case_sensitive=True):
    """The previous whole-line scan: greedy, non-overlapping, from the line start."""
    if not case_sensitive:
        return [match.span() for match in re.compile(re.escape(pattern), re.IGNORECASE).finditer(text)]
    spans, position = [], 0
    while (found := text.find(pattern, position)) >= 0:
        spans.append((found, found + len(pattern)))
        position = found + len(pattern)
    return spans


class ReferenceX:
    """x of each Python string boundary in one full layout of ``text``, computed on demand."""

    def __init__(self, widget, text, option):
        self._layout = QTextLayout(text, widget.font(), widget)
        self._layout.setTextOption(option)
        self._layout.beginLayout()
        self._layout.createLine().setLineWidth(1_000_000_000)
        self._layout.endLayout()
        self._units = list(accumulate((2 if ord(char) > 0xFFFF else 1 for char in text), initial=0))
        self._x = {}

    @property
    def width(self):
        """The line's width; a line that ends with a right-to-left run ends left of it."""
        return self._layout.lineAt(0).naturalTextWidth()

    def __getitem__(self, index):
        position = self._units[index]
        if position not in self._x:
            self._x[position] = self._layout.lineAt(0).cursorToX(position)[0]
        return self._x[position]


def visible_spans(text, pattern, xs, left, right, case_sensitive=True):
    """Cursor edges of each match; only where no match touches a bidi run edge (see painted_pieces)."""
    spans = [tuple(sorted((xs[start], xs[end]))) for start, end in full_scan(text, pattern, case_sensitive)]
    return [(x1, x2) for x1, x2 in spans if x2 > left and x1 < right]


def require_arabic_font(text):
    """Skip Arabic text without a font that has Arabic letters: Qt then lays it out in boxes of no real width."""
    if re.search("[\u0600-\u06ff]", text) and not any(
            QFontDatabase.WritingSystem.Arabic in QFontDatabase.writingSystems(family)
            for family in QFontDatabase.families()):
        pytest.skip("needs a font with Arabic letters")


def painted_pieces(widget, text, option, matches, left, right):
    """[x1, x2) pixel runs where Qt paints a selection of each (start, end) of ``matches`` from ``left``.

    Unlike cursor positions, a selection covers the selected characters'
    glyphs in each bidi run (Qt splits part of a right-to-left ligature on
    the wrong side). Each match gets its own colour; one colour's run is one
    visual piece.
    """
    layout = QTextLayout(text, widget.font(), widget)
    layout.setTextOption(option)
    layout.beginLayout()
    layout.createLine().setLineWidth(1_000_000_000)
    layout.endLayout()
    units = list(accumulate((2 if ord(char) > 0xFFFF else 1 for char in text), initial=0))
    selections = []
    for number, (start, end) in enumerate(matches, 1):
        selection = QTextLayout.FormatRange()
        selection.start, selection.length = units[start], units[end] - units[start]
        selection_format = QTextCharFormat()
        selection_format.setBackground(QColor.fromRgb(number))
        selection.format = selection_format
        selections.append(selection)
    image = QImage(int(right - left), 4, QImage.Format.Format_RGB32)
    image.fill(0)
    painter = QPainter(image)
    painter.setPen(QColor(0, 0, 0, 0))
    layout.draw(painter, QPointF(-left, 0), selections)
    painter.end()
    runs = []
    for column in range(image.width()):
        number = image.pixel(column, 2) & 0xFFFFFF
        if number and runs and runs[-1][2] == number and runs[-1][1] == left + column:
            runs[-1][1] += 1
        elif number:
            runs.append([left + column, left + column + 1, number])
    return [(x1, x2) for x1, x2, _ in runs]


def assert_painted(widget, text, option, matches, spans, left, right):
    """Mark spans between ``left`` and ``right`` lie within a pixel of the painted selection pieces.

    Edges of a long line's mark beyond the painted piece may be parked
    outside the window, so both sides are clipped to it.
    """
    right = left + int(right - left)
    clipped = [(max(x1, left), min(x2, right)) for x1, x2 in sorted(spans)]
    clipped = [(x1, x2) for x1, x2 in clipped if x2 - x1 >= 1 and x2 > left + 1 and x1 < right - 1]
    expected = [(x1, x2) for x1, x2 in painted_pieces(widget, text, option, matches, left, right)
                if x2 - x1 >= 1 and x2 > left + 1 and x1 < right - 1]
    assert len(clipped) == len(expected), (left, clipped, expected)
    for (x1, x2), (e1, e2) in zip(clipped, expected):
        assert x1 == pytest.approx(e1, abs=1) and x2 == pytest.approx(e2, abs=1), (left, clipped, expected)


def record_marks(monkeypatch, module):
    drawn = []
    original = module.paint_marks

    def recorder(painter, spans, x, y, height, brush, border=None, minimum=1):
        drawn.append({"spans": list(spans), "x": x, "y": y, "border": border, "minimum": minimum})
        return original(painter, spans, x, y, height, brush, border, minimum)

    monkeypatch.setattr(module, "paint_marks", recorder)
    return drawn


def count_layouts(monkeypatch):
    built = []

    class CountingLayout(QTextLayout):
        def __init__(self, text, *args):
            built.append(text)
            super().__init__(text, *args)

    monkeypatch.setattr(match_marks, "QTextLayout", CountingLayout)
    return built


def count_measurements(monkeypatch, module):
    measured = []
    original = module.text_advance

    def counting(metrics, text, option):
        measured.append(len(text))
        return original(metrics, text, option)

    monkeypatch.setattr(module, "text_advance", counting)
    return measured


def all_spans(drawn):
    return [span for call in drawn for span in call["spans"]]


def show_viewer(app, text, width):
    viewer = Viewer()
    viewer.resize(width + 40, 160)
    viewer.show()
    viewer.set_file_size(len(text.encode("utf-8")))
    viewer.show_page(Page(0, (text,), len(text.encode("utf-8")), False, True))
    app.processEvents()
    viewer.resize(width + viewer.width() - viewer.viewport().width(), 160)
    app.processEvents()
    viewer.refresh_layout()
    return viewer


def show_canvas(app, text, width):
    canvas = EditCanvas()
    canvas.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    canvas.resize(width + 40, 160)
    canvas.show()
    offsets = tuple(accumulate((len(char.encode("utf-8")) for char in text), initial=0))
    canvas.show_edit_page(EditPage(0, (EditLine(text, offsets, False),), offsets[-1], True), Selection(0, 0), offsets[-1])
    app.processEvents()
    canvas.resize(width + canvas.width() - canvas.viewport().width(), 160)
    app.processEvents()
    return canvas


def viewer_window(viewer):
    """Painted text columns in line coordinates for a full repaint."""
    hscroll = viewer.horizontalScrollBar().value()
    return hscroll - 8, viewer.viewport().width() - viewer.text_origin() + hscroll


def canvas_window(canvas):
    hscroll = canvas.horizontalScrollBar().value()
    return hscroll, canvas.viewport().width() - canvas.text_origin() + hscroll


TEXTS = ["aaaaaaa", "abababab", "xxabaabaxaba", "AaAaaAaA", "가나가나가나", "😀a😀a😀a", "a\tb\ta\t", "a"]
PATTERNS = [("a", True), ("aa", True), ("aba", True), ("Aa", False), ("aA", False), ("가나", True),
            ("😀a", True), ("A", False), ("\t", True), ("aaa", False)]


@pytest.mark.parametrize("text", TEXTS)
@pytest.mark.parametrize("pattern,case_sensitive", PATTERNS)
def test_window_matches_equal_the_whole_line_scan(text, pattern, case_sensitive):
    finder = MatchFinder(pattern, case_sensitive)
    full = full_scan(text, pattern, case_sensitive)
    for first in range(len(text) + 1):
        for last in range(first + 1, len(text) + 3):
            expected = [span for span in full if span[1] > first and span[0] < last]
            assert list(finder.spans(text, first, last)) == expected, (first, last)


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_overlapping_run_resumes_without_visiting_every_match(case_sensitive):
    # One million overlapping occurrences of "aa": the walk-back gives up and
    # the scan is replayed in the regex engine, then only the window is visited.
    text = "a" * 1_000_001 + "b"
    finder = MatchFinder("aa" if case_sensitive else "AA", case_sensitive)
    calls = []
    search = finder._search
    finder._search = lambda *args: calls.append(args) or search(*args)
    spans = list(finder.spans(text, 600_001, 600_011))
    assert spans == [(start, start + 2) for start in range(600_000, 600_011, 2)]
    assert len(calls) <= match_marks._RESUME_STEPS + len(spans) + 1
    # The end of the run keeps the scan's alignment too.
    assert list(finder.spans(text, 999_999, 1_000_002)) == [(999_998, 1_000_000)]


def test_window_of_single_character_matches_visits_only_the_window():
    text = "a" * 1_000_000
    finder = MatchFinder("a")
    calls = []
    search = finder._search
    finder._search = lambda *args: calls.append(args) or search(*args)
    assert list(finder.spans(text, 999_990, 2_000_000)) == [(i, i + 1) for i in range(999_990, 1_000_000)]
    assert len(calls) <= 12


@pytest.mark.parametrize("text,pattern,case_sensitive", [
    ("ab\tcd ef\tgh AVAV To\tx" * 3, "AV", True),
    ("가나다 abc 漢字\t가나" * 3, "가나", True),
    ("x😀y😀z\tX😀Y" * 4, "😀y", False),
    ("\t\tab\tAB" * 5, "ab", False),
])
def test_mark_x_positions_follow_the_line_layout(qt_app, text, pattern, case_sensitive):
    widget = QWidget()
    try:
        option = tab_text_option(widget, 4)
        marks = MarkLayouts(widget)
        finder = marks.finder(pattern, case_sensitive)
        xs = ReferenceX(widget, text, option)
        spans = marks.spans(text, finder, -10.0, xs[-1] + 10, widget.font(), option)
        assert spans == visible_spans(text, pattern, xs, -10.0, xs[-1] + 10, case_sensitive)
        assert spans
        # Prefix measurement (the old method) agrees up to kerning across the cut.
        metrics = widget.fontMetrics()
        for (start, end), (x1, x2) in zip(full_scan(text, pattern, case_sensitive), spans):
            assert abs(app_module.text_advance(metrics, text[:start], option) - x1) <= 2
            assert abs(app_module.text_advance(metrics, text[:end], option) - x2) <= 2
    finally:
        widget.deleteLater()


@pytest.mark.parametrize("text,pattern,case_sensitive", [
    ("ab\tcd ef\tgh AVAV To\tx " * 12, "AV", True),
    ("가나다 abc 漢字\t가나" * 12, "나", True),
    ("x😀y😀z\tX😀Y" * 16, "😀y", False),
    ("\t\tab\tAB" * 24, "ab", False),
    ("word" * 80, "dw", True),
])
def test_long_line_checkpoints_place_marks_like_the_whole_layout(qt_app, monkeypatch, text, pattern, case_sensitive):
    widget = QWidget()
    try:
        option = tab_text_option(widget, 4)
        xs = ReferenceX(widget, text, option)
        monkeypatch.setattr(match_marks, "SEGMENT", 16)
        built = count_layouts(monkeypatch)
        marks = MarkLayouts(widget)
        finder = marks.finder(pattern, case_sensitive)
        width = xs[-1]
        # The checkpoints come from one temporary whole-line layout.
        marks.spans(text, finder, 0.0, 1.0, widget.font(), option)
        assert built[0] == text
        for left in (0.0, width / 7, width / 3, width / 2, width - 120, width - 30):
            right = left + 90
            built.clear()
            spans = marks.spans(text, finder, left, right, widget.font(), option)
            expected = visible_spans(text, pattern, xs, left, right, case_sensitive)
            assert len(spans) == len(expected), left
            for (x1, x2), (e1, e2) in zip(spans, expected):
                # Edges beyond the painted piece are parked just outside the window.
                assert x1 == pytest.approx(e1, abs=1) or (e1 <= left and x1 <= left)
                assert x2 == pytest.approx(e2, abs=1) or (e2 >= right and x2 >= right)
            # Only the painted piece is laid out once the checkpoints exist.
            assert all(len(piece) < len(text) for piece in built if piece != "\tx")
    finally:
        widget.deleteLater()


@pytest.mark.parametrize("width", [598, 160])
def test_read_view_marks_only_visible_matches_of_a_long_line(qt_app, monkeypatch, width):
    text = "a" * 2048
    viewer = show_viewer(qt_app, text, width)
    try:
        assert viewer.viewport().width() == width
        drawn = record_marks(monkeypatch, app_module)
        built = count_layouts(monkeypatch)
        measured = count_measurements(monkeypatch, app_module)
        viewer.set_highlight_pattern("a")
        viewer.viewport().repaint()
        xs = ReferenceX(viewer, text, viewer._tab_option)
        left, right = viewer_window(viewer)
        spans = all_spans(drawn)
        assert spans == visible_spans(text, "a", xs, left, right)
        assert spans[0][0] == 0 and len(spans) < 2048
        # One layout for the line and no prefix measurement per match.
        assert built == [text] and measured == []
        assert drawn[0]["minimum"] == 2 and drawn[0]["border"] is None

        drawn.clear()
        viewer.viewport().repaint()
        assert all_spans(drawn) == spans and built == [text]

        bar = viewer.horizontalScrollBar()
        assert bar.maximum() > 0
        bar.setValue(bar.maximum())
        drawn.clear()
        viewer.viewport().repaint()
        left, right = viewer_window(viewer)
        spans = all_spans(drawn)
        assert spans == visible_spans(text, "a", xs, left, right)
        assert spans[-1][1] == xs[-1] and len(spans) < 2048
        assert built == [text] and measured == []
    finally:
        viewer.close()
        qt_app.processEvents()


@pytest.mark.parametrize("width", [598, 160])
def test_edit_view_marks_only_visible_matches_of_a_long_row(qt_app, monkeypatch, width):
    text = "a" * 2048
    canvas = show_canvas(qt_app, text, width)
    try:
        assert canvas.viewport().width() == width
        drawn = record_marks(monkeypatch, canvas_module)
        built = count_layouts(monkeypatch)
        measured = count_measurements(monkeypatch, canvas_module)
        canvas.set_highlight_pattern("a")
        canvas.viewport().repaint()
        xs = ReferenceX(canvas, text, canvas._tab_option)
        left, right = canvas_window(canvas)
        spans = all_spans(drawn)
        assert spans == visible_spans(text, "a", xs, left, right)
        assert spans[0][0] == 0 and len(spans) < 2048
        assert built == [text] and measured == []

        bar = canvas.horizontalScrollBar()
        bar.setValue(bar.maximum())
        drawn.clear()
        canvas.viewport().repaint()
        left, right = canvas_window(canvas)
        spans = all_spans(drawn)
        assert spans == visible_spans(text, "a", xs, left, right)
        assert spans[-1][1] == xs[-1]
        assert built == [text] and measured == []
    finally:
        canvas.close()
        qt_app.processEvents()


@pytest.mark.parametrize("view", ["read", "edit"])
def test_scrolled_marks_keep_case_tab_and_utf16_positions(qt_app, monkeypatch, view):
    text = "Ab\t가나😀ab x" * 120
    widget = show_viewer(qt_app, text, 300) if view == "read" else show_canvas(qt_app, text, 300)
    module = app_module if view == "read" else canvas_module
    window = viewer_window if view == "read" else canvas_window
    try:
        drawn = record_marks(monkeypatch, module)
        widget.set_highlight_pattern("aB", case_sensitive=False)
        xs = ReferenceX(widget, text, widget._tab_option)
        bar = widget.horizontalScrollBar()
        for value in (0, bar.maximum() // 3, bar.maximum() // 2, bar.maximum()):
            bar.setValue(value)
            drawn.clear()
            widget.viewport().repaint()
            left, right = window(widget)
            spans = all_spans(drawn)
            assert spans == visible_spans(text, "aB", xs, left, right, case_sensitive=False)
            assert spans
            assert {call["x"] for call in drawn} == {widget.text_origin() - value}
        widget.set_highlight_pattern("aB", case_sensitive=True)
        drawn.clear()
        widget.viewport().repaint()
        assert all_spans(drawn) == []
    finally:
        widget.close()
        qt_app.processEvents()


def show_whole_line(app, widget, text):
    """Widen ``widget`` so its viewport paints all of ``text``, whatever the font and tab stops."""
    end = math.ceil(ReferenceX(widget, text, widget._tab_option)[len(text)])
    widget.resize(widget.width() - widget.viewport().width() + widget.text_origin() + end + 16, widget.height())
    app.processEvents()


@pytest.mark.parametrize("view", ["read", "edit"])
def test_mark_layouts_follow_tab_and_font_changes(qt_app, monkeypatch, view):
    text = "\tb"
    widget = show_viewer(qt_app, text, 300) if view == "read" else show_canvas(qt_app, text, 300)
    module = app_module if view == "read" else canvas_module
    try:
        drawn = record_marks(monkeypatch, module)
        widget.set_highlight_pattern("b")
        widget.viewport().repaint()
        before = all_spans(drawn)[0][0]
        assert before == pytest.approx(ReferenceX(widget, text, widget._tab_option)[1])
        assert widget.set_tab_width(8)
        assert not widget._marks._lines
        # Wider tab stops and a larger font can push "b" past a 300-pixel viewport.
        show_whole_line(qt_app, widget, text)
        drawn.clear()
        widget.viewport().repaint()
        after = all_spans(drawn)[0][0]
        assert after == pytest.approx(ReferenceX(widget, text, widget._tab_option)[1])
        assert after > before
        font = QFont(widget.font())
        font.setPointSizeF(font.pointSizeF() * 2)
        widget.apply_font(font)
        show_whole_line(qt_app, widget, text)
        drawn.clear()
        widget.viewport().repaint()
        assert all_spans(drawn)[0][0] == pytest.approx(ReferenceX(widget, text, widget._tab_option)[1])
        assert all_spans(drawn)[0][0] > after
        widget.set_highlight_pattern("")
        assert not widget._marks._lines
        drawn.clear()
        widget.viewport().repaint()
        assert drawn == []
    finally:
        widget.close()
        qt_app.processEvents()


class ReadSpans:
    def line_ranges(self, start, line):
        return [(0, 1, KEYWORD)]


class EditSyntax:
    valid = True

    def __init__(self, revision):
        self.current = revision

    def line_ranges(self, offset, text):
        return [(0, 1, KEYWORD)]


@pytest.mark.parametrize("view", ["read", "edit"])
def test_marks_reuse_syntax_layouts_with_their_own_keys(qt_app, monkeypatch, view):
    text = "abc abc abc"
    if view == "read":
        widget = Viewer()
        widget.resize(400, 120)
        widget.show()
        widget.set_file_size(len(text))
        widget.show_page(Page(0, (text,), len(text), False, True, line_starts=(0,)))
        widget.set_syntax(ReadSpans())
        key = (0, text)
    else:
        widget = show_canvas(qt_app, text, 360)
        widget.set_syntax(EditSyntax(widget.page.revision))
        key = (text, ((0, 1, KEYWORD),))
    widget.apply_theme(get_theme("dark"))
    module = app_module if view == "read" else canvas_module
    try:
        qt_app.processEvents()
        drawn = record_marks(monkeypatch, module)
        built = count_layouts(monkeypatch)
        widget.set_highlight_pattern("abc")
        widget.viewport().repaint()
        assert key in widget._color_layouts
        assert built == []
        xs = ReferenceX(widget, text, widget._tab_option)
        assert all_spans(drawn) == [(xs[0], xs[3]), (xs[4], xs[7]), (xs[8], xs[11])]
        assert drawn[0]["border"] == get_theme("dark").match_border_color
    finally:
        widget.close()
        qt_app.processEvents()


def test_composing_row_has_no_marks_but_other_rows_keep_them(qt_app, monkeypatch):
    canvas = EditCanvas()
    canvas.resize(400, 120)
    canvas.show()
    lines = (EditLine("abab", (0, 1, 2, 3, 4), False), EditLine("abab", (5, 6, 7, 8, 9), False))
    canvas.show_edit_page(EditPage(0, lines, 9, True), Selection(2, 2), 9)
    canvas.setFocus()
    qt_app.processEvents()
    try:
        drawn = record_marks(monkeypatch, canvas_module)
        canvas.set_highlight_pattern("ab")
        qt_app.sendEvent(canvas, QInputMethodEvent("x", []))
        assert canvas._composition_layout()[0] == 0
        drawn.clear()
        canvas.viewport().repaint()
        assert [call["y"] for call in drawn] == [canvas.line_height()]
        assert len(drawn[0]["spans"]) == 2
    finally:
        canvas.close()
        qt_app.processEvents()


def test_long_read_line_lays_out_only_the_painted_piece(qt_app, monkeypatch):
    text = ("lorem ipsum\tdolor " * 4000)[:70_000]
    viewer = show_viewer(qt_app, text, 400)
    try:
        drawn = record_marks(monkeypatch, app_module)
        built = count_layouts(monkeypatch)
        viewer.set_highlight_pattern("or")
        viewer.viewport().repaint()
        # One temporary whole-line layout for the checkpoints, then a piece.
        assert built[0] == text and len(built[-1]) < 3 * match_marks.SEGMENT
        assert not viewer._marks._lines
        xs = ReferenceX(viewer, text, viewer._tab_option)
        bar = viewer.horizontalScrollBar()
        for value in (bar.maximum() // 2, bar.maximum()):
            bar.setValue(value)
            built.clear()
            drawn.clear()
            viewer.viewport().repaint()
            assert all(len(piece) < 3 * match_marks.SEGMENT for piece in built)
            left, right = viewer_window(viewer)
            spans = all_spans(drawn)
            expected = visible_spans(text, "or", xs, left, right)
            assert len(spans) == len(expected) > 0
            for (x1, x2), (e1, e2) in zip(spans, expected):
                assert x1 == pytest.approx(e1, abs=1) or (e1 <= left and x1 <= left)
                assert x2 == pytest.approx(e2, abs=1) or (e2 >= right and x2 >= right)
    finally:
        viewer.close()
        qt_app.processEvents()


ALEF, SHIN, BET = chr(0x5D0), chr(0x5E9), chr(0x5D1)
ARABIC_WORD = "".join(map(chr, (0x633, 0x644, 0x627, 0x645)))


@pytest.mark.parametrize("index", [8, 5000, 9991])
def test_long_right_to_left_line_keeps_its_visible_match(qt_app, index):
    # A 10,000-letter Hebrew line without spaces and one match near either end.
    widget = QWidget()
    try:
        if "Arial" in QFontDatabase.families():
            widget.setFont(QFont("Arial", 12))
        text = ALEF * index + SHIN + ALEF * (9999 - index)
        option = tab_text_option(widget, 4)
        xs = ReferenceX(widget, text, option)
        expected = tuple(sorted((xs[index], xs[index + 1])))
        assert xs[0] > xs[len(text)]
        marks = MarkLayouts(widget)
        finder = marks.finder(SHIN)
        left, right = expected[0] - 30, expected[1] + 30
        assert marks.spans(text, finder, left, right, widget.font(), option) == [expected]
        # Pieces, not the whole line, are laid out per paint.
        assert len(marks._long[text][0]) > 3 and not marks._lines
        assert marks.spans(text, finder, expected[1] + 5, expected[1] + 90, widget.font(), option) == []
    finally:
        widget.deleteLater()


BIDI_LINES = [
    # Right-to-left paragraph: Hebrew words with Latin words and numbers.
    (f"{ALEF}{BET}{SHIN} abc 123 {SHIN}{ALEF} " * 40, SHIN, True),
    (f"{ALEF}{BET}{SHIN}{ALEF}{SHIN}abc{SHIN}{BET}" * 40, "abc", True),
    # Left-to-right paragraph with right-to-left words.
    (f"abc {ALEF}{BET}{SHIN} de {ARABIC_WORD} 42, xy " * 30, BET + SHIN, True),
    (f"Word {ARABIC_WORD} {ARABIC_WORD} word " * 30, "WORD", False),
    # Joining Arabic letters without spaces leave no safe cut.
    (ARABIC_WORD * 120, ARABIC_WORD[1:3], True),
    # Matches that end, start or straddle an embedded run, and tabs.
    (f"{ALEF}{BET}{SHIN} abc MATCH {ALEF}{BET}{SHIN} MATCH xy " * 20, "MATCH", True),
    (f"{ALEF}{BET}{SHIN} abc {ALEF}{BET}{SHIN} x " * 30, f"c {ALEF}", True),
    (f"abc\t{ALEF}{BET}{SHIN}\tde " * 30, "\t", True),
]


@pytest.mark.parametrize("text,pattern,case_sensitive", BIDI_LINES)
def test_long_bidirectional_lines_mark_the_painted_characters(qt_app, monkeypatch, text, pattern, case_sensitive):
    require_arabic_font(text)
    widget = QWidget()
    try:
        option = tab_text_option(widget, 4)
        xs = ReferenceX(widget, text, option)
        monkeypatch.setattr(match_marks, "SEGMENT", 24)
        marks = MarkLayouts(widget)
        finder = marks.finder(pattern, case_sensitive)
        width = xs.width
        matches = full_scan(text, pattern, case_sensitive)
        for left in (-5.0, 3.0, width / 5, width / 2, width - 150, width - 60):
            right = left + 120
            spans = marks.spans(text, finder, left, right, widget.font(), option)
            assert_painted(widget, text, option, matches, spans, left, right)
    finally:
        widget.deleteLater()


@pytest.mark.parametrize("text,pattern", [
    ((f"{ALEF}{BET}{SHIN} " * 1500)[:6000], SHIN),
    ((f"abc {ALEF}{BET}{SHIN} de " * 700)[:6000], BET + SHIN),
])
def test_read_view_marks_long_bidirectional_line_at_both_ends(qt_app, monkeypatch, text, pattern):
    viewer = show_viewer(qt_app, text, 320)
    try:
        drawn = record_marks(monkeypatch, app_module)
        viewer.set_highlight_pattern(pattern)
        bar = viewer.horizontalScrollBar()
        for value in (0, bar.maximum()):
            bar.setValue(value)
            drawn.clear()
            viewer.viewport().repaint()
            left, right = viewer_window(viewer)
            spans = all_spans(drawn)
            assert spans
            assert_painted(viewer, text, viewer._tab_option, full_scan(text, pattern), spans, left, right)
    finally:
        viewer.close()
        qt_app.processEvents()


HEBREW = ALEF + BET + SHIN
BIDI_SHORT_LINES = [
    # Right-to-left paragraph: the match ends, starts or lies inside a left-to-right run.
    (f"{HEBREW} abc MATCH {HEBREW} q", "MATCH"),
    (f"{HEBREW} MATCH abc {HEBREW} q", "MATCH"),
    (f"{HEBREW} abc MATCH de {HEBREW} q", "MATCH"),
    # Left-to-right paragraph: the match ends a right-to-left run.
    (f"abc {HEBREW} de", BET + SHIN),
    # One match, two visual pieces with other characters between them.
    (f"{HEBREW} abc {HEBREW} x", f"c {ALEF}"),
    (f"q {HEBREW} abc {BET}{SHIN} x", f"{SHIN} a"),
    # Tabs (no glyph run), trailing and inner spaces, numbers, astral characters.
    (f"{HEBREW}\tabc\t{HEBREW}", "\t"),
    (f"abc\t{HEBREW}\tde", "\t"),
    (f"{HEBREW} abc\t{HEBREW}", "c\t"),
    (f"{HEBREW}\t\tabc", "\t\t"),
    (f"{HEBREW} abc   ", " "),
    (f"{HEBREW} 123 {HEBREW}", "12"),
    (f"{HEBREW} \U0001F600a {HEBREW}", "\U0001F600a"),
    # An explicit embedding, a letter with its combining mark and a whole lam-alef ligature.
    (f"a\u202b{HEBREW} bc\u202c d", "bc"),
    (f"{HEBREW}a\u0301b {HEBREW}", "a\u0301"),
    (f"{ARABIC_WORD} abc {ARABIC_WORD}", ARABIC_WORD[1:3]),
]


@pytest.mark.parametrize("text,pattern", BIDI_SHORT_LINES)
def test_bidirectional_marks_cover_the_painted_characters(qt_app, text, pattern):
    require_arabic_font(text)
    widget = QWidget()
    try:
        option = tab_text_option(widget, 4)
        xs = ReferenceX(widget, text, option)
        left, right = -5.0, xs.width + 5
        marks = MarkLayouts(widget)
        spans = marks.spans(text, marks.finder(pattern), left, right, widget.font(), option)
        assert_painted(widget, text, option, full_scan(text, pattern), spans, left, right)
    finally:
        widget.deleteLater()


def test_part_of_a_grapheme_marks_the_whole_grapheme(qt_app):
    text = f"{HEBREW}a\u0301b {HEBREW}"
    widget = QWidget()
    try:
        option = tab_text_option(widget, 4)
        marks = MarkLayouts(widget)
        whole = marks.spans(text, marks.finder("a\u0301"), -5.0, 1000.0, widget.font(), option)
        assert marks.spans(text, marks.finder("a"), -5.0, 1000.0, widget.font(), option) == whole
        assert marks.spans(text, marks.finder("\u0301b"), -5.0, 1000.0, widget.font(), option)[0][0] == whole[0][0]
    finally:
        widget.deleteLater()


SEEN, LAM, ALEF_AR, MEEM = ARABIC_WORD


@pytest.mark.parametrize("text", [f"x {ARABIC_WORD} {ARABIC_WORD}", f"{ARABIC_WORD} abc {ARABIC_WORD}"],
                         ids=["left-to-right", "right-to-left"])
def test_part_of_a_right_to_left_ligature_marks_its_own_side(qt_app, text):
    # Lam-alef is one glyph; lam, read first, is its right half.
    require_arabic_font(text)
    widget = QWidget()
    try:
        if "Arial" in QFontDatabase.families():
            widget.setFont(QFont("Arial", 12))
        option = tab_text_option(widget, 4)
        xs = ReferenceX(widget, text, option)
        left, right = -5.0, xs.width + 5
        marks = MarkLayouts(widget)
        expected = {LAM: [], ALEF_AR: [], LAM + ALEF_AR: [], ALEF_AR + MEEM: [], SEEN + LAM: []}
        for word, _ in full_scan(text, ARABIC_WORD):
            seen, ligature, meem = (painted_pieces(widget, text, option, [(word + start, word + end)], left, right)[0]
                                    for start, end in ((0, 1), (1, 3), (3, 4)))
            # A cursor inside the ligature glyph is unambiguous.
            middle = xs[word + 2]
            assert ligature[0] < middle < ligature[1]
            expected[LAM].append((middle, ligature[1]))
            expected[ALEF_AR].append((ligature[0], middle))
            expected[LAM + ALEF_AR].append(ligature)
            expected[ALEF_AR + MEEM].append((meem[0], middle))
            expected[SEEN + LAM].append((middle, seen[1]))
        for pattern, pieces in expected.items():
            spans = sorted(marks.spans(text, marks.finder(pattern), left, right, widget.font(), option))
            assert len(spans) == len(pieces) == 2, pattern
            for (x1, x2), (e1, e2) in zip(spans, sorted(pieces)):
                assert x1 == pytest.approx(e1, abs=1) and x2 == pytest.approx(e2, abs=1), (pattern, spans, pieces)
    finally:
        widget.deleteLater()


def test_long_line_pieces_mark_ligature_parts_like_the_whole_line(qt_app, monkeypatch):
    text = f"{ARABIC_WORD} " * 200
    require_arabic_font(text)
    widget = QWidget()
    try:
        if "Arial" in QFontDatabase.families():
            widget.setFont(QFont("Arial", 12))
        option = tab_text_option(widget, 4)
        xs = ReferenceX(widget, text, option)
        width = xs.width
        patterns = (LAM, ALEF_AR, ALEF_AR + MEEM, SEEN + LAM)
        whole = MarkLayouts(widget)
        expected = {pattern: whole.spans(text, whole.finder(pattern), -5.0, width + 5, widget.font(), option)
                    for pattern in patterns}
        monkeypatch.setattr(match_marks, "SEGMENT", 24)
        marks = MarkLayouts(widget)
        for left in (-5.0, width / 3, width - 60):
            right = left + 120
            for pattern in patterns:
                spans = marks.spans(text, marks.finder(pattern), left, right, widget.font(), option)
                # Right to left with cuts at spaces: pieces, not the whole line, are laid out.
                assert len(marks._long[text][0]) > 3 and not marks._lines
                clipped = [(max(x1, left), min(x2, right)) for x1, x2 in sorted(spans)]
                want = sorted((max(x1, left), min(x2, right)) for x1, x2 in expected[pattern]
                              if x2 > left and x1 < right)
                assert len(clipped) == len(want), (pattern, left, clipped, want)
                for (x1, x2), (w1, w2) in zip(clipped, want):
                    assert x1 == pytest.approx(w1, abs=1) and x2 == pytest.approx(w2, abs=1), (pattern, left)
    finally:
        widget.deleteLater()


def differing_columns(image, other, left):
    """[first, last] runs of pixel columns from ``left`` where two renderings differ."""
    runs = []
    for x in range(left, image.width()):
        if any(image.pixel(x, y) != other.pixel(x, y) for y in range(image.height())):
            if runs and runs[-1][1] == x - 1:
                runs[-1][1] = x
            else:
                runs.append([x, x])
    return runs


HEBREW_WORD = ALEF + BET + SHIN
LONG_DRAWN_LINES = [
    # Over 4096 characters without tabs: QPainter.drawText draws these, not QStaticText.
    f"{HEBREW_WORD} abc MATCH de " + f"{HEBREW_WORD} abc 123 de " * 400 + f"xy MATCH de {HEBREW_WORD}",
    "abc MATCH de " + "abc 123 de " * 500 + "xy MATCH de",
]


@pytest.mark.parametrize("text", LONG_DRAWN_LINES, ids=["right-to-left-first", "left-to-right"])
def test_read_view_draws_long_lines_under_their_marks(qt_app, text):
    # In a fixed-pitch font, swapping the matched letters changes only their own pixels.
    family = next((name for name in ("Consolas", "Courier New") if name in QFontDatabase.families()), None)
    if family is None or not QFontDatabase.isFixedPitch(family):
        pytest.skip("needs a fixed-pitch font")
    viewer = Viewer()
    try:
        viewer.setFont(QFont(family, 11))
        viewer.resize(640, 80)
        viewer.show()
        viewer.set_file_size(len(text.encode("utf-8")))
        qt_app.processEvents()

        def grab(line, pattern, value):
            viewer.set_highlight_pattern(pattern)
            viewer.show_page(Page(0, (line,), len(line.encode("utf-8")), False, True))
            viewer.horizontalScrollBar().setValue(value)
            qt_app.processEvents()
            return viewer.viewport().grab().toImage()

        grab(text, "", 0)
        bar = viewer.horizontalScrollBar()
        assert bar.maximum() > 0
        for value in (0, bar.maximum()):
            plain = grab(text, "", value)
            left = viewer.text_origin() - 8
            glyphs = differing_columns(plain, grab(text.replace("MATCH", "NBUDI"), "", value), left)
            marks = differing_columns(plain, grab(text, "MATCH", value), left)
            assert glyphs and len(glyphs) == len(marks), (value, glyphs, marks)
            for (g1, g2), (m1, m2) in zip(glyphs, marks):
                # A mark spans the letters' advances, a few pixels wider than their ink.
                assert m1 <= g1 and g2 <= m2 and (m2 - m1) - (g2 - g1) <= 3, (value, glyphs, marks)
    finally:
        viewer.close()
        qt_app.processEvents()


def fixed_pitch_hebrew_font():
    """A fixed-pitch font with Hebrew letters, so swapping letters changes only their own pixels."""
    family = "Courier New"
    if (family not in QFontDatabase.families() or not QFontDatabase.isFixedPitch(family)
            or QFontDatabase.WritingSystem.Hebrew not in QFontDatabase.writingSystems(family)):
        pytest.skip("needs a fixed-pitch font with Hebrew letters")
    return QFont(family, 12)


def grab_line(app, widget, text, pattern):
    widget.set_highlight_pattern(pattern)
    offsets = tuple(accumulate((len(char.encode("utf-8")) for char in text), initial=0))
    if isinstance(widget, Viewer):
        widget.show_page(Page(0, (text,), offsets[-1], False, True))
    else:
        widget.show_edit_page(EditPage(0, (EditLine(text, offsets, False),), offsets[-1], True), Selection(0, 0),
                              offsets[-1])
    app.processEvents()
    return widget.viewport().grab().toImage()


def show_in_font(app, view, text, font):
    widget = show_viewer(app, text, 400) if view == "read" else show_canvas(app, text, 400)
    widget.setFont(font)
    app.processEvents()
    return widget


RUN_EDGE_GLYPHS = [
    # (line, match, the same number of other letters of the same direction)
    (f"{HEBREW} abc MATCH {HEBREW} q", "MATCH", "NBUDI"),
    (f"{HEBREW} MATCH abc {HEBREW} q", "MATCH", "NBUDI"),
    (f"{HEBREW} abc MATCH de {HEBREW} q", "MATCH", "NBUDI"),
    (f"abc {HEBREW} de", BET + SHIN, ALEF + ALEF),
]


@pytest.mark.parametrize("view", ["read", "edit"])
@pytest.mark.parametrize("text,pattern,swapped", RUN_EDGE_GLYPHS)
def test_marks_lie_on_the_matched_glyphs_at_bidi_run_edges(qt_app, view, text, pattern, swapped):
    font = fixed_pitch_hebrew_font()
    widget = show_in_font(qt_app, view, text, font)
    try:
        plain = grab_line(qt_app, widget, text, "")
        glyphs = differing_columns(plain, grab_line(qt_app, widget, text.replace(pattern, swapped), ""), 0)
        marks = differing_columns(plain, grab_line(qt_app, widget, text, pattern), 0)
        advance = widget.fontMetrics().horizontalAdvance("M")
        assert glyphs and len(marks) == 1, (glyphs, marks)
        (m1, m2), = marks
        # The mark holds the matched glyphs and is no wider than their advances.
        assert m1 <= glyphs[0][0] and glyphs[-1][1] <= m2, (glyphs, marks)
        assert m2 - m1 + 1 <= len(pattern) * advance + 2, (glyphs, marks, advance)
    finally:
        widget.close()
        qt_app.processEvents()


@pytest.mark.parametrize("view", ["read", "edit"])
def test_mark_of_a_match_split_by_bidi_runs_skips_the_glyphs_between(qt_app, view):
    # "c", a space and alef read in order, but "ab" is drawn between "c" and the space.
    text, pattern = f"{HEBREW} abc {HEBREW} x", f"c {ALEF}"
    font = fixed_pitch_hebrew_font()
    widget = show_in_font(qt_app, view, text, font)
    try:
        plain = grab_line(qt_app, widget, text, "")

        def ink(replaced, replacement):
            return differing_columns(plain, grab_line(qt_app, widget, text.replace(replaced, replacement), ""), 0)

        marks = differing_columns(plain, grab_line(qt_app, widget, text, pattern), 0)
        letter_c, alef, letter_b = ink(pattern, f"d {ALEF}"), ink(pattern, f"c {BET}"), ink("abc", "aec")

        def marked(columns):
            return [index for index, (m1, m2) in enumerate(marks)
                    if any(m1 <= c1 and c2 <= m2 for c1, c2 in columns)]

        assert len(marks) == 2, marks
        assert sorted(marked(letter_c) + marked(alef)) == [0, 1], (marks, letter_c, alef)
        assert not any(m1 <= c2 and c1 <= m2 for m1, m2 in marks for c1, c2 in letter_b), (marks, letter_b)
    finally:
        widget.close()
        qt_app.processEvents()
