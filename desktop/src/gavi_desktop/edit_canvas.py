"""Editable viewport; document I/O is performed by its controller."""

import math
import time
from bisect import bisect_left
from collections import OrderedDict
from typing import NamedTuple

from PySide6.QtCore import QEvent, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFontInfo,
    QInputMethodEvent,
    QPainter,
    QStaticText,
    QTextCharFormat,
    QTextFormat,
    QTextLayout,
    QTextLine,
)
from PySide6.QtWidgets import QAbstractScrollArea, QApplication

from .font_settings import current_font, font_settings
from .match_marks import MarkLayouts, paint_marks
from .syntax import MAX_COLOURED_LINE, syntax_formats
from .text_geometry import (
    TEXT_TOP_MARGIN,
    font_line_height,
    tab_text_option,
    text_advance,
)
from .wheel import HorizontalWheel
from .words import char_at_x

CARET_WIDTH = 2
# Measured, never shown: a full-width Hangul syllable sizes the right margin.
_WIDE_SAMPLE = "가"
_UNSET = object()


def _utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def _char_index(text, units):
    """Index of the first character starting at or after ``units`` UTF-16 units."""
    count = 0
    for index, character in enumerate(text):
        if count >= units:
            return index
        count += 2 if ord(character) > 0xFFFF else 1
    return len(text)


class _Composition(NamedTuple):
    """A preedit drawn into its row; x values exclude the origin and scroll."""

    row: int
    layout: QTextLayout
    first: int
    last: int
    prefix_units: int
    preedit_units: int
    cursor_x: float
    left: float
    right: float
    visible: bool
    color: object


