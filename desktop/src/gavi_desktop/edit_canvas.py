"""Editable viewport; document I/O is performed by its controller."""

import time
from bisect import bisect_left
from collections import OrderedDict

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


class EditCanvas(QAbstractScrollArea):
    command = Signal(str, object)
    selection_requested = Signal(int, int, int)
    seek_requested = Signal(int)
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
        self._preedit = ""
        self._preedit_formats = []
        self._preedit_cursor = (0, True, None)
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
        self.page = page
        self.document_size = size
        if page.start_offset == 0:
            self._full_display_rows = (len(page.lines) + int(page.trailing_empty_unshown)
                                       if page.at_end else None)
        self.anchor, self.caret = selection.anchor, selection.caret
        self._update_horizontal_range()
        if previous_selection != (self.anchor, self.caret):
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
        bar.setPageStep(available)
        bar.setRange(0, max(0, max(widths, default=0) - available + 8))

    def _ensure_caret_visible(self):
        rect = self._caret_rect()
        if rect is None:
            return
        bar = self.horizontalScrollBar()
        if rect.x() < self.text_origin():
            bar.setValue(bar.value() + rect.x() - self.text_origin())
        elif rect.right() >= self.viewport().width():
            bar.setValue(bar.value() + rect.right() - self.viewport().width() + 8)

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
        if self.page is not None:
            for row, line in enumerate(self.page.lines):
                if self._at_continuation_boundary(row, self.caret):
                    continue
                if line.offsets[0] <= self.caret <= line.offsets[-1]:
                    col = bisect_left(line.offsets, self.caret)
                    x = (self.text_origin() + text_advance(self.fontMetrics(), line.text[:col], self._tab_option)
                         - self.horizontalScrollBar().value())
                    height = self.line_height()
                    return QRect(x, row * height, 2, height)
        return None

    def _at_continuation_boundary(self, row, offset):
        lines = self.page.lines
        return (row + 1 < len(lines) and lines[row].continued and
                lines[row].offsets[-1] == offset == lines[row + 1].offsets[0])

    def _composition_layout(self):
        if not self._preedit or self.page is None:
            return None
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
            offset = len(prefix.encode("utf-16-le")) // 2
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
            x = text_line.cursorToX(offset + cursor_units)[0]
            height = self.line_height()
            rect = QRect(self.text_origin() + round(x) - self.horizontalScrollBar().value(), row * height, 2, height)
            return row, layout, rect, visible, color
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
            return self._caret_rect() or QRect(self.text_origin(), 0, 2, self.line_height())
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
        if event.replacementStart() or event.replacementLength():
            if self.page is None:
                event.ignore()
                return
            self.command.emit("ime_replace", (event.commitString(), event.replacementStart(),
                                              event.replacementLength(), self.page.revision, self.anchor, self.caret))
        elif event.commitString():
            self.command.emit("insert", event.commitString())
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
            self._update_horizontal_range()

    def _offset_at(self, point):
        if self.page is None or not self.page.lines:
            return None
        row = max(0, min(len(self.page.lines) - 1, point.y() // self.line_height()))
        line = self.page.lines[row]
        x = max(0, point.x() - self.text_origin() + self.horizontalScrollBar().value())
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

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setFocus()
            self._reset_caret_blink()
            if self.highlight_pattern:
                self.set_highlight_pattern("")
                self.highlight_cleared.emit()
            offset = self._offset_at(event.position().toPoint())
            if offset is not None:
                self._drag_anchor = self.anchor if event.modifiers() & Qt.KeyboardModifier.ShiftModifier else offset
                self.selection_requested.emit(self._drag_anchor, offset, self.page.revision)
            event.accept()
        else:
            super().mousePressEvent(event)

    def _update_cursor(self, x):
        shape = Qt.CursorShape.IBeamCursor if x >= self.text_origin() - 8 else Qt.CursorShape.ArrowCursor
        if self.viewport().cursor().shape() != shape:
            self.viewport().setCursor(shape)

    def mouseMoveEvent(self, event):
        self._update_cursor(event.position().x())
        if self._drag_anchor is not None and event.buttons() & Qt.MouseButton.LeftButton:
            offset = self._offset_at(event.position().toPoint())
            if offset is not None:
                self.selection_requested.emit(self._drag_anchor, offset, self.page.revision)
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
            if key in commands:
                self.command.emit(commands[key], shift)
                event.accept()
                return
        else:
            commands = {Qt.Key.Key_Left: "left", Qt.Key.Key_Right: "right", Qt.Key.Key_Up: "up",
                        Qt.Key.Key_Down: "down", Qt.Key.Key_Home: "home", Qt.Key.Key_End: "end",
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