class EditCanvas(QAbstractScrollArea):
    command = Signal(str, object)
    # (anchor or None to keep the current anchor, caret, page revision).
    # Python objects keep 64-bit offsets intact; Signal(int) truncates them.
    selection_requested = Signal(object, object, object)
    seek_requested = Signal(object)
    painted = Signal()
    rows_changed = Signal(int)
    highlight_cleared = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(current_font())
        self.tab_width = font_settings().tab_width()
        self._tab_option = tab_text_option(self, self.tab_width)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
        # paintEvent fills the whole dirty rect of the viewport, so only the
        # viewport is opaque. On the scroll area itself the frame margins are
        # never painted and keep stale pixels (e.g. a dragged tab's ghost).
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._theme = None
        self.page = None
        self.anchor = self.caret = 0
        self._drag_anchor = None
        self._pressed_preedit = None
        self._preedit = ""
        self._preedit_formats = []
        self._preedit_cursor = (0, True, None)
        self._composition_cache = _UNSET
        self._caret_cache = _UNSET
        self._caret_visible = True
        self._caret_timer = QTimer(self)
        self._caret_timer.timeout.connect(self._blink_caret)
        self._wheel_remainder = 0.0
        self._horizontal_wheel = HorizontalWheel()
        self.monitor = None
        self._last_paint = None
        self._marks = MarkLayouts(self)
        self._layouts = OrderedDict()
        self._line_widths = OrderedDict()
        self._number_layouts = OrderedDict()
        self._syntax = None
        self._syntax_formats = None
        self._color_layouts = OrderedDict()
        self.document_size = 0
        self._full_display_rows = None
        self._syncing_vertical = False
        self.top_line = None
        self.highlight_pattern = ""
        self.highlight_case_sensitive = True
        self.show_line_numbers = font_settings().line_numbers()
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.viewport().setMouseTracking(True)
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.verticalScrollBar().setRange(0, 0)
        self.verticalScrollBar().valueChanged.connect(self._scrollbar_changed)
        self._row_count = 0
        self.horizontalScrollBar().setRange(0, 0)

    def show_edit_page(self, page, selection, size=0):
        previous_revision = self.page.revision if self.page is not None else None
        previous_selection = (self.anchor, self.caret)
        if previous_revision != page.revision:
            self._full_display_rows = None
            self._pressed_preedit = None
        self.page = page
        self.document_size = size
        if page.start_offset == 0:
            self._full_display_rows = (len(page.lines) + int(page.trailing_empty_unshown)
                                       if page.at_end else None)
        self.anchor, self.caret = selection.anchor, selection.caret
        self._composition_cache = _UNSET
        self._caret_cache = _UNSET
        self._update_horizontal_range()
        if previous_selection != (self.anchor, self.caret) and page.follow_caret:
            self._ensure_caret_visible()
        self._sync_vertical_range()
        bar = self.verticalScrollBar()
        previous = bar.blockSignals(True)
        if not bar.isSliderDown():
            value = 1_000_000 if page.at_end else page.lines[0].offsets[0] * 1_000_000 // max(1, size)
            bar.setValue(value)
        bar.blockSignals(previous)
        self.viewport().update()
        if self.hasFocus() and (previous_revision != page.revision or previous_selection != (self.anchor, self.caret)):
            self._reset_caret_blink()
            QApplication.inputMethod().update(Qt.InputMethodQuery.ImQueryInput)

    def _sync_vertical_range(self):
        if self._syncing_vertical:
            return
        rows = max(1, self.viewport().height() // self.line_height())
        fits = self._full_display_rows is not None and self._full_display_rows <= rows
        bar = self.verticalScrollBar()
        self._syncing_vertical = True
        try:
            bar.setRange(0, 1_000_000 if self.document_size and not fits else 0)
        finally:
            self._syncing_vertical = False

    def _update_caret_area(self):
        rect = self._caret_rect()
        if rect is not None:
            self.viewport().update(rect.intersected(self.viewport().rect()))

    def _reset_caret_blink(self):
        self._caret_timer.stop()
        self._caret_visible = True
        if self.hasFocus() and self.isEnabled():
            interval = QApplication.cursorFlashTime()
            if interval > 0:
                self._caret_timer.start(max(1, interval // 2))
            self._update_caret_area()

    def _blink_caret(self):
        if not self.hasFocus() or not self.isEnabled():
            self._caret_timer.stop()
            return
        self._caret_visible = not self._caret_visible
        self._update_caret_area()

    def focusInEvent(self, event):
        super().focusInEvent(event)
        self._reset_caret_blink()
        self.viewport().update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self._caret_timer.stop()
        self._caret_visible = False
        self.viewport().update()

    def _scrollbar_changed(self, value):
        if self.document_size and not self._syncing_vertical:
            self.seek_requested.emit(value * self.document_size // 1_000_000)

    def scrollContentsBy(self, dx, dy):
        # Bar values are document offsets, not pixel positions.
        if dx:
            self.viewport().update()
            if self.hasFocus():
                # Keep an open IME candidate window next to the moved caret.
                QApplication.inputMethod().update(Qt.InputMethodQuery.ImCursorRectangle)

    def _right_margin(self):
        """Room right of the caret: one wide (Hangul) character, at least 8 px."""
        metrics = self.fontMetrics()
        return max(8, metrics.horizontalAdvance(_WIDE_SAMPLE), metrics.horizontalAdvance("W"))

    def _caret_line_x(self):
        """(row, x) of the caret in line coordinates, ignoring any preedit.

        Measured once per page, font and tab width instead of on every paint.
        """
        if self._caret_cache is not _UNSET:
            return self._caret_cache
        self._caret_cache = None
        if self.page is not None:
            for row, line in enumerate(self.page.lines):
                if self._at_continuation_boundary(row, self.caret):
                    continue
                if line.offsets[0] <= self.caret <= line.offsets[-1]:
                    col = bisect_left(line.offsets, self.caret)
                    self._caret_cache = (row, text_advance(self.fontMetrics(), line.text[:col], self._tab_option))
                    break
        return self._caret_cache

    def _focus_span(self):
        """(cursor, left, right) x of the caret and its preedit, or None.

        Line coordinates: add text_origin() and subtract the scroll value.
        """
        composition = self._composition_geometry()
        if composition is not None:
            cursor = composition.cursor_x
            left = min(composition.left, composition.right, cursor)
            right = max(composition.left, composition.right, cursor + CARET_WIDTH)
            return cursor, math.floor(left), math.ceil(right)
        caret = self._caret_line_x()
        if caret is None:
            return None
        return caret[1], caret[1], caret[1] + CARET_WIDTH

    def _update_horizontal_range(self):
        if self.page is None:
            return
        metrics = self.fontMetrics()
        widths = []
        for line in self.page.lines:
            width = self._line_widths.get(line.text)
            if width is None:
                if len(line.text) > 512 and line.text.isascii() and line.text.isprintable() and QFontInfo(self.font()).fixedPitch():
                    width = metrics.horizontalAdvance("M") * len(line.text)
                else:
                    width = text_advance(metrics, line.text, self._tab_option)
                self._line_widths[line.text] = width
                if len(self._line_widths) > 512:
                    self._line_widths.popitem(last=False)
            self._line_widths.move_to_end(line.text)
            widths.append(width)
        bar = self.horizontalScrollBar()
        available = max(1, self.viewport().width() - self.text_origin())
        # Give each row the same end margin even when Ctrl+A moves the caret
        # off the page. Shrinking the range would also move the viewport.
        margin = self._right_margin()
        content = max(widths, default=0) + CARET_WIDTH + margin
        span = self._focus_span()
        if span is not None:
            # An uncommitted preedit widens its row, and the caret at the end
            # of the widest row still needs room to show the next character.
            content = max(content, span[2] + margin)
        composition = self._composition_geometry()
        if composition is not None:
            # Preedit text inserted before trailing text widens the whole row,
            # not only up to the end of the preedit itself.
            composed_width = math.ceil(composition.layout.lineAt(0).naturalTextWidth())
            content = max(content, composed_width + CARET_WIDTH + margin)
        bar.setPageStep(available)
        bar.setRange(0, max(0, content - available))

    def _ensure_caret_visible(self):
        span = self._focus_span()
        if span is None:
            return
        cursor, left, right = span
        bar = self.horizontalScrollBar()
        available = max(1, self.viewport().width() - self.text_origin())
        margin = self._right_margin()
        value = bar.value()
        if right + margin > value + available:
            value = right + margin - available
        value = min(value, left)
        # A preedit wider than the view still keeps its cursor visible.
        if cursor < value:
            value = math.floor(cursor)
        elif cursor + CARET_WIDTH > value + available:
            value = min(math.floor(cursor), math.ceil(cursor + CARET_WIDTH + margin - available))
        bar.setValue(max(0, value))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_horizontal_range()
        self._sync_vertical_range()
        self.update_rows()

    def line_height(self):
        return font_line_height(self)

    def update_rows(self):
        rows = max(1, self.viewport().height() // self.line_height())
        if rows != self._row_count:
            self._row_count = rows
            self.rows_changed.emit(rows)

    def apply_font(self, font):
        """Re-measure the page; the owner calls update_rows() when visible."""
        if font == self.font():
            return False
        bar = self.horizontalScrollBar()
        old_advance = max(1, self.fontMetrics().horizontalAdvance("0"))
        old_value = bar.value()
        self.setFont(font)
        self._update_horizontal_range()
        # Keep roughly the same leftmost text column after the width changes.
        bar.setValue(round(old_value * self.fontMetrics().horizontalAdvance("0") / old_advance))
        self._wheel_remainder = 0.0
        self._horizontal_wheel.reset()
        self.viewport().update()
        if self.hasFocus():
            QApplication.inputMethod().update(Qt.InputMethodQuery.ImCursorRectangle)
        return True

    def _caret_rect(self):
        if self._preedit:
            composition = self._composition_layout()
            if composition is not None:
                return composition[2]
        caret = self._caret_line_x()
        if caret is None:
            return None
        height = self.line_height()
        x = self.text_origin() + caret[1] - self.horizontalScrollBar().value()
        return QRect(x, caret[0] * height, CARET_WIDTH, height)

    def _at_continuation_boundary(self, row, offset):
        lines = self.page.lines
        return (row + 1 < len(lines) and lines[row].continued and
                lines[row].offsets[-1] == offset == lines[row + 1].offsets[0])

    def _composition_layout(self):
        composition = self._composition_geometry()
        if composition is None:
            return None
        height = self.line_height()
        x = self.text_origin() + round(composition.cursor_x) - self.horizontalScrollBar().value()
        rect = QRect(x, composition.row * height, CARET_WIDTH, height)
        return composition.row, composition.layout, rect, composition.visible, composition.color

    def _composition_geometry(self):
        """Lay out the preedit inside the caret row once per page or IME event.

        Painting, the caret, IME queries, scrolling and hit testing all share
        this layout, so a long row is not shaped again for each of them.
        """
        if not self._preedit or self.page is None:
            return None
        if self._composition_cache is not _UNSET:
            return self._composition_cache
        self._composition_cache = None
        start, end = sorted((self.anchor, self.caret))
        for row, line in enumerate(self.page.lines):
            if self._at_continuation_boundary(row, start):
                continue
            if not line.offsets[0] <= start <= line.offsets[-1]:
                continue
            first = bisect_left(line.offsets, start)
            last = bisect_left(line.offsets, min(end, line.offsets[-1]))
            prefix = line.text[:first]
            combined = prefix + self._preedit + line.text[last:]
            layout = QTextLayout(combined, self.font())
            layout.setTextOption(self._tab_option)
            offset = _utf16_length(prefix)
            size = _utf16_length(self._preedit)
            formats = []
            for start_units, length, char_format in self._preedit_formats:
                item = QTextLayout.FormatRange()
                item.start = offset + start_units
                item.length = length
                item.format = char_format
                formats.append(item)
            layout.setFormats(formats)
            layout.beginLayout()
            text_line = layout.createLine()
            if not text_line.isValid():
                layout.endLayout()
                return None
            text_line.setLineWidth(1_000_000_000)
            layout.endLayout()
            cursor_units, visible, color = self._preedit_cursor
            self._composition_cache = _Composition(
                row, layout, first, last, offset, size, text_line.cursorToX(offset + cursor_units)[0],
                text_line.cursorToX(offset)[0], text_line.cursorToX(offset + size)[0], visible, color)
            return self._composition_cache
        return None

    def set_line_numbers(self, show):
        if show == self.show_line_numbers:
            return False
        self.show_line_numbers = show
        if not show:
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self._update_horizontal_range()
        self.viewport().update()
        if self.hasFocus():
            QApplication.inputMethod().update(Qt.InputMethodQuery.ImCursorRectangle)
        return True

    def set_tab_width(self, width):
        if width == self.tab_width:
            return False
        self.tab_width = width
        self._tab_option = tab_text_option(self, width)
        self._layouts.clear()
        self._color_layouts.clear()
        self._line_widths.clear()
        self._marks.clear()
        self._composition_cache = _UNSET
        self._caret_cache = _UNSET
        self._update_horizontal_range()
        self.viewport().update()
        if self.hasFocus():
            QApplication.inputMethod().update(Qt.InputMethodQuery.ImCursorRectangle)
        return True

    def text_origin(self):
        if not self.show_line_numbers:
            return 8
        maximum = (self.top_line or 1) + (len(self.page.lines) if self.page else 0)
        digits = max(6, len(str(maximum)))
        return self.fontMetrics().horizontalAdvance("0" * digits) + 24

    def set_top_line(self, line):
        if self.top_line != line:
            self.top_line = line
            self.viewport().update()

    def set_highlight_pattern(self, pattern, *, case_sensitive=True):
        pattern = pattern or ""
        if (self.highlight_pattern, self.highlight_case_sensitive) != (pattern, case_sensitive):
            self.highlight_pattern = pattern
            self.highlight_case_sensitive = case_sensitive
            if not pattern:
                self._marks.clear()
            self.viewport().update()

    def apply_theme(self, theme):
        if self._theme is not theme:
            self._theme = theme
            self._syntax_formats = None
            self._color_layouts.clear()
            self.viewport().update()

    def set_syntax(self, syntax):
        """Colour lines with an EditSyntax that follows the page revision."""
        self._syntax = syntax
        self.viewport().update()

    def _coloured_layout(self, syntax, line):
        if not line.text or len(line.text) > MAX_COLOURED_LINE:
            return None
        ranges = syntax.line_ranges(line.offsets[0], line.text)
        if not ranges:
            return None
        # Keyed by content, so unchanged lines survive new revisions.
        key = (line.text, tuple(ranges))
        layout = self._color_layouts.get(key)
        if layout is not None:
            self._color_layouts.move_to_end(key)
            return layout
        if self._syntax_formats is None:
            self._syntax_formats = syntax_formats(self._theme)
        formats = []
        for left, length, kind in ranges:
            item = QTextLayout.FormatRange()
            item.start, item.length, item.format = left, length, self._syntax_formats[kind]
            formats.append(item)
        layout = QTextLayout(line.text, self.font())
        layout.setTextOption(self._tab_option)
        layout.setFormats(formats)
        layout.beginLayout()
        text_line = layout.createLine()
        if text_line.isValid():
            text_line.setLineWidth(1_000_000_000)
        layout.endLayout()
        self._color_layouts[key] = layout
        if len(self._color_layouts) > 512:
            self._color_layouts.popitem(last=False)
        return layout

    def visible_line_labels(self):
        if self.page is None:
            return ()
        line_number = self.top_line
        continued = False
        labels = []
        for line in self.page.lines:
            labels.append("" if continued else "…" if line_number is None else str(line_number))
            if line_number is not None and not line.continued:
                line_number += 1
            continued = line.continued
        return tuple(labels)

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            # Painting uses viewport coordinates; Qt expects this widget's.
            rect = self._caret_rect() or QRect(self.text_origin(), 0, CARET_WIDTH, self.line_height())
            return rect.translated(self.viewport().pos())
        if query == Qt.InputMethodQuery.ImEnabled:
            return True
        if query in (Qt.InputMethodQuery.ImSurroundingText, Qt.InputMethodQuery.ImCursorPosition,
                     Qt.InputMethodQuery.ImAnchorPosition, Qt.InputMethodQuery.ImCurrentSelection):
            if self.page is None:
                return "" if query in (Qt.InputMethodQuery.ImSurroundingText, Qt.InputMethodQuery.ImCurrentSelection) else 0
            for row, line in enumerate(self.page.lines):
                if self._at_continuation_boundary(row, self.caret):
                    continue
                if line.offsets[0] <= self.caret <= line.offsets[-1]:
                    cursor = bisect_left(line.offsets, self.caret)
                    first = max(0, cursor - 1024)
                    last = min(len(line.text), cursor + 1024)
                    text = line.text[first:last]
                    cursor_units = len(line.text[first:cursor].encode("utf-16-le")) // 2
                    anchor = bisect_left(line.offsets, self.anchor)
                    anchor_valid = first <= anchor <= last and line.offsets[anchor] == self.anchor
                    anchor_units = len(line.text[first:anchor].encode("utf-16-le")) // 2 if anchor_valid else cursor_units
                    if query == Qt.InputMethodQuery.ImSurroundingText:
                        return text
                    if query == Qt.InputMethodQuery.ImCursorPosition:
                        return cursor_units
                    if query == Qt.InputMethodQuery.ImAnchorPosition:
                        return anchor_units
                    return line.text[min(cursor, anchor):max(cursor, anchor)] if anchor_valid else ""
            return "" if query in (Qt.InputMethodQuery.ImSurroundingText, Qt.InputMethodQuery.ImCurrentSelection) else 0
        return super().inputMethodQuery(query)

    def inputMethodEvent(self, event):
        self._preedit = event.preeditString()[:4096]
        size = len(self._preedit.encode("utf-16-le")) // 2
        self._preedit_formats = []
        self._preedit_cursor = (size, True, None)
        for attribute in event.attributes():
            start = max(0, min(size, attribute.start))
            if attribute.type == QInputMethodEvent.AttributeType.Cursor:
                color = attribute.value if isinstance(attribute.value, QColor) else None
                self._preedit_cursor = (start, attribute.length != 0, color)
            elif attribute.type == QInputMethodEvent.AttributeType.TextFormat:
                length = max(0, min(size - start, attribute.length))
                value = attribute.value
                if isinstance(value, QTextCharFormat):
                    self._preedit_formats.append((start, length, value))
                elif isinstance(value, QTextFormat) and value.isCharFormat():
                    self._preedit_formats.append((start, length, value.toCharFormat()))
        self._composition_cache = _UNSET
        committed = False
        if event.replacementStart() or event.replacementLength():
            if self.page is None:
                event.ignore()
                return
            committed = True
            self.command.emit("ime_replace", (event.commitString(), event.replacementStart(),
                                              event.replacementLength(), self.page.revision, self.anchor, self.caret))
        elif event.commitString():
            committed = True
            self.command.emit("insert", event.commitString())
        # Keep the horizontal range until the queued commit publishes its page;
        # shrinking against the stale page clamps the scrollbar before a click
        # or double-click can hit-test the committed text.
        if self._preedit or not committed:
            self._update_horizontal_range()
        if self._preedit:
            self._ensure_caret_visible()
        self._reset_caret_blink()
        self.viewport().update()
        if self.hasFocus():
            QApplication.inputMethod().update(Qt.InputMethodQuery.ImCursorRectangle)
        event.accept()

    def _active_row(self):
        if self.page is None:
            return None
        for row, line in enumerate(self.page.lines):
            if self._at_continuation_boundary(row, self.caret):
                continue
            if line.offsets[0] <= self.caret <= line.offsets[-1]:
                return row
        return None

    def paintEvent(self, event):
        measured = self.monitor is not None and self.monitor.enabled
        started = time.perf_counter() if measured else 0
        if measured and self._last_paint is not None:
            self.monitor.record("frame_interval_ms", (started - self._last_paint) * 1000)
        if measured:
            self._last_paint = started
        theme = self._theme
        painter = QPainter(self.viewport())
        painter.fillRect(event.rect(), self.palette().base())
        painter.setFont(self.font())
        metrics = self.fontMetrics()
        height = self.line_height()
        text_origin = self.text_origin()
        gutter_width = text_origin - 8
        text_x = text_origin - self.horizontalScrollBar().value()
        if gutter_width > 0:
            painter.fillRect(QRect(0, 0, gutter_width, self.viewport().height()), self.palette().alternateBase())
        start, end = sorted((self.anchor, self.caret))
        if self.page is not None:
            composition = self._composition_layout() if self.hasFocus() else None
            active_row = self._active_row() if theme is not None else None
            syntax = self._syntax
            if syntax is not None and (not syntax.valid or syntax.current != self.page.revision):
                syntax = None
            labels = self.visible_line_labels()
            dirty_top = event.rect().top()
            dirty_bottom = event.rect().bottom()
            finder = self._marks.finder(self.highlight_pattern, self.highlight_case_sensitive)
            if finder is not None:
                match_brush = theme.match_bg_color if theme is not None else self.palette().highlight()
                match_border = theme.match_border_color if theme is not None else None
                # Marks are searched only under the painted columns (line coordinates).
                mark_left = max(text_origin, event.rect().left()) - text_x
                mark_right = min(self.viewport().width(), event.rect().right() + 1) - text_x
                font = self.font()
            for row, line in enumerate(self.page.lines):
                y = row * height
                if y > dirty_bottom:
                    break
                if y + height <= dirty_top:
                    continue
                is_active = active_row == row
                if is_active:
                    painter.fillRect(QRect(0, y, self.viewport().width(), height), theme.active_line_color)
                    if self.show_line_numbers:
                        painter.fillRect(QRect(0, y, 3, height), theme.accent_color)
                if self.show_line_numbers and labels[row]:
                    painter.setPen(theme.gutter_active_color if is_active else self.palette().mid().color())
                    number = self._number_layouts.get(labels[row])
                    if number is None:
                        number = QStaticText(labels[row])
                        number.setTextFormat(Qt.TextFormat.PlainText)
                        self._number_layouts[labels[row]] = number
                        if len(self._number_layouts) > 512:
                            self._number_layouts.popitem(last=False)
                    self._number_layouts.move_to_end(labels[row])
                    x = text_origin - 16 - metrics.horizontalAdvance(labels[row])
                    painter.drawStaticText(x, y + TEXT_TOP_MARGIN, number)
                painter.save()
                painter.setClipRect(QRect(text_origin, y, max(0, self.viewport().width() - text_origin), height))
                composing = composition is not None and composition[0] == row
                coloured = self._coloured_layout(syntax, line) if syntax is not None and not composing else None
                if finder is not None and not composing:
                    spans = self._marks.spans(line.text, finder, mark_left, mark_right, font, self._tab_option,
                                              coloured)
                    paint_marks(painter, spans, text_x, y, height, match_brush, match_border)
                a = max(start, line.offsets[0])
                b = min(end, line.offsets[-1])
                if a < b and not composing:
                    left = bisect_left(line.offsets, a)
                    right = bisect_left(line.offsets, b)
                    x1 = text_x + text_advance(metrics, line.text[:left], self._tab_option)
                    x2 = text_x + text_advance(metrics, line.text[:right], self._tab_option)
                    sel_brush = theme.sel_bg_color if theme is not None else self.palette().highlight()
                    painter.fillRect(x1, y, max(1, x2 - x1), height, sel_brush)
                painter.setPen(self.palette().text().color())
                if composing:
                    composition[1].draw(painter, QPointF(text_x, y + TEXT_TOP_MARGIN))
                    painter.restore()
                    continue
                if coloured is not None:
                    coloured.draw(painter, QPointF(text_x, y + TEXT_TOP_MARGIN))
                    painter.restore()
                    continue
                layout = self._layouts.get(line.text)
                if layout is None:
                    layout = QStaticText(line.text)
                    layout.setTextFormat(Qt.TextFormat.PlainText)
                    layout.setTextOption(self._tab_option)
                    self._layouts[line.text] = layout
                    if len(self._layouts) > 512:
                        self._layouts.popitem(last=False)
                self._layouts.move_to_end(line.text)
                painter.drawStaticText(text_x, y + TEXT_TOP_MARGIN, layout)
                painter.restore()
            if self.hasFocus() and self._caret_visible:
                caret_brush = theme.caret_color if theme is not None else self.palette().text()
                if composition is not None:
                    if composition[3]:
                        painter.fillRect(composition[2], composition[4] or caret_brush)
                else:
                    rect = self._caret_rect()
                    if rect is not None:
                        painter.fillRect(rect, caret_brush)
        if theme is not None and self.show_line_numbers and gutter_width > 0:
            painter.setPen(theme.gutter_border_color)
            painter.drawLine(gutter_width - 1, event.rect().top(), gutter_width - 1, event.rect().bottom())
        painter.end()
        if measured:
            self.monitor.record("paint_ms", (time.perf_counter() - started) * 1000)
            self.monitor.increment("paint_count")
        self.painted.emit()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, "_layouts"):
            self._tab_option = tab_text_option(self, self.tab_width)
            self._marks.clear()
            self._layouts.clear()
            self._color_layouts.clear()
            self._number_layouts.clear()
            self._line_widths.clear()
            self._composition_cache = _UNSET
            self._caret_cache = _UNSET
            self._update_horizontal_range()

    def _offset_at(self, point):
        if self.page is None or not self.page.lines:
            return None
        row = max(0, min(len(self.page.lines) - 1, point.y() // self.line_height()))
        line = self.page.lines[row]
        x = max(0, point.x() - self.text_origin() + self.horizontalScrollBar().value())
        composition = self._composition_geometry()
        if composition is not None and composition.row == row:
            units = composition.layout.lineAt(0).xToCursor(x)
            return line.offsets[self._composition_column(composition, line, units)]
        metrics = self.fontMetrics()
        low, high = 0, len(line.offsets) - 1
        while low < high:
            middle = (low + high) // 2
            if text_advance(metrics, line.text[:middle], self._tab_option) < x:
                low = middle + 1
            else:
                high = middle
        position = low
        if position:
            before = text_advance(metrics, line.text[:position - 1], self._tab_option)
            if x - before < text_advance(metrics, line.text[:position], self._tab_option) - x:
                position -= 1
        return line.offsets[min(position, len(line.offsets) - 1)]

    @staticmethod
    def _composition_column(composition, line, units):
        """Map a UTF-16 cursor in the composed row back to the source text."""
        end_units = composition.prefix_units + composition.preedit_units
        if units < composition.prefix_units:
            index = min(_char_index(line.text, units), composition.first)
        elif units == composition.prefix_units:
            index = composition.first
        elif units <= end_units:
            index = composition.last
        else:
            index = composition.last + _char_index(line.text[composition.last:], units - end_units)
        return min(index, len(line.offsets) - 1)

    def _word_target(self, point):
        row = max(0, min(len(self.page.lines) - 1, point.y() // self.line_height()))
        line = self.page.lines[row]
        scroll_offset = self.horizontalScrollBar().value() - self.text_origin()
        composition = self._composition_geometry()
        preedit = self._preedit
        if composition is None and self._pressed_preedit is not None:
            page_start, previous, preview, pressed_offset = self._pressed_preedit
            if self.page.start_offset == page_start:
                composition, preedit, scroll_offset = previous, preview, pressed_offset
        x = point.x() + scroll_offset
        if composition is not None and composition.row == row:
            units = composition.layout.lineAt(0).xToCursor(x, QTextLine.CursorPosition.CursorOnCharacter)
            relative = units - composition.prefix_units
            if 0 <= relative < composition.preedit_units:
                # These characters have no document offsets until the IME
                # commits. Identify the clicked character from the commit end.
                suffix = preedit[_char_index(preedit, relative):]
                return line.offsets[composition.last], self.page.revision, suffix
            column = self._composition_column(composition, line, units)
        else:
            column = char_at_x(line.text, x, self.font(), self, self._tab_option)
        if line.text:
            return line.offsets[min(len(line.text) - 1, column)], self.page.revision
        return None

    def _commit_preedit(self):
        """Finish an IME composition before a click moves the caret.

        Qt's text widgets do the same. commit() serves most platforms; on
        Windows only reset() sends the composition as a synchronous commit.
        Without a platform input method the shown preedit is inserted here.
        """
        if not self._preedit:
            return
        method = QApplication.inputMethod()
        method.commit()
        if self._preedit:
            method.reset()
        if self._preedit:
            text = self._preedit
            self._preedit = ""
            self._preedit_formats = []
            self._preedit_cursor = (0, True, None)
            self._composition_cache = _UNSET
            self.command.emit("insert", text)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            self._reset_caret_blink()
            if self.highlight_pattern:
                self.set_highlight_pattern("")
                self.highlight_cleared.emit()
            # Hit-test the row as drawn (with any preedit) before committing it.
            point = event.position().toPoint()
            offset = self._offset_at(point)
            if offset is not None:
                revision = self.page.revision
                # The first press can commit before a matching double-click
                # arrives while the old page is still displayed.
                self._pressed_preedit = (
                    (self.page.start_offset, self._composition_geometry(), self._preedit,
                     self.horizontalScrollBar().value() - self.text_origin())
                    if self._preedit else None
                )
                self._commit_preedit()
                self._drag_anchor = offset
                # The controller maps these page offsets across the commit
                # queued above; Shift keeps its own, current anchor.
                extend = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
                self.selection_requested.emit(None if extend else offset, offset, revision)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if (event.button() != Qt.MouseButton.LeftButton or self.page is None or not self.page.lines or
                event.position().x() < self.text_origin() - 8):
            # Outside the text a second click is just another press.
            super().mouseDoubleClickEvent(event)
            return
        # The first press already placed the caret; select the word under the
        # pointer, and do not let a small move while held replace it.
        self._drag_anchor = None
        point = event.position().toPoint()
        target = self._word_target(point)
        self._pressed_preedit = None
        self._commit_preedit()
        if target is not None:
            self.command.emit("select_word", target)
        event.accept()

    def _update_cursor(self, x):
        shape = Qt.CursorShape.IBeamCursor if x >= self.text_origin() - 8 else Qt.CursorShape.ArrowCursor
        if self.viewport().cursor().shape() != shape:
            self.viewport().setCursor(shape)

    def mouseMoveEvent(self, event):
        self._update_cursor(event.position().x())
        if self._drag_anchor is not None and event.buttons() & Qt.MouseButton.LeftButton:
            offset = self._offset_at(event.position().toPoint())
            if offset is not None:
                # Keep the anchor the press set, even if the page moved since.
                self.selection_requested.emit(None, offset, self.page.revision)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_anchor = None
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event):
        if font_settings().handle_wheel(event):
            return
        measured = self.monitor is not None and self.monitor.enabled
        started = time.perf_counter() if measured else 0
        try:
            self._handle_wheel(event)
        finally:
            if measured:
                self.monitor.record("wheel_ms", (time.perf_counter() - started) * 1000)

    def _handle_wheel(self, event):
        # Before the fits-vertically shortcut: short files can have long lines.
        if self._horizontal_wheel.handle(event, self.horizontalScrollBar(), self.line_height()):
            return
        if self.page is not None and self.page.start_offset == 0 and self.verticalScrollBar().maximum() == 0:
            self._wheel_remainder = 0.0
            event.accept()
            return
        pixels = event.pixelDelta().y()
        angle = event.angleDelta().y()
        if pixels:
            self._wheel_remainder -= pixels / self.line_height()
        elif angle:
            self._wheel_remainder -= angle * max(1, QApplication.wheelScrollLines()) / 120
        else:
            event.ignore()
            return
        lines = int(self._wheel_remainder)
        self._wheel_remainder -= lines
        if lines:
            self.command.emit("wheel", lines)
        event.accept()

    def event(self, event):
        if (event.type() == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Tab and
                not event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            self.keyPressEvent(event)
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        self._reset_caret_blink()
        key = event.key()
        modifiers = event.modifiers()
        shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        if ctrl:
            commands = {Qt.Key.Key_A: "select_all", Qt.Key.Key_C: "copy", Qt.Key.Key_X: "cut",
                        Qt.Key.Key_V: "paste", Qt.Key.Key_Z: "redo" if shift else "undo", Qt.Key.Key_Y: "redo",
                        Qt.Key.Key_Home: "document_home", Qt.Key.Key_End: "document_end"}
            if not modifiers & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
                # Windows word and paragraph keys; Shift extends from the anchor.
                commands.update({Qt.Key.Key_Left: "word_left", Qt.Key.Key_Right: "word_right",
                                 Qt.Key.Key_Up: "paragraph_up", Qt.Key.Key_Down: "paragraph_down"})
                if not shift:
                    commands.update({Qt.Key.Key_Backspace: "delete_word_left",
                                     Qt.Key.Key_Delete: "delete_word_right"})
            if key in commands:
                self.command.emit(commands[key], shift)
                event.accept()
                return
        else:
            # Page keys move by display rows; the scrollbar holds byte positions.
            commands = {Qt.Key.Key_Left: "left", Qt.Key.Key_Right: "right", Qt.Key.Key_Up: "up",
                        Qt.Key.Key_Down: "down", Qt.Key.Key_Home: "home", Qt.Key.Key_End: "end",
                        Qt.Key.Key_PageUp: "page_up", Qt.Key.Key_PageDown: "page_down",
                        Qt.Key.Key_Backspace: "backspace", Qt.Key.Key_Delete: "delete"}
            if key in commands:
                self.command.emit(commands[key], shift)
                event.accept()
                return
            if key == Qt.Key.Key_Escape:
                if self.highlight_pattern:
                    self.set_highlight_pattern("")
                    self.highlight_cleared.emit()
                    event.accept()
                    return
                super().keyPressEvent(event)
                return
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab):
                if key == Qt.Key.Key_Tab:
                    self.command.emit("insert", "\t")
                else:
                    self.command.emit("newline", None)
                event.accept()
                return
            text = event.text()
            if (text and not modifiers & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
                    and not any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)):
                self.command.emit("insert", text)
                event.accept()
                return
        super().keyPressEvent(event)
