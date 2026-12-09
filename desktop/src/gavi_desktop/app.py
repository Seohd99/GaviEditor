import sys
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import (
    QEvent,
    QMargins,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
    QRegion,
    QStaticText,
    QTextLayout,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .csv_filter import CsvFilterQuery
from .csv_records import MAX_PAGE_ROWS
from .csv_sort import CsvSortQuery
from .documents import DocumentRegistry, RegistrationDeferred
from .editing import MAX_CLIPBOARD_BYTES
from .font_settings import TAB_WIDTHS, current_font, current_theme, font_settings
from .i18n import LANGUAGES, N_, RESTART_NOTICE, error_text, tr
from .i18n import language as ui_language
from .match_marks import MarkLayouts, paint_marks
from .model import (
    MAX_READ,
    CachedReader,
    Page,
    ScrollCancelled,
    build_index,
    checked_read,
    move_lines,
    read_viewport,
)
from .performance import PerformanceMonitor, PerformanceOverlay
from .read_selection import (
    COMMANDS,
    LineMap,
    copy_text,
    cursor_at_x,
    cursor_xs,
    page_line,
    page_row,
    reveal_page,
    select_word,
    step,
)
from .syntax import MAX_COLOURED_LINE, language_for_path
from .text_geometry import (
    TEXT_TOP_MARGIN,
    font_line_height,
    tab_text_option,
    text_advance,
)
from .theme import (
    THEME_LABELS,
    THEME_ORDER,
    TabCloseProxyStyle,
    apply_application_theme,
    apply_window_chrome,
    get_theme,
    toolbar_icon,
)
from .wheel import HorizontalWheel
from .words import char_at_x

SCROLL_MAX = 1_000_000
_ORIGINAL_GET_TEXT = QInputDialog.getText


class TrackedExecutor(ThreadPoolExecutor):
    """Track submitted work so a closed session can outlive its workers."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._active_lock = threading.RLock()
        self._active = set()

    def submit(self, *args, **kwargs):
        with self._active_lock:
            future = super().submit(*args, **kwargs)
            self._active.add(future)
            future.add_done_callback(self._forget)
            return future

    def _forget(self, future):
        with self._active_lock:
            self._active.discard(future)

    def idle(self):
        with self._active_lock:
            return not self._active


def _size_text(size):
    return tr("{size}바이트", size=f"{size:,}")


def _newline_text(value):
    """Status text for a newline kind ("LF", "CRLF", "CR" or an N_ label)."""
    return tr("줄바꿈 {newline}", newline=tr(value)) if value else tr("줄바꿈 미확인")


def _index_newline(kinds, complete):
    """(label, final) for the line-ending kinds an index pass has found so far.

    Kinds only accumulate during one pass, so two of them are already final
    ("혼합"). A single kind stays provisional until the pass read the whole
    file; nothing found yet returns a None label (keep "줄바꿈 확인 중").
    """
    if len(kinds) > 1:
        return N_("혼합"), True
    if not kinds:
        return (N_("없음"), True) if complete else (None, False)
    return next(iter(kinds)), complete


def _two_stage_progress(conversion_control, edit_control):
    """Progress out of 1000: text conversion fills the first half, the edit engine the second."""
    if edit_control.total:
        return 500 + edit_control.done * 500 // edit_control.total
    return conversion_control.done * 500 // max(1, conversion_control.total)


def _run_with_progress(parent, label, finished, start, controls, value):
    """Show a cancellable progress dialog for a background job.

    ``start()`` begins the job and returns False when it is refused; the job
    then reports nothing. Otherwise ``finished`` (the job's own signal, with
    any arguments) closes the dialog, even when it fires before ``start()``
    returns. ``value()`` (0..1000) is polled every 100 ms and Cancel calls
    each control's ``cancel()``.
    """
    progress = QProgressDialog(label, tr("취소"), 0, 1000, parent)
    progress.setWindowModality(Qt.WindowModality.NonModal)
    progress.setAutoClose(False)
    progress.setAutoReset(False)
    progress.setMinimumDuration(250)
    for control in controls:
        progress.canceled.connect(control.cancel)
    timer = QTimer(progress)
    timer.setInterval(100)
    timer.timeout.connect(lambda: progress.setValue(min(1000, value())))
    done = False

    def close(*_args):
        nonlocal done
        done = True
        timer.stop()
        finished.disconnect(close)
        progress.close()
        progress.deleteLater()

    finished.connect(close)
    if not start():
        if not done:
            finished.disconnect(close)
            progress.deleteLater()
        return False
    if not done:
        timer.start()
    return True


def file_reader(path, monitor=None):
    try:
        import gavi_core
    except ModuleNotFoundError as exc:
        if exc.name != "gavi_core":
            raise
        from . import fallback as gavi_core
    return CachedReader(gavi_core.FileReader(str(path)), monitor)


def _read_viewport(reader, offset, count):
    encoding = getattr(reader, "view_encoding", "utf-8")
    if encoding == "utf-8":
        return read_viewport(reader, offset, count)
    from .encoded_view import read_viewport as read_encoded
    return read_encoded(reader, offset, count, encoding)


def _move_lines(reader, offset, lines, cancelled):
    encoding = getattr(reader, "view_encoding", "utf-8")
    if encoding == "utf-8":
        return move_lines(reader, offset, lines, cancelled)
    from .encoded_view import move_lines as move_encoded
    return move_encoded(reader, offset, lines, encoding, cancelled)


def _shifted_line(reader, old, old_line, new, cancelled):
    """Line number at new from the known one at old, or None.

    Counts only the line breaks between the two offsets, so scrolling keeps
    its line numbers without waiting for the background lookup.
    """
    from .position import MAX_SHIFT_BYTES
    from .view_line import line_at

    if old_line is None or abs(new - old) > MAX_SHIFT_BYTES:
        return None
    if new == old:
        return old_line
    encoding = getattr(reader, "view_encoding", "utf-8")
    try:
        if new > old:
            return line_at(reader, new, encoding, (old_line - 1, old), cancelled)
        return old_line - (line_at(reader, old, encoding, (0, new), cancelled) - 1)
    except (InterruptedError, OSError, ValueError):
        return None


class Bridge(QObject):
    opened = Signal(int, object, object)
    page = Signal(int, int, object, object)
    progress = Signal(int, object, object)
    indexed = Signal(int, object, object)
    error = Signal(int, str)
    seek_done = Signal(int, int, object, object)
    page_error = Signal(int, int, str)
    export_done = Signal(object, object, object)
    search_done = Signal(int, int, object, object)
    select_all_done = Signal(int, int, str, int, object, object)
    line_ready = Signal(int, int, object, object)
    view_newline = Signal(int, object, bool)
    boundary_progress = Signal(int, object)
    syntax_ready = Signal(int, object, object)
    edit_syntax_ready = Signal(int, object, object)
    markdown_ready = Signal(int, int, object, object)
    read_selection_done = Signal(int, str, object, object)


class Viewer(QAbstractScrollArea):
    painted = Signal()
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(current_font())
        self._theme = None
        self.lines = ()
        self.line_starts = ()
        self._syntax = None
        self._syntax_formats = None
        self._color_layouts = OrderedDict()
        self.offset = 0
        self.next_offset = 0
        self.size = 0
        self._first_offset = 0
        self._full_line_count = None
        self._syncing_vertical = False
        self._visible_rows = None
        self.truncated = False
        self.boundary_uncertain = False
        self.at_end = False
        self.top_line = None
        self.on_seek = lambda offset: None
        self.on_resize = lambda: self.on_seek(self.offset)
        self.on_wheel = lambda lines: None
        self.on_release = lambda: None
        self.wheel_remainder = 0.0
        self._horizontal_wheel = HorizontalWheel()
        self.monitor = None
        self._last_paint = None
        self._metrics = self.fontMetrics()
        self.tab_width = font_settings().tab_width()
        self._tab_option = tab_text_option(self, self.tab_width)
        self._marks = MarkLayouts(self)
        self._layouts = OrderedDict()
        self._number_layouts = OrderedDict()
        self._gutter_cache = None
        self._widths = OrderedDict()
        self._long_widths = {}
        self._pending_scroll = None
        self.highlight_pattern = ""
        self.highlight_case_sensitive = True
        # Read-only selection as source byte offsets; caret None: none yet.
        # Mouse changes bump selection_version so a queued key result that
        # started before them is dropped. See read_selection.
        self.anchor = None
        self.caret = None
        self.selection_version = 0
        self.text_start = 0
        self.page = None
        self._line_maps = OrderedDict()
        self._cursor_x_cache = OrderedDict()
        self._dragging = False
        self.on_selection_key = lambda command, extend: None
        self.on_select_all = lambda: None
        self.on_copy = lambda: None
        self.on_word = lambda offset: None
        self.show_line_numbers = font_settings().line_numbers()
        self.viewport().setMouseTracking(True)
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.verticalScrollBar().setRange(0, 0)
        self.verticalScrollBar().valueChanged.connect(self._scroll)
        self.verticalScrollBar().sliderReleased.connect(self._released)
        self.horizontalScrollBar().setRange(0, 0)
        self.horizontalScrollBar().valueChanged.connect(self.viewport().update)

    def _scroll(self, value):
        if self.size and not self._syncing_vertical:
            self.on_seek(value * self.size // SCROLL_MAX)

    def _released(self):
        self.on_release()

    def sync_scrollbar(self):
        bar = self.verticalScrollBar()
        if not bar.isSliderDown():
            value = SCROLL_MAX if self.at_end else self.offset * SCROLL_MAX // max(1, self.size)
            previous = bar.blockSignals(True)
            bar.setValue(value)
            bar.blockSignals(previous)

    def set_file_size(self, size, first_offset=0, text_start=0):
        self.clear_selection()
        self.page = None
        self._line_maps.clear()
        bar = self.verticalScrollBar()
        self.size = 0
        bar.setRange(0, 0)
        self.size = size
        self._first_offset = first_offset
        self.text_start = text_start
        self._full_line_count = None
        if not size:
            self.horizontalScrollBar().setRange(0, 0)

    def _sync_vertical_range(self):
        if self._syncing_vertical:
            return
        rows = max(1, self.viewport().height() // self.line_height())
        fits = self._full_line_count is not None and self._full_line_count <= rows
        bar = self.verticalScrollBar()
        self._syncing_vertical = True
        try:
            bar.setRange(0, SCROLL_MAX if self.size and not fits else 0)
        finally:
            self._syncing_vertical = False

    def scrollContentsBy(self, dx, dy):
        # The bars select document positions, not pixel offsets in this widget.
        # Page reads and horizontal valueChanged schedule the needed repaint.
        pass

    def show_page(self, page, top_line=None):
        """Show page; top_line is its first line number when the caller measured it."""
        self.boundary_uncertain = getattr(page, "boundary_uncertain", False)
        old_lines, old_truncated = self.lines, self.truncated
        old_starts = self.line_starts
        old_horizontal = self.horizontalScrollBar().value()
        old_origin = self.text_origin()
        old_top_line = self.top_line
        if page.offset != self.offset:
            self.top_line = top_line
        self.lines, self.offset = page.lines, page.offset
        self.line_starts = getattr(page, "line_starts", ())
        self.page = page
        self.next_offset, self.truncated = page.next_offset, page.truncated
        self.at_end = page.at_end
        if page.offset == self._first_offset:
            self._full_line_count = (len(page.lines) if page.next_offset == self.size and not page.truncated else None)
        self._sync_vertical_range()
        self.sync_scrollbar()
        self._update_horizontal_range()
        if self._syntax is not None:
            # Equal text at another offset can have other colours, so reuse
            # pixels only for lines at the same byte positions.
            shift = self._position_shift(old_starts, self.line_starts)
            if shift is not None and not self._same_shifted(old_lines, self.lines, shift):
                shift = None
        else:
            shift = self._overlap_shift(old_lines, self.lines)
        height = self.line_height()
        if (shift is not None and shift != 0 and not old_truncated and not page.truncated
                and old_horizontal == self.horizontalScrollBar().value()
                and old_origin == self.text_origin()
                and abs(shift * height) < self.viewport().height()):
            gutter = self.text_origin() - 8
            self.viewport().scroll(0, -shift * height,
                                   QRect(gutter, 0, max(0, self.viewport().width() - gutter), self.viewport().height()))
            if old_top_line is not None or len(old_lines) != len(self.lines):
                self.viewport().update(QRect(0, 0, gutter, self.viewport().height()))
        else:
            self.viewport().update()

    def line_height(self):
        return font_line_height(self)

    def text_origin(self):
        if not self.show_line_numbers:
            return 8
        maximum = (self.top_line or 1) + len(self.lines)
        return self._metrics.horizontalAdvance("0" * max(6, len(str(maximum)))) + 24

    def set_line_numbers(self, show):
        """Show or hide the gutter; refresh_layout() updates the scroll range."""
        if show == self.show_line_numbers:
            return False
        self.show_line_numbers = show
        if not show:
            self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self._gutter_cache = None
        self.viewport().update()
        return True

    def set_tab_width(self, width):
        """Change tab stops; refresh_layout() updates the scroll range."""
        if width == self.tab_width:
            return False
        self.tab_width = width
        self._tab_option = tab_text_option(self, width)
        self._clear_text_caches()
        self.viewport().update()
        return True

    def _clear_text_caches(self):
        self._layouts.clear()
        self._color_layouts.clear()
        self._widths.clear()
        self._long_widths = {}
        self._marks.clear()
        self._cursor_x_cache.clear()

    def set_highlight_pattern(self, pattern, *, case_sensitive=True):
        pattern = pattern or ""
        if (self.highlight_pattern, self.highlight_case_sensitive) == (pattern, case_sensitive):
            return
        self.highlight_pattern = pattern
        self.highlight_case_sensitive = case_sensitive
        if not pattern:
            self._marks.clear()
        self.viewport().update()

    def apply_theme(self, theme):
        if self._theme is not theme:
            self._theme = theme
            self._gutter_cache = None
            self._syntax_formats = None
            self._color_layouts.clear()
            self.viewport().update()

    def set_top_line(self, line):
        if self.top_line == line:
            return
        old_origin = self.text_origin()
        self.top_line = line
        origin = self.text_origin()
        if old_origin != origin:
            self._update_horizontal_range()
            self.viewport().update()
        else:
            self.viewport().update(QRect(0, 0, origin - 8, self.viewport().height()))

    def _update_horizontal_range(self):
        width = max((self._line_width(line) for line in self.lines), default=0)
        self.horizontalScrollBar().setRange(0, max(0, width - self.viewport().width() + self.text_origin() + 8))

    def apply_font(self, font):
        """Switch fonts; refresh_layout() re-measures once visible."""
        if font == self.font():
            return False
        if self._pending_scroll is None:
            self._pending_scroll = (self.horizontalScrollBar().value(), max(1, self._metrics.horizontalAdvance("0")))
        self.setFont(font)
        self.wheel_remainder = 0.0
        self._horizontal_wheel.reset()
        self.viewport().update()
        return True

    def refresh_layout(self):
        self._update_horizontal_range()
        if self._pending_scroll is not None:
            # Keep roughly the same leftmost text column after the width changes.
            value, advance = self._pending_scroll
            self._pending_scroll = None
            self.horizontalScrollBar().setValue(round(value * self._metrics.horizontalAdvance("0") / advance))

    def visible_line_labels(self):
        return tuple("…" if self.top_line is None else str(self.top_line + i) for i in range(len(self.lines)))

    def _gutter_pixmap(self, origin):
        width = origin - 8
        vp_height = self.viewport().height()
        ratio = self.devicePixelRatioF()
        border_rgba = self._theme.gutter_border_color.rgba() if self._theme is not None else None
        key = (self.top_line, len(self.lines), width, vp_height, ratio, self.font().toString(),
               self.palette().alternateBase().color().rgba(), self.palette().mid().color().rgba(), border_rgba)
        if self._gutter_cache is not None and self._gutter_cache[0] == key:
            return self._gutter_cache[1]
        pixmap = QPixmap(max(1, round(width * ratio)), max(1, round(vp_height * ratio)))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(self.palette().alternateBase().color())
        painter = QPainter(pixmap)
        painter.setFont(self.font())
        painter.setPen(self.palette().mid().color())
        height = self.line_height()
        for i, label in enumerate(self.visible_line_labels()):
            layout = self._number_layouts.get(label)
            if layout is None:
                layout = QStaticText(label)
                layout.setTextFormat(Qt.TextFormat.PlainText)
                self._number_layouts[label] = layout
                if len(self._number_layouts) > 512:
                    self._number_layouts.popitem(last=False)
            self._number_layouts.move_to_end(label)
            painter.drawStaticText(origin - 16 - self._metrics.horizontalAdvance(label),
                                   i * height + TEXT_TOP_MARGIN, layout)
        if self._theme is not None and width > 0:
            painter.setPen(self._theme.gutter_border_color)
            painter.drawLine(width - 1, 0, width - 1, vp_height)
        painter.end()
        self._gutter_cache = (key, pixmap)
        return pixmap

    @staticmethod
    def _same_shifted(old, new, shift):
        if shift > 0:
            return old[shift:] == new[:len(old) - shift]
        return new[-shift:] == old[:len(new) + shift]

    @classmethod
    def _position_shift(cls, old, new):
        """Rows the page moved, from line byte offsets; None if unrelated."""
        if not old or len(old) != len(new) or old[0] == new[0]:
            return None
        if new[0] in old:
            shift = old.index(new[0])
        elif old[0] in new:
            shift = -new.index(old[0])
        else:
            return None
        return shift if cls._same_shifted(old, new, shift) else None

    def set_syntax(self, spans):
        """Colour lines with ``spans`` (a SyntaxSpans), or None for plain text."""
        if spans is self._syntax:
            return
        self._syntax = spans
        self._syntax_formats = None
        self._color_layouts.clear()
        self.viewport().update()

    @staticmethod
    def _overlap_shift(old, new):
        if not old or len(old) != len(new):
            return None
        for shift in range(1, min(len(old), len(new))):
            if old[shift:] == new[:len(old) - shift]:
                return shift
            if new[shift:] == old[:len(new) - shift]:
                return -shift
        return None

    def _line_width(self, line):
        if len(line) > 4096:
            # Measuring a very long line is slow; keep widths only for the
            # lines on screen so a re-read of the same page reuses them.
            width = self._long_widths.get(line)
            if width is None:
                width = text_advance(self._metrics, line, self._tab_option)
                self._long_widths = {key: value for key, value in self._long_widths.items() if key in self.lines}
                self._long_widths[line] = width
            return width
        if line not in self._widths:
            self._widths[line] = text_advance(self._metrics, line, self._tab_option)
            if len(self._widths) > 512:
                self._widths.popitem(last=False)
        self._widths.move_to_end(line)
        return self._widths[line]

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, '_layouts'):
            self._metrics = self.fontMetrics()
            self._tab_option = tab_text_option(self, self.tab_width)
            self._number_layouts.clear()
            self._gutter_cache = None
            self._clear_text_caches()

    def _coloured_layout(self, line, start):
        key = (start, line)
        layout = self._color_layouts.get(key)
        if layout is None:
            ranges = self._syntax.line_ranges(start, line)
            if not ranges:
                return None
            if self._syntax_formats is None:
                from .syntax import syntax_formats

                self._syntax_formats = syntax_formats(self._theme)
            formats = []
            for left, length, kind in ranges:
                item = QTextLayout.FormatRange()
                item.start, item.length, item.format = left, length, self._syntax_formats[kind]
                formats.append(item)
            layout = QTextLayout(line, self.font())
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
        else:
            self._color_layouts.move_to_end(key)
        return layout

    def _syntax_layout(self, line, start):
        if self._syntax is None or start is None or not line or len(line) > MAX_COLOURED_LINE:
            return None
        return self._coloured_layout(line, start)

    def _draw_line(self, painter, x, y, line, start=None):
        y += TEXT_TOP_MARGIN
        layout = self._syntax_layout(line, start)
        if layout is not None:
            layout.draw(painter, QPointF(x, y))
            return
        if len(line) > 4096:
            if "\t" in line:
                painter.drawText(QRectF(x, y, self._line_width(line) + 1, self.line_height()), line, self._tab_option)
            else:
                # The painter starts with the widget's left-to-right direction;
                # take the paragraph direction the other paths and the marks use.
                direction = painter.layoutDirection()
                painter.setLayoutDirection(self._tab_option.textDirection())
                painter.drawText(x, y + self._metrics.ascent(), line)
                painter.setLayoutDirection(direction)
            return
        layout = self._layouts.get(line)
        if layout is None:
            layout = QStaticText(line)
            layout.setTextFormat(Qt.TextFormat.PlainText)
            layout.setTextOption(self._tab_option)
            self._layouts[line] = layout
            if len(self._layouts) > 512:
                self._layouts.popitem(last=False)
        self._layouts.move_to_end(line)
        painter.drawStaticText(x, y, layout)

    def paintEvent(self, event):
        measured = self.monitor is not None and self.monitor.enabled
        started = time.perf_counter() if measured else 0
        if measured:
            if self._last_paint is not None:
                self.monitor.record('frame_interval_ms', (started - self._last_paint) * 1000)
            self._last_paint = started
        painter = QPainter(self.viewport())
        painter.fillRect(event.rect(), self.palette().base())
        painter.setPen(self.palette().text().color())
        painter.setFont(self.font())
        metrics = self._metrics
        height = self.line_height()
        origin = self.text_origin()
        gutter = origin - 8
        gutter_rect = QRect(0, 0, gutter, self.viewport().height())
        text_rect = QRect(gutter, 0, max(0, self.viewport().width() - gutter), self.viewport().height())
        gutter_dirty = event.region().intersected(QRegion(gutter_rect)).boundingRect()
        text_dirty = event.region().intersected(QRegion(text_rect)).boundingRect()
        first = max(0, text_dirty.top() // height) if not text_dirty.isEmpty() else 0
        last = min(len(self.lines), text_dirty.bottom() // height + 1) if not text_dirty.isEmpty() else 0
        render_started = time.perf_counter() if measured else 0
        if not gutter_dirty.isEmpty():
            painter.drawPixmap(0, 0, self._gutter_pixmap(origin))
        painter.save()
        painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
        painter.setPen(self.palette().text().color())
        x = origin - self.horizontalScrollBar().value()
        finder = self._marks.finder(self.highlight_pattern, self.highlight_case_sensitive)
        if finder is not None:
            theme = self._theme
            match_brush = theme.match_bg_color if theme is not None else self.palette().highlight()
            match_border = theme.match_border_color if theme is not None else None
            # Marks are searched only under the painted columns (line coordinates).
            mark_left, mark_right = text_dirty.left() - x, text_dirty.right() + 1 - x
            font = self.font()
        starts = self.line_starts if self._syntax is not None else ()
        selection = self.selection_bounds()
        if selection is not None and selection[0] == selection[1]:
            selection = None
        if selection is not None:
            sel_brush = self._theme.sel_bg_color if self._theme is not None else self.palette().highlight()
        for i in range(first, last):
            y = i * height
            line = self.lines[i]
            start = starts[i] if i < len(starts) else None
            if finder is not None:
                spans = self._marks.spans(line, finder, mark_left, mark_right, font, self._tab_option,
                                          self._syntax_layout(line, start))
                if spans:
                    paint_marks(painter, spans, x, y, height, match_brush, match_border, minimum=2)
                    painter.setPen(self.palette().text().color())
            if selection is not None:
                span = self._selection_span(i, *selection)
                if span is not None:
                    painter.fillRect(QRectF(x + span[0], y, max(1.0, span[1] - span[0]), height), sel_brush)
            self._draw_line(painter, x, y, line, start)
        if self.caret is not None and self.hasFocus() and not text_dirty.isEmpty():
            row = self._row_of(self.caret)
            if row is not None and text_dirty.intersects(QRect(gutter, row * height, text_rect.width(), height)):
                caret_x = self._caret_x(row)
                brush = self._theme.caret_color if self._theme is not None else self.palette().text()
                painter.fillRect(QRectF(x + caret_x - 1, row * height, 2, height), brush)
        painter.restore()
        if measured:
            self.monitor.record('render_ms', (time.perf_counter() - render_started) * 1000)
            self.monitor.record('lines', max(0, last - first))
        if self.lines:
            self.painted.emit()
        if self.truncated and len(self.lines) * height < self.viewport().height():
            painter.drawText(origin, len(self.lines) * height + TEXT_TOP_MARGIN + metrics.ascent(), tr("… (긴 줄 일부)"))
        painter.end()
        if measured:
            self.monitor.record('paint_ms', (time.perf_counter() - started) * 1000)
            self.monitor.increment('paint_count')

    def resizeEvent(self, event):
        super().resizeEvent(event)
        rows = max(1, self.viewport().height() // self.line_height())
        changed = rows != self._visible_rows
        self._visible_rows = rows
        self._sync_vertical_range()
        if self.size and changed:
            self.on_resize()

    def _update_cursor(self, x):
        shape = Qt.CursorShape.IBeamCursor if x >= self.text_origin() - 8 else Qt.CursorShape.ArrowCursor
        if self.viewport().cursor().shape() != shape:
            self.viewport().setCursor(shape)

    def mouseMoveEvent(self, event):
        self._update_cursor(event.position().x())
        if self._dragging and event.buttons() & Qt.MouseButton.LeftButton:
            offset = self._offset_at(event.position())
            if offset is not None and self.caret is not None:
                self.set_selection(self.anchor, offset, user=True)
        super().mouseMoveEvent(event)

    def _row_key(self, row):
        # Byte offsets follow a line while it scrolls; encoded pages lack them.
        return self.line_starts[row] if row < len(self.line_starts) else (self.offset, row)

    def _line_map(self, row):
        """LineMap of a shown row, or None when its byte positions are unknown."""
        page = self.page
        if page is None or not 0 <= row < len(self.lines) or row >= len(page.line_starts):
            return None
        text = self.lines[row]
        key = (page.line_starts[row], text)
        line = self._line_maps.get(key)
        if line is None:
            if page.raw or not text:
                line = page_line(page, row)
            else:  # a page made without source bytes (tests): assume UTF-8 text
                line = LineMap(page.line_starts[row], text.encode("utf-8", "surrogatepass"), "utf-8")
            self._line_maps[key] = line
            if len(self._line_maps) > 64:
                self._line_maps.popitem(last=False)
        else:
            self._line_maps.move_to_end(key)
        return line

    def _row_of(self, offset):
        return None if self.page is None or offset is None else page_row(self.page, offset, self.size)

    def _cursor_x(self, row, column):
        """Line x of the cursor before ``lines[row][column]``."""
        text = self.lines[row]
        if column <= 0:
            return 0.0
        if column >= len(text):
            return float(self._line_width(text))
        key = (self._row_key(row), text, column)
        x = self._cursor_x_cache.get(key)
        if x is None:
            if len(text) > 4096:
                # Drawn with drawText and measured like _line_width; a layout is slower.
                x = float(text_advance(self._metrics, text[:column], self._tab_option))
            else:
                x = cursor_xs(text, (column,), self.font(), self, self._tab_option)[0]
            self._cursor_x_cache[key] = x
            if len(self._cursor_x_cache) > 256:
                self._cursor_x_cache.popitem(last=False)
        return x

    def _caret_x(self, row):
        line = self._line_map(row)
        return 0.0 if line is None else self._cursor_x(row, line.column(self.caret))

    def _selection_span(self, row, start, end):
        """(left, right) line x of the selection on a shown row, or None.

        A selection that continues past the row's text (its newline, or the
        rest of a cut long line) also covers one space after it.
        """
        text = self.lines[row]
        starts = self.page.line_starts if self.page is not None else ()
        if row + 1 < len(starts) and start <= starts[row] and end >= starts[row + 1]:
            # The whole row and its newline: no byte mapping needed.
            return 0.0, self._line_width(text) + self._metrics.horizontalAdvance(" ")
        line = self._line_map(row)
        if line is None or end <= line.start or start > line.end:
            return None
        through = end > line.end
        left = self._cursor_x(row, line.column(max(start, line.start)))
        right = self._cursor_x(row, len(text) if through else line.column(end))
        if through:
            right += self._metrics.horizontalAdvance(" ")
        return (left, right) if right > left else None

    def selection_bounds(self):
        """(start, end) byte offsets of the selection, or None without a caret."""
        if self.caret is None:
            return None
        return min(self.anchor, self.caret), max(self.anchor, self.caret)

    def set_selection(self, anchor, caret, *, user=False):
        """Select ``[anchor, caret)`` in source byte offsets; the file is never changed."""
        if user:
            self.selection_version += 1
        if (anchor, caret) != (self.anchor, self.caret):
            self.anchor, self.caret = anchor, caret
            self.viewport().update()

    def clear_selection(self):
        self.selection_version += 1
        if self.caret is not None:
            self.anchor = self.caret = None
            self.viewport().update()

    def selected_text(self):
        """The selection's text when it lies within the shown page, else "".

        Ctrl+C reads the file instead, so a selection beyond the page copies too.
        """
        bounds, page = self.selection_bounds(), self.page
        if bounds is None or page is None or not page.line_starts or not page.raw:
            return ""
        base = page.line_starts[0]
        if bounds[0] < base or bounds[1] > base + len(page.raw):
            return ""
        return page.raw[bounds[0] - base:bounds[1] - base].decode(page.encoding, errors="replace")

    def shows(self, offset):
        """Whether the cursor position ``offset`` is on a fully visible row."""
        row = self._row_of(offset)
        rows = max(1, self.viewport().height() // self.line_height())
        # At the file end the last line is on the partial row; it cannot scroll further.
        return row is not None and (row < rows or row == rows and self.at_end)

    def reveal_caret(self):
        """Scroll horizontally so the caret's column is inside the text area."""
        row = self._row_of(self.caret)
        if row is None:
            return
        x = 0.0 if row >= len(self.lines) else self._caret_x(row)
        bar = self.horizontalScrollBar()
        width = self.viewport().width() - self.text_origin()
        margin = min(max(0, width // 4), self._metrics.horizontalAdvance("0") * 4)
        if x < bar.value():
            bar.setValue(max(0, int(x) - margin))
        elif x > bar.value() + width - 2:
            bar.setValue(int(x) - width + margin)

    def _offset_at(self, point, *, character=False):
        """Byte offset of the nearest cursor position under a viewport point.

        With ``character`` it is the start of the character drawn there; right
        of a line's text the last character counts.
        """
        if not self.lines:
            return None
        row = max(0, min(len(self.lines) - 1, int(point.y()) // self.line_height()))
        line = self._line_map(row)
        if line is None:
            return None
        text = self.lines[row]
        x = point.x() - self.text_origin() + self.horizontalScrollBar().value()
        if character:
            column = min(len(text) - 1, char_at_x(text, x, self.font(), self, self._tab_option)) if text else 0
        else:
            column = cursor_at_x(text, x, self.font(), self, self._tab_option)
        return max(self.text_start, line.offset(column))

    def focusInEvent(self, event):
        super().focusInEvent(event)
        if self.caret is not None:
            self.viewport().update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        if self.caret is not None:
            self.viewport().update()

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton and
                event.position().x() >= self.text_origin() - 8):
            offset = self._offset_at(event.position())
            if offset is not None:
                extend = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier) and self.caret is not None
                self.set_selection(self.anchor if extend else offset, offset, user=True)
                self._dragging = True
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        """Select the word under the pointer, read from the file; it is never changed."""
        point = event.position()
        if (event.button() != Qt.MouseButton.LeftButton or not self.lines or
                point.x() < self.text_origin() - 8):
            super().mouseDoubleClickEvent(event)
            return
        offset = self._offset_at(point, character=True)
        self._dragging = False
        if offset is not None:
            self.on_word(offset)
        event.accept()

    @staticmethod
    def _selection_command(event):
        """(command, extend) for Ctrl(+Shift)+Left/Right/Up/Down, else None."""
        modifiers = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        control, shift = Qt.KeyboardModifier.ControlModifier, Qt.KeyboardModifier.ShiftModifier
        if modifiers != control and modifiers != control | shift:
            return None
        command = {Qt.Key.Key_Left: "word_left", Qt.Key.Key_Right: "word_right",
                   Qt.Key.Key_Up: "paragraph_up", Qt.Key.Key_Down: "paragraph_down"}.get(event.key())
        return None if command is None else (command, modifiers == control | shift)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.highlight_pattern:
            self.set_highlight_pattern("")
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.SelectAll):
            self.on_select_all()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.Copy):
            self.on_copy()
            event.accept()
            return
        command = self._selection_command(event)
        if command is not None:
            self.on_selection_key(*command)
            event.accept()
            return
        lines = self._key_scroll_lines(event)
        if lines:
            self.on_wheel(lines)
            event.accept()
            return
        super().keyPressEvent(event)

    def _key_scroll_lines(self, event):
        """Rows to scroll for Up/Down/PageUp/PageDown, or 0.

        The vertical bar holds a normalized byte position, so its own single
        and page steps would jump by bytes; these keys follow visible rows
        like the wheel, one overlapping row per page.
        """
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier |
                                Qt.KeyboardModifier.MetaModifier):
            return 0
        key = event.key()
        if key in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            return -1 if key == Qt.Key.Key_Up else 1
        if key not in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            return 0
        rows = max(1, self.viewport().height() // self.line_height())
        if self.truncated:
            # Rows hidden behind a cut long line were never on screen.
            rows = min(rows, max(1, len(self.lines)))
        step = max(1, rows - 1)
        return -step if key == Qt.Key.Key_PageUp else step

    def wheelEvent(self, event):
        if font_settings().handle_wheel(event):
            return
        measured = self.monitor is not None and self.monitor.enabled
        started = time.perf_counter() if measured else 0
        try:
            self._handle_wheel(event)
        finally:
            if measured:
                self.monitor.record('wheel_ms', (time.perf_counter() - started) * 1000)

    def _handle_wheel(self, event):
        if self._horizontal_wheel.handle(event, self.horizontalScrollBar(), self.line_height()):
            return
        pixels = event.pixelDelta().y()
        angle = event.angleDelta().y()
        if pixels:
            self.wheel_remainder -= pixels / self.line_height()
        elif angle:
            self.wheel_remainder -= angle * max(1, QApplication.wheelScrollLines()) / 120
        else:
            event.ignore()
            return
        lines = int(self.wheel_remainder)
        self.wheel_remainder -= lines
        if lines:
            self.on_wheel(lines)
        event.accept()


class Window(QMainWindow):
    open_failed = Signal()
    file_opened = Signal()
    modified_changed = Signal(bool)
    edit_saved = Signal(object, object)
    edit_exported = Signal(object, object)
    edit_replaced = Signal(int, object, object)
    edit_close_ready = Signal()
    search_status_changed = Signal(str)
    view_mode_changed = Signal()
    backup_restore_failed = Signal(object)  # the backup.read_manifest() spec that could not be restored

    def __init__(self):
        super().__init__()
        self.setWindowTitle("gaviEditor")
        self.setWindowIcon(QIcon(str(Path(__file__).with_name("icon.ico"))))
        self.setAcceptDrops(True)
        self.resize(1000, 700)
        self.performance = PerformanceMonitor()
        self.viewer = Viewer(self)
        self.viewer.monitor = self.performance
        self.setCentralWidget(self.viewer)
        self.viewer.on_seek = self.seek
        self.viewer.on_resize = self._viewer_resized
        self.viewer.on_wheel = self.scroll_lines
        self.viewer.on_release = self._slider_released
        self.viewer.on_selection_key = self._queue_read_job
        self.viewer.on_select_all = lambda: self._queue_read_job("select_all")
        self.viewer.on_copy = lambda: self._queue_read_job("copy")
        self.viewer.on_word = lambda offset: self._queue_read_job("word", offset)
        self.viewer.painted.connect(self._painted)
        self.performance_overlay = PerformanceOverlay(self.performance, self)
        self.performance_overlay.timer.timeout.connect(self._place_overlay)
        self.index_timer = QTimer(self)
        self.index_timer.setInterval(200)
        self.index_timer.timeout.connect(self._poll_index)
        self.bridge = Bridge()
        self.bridge.opened.connect(self._opened)
        self.bridge.page.connect(self._page)
        self.bridge.progress.connect(self._progress)
        self.bridge.indexed.connect(self._indexed)
        self.bridge.error.connect(self._error)
        self.bridge.seek_done.connect(self._seek_done)
        self.bridge.page_error.connect(self._page_error)
        self.bridge.export_done.connect(self._read_export_finished)
        self.bridge.search_done.connect(self._read_search_finished)
        self.bridge.select_all_done.connect(self._read_select_all_finished)
        self.bridge.line_ready.connect(self._read_line_ready)
        self.bridge.view_newline.connect(self._view_newline_ready)
        self.bridge.boundary_progress.connect(self._boundary_index_progress)
        self.bridge.syntax_ready.connect(self._syntax_ready)
        self.bridge.markdown_ready.connect(self._markdown_ready)
        self.bridge.edit_syntax_ready.connect(self._edit_syntax_ready)
        self.bridge.read_selection_done.connect(self._read_selection_done)
        self.pool = TrackedExecutor(max_workers=3, thread_name_prefix="gavi")
        # Read-only selection keys run one at a time, in order, each taking the
        # selection left by the previous one; see _start_read_job.
        self._read_jobs = deque()
        self._read_job_token = 0
        self._read_job_running = False
        self._read_job_cancel = threading.Event()
        self._caret_reveal_request = None
        self.generation = 0
        self.request = 0
        self.stop = threading.Event()
        self._search_cancel = threading.Event()
        self._search_request = 0
        self._search_text = ""
        self._search_case_sensitive = True
        self._search_start = 0
        self._search_can_wrap = False
        self._search_backward = False
        self._search_next = None
        self._search_prev = None
        self._search_status = None
        self._read_line_cancel = threading.Event()
        self._read_line_request = 0
        self._read_line_running = False
        self._read_line_pending = False
        self._read_line_timer = QTimer(self)
        self._read_line_timer.setSingleShot(True)
        self._read_line_timer.setInterval(150)
        self._read_line_timer.timeout.connect(self._start_read_line)
        self._view_newline_stop = threading.Event()
        # (label, final) last shown for the read view of this reader.
        self._view_newline_value = None
        self._view_newline_label = QLabel(tr("줄바꿈 확인 중"), self)
        self._view_newline_label.setObjectName("statusChip")
        self.statusBar().addPermanentWidget(self._view_newline_label)
        self._boundary_label = QLabel(tr("문자 경계 미확인"), self)
        self._boundary_label.setObjectName("statusWarningChip")
        self._boundary_label.setToolTip(tr("긴 줄에서 문자 경계를 확정하지 못해 일부 문자가 다르게 보일 수 있습니다."))
        self._boundary_label.hide()
        self.statusBar().addPermanentWidget(self._boundary_label)
        self._syntax_label = QLabel(self)
        self._syntax_label.setObjectName("statusChip")
        self._syntax_label.hide()
        self.statusBar().addPermanentWidget(self._syntax_label)
        self._syntax_language = None
        self._syntax_control = None
        self._markdown_view = None
        self._markdown_pending = False
        self._markdown_request = 0
        # Edit mode colours: spans shown now, spans of a revision not yet
        # displayed, one job at a time, and recent single edits to follow.
        self._edit_syntax = None
        self._edit_syntax_next = None
        self._edit_syntax_running = False
        self._edit_history = OrderedDict()
        self._edit_seen = OrderedDict()
        self.path = None
        self.reader = None
        self.pending_read = None
        self._seek_running = False
        self._pending_seek = None
        self._resize_pending = False
        self._closed = False
        self.pending_lines = 0
        self.wheel_request = None
        self.size = 0
        self.open_started = 0.0
        self.first_page = False
        self._first_page_hidden = None
        self._index_complete_status = None
        self.checkpoints = []
        self._encoding_label = "UTF-8"
        self.edit_controller = None
        self.edit_canvas = None
        self.edit_pending = 0
        self.edit_dirty = False
        self.edit_saving = False
        self.edit_replacing = False  # one replace job at a time; see replace_blocked()
        self.edit_close_after_save = False
        self.edit_save_succeeded = False
        self._edit_loaded = False
        self._edit_open_failed = False
        # Crash backups: the directory for new edit files, the last backed-up
        # revision and manifest, whether quitting kept the backup, and the
        # manifest spec being restored (until its first page arrives).
        self.scratch_dir = None
        self._backup_revision = None
        self._backup_manifest = None
        self._backup_kept = False
        self._backup_running = False
        self._restoring_backup = None
        self._retired_edit_controllers = []
        self._edit_encoding_label = "UTF-8"
        self._edit_source_encoding = "utf-8"
        self._edit_converted = False
        self._position_key = None
        self._viewport_key = None
        self._viewport_position = None
        self._position_value = None
        self._status_modified = False
        self._newline_revision = None
        self._newline_value = None
        self._position_timer = QTimer(self)
        self._position_timer.setSingleShot(True)
        self._position_timer.setInterval(200)
        self._position_timer.timeout.connect(self._request_position)
        self.csv_model = None
        self.csv_view = None
        self._cell_dialog = None
        self._csv_pending = None
        self._csv_generation = 0
        self._csv_separator = None
        # A tab restored from the session opens its file when first shown;
        # until then _restore_spec describes it.
        self._restore_spec = None
        self._deferred_open = False
        self._edit_load_callbacks = []  # run once when the edit model shows its first page
        file_menu = self.menuBar().addMenu(tr("파일"))
        self._action(file_menu, tr("열기…"), "Ctrl+O", self.open_dialog)
        move_menu = self.menuBar().addMenu(tr("이동"))
        self._action(move_menu, tr("파일 처음"), "Ctrl+Home", lambda: self.seek(0))
        self._action(move_menu, tr("파일 끝"), "Ctrl+End", lambda: self.seek(self.size))
        self._action(move_menu, tr("바이트 오프셋…"), "Ctrl+G", self.goto_dialog)
        self._action(self.menuBar().addMenu(tr("보기")), tr("성능 표시"), "F12", self.toggle_performance)
        self.statusBar().showMessage(tr("파일을 여세요."))
        self._font_reflow_pending = False
        self._layout_pending = False
        self._theme = current_theme()
        self._theme_connected = True
        font_settings().changed.connect(self.apply_font)
        font_settings().line_numbers_changed.connect(self.apply_line_numbers)
        font_settings().tab_width_changed.connect(self.apply_tab_width)
        font_settings().theme_changed.connect(self.apply_theme)
        self.apply_theme(self._theme)

    def apply_theme(self, theme_or_name):
        if self._closed:
            return
        theme = get_theme(theme_or_name) if isinstance(theme_or_name, str) else theme_or_name
        self._theme = theme
        if self.isWindow():
            apply_application_theme(theme)
            apply_window_chrome(self, theme)
        self.viewer.apply_theme(theme)
        if self.edit_canvas is not None:
            self.edit_canvas.apply_theme(theme)
        self.performance_overlay.apply_theme(theme)

    def apply_line_numbers(self, show):
        """Show or hide line numbers; the line count and file reads are unchanged."""
        if self._closed:
            return
        self.viewer.set_line_numbers(show)
        if self.edit_canvas is not None:
            self.edit_canvas.set_line_numbers(show)
        if self.isVisible():
            self.viewer.refresh_layout()
        else:
            self._layout_pending = True

    def apply_tab_width(self, width):
        """Change tab stops; the line count and file reads are unchanged."""
        if self._closed:
            return
        self.viewer.set_tab_width(width)
        if self.edit_canvas is not None:
            self.edit_canvas.set_tab_width(width)
        if self.isVisible():
            self.viewer.refresh_layout()
        else:
            self._layout_pending = True

    def apply_font(self, font):
        """Apply the display font without reopening or re-indexing the file."""
        if self._closed:
            return
        self.viewer.apply_font(font)
        if self.edit_canvas is not None:
            self.edit_canvas.apply_font(font)
        if self.csv_view is not None:
            self.csv_view.apply_font(font)
        if self._markdown_view is not None:
            self._markdown_view.apply_font(font)
        # Hidden tabs re-measure and read their bounded viewport when shown.
        if self.isVisible():
            self._reflow_font()
        else:
            self._font_reflow_pending = True

    def _reflow_font(self):
        self._font_reflow_pending = False
        self._layout_pending = False
        if self._closed:
            return
        self.viewer.refresh_layout()
        if self.edit_canvas is not None:
            self.edit_canvas.update_rows()
        elif self.reader is not None and self.viewer.size:
            # Same path as a resize: keep the first visible offset and read
            # the new number of visible lines.
            self._viewer_resized()

    def showEvent(self, event):
        super().showEvent(event)
        if self.isWindow():
            apply_window_chrome(self, self._theme)
        font = current_font()
        views = (self.viewer, self.edit_canvas, self.csv_view)
        # Reparenting a tab can restore the font Qt cached at stylesheet polish.
        if (any(view is not None and view.font() != font for view in views)
                or (self._markdown_view is not None and self._markdown_view.document().defaultFont() != font)):
            self.apply_font(font)
        elif self._font_reflow_pending:
            self._reflow_font()
        elif self._layout_pending:
            self._layout_pending = False
            self.viewer.refresh_layout()
        if self._markdown_view is not None:
            self._markdown_view.setGeometry(self.viewer.rect())

    def _action(self, menu, name, shortcut, callback):
        action = QAction(name, self)
        action.setShortcut(shortcut)
        action.triggered.connect(callback)
        menu.addAction(action)

    def begin_edit_from_backup(self, spec):
        """Enter edit mode with the document rebuilt from a crash backup manifest."""
        self.path = spec.path
        self._restoring_backup = spec
        if not self.begin_edit(restore=spec):
            self._restoring_backup = None
            return False
        return True

    def _backup_finished(self, revision, manifest, error):
        self._backup_running = False
        if error is None:
            self._backup_revision, self._backup_manifest = revision, manifest

    def begin_edit(self, restore=None):
        if self.edit_saving:
            return False
        if self.edit_controller is not None:
            self.edit_canvas.setFocus()
            return True
        try:
            from gavi_core import EditableDocument
        except (ImportError, AttributeError):
            QMessageBox.warning(self, tr("편집 오류"), tr("편집 엔진을 사용할 수 없습니다."))
            return False
        from .edit_canvas import EditCanvas
        from .edit_controller import EditController

        # Keep focus with this document during asynchronous edit setup. If the
        # user changes panes before it finishes, do not take focus back.
        if self.isVisible():
            self.viewer.setFocus()
        self._resize_pending = False
        self._reset_read_jobs()
        self._search_cancel.set()
        self._search_request += 1
        self._read_line_cancel.set()
        self._read_line_timer.stop()
        self._read_line_request += 1
        self._read_line_pending = False
        self._view_newline_stop.set()
        self._view_newline_label.hide()
        self._boundary_label.hide()
        self._cancel_index()
        # The edit canvas colours the edit model itself (_update_edit_syntax).
        self._stop_syntax()
        self._reset_edit_syntax()
        self.close_markdown_preview()
        if self.performance.enabled:
            self.performance_overlay.set_enabled(False)
        self.generation += 1
        self.request += 1
        self._pending_seek = None
        self.pending_lines = 0
        self.wheel_request = None
        canvas = EditCanvas(self.viewer.viewport())
        canvas.monitor = self.performance
        canvas.apply_theme(self._theme)
        self.viewer.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewer.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        canvas.setGeometry(self.viewer.viewport().rect())
        canvas.setEnabled(False)
        self.viewer.viewport().installEventFilter(self)
        self._manual_edit_utf8 = bool(self.reader and getattr(self.reader, "manual_utf8", False))
        if restore is not None:
            self._edit_source_encoding = restore.encoding
        else:
            self._edit_source_encoding = self.reader.view_encoding if self.reader is not None else "utf-8"
        self._edit_converted = self.path is not None and self._edit_source_encoding != "utf-8"
        open_control = None
        if self._edit_converted and restore is None:
            from .encoding import ExportProgress

            open_control = ExportProgress()
        factory = EditableDocument
        if self.scratch_dir is not None:
            from functools import partial

            # Edit files live in this process's backup directory.
            factory = partial(EditableDocument, scratch_dir=str(self.scratch_dir))
        controller = EditController(factory, self.path, self, manual_utf8=self._manual_edit_utf8,
                                    view_encoding=self._edit_source_encoding,
                                    manual_encoding=bool(self.reader and self.reader.manual_encoding),
                                    open_control=open_control,
                                    expected_source=self.reader.source_fingerprint if self.reader else None,
                                    scratch_dir=self.scratch_dir, restore=restore)
        self._backup_revision = self._backup_manifest = None
        self._backup_kept = self._backup_running = False
        controller.backup_finished.connect(self._backup_finished)
        self.edit_controller = controller
        self.edit_canvas = canvas
        canvas.command.connect(self._edit_command)
        canvas.selection_requested.connect(self._edit_select)
        canvas.seek_requested.connect(self._edit_seek)
        canvas.rows_changed.connect(self._edit_rows)
        canvas.highlight_cleared.connect(self._clear_search_highlight)
        controller.updated.connect(self._edit_updated)
        controller.status.connect(self._edit_status)
        controller.encoding_detected.connect(self._edit_encoding)
        controller.copied.connect(QApplication.clipboard().setText)
        controller.failed.connect(self._edit_error)
        controller.cleanup_warning.connect(lambda message: QMessageBox.warning(self, tr("임시 파일 정리"), message))
        controller.settled.connect(self._edit_settled)
        controller.save_finished.connect(self._edit_save_finished)
        controller.export_finished.connect(self._edit_export_finished)
        controller.search_finished.connect(self._edit_search_finished)
        controller.select_all_finished.connect(self._edit_select_all_finished)
        controller.replace_finished.connect(self._edit_replace_finished)
        controller.position_ready.connect(self._edit_position_ready)
        controller.viewport_line_ready.connect(self._edit_viewport_line_ready)
        controller.newline_ready.connect(self._edit_newline_ready)
        controller.format_promoted.connect(self._edit_format_promoted)
        controller.format_changed.connect(self._edit_format_changed)
        controller.csv_ready.connect(self._csv_ready)
        controller.csv_config_failed.connect(self._csv_config_failed)
        controller.csv_page_ready.connect(self._csv_page_ready)
        controller.csv_page_failed.connect(self._csv_page_failed)
        controller.csv_filter_progress.connect(self._csv_filter_progress)
        controller.csv_edited.connect(self._csv_edited)
        controller.csv_edit_failed.connect(self._csv_edit_failed)
        if open_control is not None:
            progress = QProgressDialog(tr("편집용 임시 파일 준비 중…"), tr("취소"), 0, 1000, self)
            progress.setWindowModality(Qt.WindowModality.NonModal)
            progress.setAutoClose(False)
            progress.setAutoReset(False)
            progress.setMinimumDuration(250)
            progress.canceled.connect(open_control.cancel)
            timer = QTimer(progress)
            timer.setInterval(100)
            timer.timeout.connect(lambda: progress.setValue(
                min(1000, open_control.done * 1000 // max(1, open_control.total))))

            open_finished = False

            def finished_open(*_args):
                nonlocal open_finished
                if open_finished:
                    return
                open_finished = True
                timer.stop()
                controller.updated.disconnect(finished_open)
                controller.failed.disconnect(finished_open)
                progress.close()
                progress.deleteLater()

            controller.updated.connect(finished_open)
            controller.failed.connect(finished_open)
            timer.start()
        self.edit_pending += 1
        controller.start()
        canvas.show()
        self._edit_rows(max(1, canvas.viewport().height() // canvas.line_height()))
        self.statusBar().showMessage(tr("편집 문서 여는 중…"))
        return True

    def eventFilter(self, watched, event):
        if self._markdown_view is not None and watched is self.viewer and event.type() == QEvent.Type.Resize:
            self._markdown_view.setGeometry(watched.rect())
        if self.edit_canvas is not None and watched is self.viewer.viewport() and event.type() == QEvent.Type.Resize:
            self.edit_canvas.setGeometry(watched.rect())
            if self.csv_view is not None:
                self.csv_view.setGeometry(watched.rect())
        return super().eventFilter(watched, event)

    def _edit_command(self, command, value):
        if command == "paste":
            value = QApplication.clipboard().text()
        if command != "copy":
            self._search_status = None
            if self.edit_canvas.highlight_pattern:
                self.edit_canvas.set_highlight_pattern("")
        if self._position_value is None or self._newline_value is None or not self._newline_value[1]:
            self._position_key = None
        if self.edit_canvas.top_line is None:
            self._viewport_key = None
        if self.edit_controller.command(command, value):
            self.edit_pending += 1

    def _edit_select(self, anchor, caret, revision):
        self._search_status = None
        if self.edit_canvas.highlight_pattern:
            self.edit_canvas.set_highlight_pattern("")
        if self._position_value is None or self._newline_value is None or not self._newline_value[1]:
            self._position_key = None
        if self.edit_canvas.top_line is None:
            self._viewport_key = None
        if self.edit_controller.select(anchor, caret, revision):
            self.edit_pending += 1

    def _edit_seek(self, offset):
        self._search_status = None
        if self._position_value is None or self._newline_value is None or not self._newline_value[1]:
            self._position_key = None
        if self.edit_canvas.top_line is None:
            self._viewport_key = None
        if self.edit_controller.seek(offset):
            self.edit_pending += 1

    def _edit_rows(self, rows):
        if self.edit_controller.set_rows(rows):
            self.edit_pending += 1

    def _set_edit_canvas_enabled(self, enabled):
        canvas = self.edit_canvas
        if canvas is None:
            return
        if not enabled and canvas.hasFocus():
            # Leave a focus anchor in this pane while edits are disabled. If
            # the user changes focus, the anchor naturally stops matching.
            self.viewer.setFocus()
        restore_focus = (enabled and not canvas.isEnabled() and self.viewer.hasFocus() and
                         self.isVisible() and self.csv_view is None and self._markdown_view is None)
        canvas.setEnabled(enabled)
        if restore_focus:
            canvas.setFocus()

    def _edit_updated(self, page, selection, modified, size):
        if self._closed:
            return
        self.first_page = True
        self._edit_loaded = True
        self._restoring_backup = None
        self.size = size
        self.edit_canvas.show_edit_page(page, selection, size)
        if self._edit_load_callbacks:
            callbacks, self._edit_load_callbacks = self._edit_load_callbacks, []
            for callback in callbacks:
                QTimer.singleShot(0, callback)
        self._update_edit_syntax(page, size)
        self._set_edit_canvas_enabled(not self.edit_saving)
        if self.csv_model is not None:
            self.csv_model.reset_revision(page.revision)
            self.csv_view.setEnabled(not self.edit_saving)
            self._scan_csv_filter()
        if self._csv_pending is not None:
            separator = self._csv_pending
            self._csv_pending = None
            self._activate_csv(separator)
        self._status_modified = modified
        key = (page.revision, selection.caret)
        if page.revision != self._newline_revision:
            self._newline_revision = page.revision
            self._newline_value = None
        viewport_key = (page.revision, page.lines[0].offsets[0])
        changed = False
        if key != self._position_key:
            self._position_key = key
            self._position_value = None
            changed = True
        if viewport_key != self._viewport_key:
            if page.start_offset == 0:
                self._viewport_position = (1, 1)
            elif self._viewport_key != (page.stable_start_revision, viewport_key[1]):
                self._viewport_position = self._shifted_viewport_position(page.top_shift)
            self._viewport_key = viewport_key
            self.edit_canvas.set_top_line(None if self._viewport_position is None else self._viewport_position[0])
            changed = True
        if changed:
            self._position_timer.start()
        self._render_edit_status()

    def _shifted_viewport_position(self, shift):
        """First row position from the previous one and how the row moved, or None."""
        if (shift is None or self._viewport_position is None or
                self._viewport_key != (shift.revision, shift.offset)):
            return None
        line, column = self._viewport_position
        if shift.column is None or (shift.relative and column is None):
            column = None
        else:
            column = column + shift.column if shift.relative else shift.column
        return line + shift.lines, column

    def _request_position(self):
        if (self.edit_controller is not None and self._position_key is not None and
                self._viewport_key is not None and self._position_key[0] == self._viewport_key[0]):
            known = self._viewport_position
            if known is not None and known[1] is None:
                # Only the line is known: the worker locates the row for its column.
                known = None
            self.edit_controller.locate(*self._position_key, self._viewport_key[1], known)

    def _edit_position_ready(self, revision, caret, line, column):
        if self._position_key != (revision, caret):
            return
        self._position_value = (line, column)
        self._render_edit_status()

    def _edit_viewport_line_ready(self, revision, offset, line, column):
        if self._viewport_key == (revision, offset) and self.edit_canvas is not None:
            if line is None and self._viewport_position is not None:
                return  # keep the line number measured from the previous row
            self._viewport_position = None if line is None else (line, column)
            self.edit_canvas.set_top_line(line)

    def _edit_newline_ready(self, revision, newline, complete):
        if revision == self._newline_revision:
            self._newline_value = (newline, complete)
            self._render_edit_status()

    def _render_edit_status(self):
        if self.csv_model is not None and self.csv_model.indexed:
            self._show_csv_filter_status()
            return
        if self._position_key is None:
            return
        byte_label = tr("편집 UTF-8 바이트") if self._edit_converted else tr("바이트")
        if self._position_value is None:
            location = tr("줄·열 계산 중")
        elif self._position_value[0] is None:
            location = tr("줄·열 미확인")
        else:
            location = tr("{line}줄 {column}열", line=f"{self._position_value[0]:,}",
                          column=f"{self._position_value[1]:,}")
        if self._newline_value is None:
            newline = tr("줄바꿈 확인 중")
        else:
            value, complete = self._newline_value
            newline = _newline_text(value) + (tr(" (표본)") if not complete else "")
        state = tr("수정됨") if self._status_modified else tr("저장됨")
        self.statusBar().showMessage(" | ".join((
            _size_text(self.size), self._edit_encoding_label, f"{byte_label} {self._position_key[1]:,}",
            location, newline, state, *([self._search_status] if self._search_status else []))))

    def _edit_encoding(self, guess):
        manual = bool(self.reader and self.reader.manual_encoding)
        qualifier = "BOM" if guess.bom else tr("수동") if manual else tr("ASCII 표본") if guess.encoding == "ascii" else tr("추정")
        self._edit_encoding_label = f"{self._edit_source_encoding.upper()} ({qualifier})"

    def _edit_format_promoted(self):
        self._edit_converted = True

    def _edit_format_changed(self, encoding, bom):
        self._edit_source_encoding = encoding
        self._edit_encoding_label = f"{encoding.upper()} ({'BOM' if bom else tr('수동')})"
        self._render_edit_status()

    def _edit_status(self, modified, size):
        self.size = size
        self.edit_dirty = modified
        self.modified_changed.emit(modified)

    def _edit_error(self, message):
        if self._closed:
            return
        if not self._edit_loaded:
            self._edit_open_failed = True
            self._csv_pending = None
        self.statusBar().showMessage(message)
        QMessageBox.warning(self, tr("편집 오류"), message)

    def _edit_settled(self):
        self.edit_pending = max(0, self.edit_pending - 1)
        if not self.edit_pending and self._edit_open_failed:
            self._position_timer.stop()
            self._position_key = None
            self._viewport_key = None
            self.edit_controller.close()
            self._retired_edit_controllers.append(self.edit_controller)
            self.edit_controller = None
            self.edit_canvas.hide()
            self.edit_canvas.deleteLater()
            self.edit_canvas = None
            self.viewer.viewport().removeEventFilter(self)
            self.viewer.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.viewer.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.viewer.viewport().update()
            self._edit_open_failed = False
            if self._restoring_backup is not None:
                spec, self._restoring_backup = self._restoring_backup, None
                self.backup_restore_failed.emit(spec)
                return
            self.statusBar().showMessage(tr("읽기 전용 | 인코딩을 확인하세요."))
            self._boundary_label.setVisible(self.viewer.boundary_uncertain)
            self._resume_view_newline()
            if self.reader is not None and not self.viewer.lines:
                # Starting edit mode invalidated any pending first read page.
                self.seek(self.viewer.offset)
            else:
                self._schedule_read_line()
            return
        if (not self.edit_pending and self.edit_close_after_save and
                self.edit_save_succeeded and not self.edit_dirty):
            self.edit_close_after_save = False
            self.edit_close_ready.emit()

    def _edit_save_finished(self, path, error):
        self.edit_saving = False
        self.edit_save_succeeded = error is None
        if error is not None:
            self.edit_close_after_save = False
            self._set_edit_canvas_enabled(True)
            if self.csv_view is not None:
                self.csv_view.setEnabled(True)
        self.edit_saved.emit(path, error)

    def _edit_export_finished(self, path, error):
        self.edit_saving = False
        if error is not None:
            self._set_edit_canvas_enabled(True)
            if self.csv_view is not None:
                self.csv_view.setEnabled(True)
        self.edit_exported.emit(path, error)

    def save_edit(self, path, control, transaction):
        if self.edit_controller is None:
            return False
        if self.edit_saving:
            return False
        if self.edit_controller.save(path, control, transaction):
            self.edit_pending += 1
            self.edit_saving = True
            self.edit_save_succeeded = False
            self._set_edit_canvas_enabled(False)
            if self.csv_view is not None:
                self.csv_view.setEnabled(False)
            return True
        return False

    def save_edit_with_encoding(self, path, target, bom, control, transaction):
        if self.edit_controller is None or self.edit_saving:
            return False
        if self.edit_controller.save_with_encoding(path, target, bom, control, transaction):
            self.edit_pending += 1
            self.edit_saving = True
            self.edit_save_succeeded = False
            self._set_edit_canvas_enabled(False)
            if self.csv_view is not None:
                self.csv_view.setEnabled(False)
            return True
        return False

    def export_edit(self, path, target, bom, newline, control):
        if self.edit_controller is None or self.edit_saving:
            return False
        if self.edit_controller.export(path, target, bom, newline, control):
            self.edit_pending += 1
            self.edit_saving = True
            self._set_edit_canvas_enabled(False)
            if self.csv_view is not None:
                self.csv_view.setEnabled(False)
            return True
        return False

    def normalize_edit_newlines(self, newline, conversion_control, edit_control):
        if self.edit_controller is None or self.edit_saving:
            return False
        if self.edit_controller.normalize_newlines(newline, conversion_control, edit_control):
            self.edit_pending += 1
            self.edit_saving = True
            self._set_edit_canvas_enabled(False)
            if self.csv_view is not None:
                self.csv_view.setEnabled(False)
            return True
        return False

    def export_readonly(self, path, target, bom, newline, control, transaction=None):
        if self.reader is None or self.edit_controller is not None or self.edit_saving:
            return False
        reader = self.reader
        source = reader.view_encoding
        self.edit_saving = True
        self.edit_pending += 1

        def run():
            try:
                import codecs

                from .encoding import export_encoded_copy

                prefix = reader.read(0, min(4, reader.size))
                signatures = ((codecs.BOM_UTF32_LE, None), (codecs.BOM_UTF32_BE, None),
                              (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                              (codecs.BOM_UTF16_BE, "utf-16-be"))
                signature = next(((marker, name) for marker, name in signatures if prefix.startswith(marker)), None)
                if signature is not None and signature[1] != source:
                    raise ValueError(tr("파일의 BOM이 선택한 인코딩과 일치하지 않습니다."))
                if transaction is None:
                    warning = export_encoded_copy(reader, path, target, source=source, source_bom=signature is not None,
                                                  target_bom=bom, newline=newline, cancelled=control.is_cancelled,
                                                  progress=control.update)
                else:
                    warning = transaction(reader, path, target, source, signature is not None, bom, newline, control)
            except Exception as exc:  # noqa: BLE001 - report worker errors to the UI
                self.bridge.export_done.emit(path, error_text(exc), None)
                return
            self.bridge.export_done.emit(path, None, warning)

        self.pool.submit(run)
        return True

    def _read_export_finished(self, path, error, warning):
        self.edit_saving = False
        self.edit_pending -= 1
        self.edit_exported.emit(path, error)
        if error is not None:
            QMessageBox.warning(self, tr("변환 오류"), error)
        elif warning:
            QMessageBox.warning(self, tr("임시 파일 정리"), warning)

    def search(self, text, repeat=False, *, case_sensitive=True, from_start=False, backward=False, from_end=False):
        if self.edit_saving:
            return
        if self.csv_view is not None:
            QMessageBox.warning(self, tr("찾기"), tr("텍스트 보기로 전환한 뒤 검색하세요."))
            return
        self._search_cancel.set()
        self._search_cancel = threading.Event()
        self._search_request += 1
        if (text, case_sensitive) != (self._search_text, self._search_case_sensitive):
            self._search_next = None
            self._search_prev = None
        self._search_text, self._search_case_sensitive = text, case_sensitive
        self._search_backward = backward
        self._search_status = None
        self.viewer.set_highlight_pattern("")
        if self.edit_canvas is not None:
            self.edit_canvas.set_highlight_pattern("")
        if self.edit_controller is not None:
            if self.edit_controller.search(text, from_start=from_start, case_sensitive=case_sensitive,
                                           backward=backward, from_end=from_end):
                self.edit_pending += 1
                if self._newline_value is None or not self._newline_value[1]:
                    self._position_timer.start()
            return
        if self.reader is None:
            return
        if self.reader.view_encoding != "utf-8":
            QMessageBox.warning(self, tr("찾기"), tr("현재 텍스트 검색은 UTF-8 읽기와 편집에서 지원합니다."))
            return
        reader, cancel = self.reader, self._search_cancel
        request, generation = self._search_request, self.generation
        if backward:
            if from_end:
                end = reader.size
            elif repeat and self._search_prev is not None:
                end = self._search_prev
            elif self.viewer.caret is not None:
                end = self.viewer.selection_bounds()[0]
            else:
                end = self.viewer.offset
            self._search_start = end
            self._search_can_wrap = not from_end and end < reader.size
        else:
            start = 0 if from_start else self.viewer.offset
            if not from_start and repeat and self._search_next is not None:
                start = self._search_next
            self._search_start = start
            self._search_can_wrap = not from_start and start > 0
        self.statusBar().showMessage(tr("검색 중…"))

        def run():
            try:
                from .search import find_previous_utf8, find_utf8

                if backward:
                    found = find_previous_utf8(reader, text, end, cancel.is_set, case_sensitive=case_sensitive)
                else:
                    found = find_utf8(reader, text, start, cancel.is_set, case_sensitive=case_sensitive)
            except InterruptedError:
                return
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.search_done.emit(generation, request, None, error_text(exc))
                return
            self.bridge.search_done.emit(generation, request, found, None)

        self.pool.submit(run)

    def _read_search_finished(self, generation, request, found, error):
        if generation != self.generation or request != self._search_request:
            return
        if error is not None:
            QMessageBox.warning(self, tr("찾기 오류"), error)
            self.search_status_changed.emit(error)
        elif found is None:
            if self._search_can_wrap and self._confirm_search_wrap(self._search_cancel, backward=self._search_backward):
                return
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        else:
            self._search_prev, self._search_next = found
            self.seek(found[0])
            message = tr("검색 결과: 바이트 {offset}", offset=f"{found[0]:,}")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)

    def _search_prompt_owner(self):
        """Return the window a search prompt should belong to.

        Closing a modal box hands activation back to its owner. A search run
        from an active child window of this document's window, such as the
        find dialog, must get the keyboard back there: a prompt owned by the
        document would return focus to the editor.
        """
        active = QApplication.activeWindow()
        parent = active.parentWidget() if active is not None else None
        window = self.window()
        if active is not window and parent is not None and parent.window() is window and active.isVisible():
            return active
        return self

    def _confirm_search_wrap(self, cancellation, *, backward=False):
        if cancellation.is_set() or self._closed:
            return True
        from .search import ask_search_from_start

        owner = self._search_prompt_owner()
        # Not every platform activates the owner again when the prompt closes.
        restore = owner.window() if QApplication.activeWindow() is owner.window() else None
        accepted = ask_search_from_start(owner, backward=backward)
        if self._closed:
            return True
        if restore is not None and restore.isVisible():
            restore.activateWindow()
        if cancellation.is_set():
            return True
        if accepted:
            if backward:
                self.search(self._search_text, case_sensitive=self._search_case_sensitive, backward=True, from_end=True)
            else:
                self.search(self._search_text, case_sensitive=self._search_case_sensitive, from_start=True)
            return True
        return False

    def _edit_search_finished(self, found, error, cancellation, can_wrap):
        if cancellation.is_set() or self._closed:
            return
        if error is not None:
            QMessageBox.warning(self, tr("찾기 오류"), error)
            self.search_status_changed.emit(error)
        elif found is None:
            if can_wrap and self._confirm_search_wrap(cancellation, backward=self._search_backward):
                return
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        else:
            self.search_status_changed.emit(tr("검색 결과: 바이트 {offset}", offset=f"{found[0]:,}"))

    def select_all_matches(self, text, *, case_sensitive=True):
        if self.edit_saving:
            return
        if self.csv_view is not None:
            QMessageBox.warning(self, tr("찾기"), tr("텍스트 보기로 전환한 뒤 검색하세요."))
            return
        self._search_cancel.set()
        self._search_cancel = threading.Event()
        self._search_request += 1
        self._search_text, self._search_case_sensitive = text, case_sensitive
        self._search_next = None
        self._search_prev = None
        if self.edit_controller is not None:
            if self.edit_controller.select_all_matches(text, case_sensitive=case_sensitive):
                self.edit_pending += 1
                if self._newline_value is None or not self._newline_value[1]:
                    self._position_timer.start()
            return
        if self.reader is None:
            return
        if self.reader.view_encoding != "utf-8":
            QMessageBox.warning(self, tr("찾기"), tr("현재 텍스트 검색은 UTF-8 읽기와 편집에서 지원합니다."))
            return
        reader, cancel = self.reader, self._search_cancel
        request, generation = self._search_request, self.generation
        self.statusBar().showMessage(tr("검색 중…"))

        def run():
            try:
                from .search import count_utf8

                count, first = count_utf8(reader, text, 0, cancel.is_set, case_sensitive=case_sensitive)
            except InterruptedError:
                return
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.select_all_done.emit(generation, request, text, 0, None, error_text(exc))
                return
            self.bridge.select_all_done.emit(generation, request, text, count, first, None)

        self.pool.submit(run)

    def _read_select_all_finished(self, generation, request, text, count, first, error):
        if generation != self.generation or request != self._search_request:
            return
        if error is not None:
            QMessageBox.warning(self, tr("찾기 오류"), error)
            self.search_status_changed.emit(error)
        elif count == 0:
            self.viewer.set_highlight_pattern("")
            self._search_next = None
            self._search_prev = None
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        else:
            self.viewer.set_highlight_pattern(text, case_sensitive=self._search_case_sensitive)
            if first is not None:
                self._search_prev, self._search_next = first
                self.seek(first[0])
            message = tr("모두 선택: {count}개 일치", count=f"{count:,}")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)

    def _edit_select_all_finished(self, text, count, _first, error, cancellation):
        if cancellation.is_set() or self._closed:
            return
        if error is not None:
            QMessageBox.warning(self, tr("찾기 오류"), error)
            self.search_status_changed.emit(error)
        elif count == 0:
            if self.edit_canvas is not None:
                self.edit_canvas.set_highlight_pattern("")
            self._search_status = None
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        else:
            if self.edit_canvas is not None:
                self.edit_canvas.set_highlight_pattern(text, case_sensitive=self._search_case_sensitive)
            message = tr("모두 선택: {count}개 일치", count=f"{count:,}")
            self._search_status = message
            self._render_edit_status()
            self.search_status_changed.emit(message)

    def _clear_search_highlight(self):
        self._search_status = None
        if self.edit_controller is not None:
            self.edit_controller.clear_selected_matches()
            self._render_edit_status()

    def replace_blocked(self):
        """Return True, warning when useful, if a replace cannot start now."""
        if self.edit_saving or self.edit_replacing:
            return True
        if self.csv_view is not None:
            QMessageBox.warning(self, tr("바꾸기"), tr("텍스트 보기로 전환한 뒤 검색하세요."))
            return True
        if self.edit_controller is None:
            QMessageBox.warning(self, tr("바꾸기"), tr("편집 모드(Ctrl+E)에서 바꾸기를 사용할 수 있습니다."))
            return True
        return False

    def replace_one(self, find_text, replace_text, *, case_sensitive=True):
        if self.replace_blocked():
            return False
        self._search_text, self._search_case_sensitive = find_text, case_sensitive
        self._search_next = None
        self._search_prev = None
        self._search_status = None
        if self.edit_canvas is not None:
            self.edit_canvas.set_highlight_pattern("")
        if self.edit_controller.replace_one(find_text, replace_text, case_sensitive=case_sensitive):
            self.edit_pending += 1
            self.edit_replacing = "one"
            if self._newline_value is None or not self._newline_value[1]:
                self._position_timer.start()
            return True
        return False

    def replace_all(self, find_text, replace_text, conversion_control=None, edit_control=None, *, case_sensitive=True):
        if self.replace_blocked():
            return False
        self._search_text, self._search_case_sensitive = find_text, case_sensitive
        self._search_next = None
        self._search_prev = None
        self._search_status = None
        if self.edit_canvas is not None:
            self.edit_canvas.set_highlight_pattern("")
        if self.edit_controller.replace_all(find_text, replace_text, conversion_control, edit_control,
                                            case_sensitive=case_sensitive):
            self.edit_pending += 1
            self.edit_replacing = "all"
            self.edit_saving = True
            self._set_edit_canvas_enabled(False)
            if self._newline_value is None or not self._newline_value[1]:
                self._position_timer.start()
            return True
        return False

    def _edit_replace_finished(self, count, next_found, error):
        from .edit_controller import REPLACE_CANCELLED

        # Only "replace all" holds edit_saving; a single replace must not
        # release a lock taken by a save queued behind it.
        mode, self.edit_replacing = self.edit_replacing, False
        if mode == "all" and self.edit_saving:
            self.edit_saving = False
            if self.edit_canvas is not None:
                self._set_edit_canvas_enabled(True)
        self.edit_replaced.emit(count, next_found, error)
        if error is not None:
            QMessageBox.warning(self, tr("바꾸기 오류"), error)
            self.search_status_changed.emit(error)
        elif count == REPLACE_CANCELLED:
            message = tr("바꾸기를 취소했습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        elif count == 0 and next_found is None:
            self._search_status = None
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        elif count > 0:
            message = tr("{count}개 바꿈", count=f"{count:,}")
            self._search_status = message
            self._render_edit_status()
            self.search_status_changed.emit(message)
        elif next_found is not None:
            self.search_status_changed.emit(tr("검색 결과: 바이트 {offset}", offset=f"{next_found[0]:,}"))

    def background_idle(self):
        return (self.pool.idle() and (self.edit_controller is None or self.edit_controller.idle()) and
                all(controller.idle() for controller in self._retired_edit_controllers))

    def supports_table_view(self):
        return self.path is not None and Path(self.path).suffix.lower() in (".csv", ".tsv")

    def supports_markdown_preview(self):
        return language_for_path(self.path) == "markdown"

    def start_csv(self, separator):
        if self.edit_controller is None:
            if self.path is not None and self.reader is None:
                QMessageBox.warning(self, tr("표 보기"), tr("파일 열기가 끝난 뒤 다시 시도하세요."))
                return
            self._csv_pending = separator
            if not self.begin_edit():
                self._csv_pending = None
            return
        if not self._edit_loaded:
            self._csv_pending = separator
            return
        self._activate_csv(separator)

    def _activate_csv(self, separator):
        from .csv_table import CsvTableModel, CsvTableView

        if self.performance.enabled:
            self.performance_overlay.set_enabled(False)
        if not self.show_text():
            return
        self._csv_generation += 1
        generation = self._csv_generation
        model = CsvTableModel(generation, self)
        view = CsvTableView(self.viewer.viewport())
        view.setGeometry(self.viewer.viewport().rect())
        view.setModel(model)
        header = view.horizontalHeader()
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._csv_header_menu)
        model.request_page.connect(self._csv_request_page)
        model.request_edit.connect(self._csv_request_edit)
        model.error.connect(lambda message: QMessageBox.warning(self, tr("표 오류"), message))
        view.copy_error.connect(lambda message: QMessageBox.warning(self, tr("복사 오류"), message))
        view.paste_error.connect(lambda message: QMessageBox.warning(self, tr("붙여넣기 오류"), message))
        self.csv_model, self.csv_view = model, view
        self.edit_canvas.hide()
        view.show()
        view.setFocus()
        self.view_mode_changed.emit()
        if self.edit_controller.csv_configure(separator, generation):
            self.edit_pending += 1

    def _csv_header_menu(self, position):
        from .csv_table import FILTER_PAGE_ROWS

        model, view = self.csv_model, self.csv_view
        if model is None or not self._csv_separator or self.edit_saving:
            return
        header = view.horizontalHeader()
        column = header.logicalIndexAt(position)
        menu = QMenu(view)
        sort_menu = menu.addMenu(tr("이 열 정렬"))
        sort_menu.setEnabled(column >= 0)
        for label, descending, integers in (
            (tr("텍스트 오름차순"), False, False),
            (tr("텍스트 내림차순"), True, False),
            (tr("정수 오름차순"), False, True),
            (tr("정수 내림차순"), True, True),
        ):
            choice = CsvSortQuery(column, descending, integers)
            sort_menu.addAction(label).triggered.connect(lambda checked=False, value=choice: self._set_csv_sort(value))
        clear_sort = menu.addAction(tr("열 정렬 해제"))
        clear_sort.setEnabled(model.sort_query is not None)
        clear_sort.triggered.connect(lambda: self._set_csv_sort(None))
        menu.addSeparator()
        exact = menu.addAction(tr("이 열에서 정확히 일치…"))
        contains = menu.addAction(tr("이 열에서 포함하는 값…"))
        exact.setEnabled(column >= 0)
        contains.setEnabled(column >= 0)
        menu.addSeparator()
        previous = menu.addAction(tr("이전 결과 페이지") if model.sort_query is not None else tr("이전 필터 결과 페이지"))
        following = menu.addAction(tr("다음 결과 페이지") if model.sort_query is not None else tr("다음 필터 결과 페이지"))
        jump = menu.addAction(tr("결과 페이지로 이동…") if model.sort_query is not None else tr("필터 결과 페이지로 이동…"))
        clear = menu.addAction(tr("열 필터 해제"))
        previous.setEnabled(model.can_move_filter_page(-1))
        following.setEnabled(model.can_move_filter_page(1))
        jump.setEnabled(model.filter_progress is not None and model.filter_progress.count > FILTER_PAGE_ROWS)
        clear.setEnabled(model.filter_query is not None)
        exact.triggered.connect(lambda: self._prompt_csv_filter(column, False))
        contains.triggered.connect(lambda: self._prompt_csv_filter(column, True))
        previous.triggered.connect(lambda: self._move_csv_filter_page(-1))
        following.triggered.connect(lambda: self._move_csv_filter_page(1))
        jump.triggered.connect(self._jump_csv_filter_page)
        clear.triggered.connect(lambda: self._set_csv_filter(None))
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(header.viewport().mapToGlobal(position))

    def _prompt_csv_filter(self, column, contains):
        model = self.csv_model
        label = (model.header[column] if column < len(model.header) else str(column + 1))[:80]
        prompt = (tr("{column} 열에 포함할 값을 입력하세요.", column=label) if contains else
                  tr("{column} 열에 일치할 값을 입력하세요.", column=label))
        text, accepted = QInputDialog.getText(self, tr("열 필터"), prompt)
        if accepted and self.csv_model is model:
            self._set_csv_filter(CsvFilterQuery(column, text, contains))

    def _move_csv_filter_page(self, direction):
        if self._csv_filter_can_change() and self.csv_model.move_filter_page(direction):
            self.csv_view.scrollToTop()
            self._show_csv_filter_status()
            self._scan_csv_filter()

    def _jump_csv_filter_page(self):
        from .csv_table import FILTER_PAGE_ROWS

        model = self.csv_model
        if model is None or model.filter_progress is None:
            return
        current = model.filter_start // FILTER_PAGE_ROWS + 1
        pages = (model.filter_progress.count + FILTER_PAGE_ROWS - 1) // FILTER_PAGE_ROWS
        text, accepted = QInputDialog.getText(
            self, tr("결과 페이지로 이동…"), tr("페이지 번호를 입력하세요 (1~{pages}).", pages=pages),
        )
        if not accepted or self.csv_model is not model:
            return
        try:
            target = int(text)
        except ValueError:
            target = 0
        if not 1 <= target <= pages:
            QMessageBox.warning(self, tr("열 필터"), tr("페이지 번호를 입력하세요 (1~{pages}).", pages=pages))
        elif target != current:
            self._move_csv_filter_page(target - current)

    def _csv_filter_can_change(self):
        if self.csv_view is None or self.edit_saving:
            return False
        if self.csv_view.commit_editor() and not self.csv_model.editing:
            return True
        QMessageBox.warning(self, tr("열 필터"), tr("셀 편집이 끝난 뒤 다시 시도하세요."))
        return False

    def _set_csv_filter(self, query):
        if self.csv_model is not None:
            self._set_csv_row_order(query, self.csv_model.sort_query)

    def _set_csv_sort(self, sort):
        if self.csv_model is not None:
            self._set_csv_row_order(self.csv_model.filter_query, sort)

    def _set_csv_row_order(self, query, sort):
        if not self._csv_separator or not self._csv_filter_can_change():
            return
        self._csv_generation += 1
        self.csv_model.set_row_order(self._csv_generation, query, sort)
        if self.edit_controller.csv_configure(self._csv_separator, self._csv_generation, query, sort):
            self.edit_pending += 1
        if sort is not None:
            self.statusBar().showMessage(tr("열 정렬 준비 중…"))
        elif query is not None:
            self.statusBar().showMessage(tr("열 필터 준비 중…"))

    def _scan_csv_filter(self):
        model = self.csv_model
        if (model is None or not model.indexed or model.filter_task is not None or
                model.complete or model.failed or self._closed):
            return
        token = (model.generation, model.epoch)
        if self.edit_controller.csv_filter_step(token):
            model.filter_task = token

    def _csv_filter_progress(self, token, progress, message):
        model = self.csv_model
        if model is None or model.filter_task != token:
            return
        model.filter_task = None
        if message is not None:
            model.failed = True
            self.statusBar().showMessage(message)
            QMessageBox.warning(self, tr("열 정렬") if model.sort_query is not None else tr("열 필터"), message)
            return
        model.receive_filter_progress(progress)
        self._show_csv_filter_status()
        self._scan_csv_filter()

    def _show_csv_filter_status(self):
        model = self.csv_model
        progress = model.filter_progress
        if progress is None:
            return
        percent = 100 if progress.complete else progress.scanned * 100 // max(1, progress.size)
        count = f"{progress.count:,}"
        if model.sort_query is None:
            message = tr("열 {column} 필터 | {percent}% | {count}행 일치", column=model.filter_query.column + 1,
                         percent=percent, count=count)
        elif progress.complete:
            message = tr("열 {column} 정렬 | {count}행", column=model.sort_query.column + 1, count=count)
        elif progress.scanned == progress.size:
            message = tr("열 {column} 정렬 결과 병합 중…", column=model.sort_query.column + 1)
        else:
            message = tr("열 {column} 정렬 | {percent}%", column=model.sort_query.column + 1, percent=percent)
        if model.known:
            message += tr(" | 결과 {first}–{last}행", first=f"{model.filter_start + 1:,}",
                          last=f"{model.filter_start + model.known:,}")
        self.statusBar().showMessage(message)

    def show_csv_cell(self):
        if self.csv_view is None or self.csv_model is None or self.edit_saving:
            return
        if self._cell_dialog is not None:
            self._cell_dialog.raise_()
            return
        if not self.csv_view.commit_editor() or self.csv_model.editing:
            QMessageBox.warning(self, tr("셀 내용"), tr("셀 편집이 끝난 뒤 다시 시도하세요."))
            return
        index = self.csv_view.currentIndex()
        if not index.isValid():
            QMessageBox.warning(self, tr("셀 내용"), tr("셀을 선택하세요."))
            return
        record = None if index.row() in self.csv_model.stale else self.csv_model.cache.get(index.row())
        if record is None:
            self.csv_model.data(index)
            QMessageBox.warning(self, tr("셀 내용"), tr("셀을 불러온 뒤 다시 시도하세요."))
            return
        if index.column() >= len(record.fields):
            QMessageBox.warning(self, tr("셀 내용"), tr("이 행에 해당 셀이 없습니다."))
            return
        from .csv_cell_dialog import CsvCellDialog

        def request(start, end, cursor, revision, token):
            if self.edit_controller.csv_cell_page(start, end, cursor, revision, token):
                self.edit_pending += 1
                return True
            return False

        dialog = CsvCellDialog(self.edit_controller, request, record.fields[index.column()],
                               self.csv_model.revision, self)
        self._cell_dialog = dialog
        dialog.destroyed.connect(lambda: setattr(self, "_cell_dialog", None))
        dialog.start()

    def show_text(self):
        self.close_markdown_preview()
        self._csv_pending = None
        if self.csv_view is not None:
            if not self.csv_view.commit_editor():
                QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 다시 시도하세요."))
                return False
            self.edit_controller.csv_cancel()
            self._csv_generation += 1
            self.csv_view.hide()
            self.csv_view.deleteLater()
            self.csv_model.deleteLater()
            self.csv_view = self.csv_model = None
            self._csv_separator = None
            self.edit_canvas.show()
            self.edit_canvas.setFocus()
            self._render_edit_status()
            self.view_mode_changed.emit()
        return True

    def _csv_ready(self, generation, separator):
        if self.csv_model is not None and self.csv_model.generation == generation:
            self._csv_separator = separator
            self.csv_model.complete = False
            if self.csv_model.indexed:
                self._scan_csv_filter()
                return
            label = tr("탭") if separator == b"\t" else tr("쉼표")
            self.statusBar().showMessage(tr("표 보기 | 구분자 {separator}", separator=label))
            self.csv_model.fetchMore()

    def _csv_config_failed(self, generation, message):
        if self.csv_model is not None and self.csv_model.generation == generation:
            self.show_text()
            QMessageBox.warning(self, tr("표 오류"), message)

    def _csv_request_page(self, start, token):
        model = self.csv_model
        count = min(MAX_PAGE_ROWS, model.known - start) if model.indexed else MAX_PAGE_ROWS
        if self.edit_controller.csv_page(model.filter_start + start, token, count):
            self.edit_pending += 1

    def _csv_request_edit(self, row, column, value, revision):
        if self.edit_controller.csv_edit(self.csv_model.filter_start + row, column, value, revision):
            self.edit_pending += 1

    def _csv_page_ready(self, token, page):
        if self.csv_model is not None:
            self.csv_model.receive_page(token, page)
            self._scan_csv_filter()

    def _csv_page_failed(self, token, message):
        model = self.csv_model
        if model is not None and token in model.pending and model.rowCount() == 0:
            self.show_text()
            QMessageBox.warning(self, tr("표 오류"), message)
        elif model is not None:
            model.receive_error(token, message)

    def _csv_edited(self, revision):
        if self.csv_model is not None:
            self.csv_model.reset_revision(revision)
            self._scan_csv_filter()

    def _csv_edit_failed(self, message):
        if self.csv_model is not None:
            self.csv_model.edit_failed(message)
        else:
            QMessageBox.warning(self, tr("표 편집 오류"), message)

    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("파일 열기"))
        if path:
            self.open_file(path)

    def toggle_performance(self):
        if self.csv_view is not None:
            self.statusBar().showMessage(tr("표 모드의 성능 표시는 아직 지원하지 않습니다."))
            return
        self.viewer._last_paint = None
        if self.edit_canvas is not None:
            self.edit_canvas._last_paint = None
        self.performance_overlay.set_enabled(not self.performance.enabled)
        if self.performance.enabled:
            if self.edit_canvas is None:
                self.performance.increment('cache_hits', 0)
                self.performance.increment('cache_misses', 0)
            self._place_overlay()

    def _place_overlay(self):
        overlay = self.performance_overlay
        overlay.move(max(0, self.width() - overlay.width() - 16), self.menuBar().height() + 8)

    def _slider_released(self):
        if not self._seek_running and self._pending_seek is None and self.wheel_request is None:
            self.viewer.sync_scrollbar()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'performance_overlay'):
            self._place_overlay()

    @staticmethod
    def _dropped_path(mime):
        urls = mime.urls() if mime.hasUrls() else []
        if len(urls) == 1 and urls[0].isLocalFile():
            return urls[0].toLocalFile()
        return None

    def dragEnterEvent(self, event):
        owner = self.window()
        paths = (owner._dropped_paths(event.mimeData()) if owner is not self and isinstance(owner, EditorWindow)
                 else [self._dropped_path(event.mimeData())])
        if paths and all(paths):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        owner = self.window()
        paths = (owner._dropped_paths(event.mimeData()) if owner is not self and isinstance(owner, EditorWindow)
                 else [self._dropped_path(event.mimeData())])
        if paths and all(paths):
            event.acceptProposedAction()
            if owner is not self and isinstance(owner, EditorWindow):
                # A drop on a split pane opens the files in that pane.
                tabs = owner.tabs_of(self)
                QTimer.singleShot(0, lambda: owner.open_paths(paths, tabs))
            else:
                self.open_file(paths[0])
        else:
            event.ignore()

    def open_file(self, path, encoding=None):
        self._resize_pending = False
        self._reset_read_jobs()
        self._search_cancel.set()
        self._view_newline_stop.set()
        self._view_newline_stop = threading.Event()
        self._view_newline_value = None
        self._view_newline_label.setText(tr("줄바꿈 확인 중"))
        self._view_newline_label.show()
        self._boundary_label.hide()
        self._read_line_cancel.set()
        self._read_line_timer.stop()
        self._read_line_request += 1
        self._read_line_pending = False
        self._search_next = None
        self._search_prev = None
        self._search_status = None
        self.viewer.set_highlight_pattern("")
        self._cancel_index()
        self._stop_syntax()
        self.close_markdown_preview()
        self.stop = threading.Event()
        self.generation += 1
        generation = self.generation
        self.request += 1
        self.pending_lines = 0
        self.wheel_request = None
        self.viewer.wheel_remainder = 0.0
        self._pending_seek = None
        self.path = None
        self.reader = None
        self.viewer.lines = ()
        self.viewer.set_top_line(None)
        self.viewer.offset = self.viewer.next_offset = 0
        self.viewer.truncated = False
        self.viewer.at_end = False
        self.size = 0
        self.viewer.set_file_size(0)
        self.viewer.viewport().update()
        self.open_started = time.perf_counter()
        self.first_page = False
        self._first_page_hidden = None
        self._index_complete_status = None
        self.checkpoints = []
        self.statusBar().showMessage(tr("파일 여는 중…"))

        def run():
            try:
                from .encoded_save import _fingerprint
                from .encoding import detect_encoding

                try:
                    fingerprint = _fingerprint(Path(path).stat())
                except FileNotFoundError:
                    # A reader may be virtual (for example, a test reader).
                    # A real file reader still reports an absent path itself.
                    fingerprint = None
                reader = file_reader(path, self.performance)
                guess = detect_encoding(reader)
                if fingerprint is not None and _fingerprint(Path(path).stat()) != fingerprint:
                    raise OSError(tr("파일을 여는 동안 외부에서 변경되었습니다."))
                if encoding is not None:
                    selected, certainty = encoding, tr("수동")
                elif guess.encoding in ("ascii", "utf-8"):
                    selected = "utf-8"
                    certainty = "BOM" if guess.bom else tr("ASCII 표본") if guess.encoding == "ascii" else tr("추정·모호") if guess.confidence == "ambiguous" else tr("추정")
                elif guess.encoding in ("utf-16-le", "utf-16-be", "cp949", "euc-kr"):
                    selected, certainty = guess.encoding, "BOM" if guess.bom else tr("추정")
                    if guess.confidence == "ambiguous" and "cp949" in guess.candidates:
                        selected = "cp949"
                        certainty = tr("추정·EUC-KR 가능")
                else:
                    selected, certainty = "utf-8", tr("판별 불가")
                reader.view_encoding = selected
                reader.manual_utf8 = encoding == "utf-8"
                reader.manual_encoding = encoding is not None
                reader.source_fingerprint = fingerprint
                reader.view_start = (2 if selected in ("utf-16-le", "utf-16-be") and
                                     guess.encoding == selected and guess.bom else 0)
                # First text byte: selections and copies leave a BOM out.
                reader.text_start = ({"utf-8": 3, "utf-16-le": 2, "utf-16-be": 2}.get(selected, 0)
                                     if guess.encoding == selected and guess.bom else 0)
                reader.encoding_label = f"{selected.upper()} ({certainty})"
                self.bridge.opened.emit(generation, str(path), reader)
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.error.emit(generation, error_text(exc))
        self.pool.submit(run)

    def _opened(self, generation, path, reader):
        if generation != self.generation:
            return
        self.path, self.reader, self.size = path, reader, reader.size
        self._encoding_label = reader.encoding_label
        self.viewer.set_file_size(reader.size, getattr(reader, "view_start", 0), getattr(reader, "text_start", 0))
        self.setWindowTitle(f"{path} — gaviEditor")
        self.file_opened.emit()
        self.seek(0)
        self._start_syntax(generation, path, reader)
        if reader.view_encoding in ("cp949", "euc-kr"):
            self._start_boundary_index(generation, reader, self.stop)
        # The line index pass also reports line-ending kinds, so the read view
        # does not scan the file a second time for them. CR and LF are single
        # bytes that never occur inside a UTF-8, CP949 or EUC-KR character,
        # so the native byte index serves those encodings; UTF-16 needs the
        # code-unit aware Python index.
        if reader.view_encoding not in ("utf-16-le", "utf-16-be") and all(hasattr(reader, name) for name in ('start_indexing', 'index_status', 'cancel_indexing')):
            try:
                reader.start_indexing()
                if "newline_kinds" not in reader.index_status():
                    # Compatibility: an older native engine without newline kinds.
                    self._start_view_newline_scan()
                self.index_timer.start()
            except Exception as exc:  # noqa: BLE001 - report native indexing failures
                self._view_newline_ready(generation, None, True)
                self._error(generation, tr("인덱싱 오류: {error}", error=error_text(exc)))
            return
        stop = self.stop
        view_encoding = reader.view_encoding
        def index():
            shown = None

            def newline_progress(kinds):
                nonlocal shown
                if kinds != shown:
                    shown = kinds
                    label, final = _index_newline(kinds, False)
                    if label is not None:
                        self.bridge.view_newline.emit(generation, label, final)

            try:
                reader = file_reader(path, self.performance)
                progress = lambda done, total: self.bridge.progress.emit(generation, done, total)
                if view_encoding in ("utf-16-le", "utf-16-be"):
                    from .encoded_view import build_index as build_encoded_index
                    result = build_encoded_index(reader, view_encoding, stop.is_set, progress,
                                                 newline_progress=newline_progress)
                else:
                    result = build_index(reader, stop.is_set, progress, newline_progress=newline_progress)
                if stop.is_set():
                    # Stopped before the end: a newer generation drops this;
                    # an error stop of this one leaves the kinds unknown.
                    self.bridge.view_newline.emit(generation, None, True)
                else:
                    # A completed pass reported its final kinds last.
                    final = (None, True) if shown is None else _index_newline(shown, True)
                    self.bridge.view_newline.emit(generation, *final)
                    self.bridge.indexed.emit(generation, result, None)
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.view_newline.emit(generation, None, True)
                self.bridge.error.emit(generation, tr("인덱싱 오류: {error}", error=error_text(exc)))
        self.pool.submit(index)

    def _stop_syntax(self):
        if self._syntax_control is not None:
            self._syntax_control.cancel()
            self._syntax_control = None
        self._syntax_language = None
        self.viewer.set_syntax(None)
        self._syntax_label.hide()

    def _show_syntax_status(self, text, tooltip):
        self._syntax_label.setText(text)
        self._syntax_label.setToolTip(tooltip)
        self._syntax_label.show()

    def _start_syntax(self, generation, path, reader):
        """Colour a small UTF-8 source file in the background (read view only)."""
        from .syntax import SYNTAX_LIMIT, language_for_path, language_label

        language = language_for_path(path)
        self._syntax_language = language
        if language is None:
            return
        label = language_label(language)
        off = tr("{language} · 강조 꺼짐", language=label)
        if getattr(reader, "view_encoding", "utf-8") != "utf-8":
            self._show_syntax_status(off, tr("UTF-8 파일만 구문을 강조합니다."))
            return
        if reader.size > SYNTAX_LIMIT:
            self._show_syntax_status(off, tr("4 MiB를 넘는 파일은 구문 강조 없이 표시합니다."))
            return
        if not hasattr(reader, "highlight"):
            return  # the Python fallback engine has no highlighter
        try:
            import gavi_core

            control = gavi_core.SaveControl()
        except (ImportError, AttributeError):
            control = None
        self._syntax_control = control
        self._show_syntax_status(label, tr("구문 강조 중…"))

        def run():
            try:
                result = reader.highlight(language, SYNTAX_LIMIT, control)
            except Exception as exc:  # noqa: BLE001 - colours are optional; report and keep plain text
                self.bridge.syntax_ready.emit(generation, None, error_text(exc))
                return
            self.bridge.syntax_ready.emit(generation, result, None)

        self.pool.submit(run)

    def _syntax_ready(self, generation, result, error):
        if self._closed or generation != self.generation or self.edit_controller is not None:
            return
        self._syntax_control = None
        from .syntax import SyntaxSpans, language_label

        label = language_label(self._syntax_language)
        off = tr("{language} · 강조 꺼짐", language=label)
        if error is not None:
            self._show_syntax_status(off, tr("구문 강조를 하지 못했습니다: {error}", error=error))
            return
        if result is None:
            self._show_syntax_status(off, tr("UTF-8이 아닌 바이트가 있어 구문 강조 없이 표시합니다."))
            return
        self.viewer.set_syntax(SyntaxSpans(*result))
        self._show_syntax_status(label, tr("구문 강조 사용 중"))

    def _update_edit_syntax(self, page, size):
        """Keep edit-mode colours on the displayed revision; refresh in the background."""
        from .syntax import SYNTAX_LIMIT, language_for_path, language_label

        self._edit_seen[page.revision] = None
        self._edit_seen.move_to_end(page.revision)
        if page.edit is not None:
            self._edit_history[page.edit[0]] = (page.revision, page.edit[1], page.edit[2])
            self._edit_history.move_to_end(page.edit[0])
        for history in (self._edit_seen, self._edit_history):
            while len(history) > 512:
                history.popitem(last=False)
        language = language_for_path(self.path)
        if language is None:
            if self._edit_syntax is not None or self._edit_syntax_next is not None:
                self._edit_syntax = self._edit_syntax_next = None
                self.edit_canvas.set_syntax(None)
            self._syntax_label.hide()
            return
        label = language_label(language)
        if size > SYNTAX_LIMIT:
            if self._edit_syntax is not None:
                self._edit_syntax = self._edit_syntax_next = None
                self.edit_canvas.set_syntax(None)
            self._show_syntax_status(tr("{language} · 강조 꺼짐", language=label),
                                     tr("4 MiB를 넘는 파일은 구문 강조 없이 표시합니다."))
            return
        following = self._edit_syntax_next
        if following is not None and following.revision == page.revision:
            self._edit_syntax, self._edit_syntax_next = following, None
            self.edit_canvas.set_syntax(following)
        elif self._edit_syntax is not None:
            self._edit_syntax.follow(page.revision, page.edit)
        if self._edit_syntax is None or self._edit_syntax.revision != page.revision:
            if self._syntax_label.isHidden():
                self._show_syntax_status(label, tr("구문 강조 중…"))
            self._request_edit_syntax(language)

    def _request_edit_syntax(self, language):
        if self._edit_syntax_running or self.edit_controller is None:
            return
        document = self.edit_controller.document()
        if document is None or not hasattr(document, "highlight"):
            return
        from .syntax import SYNTAX_LIMIT

        self._edit_syntax_running = True
        generation = self.generation

        def run():
            try:
                result = document.highlight(language, SYNTAX_LIMIT)
            except Exception as exc:  # noqa: BLE001 - colours are optional; report and keep plain text
                self.bridge.edit_syntax_ready.emit(generation, None, error_text(exc))
                return
            self.bridge.edit_syntax_ready.emit(generation, (language, result), None)

        self.pool.submit(run)

    def _edit_syntax_ready(self, generation, result, error):
        if self._closed or generation != self.generation or self.edit_canvas is None:
            return
        self._edit_syntax_running = False
        from .syntax import EditSyntax, SyntaxSpans, language_for_path, language_label

        language = language_for_path(self.path)
        if language is None:
            return
        label = language_label(language)
        off = tr("{language} · 강조 꺼짐", language=label)
        if error is not None:
            self._show_syntax_status(off, tr("구문 강조를 하지 못했습니다: {error}", error=error))
            return
        result_language, spans = result
        page = self.edit_canvas.page
        if result_language != language or page is None:
            self._request_edit_syntax(language)
            return
        if spans is None:
            self._edit_syntax = self._edit_syntax_next = None
            self.edit_canvas.set_syntax(None)
            self._show_syntax_status(off, tr("UTF-8이 아닌 바이트가 있어 구문 강조 없이 표시합니다."))
            return
        revision, *arrays = spans
        state = EditSyntax(SyntaxSpans(*arrays), revision)
        if revision not in self._edit_seen:
            # The document is ahead of the displayed page; use it once shown.
            self._edit_syntax_next = state
            return
        # Follow single edits published while the job ran.
        while state.valid and state.current != page.revision:
            step = self._edit_history.get(state.current)
            if step is None:
                break
            state.follow(step[0], (state.current, step[1], step[2]))
        if state.valid and state.current == page.revision:
            self._edit_syntax = state
            self.edit_canvas.set_syntax(state)
            self._show_syntax_status(label, tr("구문 강조 사용 중"))
        if state.revision != page.revision:
            self._request_edit_syntax(language)

    def _reset_edit_syntax(self):
        # A job of an older generation is ignored when it finishes.
        self._edit_syntax_running = False
        self._edit_syntax = self._edit_syntax_next = None
        self._edit_history.clear()
        self._edit_seen.clear()

    def markdown_preview_active(self):
        return self._markdown_view is not None or self._markdown_pending

    def toggle_markdown_preview(self):
        if self.markdown_preview_active():
            self.close_markdown_preview()
            return False
        from .syntax import MARKDOWN_PREVIEW_LIMIT

        editing = self.edit_controller is not None
        document = self.edit_controller.document() if editing else None
        if not self.supports_markdown_preview() or (document is None if editing else self.reader is None):
            message = tr("Markdown 파일(.md)을 연 탭에서 사용할 수 있습니다.")
        elif self.csv_view is not None:
            message = tr("표 보기에서는 Markdown 미리보기를 사용할 수 없습니다.")
        elif (self.size if editing else self.reader.size) > MARKDOWN_PREVIEW_LIMIT:
            message = tr("1 MiB를 넘는 Markdown 파일은 미리보기를 지원하지 않습니다.")
        else:
            message = None
        if message is not None:
            self.statusBar().showMessage(message)
            self.view_mode_changed.emit()
            return False
        self._markdown_request += 1
        request, generation, reader = self._markdown_request, self.generation, self.reader
        encoding = "utf-8" if editing else getattr(reader, "view_encoding", "utf-8")
        self._markdown_pending = True
        self.statusBar().showMessage(tr("Markdown 미리보기 준비 중…"))

        def read_source():
            chunks, offset = [], 0
            while offset < reader.size:
                data = checked_read(reader, offset, min(MAX_READ, reader.size - offset))
                if not data:
                    raise OSError(tr("파일을 끝까지 읽지 못했습니다."))
                chunks.append(data)
                offset += len(data)
            return b"".join(chunks)

        def read_document():
            # The edit model is UTF-8; one bounded read sees one revision.
            _revision, data = document.read_versioned(0, MARKDOWN_PREVIEW_LIMIT)
            if document.size > MARKDOWN_PREVIEW_LIMIT:
                raise ValueError(tr("1 MiB를 넘는 Markdown 파일은 미리보기를 지원하지 않습니다."))
            return data

        def run():
            try:
                data = read_document() if editing else read_source()
                text = data.decode(encoding, errors="replace").removeprefix("\ufeff")
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.markdown_ready.emit(generation, request, None, error_text(exc))
                return
            self.bridge.markdown_ready.emit(generation, request, text, None)

        self.pool.submit(run)
        self.view_mode_changed.emit()
        return True

    def _markdown_ready(self, generation, request, text, error):
        if (self._closed or generation != self.generation or request != self._markdown_request
                or not self._markdown_pending):
            return
        self._markdown_pending = False
        if error is not None:
            self.statusBar().showMessage(tr("Markdown 미리보기 오류: {error}", error=error))
            self.view_mode_changed.emit()
            return
        from .markdown_preview import MarkdownPreview

        self.viewer.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewer.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewer.viewport().hide()
        view = MarkdownPreview(self.viewer)
        view.setGeometry(self.viewer.rect())
        # Parsing runs on the GUI thread (PySide keeps the GIL during
        # setMarkdown); the size limit bounds this pause.
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            view.set_markdown(text, self.viewer.font())
        finally:
            QApplication.restoreOverrideCursor()
        self._markdown_view = view
        self.first_page = True
        self.viewer.installEventFilter(self)
        view.show()
        view.raise_()
        top = self.window()
        is_active_session = self.isWindow() or (hasattr(top, "current_session") and top.current_session() is self)
        if self.isVisible() and is_active_session:
            view.setFocus()
        self.statusBar().showMessage(tr("Markdown 미리보기"))
        self.view_mode_changed.emit()

    def close_markdown_preview(self):
        was_active = self.markdown_preview_active()
        self._markdown_request += 1
        self._markdown_pending = False
        view, self._markdown_view = self._markdown_view, None
        if view is not None:
            focused = view.hasFocus()
            self.viewer.removeEventFilter(self)
            view.hide()
            view.deleteLater()
            self.viewer.viewport().show()
            if self.edit_canvas is None:
                self.viewer.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
                self.viewer.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
                self.viewer.refresh_layout()
                self.viewer.viewport().update()
            else:
                self.edit_canvas.setGeometry(self.viewer.viewport().rect())
                self.edit_canvas.update_rows()
            if focused:
                target = (self.edit_canvas
                          if self.edit_canvas is not None and not self.edit_canvas.isHidden()
                          else self.viewer)
                target.setFocus()
        if was_active:
            self.view_mode_changed.emit()

    def _start_boundary_index(self, generation, reader, stop):
        from .encoded_boundaries import BoundaryIndex

        index = BoundaryIndex(reader, reader.view_encoding)
        reader.boundary_index = index

        def run():
            last = 0.0

            def progress(offset):
                nonlocal last
                now = time.monotonic()
                if now - last >= 0.25 or offset == reader.size:
                    last = now
                    self.bridge.boundary_progress.emit(generation, offset)

            try:
                index.build(stop.is_set, progress)
            except (InterruptedError, OSError, ValueError):
                pass  # Keep the existing uncertainty indication if indexing fails.

        self.pool.submit(run)

    def _boundary_index_progress(self, generation, offset):
        if (generation == self.generation and self.edit_controller is None and
                self.reader is not None and self.viewer.boundary_uncertain and
                offset >= self.viewer.offset and self.wheel_request is None and
                not self._seek_running and self._pending_seek is None):
            self.seek(self.viewer.offset)

    def _start_view_newline_scan(self):
        """Fallback only: find line-ending kinds with a separate full read.

        A normal open takes them from the line index pass. This runs when no
        index pass can report them: an older native engine without
        ``newline_kinds``, or a return from a failed edit start that
        cancelled an unfinished index pass.
        """
        if self.reader is None or self.edit_controller is not None:
            return
        from .newline_scan import NewlineScanner

        generation, reader = self.generation, self.reader
        cancellation = self._view_newline_stop

        def run():
            last = frozenset()

            def progress(_done, _total, kinds):
                nonlocal last
                if kinds != last:
                    last = kinds
                    label = N_("혼합") if len(kinds) > 1 else next(iter(kinds), None)
                    self.bridge.view_newline.emit(generation, label, len(kinds) > 1)

            try:
                scanner = NewlineScanner(reader, reader.view_encoding)
                result = scanner.scan(cancellation.is_set, progress)
                if not cancellation.is_set():
                    self.bridge.view_newline.emit(generation, result, True)
            except InterruptedError:
                pass
            except Exception:  # noqa: BLE001 - newline status must not interrupt reading
                if not cancellation.is_set():
                    self.bridge.view_newline.emit(generation, None, True)

        self.pool.submit(run)

    def _view_newline_ready(self, generation, newline, complete):
        if generation != self.generation or self.edit_controller is not None:
            return
        value, shown = (newline, complete), self._view_newline_value
        if value == shown:
            return  # the native index is polled; keep the label unchanged
        if newline is None and shown is not None and shown[0] is not None and shown[1]:
            return  # kinds settled before a pass failed remain true
        self._view_newline_value = value
        self._view_newline_label.setText(_newline_text(newline) + (tr(" (확인 중)") if not complete else ""))

    def _poll_index_newline(self, state):
        """Show the kinds a native index pass has found; old engines lack them."""
        kinds = state.get("newline_kinds")
        if kinds is None:
            return  # an older engine: the fallback scan reports instead
        label, final = _index_newline(frozenset(kinds), bool(state["complete"]))
        if label is not None:
            self._view_newline_ready(self.generation, label, final)

    def _resume_view_newline(self):
        """Show the read view's line endings again after an edit start failed.

        Starting edit mode cancelled the index pass. A final result is kept;
        a native pass that finished before the cancel still has its kinds.
        Only an unfinished pass needs the fallback scan.
        """
        self._view_newline_label.show()
        if self._view_newline_value is not None and self._view_newline_value[1]:
            return
        reader = self.reader
        if (reader is not None and reader.view_encoding not in ("utf-16-le", "utf-16-be") and
                hasattr(reader, "index_status")):
            try:
                state = reader.index_status()
            except Exception:  # noqa: BLE001 - fall back to the separate scan
                state = {}
            if state.get("complete") and state.get("newline_kinds") is not None:
                self._poll_index_newline(state)
                return
        self._view_newline_stop = threading.Event()
        self._start_view_newline_scan()

    def seek(self, offset, *, reflow=False):
        if self.path is None:
            return
        self.pending_lines = 0
        self.wheel_request = None
        self.request += 1
        request, generation, reader = self.request, self.generation, self.reader
        count = max(1, self.viewer.viewport().height() // self.viewer.line_height() + 1)
        self._pending_seek = (generation, request, reader, offset, count, reflow)
        self._start_seek()

    def _viewer_resized(self):
        if getattr(self, "_closed", False) or getattr(self, "edit_controller", None) is not None:
            return
        if not hasattr(self, "_seek_running"):
            return
        if self._seek_running or self._pending_seek is not None or self.wheel_request is not None:
            self._resize_pending = True
        else:
            self.seek(self.viewer.offset, reflow=True)

    def _finish_deferred_resize(self):
        if self._closed or self.edit_controller is not None:
            self._resize_pending = False
            return
        if (self._resize_pending and not self._seek_running and self._pending_seek is None and
                self.wheel_request is None and not self.pending_lines):
            self._resize_pending = False
            self.seek(self.viewer.offset, reflow=True)

    def _start_seek(self):
        if self._seek_running or self._pending_seek is None:
            return
        generation, request, reader, offset, count, reflow = self._pending_seek
        self._pending_seek = None
        self._seek_running = True

        def read():
            try:
                page = None
                if reflow and offset and reader.size <= MAX_READ:
                    first = _read_viewport(reader, 0, count)
                    if first.next_offset == reader.size and not first.truncated and len(first.lines) < count:
                        page = first
                if page is None:
                    page = _read_viewport(reader, offset, count)
                self.bridge.seek_done.emit(generation, request, page, None)
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.seek_done.emit(generation, request, None, error_text(exc))
        self.pending_read = self.pool.submit(read)

    def _seek_done(self, generation, request, page, error):
        self._seek_running = False
        if generation == self.generation and request == self.request:
            if error is not None:
                self._error(generation, tr("읽기 오류: {error}", error=error))
            else:
                self._page(generation, request, page, None)
        if self._pending_seek is not None:
            if self._pending_seek[:2] == (self.generation, self.request):
                self._start_seek()
            else:
                self._pending_seek = None
        self._finish_deferred_resize()

    def _page_error(self, generation, request, message):
        if generation == self.generation and request == self.request:
            self._error(generation, message)

    def scroll_lines(self, lines):
        # While editing, the hidden read view must not read or move.
        if self.path is None or self.edit_controller is not None:
            return
        if (self.viewer._full_line_count is not None and self.viewer.verticalScrollBar().maximum() == 0 and
                self.viewer.offset == self.viewer._first_offset):
            return
        self.pending_lines = max(-10000, min(10000, self.pending_lines + lines))
        if self.wheel_request is None:
            self._read_scroll()

    def _read_scroll(self):
        if not self.pending_lines or self.reader is None:
            return
        lines = max(-1000, min(1000, self.pending_lines))
        self.pending_lines -= lines
        self.request += 1
        request, generation, reader = self.request, self.generation, self.reader
        self.wheel_request = request
        offset, top_line = self.viewer.offset, self.viewer.top_line
        count = max(1, self.viewer.viewport().height() // self.viewer.line_height() + 1)

        def read():
            cancelled = lambda: generation != self.generation or request != self.request
            try:
                target = _move_lines(reader, offset, lines, cancelled)
                page = _read_viewport(reader, target, count)
                line = _shifted_line(reader, offset, top_line, page.offset, cancelled)
                self.bridge.page.emit(generation, request, page, line)
            except ScrollCancelled:
                return
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.page_error.emit(generation, request, tr("읽기 오류: {error}", error=error_text(exc)))
        self.pending_read = self.pool.submit(read)

    def _page(self, generation, request, page, top_line):
        if generation != self.generation or request != self.request:
            return
        if not self.first_page and self._first_page_hidden is None:
            self._first_page_hidden = not self.viewer.isVisible()
        self._boundary_label.setVisible(bool(getattr(page, "boundary_uncertain", False)))
        changed = page.offset != self.viewer.offset or self.viewer.top_line is None
        self.viewer.show_page(page, top_line)
        if self._caret_reveal_request == request:
            self._caret_reveal_request = None
            self.viewer.reveal_caret()
        if changed and self.viewer.top_line is None:
            self._schedule_read_line()
        if self.wheel_request == request:
            self.wheel_request = None
            self._read_scroll()
        self._finish_deferred_resize()
        if page.boundary_uncertain and self.wheel_request is None and self._pending_seek is None:
            from .model import MAX_READ

            index = getattr(self.reader, "boundary_index", None)
            if index is not None and index.nearest(page.offset) >= max(0, page.offset - MAX_READ // 2):
                self.seek(page.offset)

    # --- Read-only selection -------------------------------------------------

    def _reset_read_jobs(self):
        """Drop queued read selection keys and cancel the running one."""
        self._read_jobs.clear()
        self._read_job_token += 1
        self._read_job_running = False
        self._read_job_cancel.set()
        self._caret_reveal_request = None

    def _queue_read_job(self, command, value=None):
        """Queue a read view selection key: a COMMANDS step, "word", "select_all" or "copy"."""
        if self._closed or self.reader is None or self.edit_controller is not None:
            return
        if len(self._read_jobs) >= 256:
            return  # a held key: each step is bounded, the backlog is too
        self._read_jobs.append((command, value))
        self._pump_read_jobs()

    def _pump_read_jobs(self):
        while self._read_jobs and not self._read_job_running:
            self._start_read_job(*self._read_jobs.popleft())

    def _start_read_job(self, command, value):
        """Start one queued key with the selection left by the keys before it.

        Select all stores two offsets without a read and keeps the view. Other
        keys read bounded windows on a worker and fail, keeping the selection
        and the clipboard, when the file changed; nothing creates an edit model.
        """
        viewer, reader = self.viewer, self.reader
        if self._closed or reader is None or self.edit_controller is not None:
            self._read_jobs.clear()
            return
        floor, encoding = viewer.text_start, reader.view_encoding
        if command == "select_all":
            viewer.set_selection(floor, reader.size, user=True)
            return
        if command == "copy":
            bounds = viewer.selection_bounds()
            if bounds is None or bounds[0] == bounds[1]:
                return  # nothing selected: keep the clipboard
            start, end = bounds
            if end - start > MAX_CLIPBOARD_BYTES:
                self._read_copy_failed(tr("클립보드 복사는 64 MiB까지 지원합니다."))
                return
            if end - start > MAX_READ:
                self.statusBar().showMessage(tr("클립보드로 복사 중…"))

            def work(cancelled):
                return copy_text(reader, encoding, start, end, cancelled)
        else:
            anchor, caret = viewer.anchor, viewer.caret
            if caret is None:
                # No click or selection yet: start at the top of the screen.
                anchor = caret = max(floor, min(viewer.offset, reader.size))
            if command == "word":
                def work(cancelled):
                    return select_word(reader, encoding, floor, value, cancelled)
            else:
                def work(cancelled):
                    return step(reader, encoding, floor, anchor, caret, command, value, cancelled)
        page = viewer.page
        rows = max(1, viewer.viewport().height() // viewer.line_height())
        token, generation = self._read_job_token, self.generation
        version, request = viewer.selection_version, self.request
        self._read_job_cancel = cancel = threading.Event()
        self._read_job_running = True

        def cancelled():
            return cancel.is_set() or generation != self.generation

        def run():
            try:
                result = work(cancelled)
                if command in COMMANDS:
                    shown = reveal_page(page, result[1], rows, reader.size,
                                        lambda offset, count: _read_viewport(reader, offset, count),
                                        lambda offset, lines: _move_lines(reader, offset, lines, cancelled))
                    result = (*result, shown)
            except (InterruptedError, ScrollCancelled):
                self.bridge.read_selection_done.emit(token, command, None, None)
                return
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.read_selection_done.emit(token, command, None, error_text(exc))
                return
            self.bridge.read_selection_done.emit(token, command, (version, request, result), None)

        self.pool.submit(run)

    def _read_selection_done(self, token, command, outcome, error):
        if token != self._read_job_token:
            return
        self._read_job_running = False
        if error is not None:
            self._read_jobs.clear()
            if command == "copy":
                self._read_copy_failed(error)
            else:
                self.statusBar().showMessage(error)
                QMessageBox.warning(self, tr("선택 오류"), error)
        elif outcome is not None:
            version, request, result = outcome
            if command == "copy":
                QApplication.clipboard().setText(result)
                if self.statusBar().currentMessage() == tr("클립보드로 복사 중…"):
                    self.statusBar().showMessage(tr("클립보드에 복사했습니다."))
            elif self.viewer.selection_version == version:
                # A click since the key started wins over its result.
                self._apply_read_selection(command, request, *result)
        self._pump_read_jobs()

    def _apply_read_selection(self, command, request, anchor, caret, shown=None):
        viewer = self.viewer
        viewer.set_selection(anchor, caret)
        if command == "word":
            return
        if shown is not None and request == self.request:
            # The step read the page that shows the caret; nothing scrolled since.
            self.request += 1
            self.pending_lines = 0
            self.wheel_request = None
            self._pending_seek = None
            self._page(self.generation, self.request, shown, None)
        elif not viewer.shows(caret):
            self.seek(caret)
            self._caret_reveal_request = self.request
            return
        viewer.reveal_caret()

    def _read_copy_failed(self, message):
        self.statusBar().showMessage(message)
        QMessageBox.warning(self, tr("복사 오류"), message)

    def _schedule_read_line(self):
        if self.reader is None or self.edit_controller is not None:
            return
        self._read_line_cancel.set()
        self._read_line_request += 1
        self._read_line_pending = True
        self._read_line_timer.start()

    def _start_read_line(self):
        if (self._read_line_running or not self._read_line_pending or self.reader is None or
                self.edit_controller is not None):
            return
        from bisect import bisect_right
        from operator import itemgetter

        from .view_line import line_at

        self._read_line_running = True
        self._read_line_pending = False
        self._read_line_cancel = threading.Event()
        cancel = self._read_line_cancel
        generation, request = self.generation, self._read_line_request
        reader, offset = self.reader, self.viewer.offset
        encoding, points = reader.view_encoding, self.checkpoints

        def run():
            result = None
            try:
                if encoding not in ("utf-16-le", "utf-16-be") and hasattr(reader, "line_checkpoint"):
                    checkpoint = reader.line_checkpoint(offset)
                elif points:
                    index = bisect_right(points, offset, key=itemgetter(1)) - 1
                    checkpoint = points[max(0, index)]
                else:
                    checkpoint = None
                if checkpoint is None and offset <= 64 * 1024:
                    checkpoint = (0, 0)
                if checkpoint is not None:
                    result = line_at(reader, offset, encoding, checkpoint, cancel.is_set)
            except (InterruptedError, OSError, ValueError):
                pass
            finally:
                self.bridge.line_ready.emit(generation, request, offset, result)

        self.pool.submit(run)

    def _read_line_ready(self, generation, request, offset, line):
        self._read_line_running = False
        if (generation == self.generation and request == self._read_line_request and
                self.edit_controller is None and offset == self.viewer.offset):
            self.viewer.set_top_line(line)
        if self._read_line_pending:
            self._read_line_timer.start()

    def _painted(self):
        if not self.first_page:
            self.first_page = True
            if self._index_complete_status is not None:
                self.statusBar().showMessage(self._index_complete_status)
            elif self._first_page_hidden:
                self.statusBar().showMessage(" | ".join((_size_text(self.size), self._encoding_label, tr("인덱싱 중"))))
            else:
                elapsed = (time.perf_counter() - self.open_started) * 1000
                self.statusBar().showMessage(" | ".join((
                    _size_text(self.size), self._encoding_label,
                    tr("첫 화면 {elapsed} ms", elapsed=f"{elapsed:.1f}"), tr("인덱싱 중"))))

    def _cancel_index(self):
        self.stop.set()
        self.index_timer.stop()
        if self.reader is not None and hasattr(self.reader, 'cancel_indexing'):
            self.reader.cancel_indexing()

    def _poll_index(self):
        try:
            state = self.reader.index_status()
            if (self.viewer.lines and self.viewer.top_line is None and not self._read_line_running and
                    not self._read_line_pending and state['scanned_bytes'] >= self.viewer.offset):
                self._schedule_read_line()
            if state['error']:
                self.index_timer.stop()
                self._view_newline_ready(self.generation, None, True)
                self._error(self.generation, tr("인덱싱 오류: {error}", error=error_text(state['error'])))
            elif state['complete']:
                self.index_timer.stop()
                self._poll_index_newline(state)
                self._index_complete_status = self._indexed_text(state['lines'])
                self.statusBar().showMessage(self._index_complete_status)
            else:
                self._poll_index_newline(state)
                self._progress(self.generation, state['scanned_bytes'], self.size)
        except Exception as exc:  # noqa: BLE001 - stop polling and report native failures
            self.index_timer.stop()
            self._view_newline_ready(self.generation, None, True)
            self._error(self.generation, tr("인덱싱 오류: {error}", error=error_text(exc)))

    def _indexed_text(self, lines):
        return " | ".join((_size_text(self.size), self._encoding_label,
                           tr("{lines}줄 인덱싱 완료", lines=f"{lines:,}")))

    def _progress(self, generation, done, total):
        if generation == self.generation and self.first_page:
            self.statusBar().showMessage(" | ".join((
                _size_text(total), self._encoding_label,
                tr("인덱싱 {percent}%", percent=done * 100 // max(1, total)))))

    def _indexed(self, generation, result, _):
        if generation == self.generation:
            self.checkpoints, lines = result
            if self.viewer.lines and self.viewer.top_line is None:
                self._schedule_read_line()
            self._index_complete_status = self._indexed_text(lines)
            self.statusBar().showMessage(self._index_complete_status)

    def _error(self, generation, message):
        if generation == self.generation:
            self.wheel_request = None
            self.pending_lines = 0
            self.stop.set()
            self.statusBar().showMessage(message)
            QMessageBox.warning(self, tr("파일 오류"), message)
            if self.reader is None:
                self.open_failed.emit()

    def goto_dialog(self):
        if self.path is None:
            return
        value, ok = QInputDialog.getText(self, tr("바이트 이동"), f"0 ~ {self.size:,}")
        if ok:
            try:
                offset = int(value.strip())
                if not 0 <= offset <= self.size:
                    raise ValueError
                if self.edit_controller is not None:
                    self._edit_command("goto", offset)
                else:
                    self.seek(offset)
            except ValueError:
                QMessageBox.warning(self, tr("입력 오류"), tr("파일 범위 내의 정수 오프셋을 입력하세요."))

    def closeEvent(self, event):
        self._closed = True
        if self._theme_connected:
            self._theme_connected = False
            font_settings().theme_changed.disconnect(self.apply_theme)
        self._resize_pending = False
        self._position_timer.stop()
        self._reset_read_jobs()
        self._search_cancel.set()
        self._read_line_cancel.set()
        self._view_newline_stop.set()
        self._read_line_timer.stop()
        self.generation += 1
        self._cancel_index()
        if self._syntax_control is not None:
            self._syntax_control.cancel()
            self._syntax_control = None
        self._markdown_request += 1
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self.edit_controller is not None:
            self.edit_controller.close()
        for controller in self._retired_edit_controllers:
            controller.close()
        super().closeEvent(event)


class Workspace:
    """Share document identity and session ownership between editor windows."""

    def __init__(self, standalone=False):
        self.registry = DocumentRegistry()
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.sessions = {}
        self.windows = set()
        self.last_active = None
        # True when this process could not join the running editor, so its
        # windows do not share tabs or documents with it.
        self.standalone = standalone
        self.session = None  # WorkspaceSession of the primary instance
        self.backups = None  # BackupKeeper of this process
        self._window_sequence = 0

    def next_window_sequence(self):
        self._window_sequence += 1
        return self._window_sequence

    def ordered_windows(self):
        """Open windows in the order they were created."""
        return sorted((window for window in self.windows if not window._closing), key=lambda window: window._sequence)

    def dirty_documents(self):
        with self.lock:
            return [document for document in self.registry if document.modified]

    def request_target(self):
        """Return the window that receives forwarded files, or None."""
        live = [window for window in self.windows if not window._closing]
        if self.last_active in live:
            return self.last_active
        return live[0] if live else None


def bring_to_front(window):
    """Show window above others, restoring it from minimized without unmaximizing."""
    state = window.windowState()
    if state & Qt.WindowState.WindowMinimized:
        window.setWindowState(state & ~Qt.WindowState.WindowMinimized)
    window.show()
    window.raise_()
    window.activateWindow()


class _InstanceRouter(QObject):
    """Open launches that later gaviEditor processes forwarded to this one."""

    RETRY_MS = 200

    def __init__(self, workspace, primary):
        app = QApplication.instance()
        super().__init__(app)
        self._workspace = workspace
        self._primary = primary
        self._pending = []
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.setInterval(self.RETRY_MS)
        self._retry.timeout.connect(self._drain)
        # The last window closing must not quit while a launch is on its way.
        app.setQuitOnLastWindowClosed(False)
        app.lastWindowClosed.connect(self._last_window_closed)
        primary.server.requested.connect(self._requested)

    def stop(self):
        app = QApplication.instance()
        self._retry.stop()
        self._primary.server.requested.disconnect(self._requested)
        app.lastWindowClosed.disconnect(self._last_window_closed)
        app.setQuitOnLastWindowClosed(True)

    def _requested(self, batch):
        self._pending.extend(batch)
        self._drain()

    def _new_window(self):
        window = EditorWindow(self._workspace)
        window.show()
        return window

    def _drain(self):
        if not self._pending:
            return
        target = self._workspace.request_target()
        if QApplication.activeModalWidget() is not None:
            # A dialog is waiting for an answer; open after it closes.
            if target is not None:
                QApplication.alert(target)
            self._retry.start()
            return
        batch, self._pending = self._pending, []
        fresh = None
        if target is None:
            target = fresh = self._new_window()
        # One question per batch, not one per launch.
        mode = target._choose_open_mode() if any(request.paths for request in batch) else None
        separate = font_settings().open_target() == "window"
        tab_paths = []
        for request in batch:
            if request.new_window or (separate and request.paths):
                window, fresh = (fresh, None) if fresh is not None else (self._new_window(), None)
                if request.paths and mode is not None:
                    window.open_paths(list(request.paths), mode=mode)
                else:
                    window.open_startup_document()
                bring_to_front(window)
            else:
                tab_paths.extend(request.paths)
        if fresh is not None and not (tab_paths and mode is not None):
            fresh.open_startup_document()
        if tab_paths and mode is not None:
            target.open_paths(tab_paths, mode=mode)
            bring_to_front(target)

    def _last_window_closed(self):
        if self._pending or self._primary.server.has_pending():
            self._primary.server.flush()
            self._drain()
            if self._workspace.request_target() is not None:
                return
        if self._workspace.session is not None:
            self._workspace.session.finish_quit()
        self._primary.close()
        QApplication.instance().quit()


class _TabDropOverlay(QWidget):
    """Translucent highlight over the pane that will receive a dragged tab."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("tabDropOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.hide()

    def paintEvent(self, _event):
        color = self.palette().color(QPalette.ColorRole.Highlight)
        fill = QColor(color)
        fill.setAlpha(40)
        painter = QPainter(self)
        painter.fillRect(self.rect(), fill)
        painter.setPen(QPen(color, 2))
        painter.drawRect(QRectF(self.rect()).adjusted(1, 1, -1, -1))


class _TabDragTracker(QObject):
    """Application-wide filter installed only while a tab button is held.

    Watching every widget (not only the tab bar) lets a drag end cleanly even
    when the release is lost, e.g. a screenshot tool takes the mouse: the next
    move without the button, Escape or the app losing focus cancels it.
    """

    def __init__(self, window):
        super().__init__(window)
        self._window = window
        self._installed = False

    def start(self):
        if not self._installed:
            QApplication.instance().installEventFilter(self)
            self._installed = True

    def stop(self):
        if self._installed:
            QApplication.instance().removeEventFilter(self)
            self._installed = False

    def eventFilter(self, watched, event):
        kind = event.type()
        window = self._window
        if kind == QEvent.Type.ApplicationStateChange:
            if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
                window._clear_tab_drag()
        elif isinstance(watched, QWidget):
            # Mouse events propagate to parents and pass here once per widget;
            # the window handlers are idempotent for that reason.
            if kind == QEvent.Type.MouseMove:
                window._tab_drag_move(event)
            elif kind == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                window._tab_drag_release(event)
            elif kind == QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Escape and window._drag_pixmap:
                window._clear_tab_drag()
                return True
        return False


def _insertion_index(bar, x):
    """Tab slot at bar x: before the first tab whose center lies right of x."""
    return next((index for index in range(bar.count()) if x < bar.tabRect(index).center().x()), bar.count())


def _tab_ghost_pixmap(bar, index):
    """Return a translucent snapshot of one tab to follow the cursor."""
    source = bar.grab(bar.tabRect(index))
    ghost = QPixmap(source.size())
    ghost.setDevicePixelRatio(source.devicePixelRatio())
    ghost.fill(Qt.GlobalColor.transparent)
    size = source.deviceIndependentSize()
    painter = QPainter(ghost)
    painter.setOpacity(0.8)
    painter.drawPixmap(0, 0, source)
    painter.setOpacity(1.0)
    painter.setPen(QPen(bar.palette().color(QPalette.ColorRole.Highlight), 1))
    painter.drawRect(QRectF(0.5, 0.5, size.width() - 1, size.height() - 1))
    painter.end()
    return ghost


class _StyledToolBar(QToolBar):
    """QToolBar painting subtle group dividers and the segmented mode pill track."""

    # QToolBarLayout takes one uniform margin from the style and refreshes it
    # only on StyleChange, so QSS padding produced 2px at startup and 10px on
    # every side after a theme switch. Pin the metrics so every theme and every
    # switch keeps the same toolbar height (40px with 25px buttons).
    # The layout assumes a uniform margin (Qt 6.12 places items at x=top,
    # y=left for unequal margins) and lays out from (0, 0) using only the
    # contents size, so widget contents margins can only trim the far edges:
    # use them just to keep the 1px bottom border out of the button area.
    LAYOUT_MARGIN = 7
    WIDGET_MARGINS = (0, 0, 0, 1)  # left, top, right, bottom
    ITEM_SPACING = 3

    def __init__(self, title, theme, parent=None):
        super().__init__(title, parent)
        self._theme = theme
        self._divider_after = ()
        self._segment_actions = ()
        self._segment_widget = None
        self._segment_widget_action = None
        self._segment_buttons = {}
        self.setMovable(False)
        self.setFloatable(False)
        self.setIconSize(QSize(15, 15))
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._apply_layout_metrics()

    def _apply_layout_metrics(self):
        self.setContentsMargins(*self.WIDGET_MARGINS)
        layout = self.layout()
        if layout is not None:
            margin = self.LAYOUT_MARGIN
            layout.setContentsMargins(margin, margin, margin, margin)
            layout.setSpacing(self.ITEM_SPACING)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.StyleChange:
            self._apply_layout_metrics()

    def add_segment_actions(self, actions):
        container = QWidget(self)
        container.setObjectName("modeSegment")
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self._segment_buttons.clear()
        for action in actions:
            button = QToolButton(container)
            button.setAutoRaise(True)
            button.setToolButtonStyle(self.toolButtonStyle())
            button.setIconSize(self.iconSize())
            button.setDefaultAction(action)
            layout.addWidget(button)
            self._segment_buttons[action] = button
        self._segment_widget = container
        self._segment_actions = tuple(actions)
        self._segment_widget_action = self.addWidget(container)

    def widgetForAction(self, action):
        if action in self._segment_buttons:
            return self._segment_buttons[action]
        return super().widgetForAction(action)

    def set_segment_visibility(self, visibility_by_action):
        visible = []
        for action in self._segment_actions:
            shown = bool(visibility_by_action.get(action, False))
            button = self._segment_buttons.get(action)
            if button is not None:
                button.setVisible(shown)
            if shown:
                visible.append(action)
        show_container = len(visible) >= 2
        if show_container:
            for index, action in enumerate(visible):
                button = self._segment_buttons.get(action)
                if button is None:
                    continue
                if index == 0:
                    pos = "left"
                elif index == len(visible) - 1:
                    pos = "right"
                else:
                    pos = "middle"
                if button.property("segPos") != pos:
                    button.setProperty("segPos", pos)
                    _repolish(button)
        if self._segment_widget_action is not None:
            self._segment_widget_action.setVisible(show_container)
        if self._segment_widget is not None:
            self._segment_widget.setVisible(show_container)
            if show_container:
                self._segment_widget.adjustSize()
                self._segment_widget.updateGeometry()
        self.update()

    def configure_groups(self, divider_after, segment_actions):
        self._divider_after = tuple(divider_after)
        self._segment_actions = tuple(segment_actions)
        self.update()

    def apply_theme(self, theme):
        self._theme = theme
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        seg = self._segment_widget
        if seg is not None and seg.isVisible():
            track = seg.geometry().adjusted(-3, -2, 3, 2)
            painter.setBrush(self._theme.seg_bg_color)
            painter.setPen(QPen(self._theme.seg_border_color, 1))
            painter.drawRoundedRect(QRectF(track).adjusted(0.5, 0.5, -0.5, -0.5), 9.0, 9.0)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setPen(self._theme.divider_color)
        for action in self._divider_after:
            widget = self.widgetForAction(action)
            if widget is None or not widget.isVisible():
                continue
            rect = widget.geometry()
            x = rect.right() + 9
            painter.drawLine(x, rect.top() + 4, x, rect.bottom() - 4)
        if seg is not None and seg.isVisible():
            rect = seg.geometry()
            x = rect.right() + 10
            painter.drawLine(x, rect.top() + 4, x, rect.bottom() - 4)
        painter.end()


class _EditorTabWidget(QTabWidget):
    """QTabWidget that fills the full tab-strip width with the active theme."""

    def __init__(self, theme, parent=None):
        super().__init__(parent)
        self.setObjectName("editorTabs")
        self._theme = theme
        self._close_style = TabCloseProxyStyle(theme)
        self.tabBar().setStyle(self._close_style)

    def apply_theme(self, theme):
        self._theme = theme
        self._close_style.set_theme(theme)
        self.tabBar().update()
        self.update()

    def paintEvent(self, event):
        bar = self.tabBar()
        strip_height = bar.height() if bar is not None and bar.isVisible() else 0
        if strip_height > 0:
            painter = QPainter(self)
            painter.fillRect(QRect(0, 0, self.width(), strip_height), self._theme.tabbar_bg_color)
            painter.setPen(self._theme.tabbar_border_color)
            painter.drawLine(0, strip_height - 1, self.width(), strip_height - 1)
            painter.end()
        super().paintEvent(event)


def _repolish(widget):
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


class EditorWindow(QMainWindow):
    """Own independent viewer sessions until their background workers stop."""

    registered = Signal(object, bool, object, object, str, object)
    save_target_prepared = Signal(object)

    def __init__(self, workspace=None):
        super().__init__()
        self._theme = current_theme()
        apply_application_theme(self._theme)
        self.setWindowIcon(QIcon(str(Path(__file__).with_name("icon.ico"))))
        self.resize(1000, 700)
        self.setAcceptDrops(True)
        self.workspace = workspace or Workspace()
        self.workspace.windows.add(self)
        self.setWindowTitle(tr("{name} (독립 실행)", name="gaviEditor") if self.workspace.standalone
                            else "gaviEditor")
        self.registry = self.workspace.registry
        self._registry_lock = self.workspace.lock
        self._registration_pool = TrackedExecutor(max_workers=1, thread_name_prefix="gavi-open")
        self._sessions = self.workspace.sessions
        self._session_connections = {}
        self._retired = []
        self._closing = False
        self._sequence = self.workspace.next_window_sequence()
        if self.workspace.last_active is None or self.workspace.last_active._closing:
            self.workspace.last_active = self
        # Session restore: registrations still running, the saved layout to
        # apply once they finish, and files that could not be reopened.
        self._restore_pending = 0
        self._restore_layout = None
        self._restore_missing = []
        self._restore_keep_open = False
        self._window_close_in_progress = False
        self._close_after_save = None
        self._find_dialog = None
        # Split view: ``tabs`` is the primary (left) pane and ``split_tabs``
        # the right pane shown only in split mode. Each session lives in
        # exactly one pane; panes only move widgets and never reopen files.
        self._split = False
        self._pane_parts = {}
        self._startup_session = None  # untouched launch tab replaced by the first opened file
        # Tab drag: Qt's movable tab is off because it is drawn inside the tab
        # bar, which is only as wide as its tabs, so it was clipped as soon as
        # it passed the last tab. A window-level ghost and insertion marker
        # handle reordering and moving between panes instead.
        self._dragged_session = None
        self._drag_start = None  # global press position
        self._drag_hotspot = QPoint()
        self._drag_pixmap = None  # set once the drag has started
        self._drag_cursor = False
        self._drag_tracker = _TabDragTracker(self)
        self._drag_ghost = QLabel(self)
        self._drag_ghost.setObjectName("tabDragGhost")
        self._drag_ghost.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._drag_ghost.hide()
        # Outside this window the in-window ghost is clipped, so a small
        # top-level copy follows the cursor there (beside it, so it never
        # hides the window under the cursor from topLevelAt()).
        self._float_ghost = QLabel(self, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                                   | Qt.WindowType.WindowTransparentForInput
                                   | Qt.WindowType.WindowDoesNotAcceptFocus)
        self._float_ghost.setObjectName("tabDragFloatingGhost")
        self._float_ghost.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._float_ghost.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._float_ghost.hide()
        self._drag_external = None  # another window showing where the dragged tab would land
        self._drop_overlay = _TabDropOverlay(self)
        # Insertion marker is a separate widget so it stays above the ghost.
        self._drop_marker = QFrame(self)
        self._drop_marker.setObjectName("tabDropMarker")
        self._drop_marker.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._drop_marker.setAutoFillBackground(True)
        self._drop_marker.setBackgroundRole(QPalette.ColorRole.Highlight)
        self._drop_marker.hide()
        self.tabs = self._new_tabs()
        self.split_tabs = self._new_tabs()
        self._active_tabs = self.tabs
        self.splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        for index, tabs in enumerate((self.tabs, self.split_tabs)):
            self.splitter.addWidget(self._pane_frame(tabs))
            self.splitter.setStretchFactor(index, 1)
        self._pane_parts[self.split_tabs][0].hide()
        self.setCentralWidget(self.splitter)
        self._update_panes()
        QApplication.instance().focusChanged.connect(self._focus_changed)
        self._focus_connected = True
        self.registered.connect(self._registered)
        self.save_target_prepared.connect(self._save_target_ready)
        self._cleanup_timer = QTimer(self)
        self._cleanup_timer.setInterval(200)
        self._cleanup_timer.timeout.connect(self._cleanup_retired)
        file_menu = self.menuBar().addMenu(tr("파일"))
        new_action = self._action(file_menu, tr("새 문서"), "Ctrl+N", self.new_document)
        open_action = self._action(file_menu, tr("열기…"), "Ctrl+O", self.open_dialog)
        open_action.setIconText(tr("열기"))
        mode_menu = file_menu.addMenu(tr("파일 열기 방식"))
        self.open_mode_actions = {}
        mode_group = QActionGroup(self)
        mode_group.setExclusive(True)
        for mode, label in (("ask", tr("매번 선택")), ("read", tr("항상 읽기 모드")),
                            ("edit", tr("항상 편집 모드"))):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(mode == font_settings().open_mode())
            action.triggered.connect(lambda _checked=False, mode=mode: self.set_open_mode(mode))
            mode_group.addAction(action)
            mode_menu.addAction(action)
            self.open_mode_actions[mode] = action
        font_settings().open_mode_changed.connect(self._sync_open_mode_actions)
        target_menu = file_menu.addMenu(tr("탐색기에서 파일을 열 때"))
        self.open_target_actions = {}
        target_group = QActionGroup(self)
        target_group.setExclusive(True)
        for target, label in (("tab", tr("기존 창에 탭으로 열기")), ("window", tr("새 창으로 열기"))):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(target == font_settings().open_target())
            action.triggered.connect(lambda _checked=False, target=target: self.set_open_target(target))
            target_group.addAction(action)
            target_menu.addAction(action)
            self.open_target_actions[target] = action
        font_settings().open_target_changed.connect(self._sync_open_target_actions)
        startup_menu = file_menu.addMenu(tr("시작할 때"))
        self.startup_actions = {}
        startup_group = QActionGroup(self)
        startup_group.setExclusive(True)
        for startup, label in (("restore", tr("이전 작업 이어서 열기")), ("new", tr("새로 시작"))):
            action = QAction(label, self)
            action.setCheckable(True)
            action.setChecked(startup == font_settings().startup_mode())
            action.triggered.connect(lambda _checked=False, startup=startup: self.set_startup_mode(startup))
            startup_group.addAction(action)
            startup_menu.addAction(action)
            self.startup_actions[startup] = action
        font_settings().startup_mode_changed.connect(self._sync_startup_actions)
        save_action =self._action(file_menu, tr("저장"), "Ctrl+S", lambda: self.save_current(False))
        self._action(file_menu, tr("다른 이름으로 저장…"), "Ctrl+Shift+S", lambda: self.save_current(True))
        self._action(file_menu, tr("다른 인코딩으로 사본 저장…"), "", self.export_current)
        self._action(file_menu, tr("새 창"), "Ctrl+Shift+N", self.new_window)
        self._action(file_menu, tr("현재 탭 닫기"), "Ctrl+W",
                     lambda: self.close_tab(self._active_tabs.currentIndex(), self._active_tabs))
        self._action(file_menu, tr("끝내기"), "", self.quit_application)
        edit_menu = self.menuBar().addMenu(tr("편집"))
        self._action(edit_menu, tr("편집 시작"), "Ctrl+E", self.start_edit_current)
        undo_action = self._action(edit_menu, tr("실행 취소"), "Ctrl+Z", lambda: self._edit_current("undo"))
        redo_action = self._action(edit_menu, tr("다시 실행"), "Ctrl+Y", lambda: self._edit_current("redo"))
        search_menu = self.menuBar().addMenu(tr("검색"))
        find_action = self._action(search_menu, tr("찾기…"), "Ctrl+F", self.find_current)
        find_action.setIconText(tr("찾기"))
        self._action(search_menu, tr("다음 찾기"), "F3", self.find_next)
        self._action(search_menu, tr("이전 찾기"), "Shift+F3", self.find_previous)
        self._action(search_menu, tr("바꾸기…"), "Ctrl+H", self.replace_current_dialog)
        move_menu = self.menuBar().addMenu(tr("이동"))
        self._action(move_menu, tr("파일 처음"), "Ctrl+Home", lambda: self._seek_current(0))
        self._action(move_menu, tr("파일 끝"), "Ctrl+End", lambda: self._seek_current(None))
        self._action(move_menu, tr("바이트 오프셋…"), "Ctrl+G", lambda: self._call_current("goto_dialog"))
        view_menu = self.menuBar().addMenu(tr("보기"))
        text_action = self._action(view_menu, tr("텍스트 보기"), "", lambda: self._call_current("show_text"))
        text_action.setIconText(tr("텍스트"))
        table_action = self._action(view_menu, tr("표 보기 (구분자 자동 감지)"), "", lambda: self._table_current(b"auto"))
        table_action.setIconText(tr("표 보기"))
        self._table_actions = (
            table_action,
            self._action(view_menu, tr("CSV 표 보기"), "", lambda: self._table_current(b",")),
            self._action(view_menu, tr("TSV 표 보기"), "", lambda: self._table_current(b"\t")),
        )
        self._action(view_menu, tr("선택한 셀 전체 보기…"), "", lambda: self._call_current("show_csv_cell"))
        self.markdown_action = self._action(view_menu, tr("Markdown 미리보기"), "Ctrl+Shift+M",
                                            self.toggle_markdown_current)
        self.markdown_action.setCheckable(True)
        self.markdown_action.setIconText(tr("미리보기"))
        self._action(view_menu, tr("다른 인코딩으로 다시 열기…"), "", self.reopen_encoding_current)
        self._action(view_menu, tr("현재 인코딩으로 다시 열기"), "", self.reopen_same_encoding)
        view_menu.addSeparator()
        self.line_numbers_action = QAction(tr("줄 번호 표시"), self)
        self.line_numbers_action.setCheckable(True)
        self.line_numbers_action.setChecked(font_settings().line_numbers())
        self.line_numbers_action.toggled.connect(font_settings().set_line_numbers)
        font_settings().line_numbers_changed.connect(self.line_numbers_action.setChecked)
        view_menu.addAction(self.line_numbers_action)
        tab_menu = view_menu.addMenu(tr("탭 너비"))
        self.tab_width_actions = {}
        tab_group = QActionGroup(self)
        tab_group.setExclusive(True)
        for width in TAB_WIDTHS:
            action = QAction(tr("공백 {count}칸", count=width), self)
            action.setCheckable(True)
            action.setChecked(width == font_settings().tab_width())
            action.triggered.connect(lambda _checked=False, width=width: font_settings().set_tab_width(width))
            tab_group.addAction(action)
            tab_menu.addAction(action)
            self.tab_width_actions[width] = action
        font_settings().tab_width_changed.connect(self._sync_tab_width_actions)
        view_menu.addSeparator()
        self.split_action = QAction(tr("좌우 분할 화면"), self)
        self.split_action.setIconText(tr("분할"))
        self.split_action.setCheckable(True)
        self.split_action.setShortcut("Ctrl+\\")
        self.split_action.toggled.connect(self.set_split)
        view_menu.addAction(self.split_action)
        self._action(view_menu, tr("현재 탭을 반대쪽 화면으로 이동"), "", self.move_current_to_other_side)
        self._action(view_menu, tr("분할 비율 5:5로 맞추기"), "", self.equalize_split)
        view_menu.addSeparator()
        theme_menu = view_menu.addMenu(tr("테마"))
        self.theme_actions = {}
        theme_group = QActionGroup(self)
        theme_group.setExclusive(True)
        active_theme = font_settings().theme()
        for code in THEME_ORDER:
            action = QAction(tr(THEME_LABELS[code]), self)
            action.setCheckable(True)
            action.setChecked(code == active_theme)
            action.triggered.connect(lambda _checked=False, code=code: self.choose_theme(code))
            theme_group.addAction(action)
            theme_menu.addAction(action)
            self.theme_actions[code] = action
        font_settings().theme_changed.connect(self._on_theme_changed)
        self._theme_connected = True
        language_menu = view_menu.addMenu(tr("언어 (Language)"))
        self.language_actions = {}
        group = QActionGroup(self)
        group.setExclusive(True)
        for code, name in LANGUAGES.items():
            action = QAction(name, self)
            action.setCheckable(True)
            action.setChecked(code == font_settings().language())
            action.triggered.connect(lambda _checked=False, code=code: self.choose_language(code))
            group.addAction(action)
            language_menu.addAction(action)
            self.language_actions[code] = action
        font_settings().language_changed.connect(self._sync_language_actions)
        self._action(view_menu, tr("성능 표시"), "F12", lambda: self._call_current("toggle_performance"))
        format_menu = self.menuBar().addMenu(tr("서식"))
        self._action(format_menu, tr("글꼴 설정…"), "", self.show_font_dialog)
        format_menu.addSeparator()
        zoom_in = self._action(format_menu, tr("글자 크게"), "", lambda: font_settings().step_size(1))
        # Ctrl+= is the unshifted '+' key; the keypad plus also matches Ctrl++.
        zoom_in.setShortcuts([*QKeySequence.keyBindings(QKeySequence.StandardKey.ZoomIn), QKeySequence("Ctrl+=")])
        zoom_out = self._action(format_menu, tr("글자 작게"), "", lambda: font_settings().step_size(-1))
        zoom_out.setShortcuts(QKeySequence.keyBindings(QKeySequence.StandardKey.ZoomOut))
        self._action(format_menu, tr("기본 글자 크기"), "Ctrl+0", font_settings().reset_size)
        tools_menu = self.menuBar().addMenu(tr("도구"))
        self._action(tools_menu, tr("인코딩·줄바꿈 변환 사본 저장…"), "", self.export_current)
        self._action(tools_menu, tr("현재 파일 인코딩·줄바꿈 변환…"), "", lambda: self.export_current(True))
        self._action(tools_menu, tr("편집 문서 줄바꿈 변환…"), "", self.normalize_current_newlines)
        self._action(tools_menu, tr("편집 문서 인코딩을 바꿔 저장…"), "", self.save_current_with_encoding)
        help_menu = self.menuBar().addMenu(tr("도움말"))
        self._action(help_menu, tr("gaviEditor 정보"), "", self.show_about)
        toolbar = _StyledToolBar(tr("주요 기능"), self._theme, self)
        toolbar.setObjectName("mainToolbar")
        self.addToolBar(toolbar)
        self._toolbar = toolbar
        self._text_action = text_action
        self._table_action = table_action
        self._toolbar_icons = (
            (new_action, "new"),
            (open_action, "open"),
            (save_action, "save"),
            (undo_action, "undo"),
            (redo_action, "redo"),
            (text_action, "text"),
            (table_action, "table"),
            (self.markdown_action, "markdown"),
            (self.split_action, "split"),
            (find_action, "search"),
        )
        segments = (text_action, table_action, self.markdown_action)
        for action, _icon_name in self._toolbar_icons:
            shortcut = action.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
            label = action.text()
            action.setToolTip(tr("{label} ({shortcut})", label=label, shortcut=shortcut) if shortcut else label)
        for action, _icon_name in self._toolbar_icons:
            if action is text_action:
                spacer = QWidget(toolbar)
                spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
                toolbar.addWidget(spacer)
                toolbar.add_segment_actions(segments)
                continue
            if action in (table_action, self.markdown_action):
                continue
            toolbar.addAction(action)
        for action in (undo_action, redo_action):
            button = toolbar.widgetForAction(action)
            if button is not None:
                button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
                button.setProperty("iconOnly", True)
        for action in (undo_action, self.split_action):
            button = toolbar.widgetForAction(action)
            if button is not None:
                button.setProperty("groupStart", True)
        text_button = toolbar.widgetForAction(text_action)
        if text_button is not None:
            text_button.setProperty("segPos", "left")
        table_button = toolbar.widgetForAction(table_action)
        if table_button is not None:
            table_button.setProperty("segPos", "middle")
        markdown_button = toolbar.widgetForAction(self.markdown_action)
        if markdown_button is not None:
            markdown_button.setProperty("segPos", "right")
        toolbar.configure_groups((save_action,), segments)
        self._apply_toolbar_icons(self._theme)
        self._sync_toolbar_mode()
        self._action(self, tr("다음 탭"), "Ctrl+Tab", lambda: self._switch_tab(1))
        self._action(self, tr("이전 탭"), "Ctrl+Shift+Tab", lambda: self._switch_tab(-1))

    def _action(self, parent, name, shortcut, callback):
        action = QAction(name, self)
        action.setShortcut(shortcut)
        action.triggered.connect(callback)
        parent.addAction(action)
        return action

    def _new_tabs(self):
        tabs = _EditorTabWidget(self._theme)
        tabs.setMovable(False)  # reordering is done by the window's tab drag
        tabs.setTabsClosable(True)
        tabs.tabBar().installEventFilter(self)
        tabs.tabCloseRequested.connect(lambda index, tabs=tabs: self.close_tab(index, tabs))
        tabs.tabBarDoubleClicked.connect(lambda index, tabs=tabs: self.detach_tab(index, tabs))
        tabs.tabBarClicked.connect(lambda _index, tabs=tabs: self._set_active_tabs(tabs))
        tabs.currentChanged.connect(lambda _index: self._sync_toolbar_mode())
        tabs.currentChanged.connect(lambda _index, tabs=tabs: self._open_deferred(tabs.currentWidget()))
        return tabs

    def _pane_frame(self, tabs):
        frame = QWidget()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # The marker keeps a fixed height in split mode; only its color changes
        # with the active pane so switching panes never resizes a viewer.
        marker = QFrame(frame)
        marker.setObjectName("paneMarker")
        marker.setFixedHeight(2)
        marker.setAutoFillBackground(True)
        hint = QLabel(tr("파일을 열거나 이곳에 끌어 놓으세요."), frame)
        hint.setObjectName("emptyPaneHint")
        hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        hint.setEnabled(False)
        hint.installEventFilter(self)
        layout.addWidget(marker)
        layout.addWidget(tabs)
        layout.addWidget(hint)
        self._pane_parts[tabs] = (frame, marker, hint)
        return frame

    def _update_panes(self):
        for tabs, (_frame, marker, hint) in self._pane_parts.items():
            empty = self._split and tabs.count() == 0
            tabs.setVisible(not empty)
            hint.setVisible(empty)
            marker.setVisible(self._split)
            is_active = tabs is self._active_tabs
            marker.setBackgroundRole(QPalette.ColorRole.Highlight if is_active else QPalette.ColorRole.Midlight)
            if marker.property("activePane") != is_active:
                marker.setProperty("activePane", is_active)
                _repolish(marker)
        self._sync_toolbar_mode()

    def is_split(self):
        return self._split

    def active_tabs(self):
        return self._active_tabs

    def current_session(self):
        return self._active_tabs.currentWidget()

    def tabs_of(self, session):
        """Return the pane that contains session, or None."""
        for tabs in self._pane_parts:
            if session is not None and tabs.indexOf(session) >= 0:
                return tabs
        return None

    def _target_tabs(self, tabs):
        if tabs is None:
            tabs = self._active_tabs
        return self.tabs if tabs is self.split_tabs and not self._split else tabs

    def _set_active_tabs(self, tabs):
        tabs = self._target_tabs(tabs)
        if tabs is not self._active_tabs:
            self._active_tabs = tabs
            self._update_panes()

    def _activate_empty_pane(self, tabs):
        """Make an empty pane active and move keyboard focus into it.

        The pane's hint label cannot take focus, so without this the focus
        stays in the other pane's text: typing would go there, and clicking
        that text again would not emit focusChanged to reactivate its pane.
        """
        self._set_active_tabs(tabs)
        if tabs is self._active_tabs and tabs.count() == 0:
            self._pane_parts[tabs][0].setFocus(Qt.FocusReason.OtherFocusReason)

    def _focus_changed(self, _old, new):
        if new is None or self._closing:
            return
        for tabs, (frame, _marker, _hint) in self._pane_parts.items():
            if frame.isAncestorOf(new):
                self._set_active_tabs(tabs)
                return

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.MouseButtonPress:
            for tabs, (_frame, _marker, hint) in self._pane_parts.items():
                if watched is hint:
                    self._activate_empty_pane(tabs)
                elif watched is tabs.tabBar() and event.button() == Qt.MouseButton.LeftButton:
                    self._clear_tab_drag()
                    point = event.position().toPoint()
                    index = watched.tabAt(point)
                    if index >= 0:
                        self._dragged_session = tabs.widget(index)
                        self._drag_start = event.globalPosition().toPoint()
                        self._drag_hotspot = point - watched.tabRect(index).topLeft()
                        self._drag_tracker.start()
        return super().eventFilter(watched, event)

    def _tab_drag_move(self, event):
        if self._dragged_session is None:
            return
        if not (event.buttons() & Qt.MouseButton.LeftButton):
            self._clear_tab_drag()  # the release was lost
            return
        source = self.tabs_of(self._dragged_session)
        if source is None:
            self._clear_tab_drag()
            return
        global_pos = event.globalPosition().toPoint()
        if self._drag_pixmap is None:
            if (global_pos - self._drag_start).manhattanLength() < QApplication.startDragDistance():
                return
            self._drag_pixmap = _tab_ghost_pixmap(source.tabBar(), source.indexOf(self._dragged_session))
            for ghost in (self._drag_ghost, self._float_ghost):
                ghost.setPixmap(self._drag_pixmap)
                ghost.adjustSize()
            QApplication.setOverrideCursor(Qt.CursorShape.ClosedHandCursor)
            self._drag_cursor = True
        self._update_tab_drag(source, global_pos)

    def _tab_drag_release(self, event):
        session, started = self._dragged_session, self._drag_pixmap is not None
        global_pos = event.globalPosition().toPoint()
        kind, window = self._drag_destination(global_pos) if started else ("here", self)
        self._clear_tab_drag()
        source = self.tabs_of(session)
        if not started or source is None:
            return
        if kind == "window":
            tabs, index = window._external_drop_target(global_pos)
            self.move_session_to_window(session, window, tabs, index)
        elif kind == "new":
            self.detach_tab(source.indexOf(session), source, global_pos)
        elif kind == "here":
            self._drop_tab_at(session, source, self.mapFromGlobal(global_pos))

    # A drop must be this far outside the window frame to open a new window,
    # so releasing just past the edge still cancels.
    DETACH_MARGIN = 24

    def _drag_destination(self, global_pos):
        """Where a tab dropped at global_pos goes: ``here``, ``window`` (another one), ``new`` or ``none``."""
        widget = QApplication.topLevelAt(global_pos)
        window = widget.window() if widget is not None else None
        if window is self:
            return "here", self
        if window is not None and getattr(window, "workspace", None) is self.workspace and not window._closing:
            return "window", window
        margin = self.DETACH_MARGIN
        if self.frameGeometry().adjusted(-margin, -margin, margin, margin).contains(global_pos):
            return "here", self
        # The last tab cannot leave: the window would be left empty.
        return ("new", None) if self._total_tab_count() > 1 else ("none", None)

    def _set_external_preview(self, window, global_pos):
        if self._drag_external is not None and self._drag_external is not window:
            try:
                self._drag_external._hide_drop_preview()
            except RuntimeError:  # the window was deleted during the drag
                pass
        self._drag_external = window
        if window is not None:
            window._show_drop_preview(*window._external_drop_target(global_pos))

    def _update_tab_drag(self, source, global_pos):
        kind, window = self._drag_destination(global_pos)
        self._set_external_preview(window if kind == "window" else None, global_pos)
        if kind != "here":
            self._drag_ghost.hide()
            self._hide_drop_preview()
            if kind == "none":
                self._float_ghost.hide()
            else:
                self._float_ghost.move(global_pos + QPoint(12, 16))
                self._float_ghost.show()
            return
        self._float_ghost.hide()
        pos = self.mapFromGlobal(global_pos)
        ghost = self._drag_ghost
        top_left = pos - self._drag_hotspot
        ghost.move(min(max(0, top_left.x()), max(0, self.width() - ghost.width())),
                   min(max(0, top_left.y()), max(0, self.height() - ghost.height())))
        overlay, marker = self._drop_overlay, self._drop_marker
        target, index = self._drop_target(self._dragged_session, source, pos)
        if target is not None and target is not source:
            if self._split:
                frame = self._pane_parts[target][0]
                overlay.setGeometry(QRect(frame.mapTo(self, QPoint(0, 0)), frame.size()))
            else:
                # Preview where the tab lands once the window splits 5:5.
                frame = self._pane_parts[source][0]
                half = frame.width() // 2
                overlay.setGeometry(QRect(frame.mapTo(self, QPoint(half, 0)),
                                          frame.size().shrunkBy(QMargins(half, 0, 0, 0))))
            overlay.raise_()
            overlay.show()
        else:
            overlay.hide()
        ghost.raise_()
        ghost.show()
        marker_rect = self._insert_marker(target, index) if target is not None else None
        if marker_rect is None:
            marker.hide()
        else:
            marker.setGeometry(marker_rect)
            marker.raise_()
            marker.show()

    def _drop_target(self, session, source, pos):
        """Return (pane, insertion index) for a drop at pos, or (None, None).

        On the other pane the tab goes to the pointed slot of its bar, or to
        the end when dropped on the document area. On the source pane only a
        drop near its own bar reorders; anywhere else cancels. Without a split,
        the right third of the document area splits the window and puts the
        tab on the new right pane.
        """
        if self._split_zone(session, source, pos):
            return self.split_tabs, 0
        target = self._tabs_at(pos)
        if target is None:
            return None, None
        bar = target.tabBar()
        on_bar = target.isVisible() and bar.isVisible()
        if on_bar:
            bar_pos = bar.mapFrom(self, pos)
            slack = bar.height() // 2 if target is source else 0
            on_bar = -slack <= bar_pos.y() <= bar.height() + slack
        index = _insertion_index(bar, bar_pos.x()) if on_bar else bar.count()
        if target is source:
            current = source.indexOf(session)
            if not on_bar or index in (current, current + 1):
                return None, None  # nowhere to go, or the same place
        return target, index

    def _split_zone(self, session, source, pos):
        """True over the right third of the document area of an unsplit window."""
        if self._split or source is not self.tabs or source.count() < 2 or source.indexOf(session) < 0:
            return False
        frame = self._pane_parts[source][0]
        local = frame.mapFrom(self, pos)
        bar = source.tabBar()
        document_top = bar.mapTo(frame, QPoint(0, bar.height())).y()
        return (frame.rect().contains(local) and local.y() >= document_top
                and local.x() >= frame.width() - frame.width() // 3)

    def _external_drop_target(self, global_pos):
        """Pane and insertion index here for a tab dropped from another window.

        Over a tab bar the tab goes to the pointed slot; anywhere else in the
        window it goes to the end of the pane under the cursor, or of the
        active pane when the cursor is outside both panes (menus, title bar).
        """
        pos = self.mapFromGlobal(global_pos)
        tabs = self._tabs_at(pos) or self._target_tabs(None)
        bar = tabs.tabBar()
        index = tabs.count()
        if tabs.isVisible() and bar.isVisible() and bar.count():
            bar_pos = bar.mapFrom(self, pos)
            if 0 <= bar_pos.y() <= bar.height():
                index = _insertion_index(bar, bar_pos.x())
        return tabs, index

    def _show_drop_preview(self, tabs, index):
        frame = self._pane_parts[tabs][0]
        self._drop_overlay.setGeometry(QRect(frame.mapTo(self, QPoint(0, 0)), frame.size()))
        self._drop_overlay.raise_()
        self._drop_overlay.show()
        marker_rect = self._insert_marker(tabs, index)
        if marker_rect is None:
            self._drop_marker.hide()
        else:
            self._drop_marker.setGeometry(marker_rect)
            self._drop_marker.raise_()
            self._drop_marker.show()

    def _hide_drop_preview(self):
        self._drop_overlay.hide()
        self._drop_marker.hide()

    def _insert_marker(self, target, index):
        """Vertical bar in window coordinates where the tab would be inserted."""
        bar = target.tabBar()
        if not (target.isVisible() and bar.isVisible() and bar.count()):
            return None
        x = bar.tabRect(bar.count() - 1).right() + 1 if index >= bar.count() else bar.tabRect(index).left()
        top = bar.mapTo(self, QPoint(x, 0))
        frame = self._pane_parts[target][0]
        left_edge = frame.mapTo(self, QPoint(0, 0)).x()
        left = min(max(left_edge, top.x() - 1), left_edge + frame.width() - 3)
        return QRect(left, top.y(), 3, bar.height())

    def _clear_tab_drag(self):
        self._drag_tracker.stop()
        if self._drag_cursor:
            QApplication.restoreOverrideCursor()
            self._drag_cursor = False
        self._dragged_session = None
        self._drag_start = None
        self._drag_pixmap = None
        self._drag_ghost.hide()
        self._float_ghost.hide()
        self._hide_drop_preview()
        self._set_external_preview(None, None)

    def changeEvent(self, event):
        if event.type() == QEvent.Type.ActivationChange:
            if self.isActiveWindow():
                # Files forwarded from Explorer go to the window used last.
                if not self._closing:
                    self.workspace.last_active = self
            else:
                # A drag whose release went to another window must not leave the ghost.
                self._clear_tab_drag()
        super().changeEvent(event)

    def _drop_tab_at(self, session, source, pos):
        target, index = self._drop_target(session, source, pos)
        if target is None:
            return False
        if target is self.split_tabs and not self._split:
            # Splitting moves the current tab to the new right pane.
            source.setCurrentWidget(session)
            self.set_split(True)
            return self.tabs_of(session) is self.split_tabs
        if target is source:
            current = source.indexOf(session)
            source.tabBar().moveTab(current, index - 1 if index > current else index)
            return True
        return self._move_session(session, target, index=index)

    def _tabs_at(self, pos):
        widget = self.childAt(pos)
        for tabs, (frame, _marker, _hint) in self._pane_parts.items():
            if widget is not None and (widget is frame or frame.isAncestorOf(widget)):
                return tabs
        return None

    def set_split(self, enabled):
        """Show two panes side by side at 5:5, or merge them back into one."""
        self._startup_session = None
        enabled = bool(enabled)
        if enabled != self._split:
            if enabled:
                self._split = True
                self._pane_parts[self.split_tabs][0].show()
                self.equalize_split()
                if self.tabs.count() > 1:
                    self._move_session(self.tabs.currentWidget(), self.split_tabs)
                else:
                    self._activate_empty_pane(self.split_tabs)
            else:
                current = self.current_session()
                while self.split_tabs.count():
                    if not self._move_session(self.split_tabs.widget(0), self.tabs, focus=False):
                        # A table cell is still being edited; keep the split.
                        enabled = True
                        break
                else:
                    self._split = False
                    self._active_tabs = self.tabs
                    self._pane_parts[self.split_tabs][0].hide()
                    if current is not None:
                        self.tabs.setCurrentWidget(current)
                    target = current or self.tabs.currentWidget()
                    if target is not None:
                        self._focus_session(target)
            self._update_panes()
        if self.split_action.isChecked() != enabled:
            self.split_action.setChecked(enabled)

    def equalize_split(self):
        if self._split:
            total = sum(self.splitter.sizes())
            # Sizes are relative; equal values split the width 5:5.
            self.splitter.setSizes([total // 2, total - total // 2] if total > 1 else [1, 1])

    def move_current_to_other_side(self):
        session = self.current_session()
        if session is None:
            return
        if not self._split:
            self.set_split(True)
            if self.tabs_of(session) is self.split_tabs:
                return
        self._move_session(session, self.split_tabs if self.tabs_of(session) is self.tabs else self.tabs)

    def _move_session(self, session, target, focus=True, index=None):
        source = self.tabs_of(session)
        if source is None or source is target:
            return False
        if session.csv_view is not None and not session.csv_view.commit_editor():
            QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 다시 시도하세요."))
            return False
        source_index = source.indexOf(session)
        label, tooltip = source.tabText(source_index), source.tabToolTip(source_index)
        source.removeTab(source_index)
        if index is None or index < 0 or index >= target.count():
            index = target.addTab(session, label)
        else:
            index = target.insertTab(index, session, label)
        target.setTabToolTip(index, tooltip)
        if focus:
            target.setCurrentIndex(index)
            self._active_tabs = target
            self._focus_session(session)
        self._update_panes()
        return True

    @staticmethod
    def _focus_session(session):
        for widget in (session._markdown_view, session.csv_view, session.edit_canvas, session.viewer):
            if widget is not None and not widget.isHidden():
                widget.setFocus()
                return

    def choose_theme(self, code):
        """Apply and save one of the four UI themes immediately."""
        settings = font_settings()
        if not settings.set_theme(code):
            return
        if not settings.flush():
            QMessageBox.warning(self, tr("테마"), tr("설정 파일에 저장하지 못했습니다.\n{path}",
                                                     path=settings.last_save_error))

    def _on_theme_changed(self, code):
        if self._closing:
            return
        action = self.theme_actions.get(code)
        if action is not None and not action.isChecked():
            action.setChecked(True)
        self._apply_theme(get_theme(code))

    def _apply_theme(self, theme):
        self._theme = theme
        apply_application_theme(theme)
        apply_window_chrome(self, theme)
        if hasattr(self, "_toolbar"):
            self._toolbar.apply_theme(theme)
            self._apply_toolbar_icons(theme)
            self._sync_toolbar_mode()
        self.tabs.apply_theme(theme)
        self.split_tabs.apply_theme(theme)
        for _frame, marker, _hint in self._pane_parts.values():
            _repolish(marker)
        for tabs in (self.tabs, self.split_tabs):
            for index in range(tabs.count()):
                session = tabs.widget(index)
                if session is not None:
                    session.apply_theme(theme)

    def _apply_toolbar_icons(self, theme):
        for action, icon_name in self._toolbar_icons:
            if action in (self._text_action, self._table_action, self.markdown_action):
                continue
            active = theme.accent if action is self.split_action else None
            action.setIcon(toolbar_icon(icon_name, theme.toolbar_text, active, theme.disabled_text))

    def toggle_markdown_current(self):
        session = self.current_session()
        if session is not None:
            session.toggle_markdown_preview()
        self._sync_toolbar_mode()

    def _sync_toolbar_mode(self):
        if not hasattr(self, "_toolbar"):
            return
        session = self.current_session()
        is_markdown = session is not None and session.markdown_preview_active()
        markdown_supported = session is not None and session.supports_markdown_preview()
        self.markdown_action.setChecked(is_markdown)
        self.markdown_action.setEnabled(markdown_supported)
        is_csv = session is not None and session.csv_view is not None
        table_supported = session is not None and session.supports_table_view()
        for action in self._table_actions:
            action.setEnabled(table_supported)
        show_modes = table_supported or markdown_supported
        self._toolbar.set_segment_visibility({
            self._text_action: show_modes,
            self._table_action: table_supported,
            self.markdown_action: markdown_supported,
        })
        theme = self._theme
        for action, icon_name, active in (
            (self._text_action, "text", not is_csv and not is_markdown),
            (self._table_action, "table", is_csv),
            (self.markdown_action, "markdown", is_markdown),
        ):
            color = theme.seg_active_text if active else theme.toolbar_text
            action.setIcon(toolbar_icon(icon_name, color, disabled_hex=theme.disabled_text))
            button = self._toolbar.widgetForAction(action)
            if button is not None and button.property("segActive") != active:
                button.setProperty("segActive", active)
                _repolish(button)
        self._toolbar.update()

    def showEvent(self, event):
        super().showEvent(event)
        apply_window_chrome(self, self._theme)

    def show_about(self):
        QMessageBox.about(
            self,
            "gaviEditor",
            tr(
                "gaviEditor\n"
                "대용량 텍스트 편집기\n\n"
                "라이선스: MIT License (개인·기업·상업적 사용 가능)\n"
                "GUI: PySide6 / Qt (LGPL-3.0, 동적 링크)\n"
                "제3자 라이선스 정보는 설치 폴더의 THIRD_PARTY.md 및 licenses/를 참고하세요."
            ),
        )

    def choose_language(self, code):
        """Save the UI language; the running windows keep theirs until restart."""
        settings = font_settings()
        if not settings.set_language(code):
            return
        if not settings.flush():
            QMessageBox.warning(self, tr("언어 (Language)"), tr("설정 파일에 저장하지 못했습니다.\n{path}",
                                                                path=settings.last_save_error))
        elif code != ui_language():
            QMessageBox.information(self, tr("언어 (Language)"), RESTART_NOTICE)

    def _sync_language_actions(self, code):
        action = self.language_actions.get(code)
        if action is not None:
            action.setChecked(True)

    def set_open_mode(self, mode):
        settings = font_settings()
        if settings.set_open_mode(mode) and not settings.flush():
            QMessageBox.warning(self, tr("파일 열기 방식"), tr("설정 파일에 저장하지 못했습니다.\n{path}",
                                                           path=settings.last_save_error))

    def _sync_open_mode_actions(self, mode):
        action = self.open_mode_actions.get(mode)
        if action is not None:
            action.setChecked(True)

    def set_open_target(self, target):
        settings = font_settings()
        if settings.set_open_target(target) and not settings.flush():
            QMessageBox.warning(self, tr("탐색기에서 파일을 열 때"), tr("설정 파일에 저장하지 못했습니다.\n{path}",
                                                                path=settings.last_save_error))

    def _sync_open_target_actions(self, target):
        action = self.open_target_actions.get(target)
        if action is not None:
            action.setChecked(True)

    def set_startup_mode(self, startup):
        settings = font_settings()
        if settings.set_startup_mode(startup) and not settings.flush():
            QMessageBox.warning(self, tr("시작할 때"), tr("설정 파일에 저장하지 못했습니다.\n{path}",
                                                     path=settings.last_save_error))

    def _sync_startup_actions(self, startup):
        action = self.startup_actions.get(startup)
        if action is not None:
            action.setChecked(True)

    def quit_application(self):
        """Close every window of this process; the session records them all first."""
        windows = self.workspace.ordered_windows()
        session, backups = self.workspace.session, self.workspace.backups
        keep = backups is not None and session is not None and session.enabled()
        if keep:
            backups.keep_for_quit(windows)
        began = session is not None and session.begin_quit(windows)
        for window in windows:
            if not window.close():
                if began:
                    session.cancel_quit()
                if keep:
                    backups.cancel_keep()
                return False
        return True

    def backup_meta(self, session):
        """Document path and tab title recorded with a crash backup."""
        document = self._document_of(session)
        tabs = self.tabs_of(session)
        title = tabs.tabText(tabs.indexOf(session)).removesuffix(" *") if tabs is not None else ""
        return {"path": str(document.path) if document is not None and document.path is not None else None,
                "title": title}

    def _show_notice(self, title, text):
        notice = QMessageBox(QMessageBox.Icon.Information, title, text, QMessageBox.StandardButton.Ok, self)
        notice.setModal(False)
        notice.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        notice.show()
        return notice

    def _backup_restore_failed(self, session, document, spec):
        manifest = getattr(spec, "manifest", None)
        where = manifest.parent if manifest is not None else (
            self.workspace.backups.workspace_dir if self.workspace.backups is not None else "")
        self._show_notice(tr("복원하지 못한 변경 내용"),
                          tr("저장하지 않은 변경 내용을 복원하지 못했습니다. 백업 파일은 지우지 않았습니다.\n{path}",
                             path=str(where)))
        if getattr(spec, "path", None) is not None and document is not None and document.path is not None:
            session.open_file(document.path)  # show the file as it is on disk
        elif document is not None:
            self._close_document(document)

    def session_state(self, fresh=False):
        """Describe this window and its file tabs for the session file, or None without any."""
        panes = []
        for tabs in (self.tabs, self.split_tabs):
            pane = []
            for index in range(tabs.count()):
                state = self._tab_state(tabs.widget(index), fresh)
                if state is not None:
                    state["current"] = index == tabs.currentIndex()
                    pane.append(state)
            panes.append(pane)
        if not panes[0] and not panes[1]:
            return None
        geometry = self.normalGeometry() if self.isMaximized() or self.isMinimized() else self.geometry()
        return {"geometry": [geometry.x(), geometry.y(), geometry.width(), geometry.height()],
                "maximized": self.isMaximized(), "split": self._split, "splitter": self.splitter.sizes(),
                "active_pane": 1 if self._active_tabs is self.split_tabs else 0, "panes": panes}

    @staticmethod
    def _edit_position(session):
        page = session.edit_canvas.page if session.edit_controller is not None and session.edit_canvas else None
        return {} if page is None else {"top": page.lines[0].offsets[0], "caret": session.edit_canvas.caret}

    def _tab_state(self, session, fresh):
        if session._deferred_open:
            return {key: value for key, value in session._restore_spec.items() if key != "current"}
        document = self._document_of(session)
        if document is None:
            return None
        backups = self.workspace.backups
        reference = (backups.reference(session._backup_manifest)
                     if backups is not None and session.edit_dirty else None)
        if reference is not None:
            # The backup holds the unsaved content; positions refer to it.
            meta = self.backup_meta(session)
            return {"path": meta["path"], "mode": "edit", "backup": reference, "title": meta["title"],
                    **self._edit_position(session)}
        if document.path is None:
            return None  # a new document without a backup has nothing to restore
        state = {"path": str(document.path), "mode": "edit" if session.edit_controller is not None else "read"}
        reader = session.reader
        if reader is not None and getattr(reader, "manual_encoding", False):
            state["encoding"] = reader.view_encoding
        if session.csv_view is not None and session._csv_separator:
            state["view"], state["separator"] = "csv", session._csv_separator.decode("latin-1")
        elif session.markdown_preview_active():
            state["view"] = "markdown"
        # Positions only mean something for the bytes they were taken from.
        if document.modified or reader is None:
            return state
        fingerprint = getattr(reader, "source_fingerprint", None)
        if fresh:
            from .encoded_save import _fingerprint

            try:
                fingerprint = _fingerprint(Path(document.path).stat())
            except OSError:
                fingerprint = None
        if fingerprint is None:
            return state
        from .workspace_session import fingerprint_value

        state["fingerprint"] = fingerprint_value(fingerprint)
        page = session.edit_canvas.page if session.edit_controller is not None else None
        if page is not None:
            state["top"], state["caret"] = page.lines[0].offsets[0], session.edit_canvas.caret
        elif session.edit_controller is None:
            state["top"] = session.viewer.offset
        return state

    def restore_session_state(self, state, keep_open=False):
        """Recreate a saved window: geometry and split now, tabs as their files register.

        ``keep_open`` keeps this window with a new document when none of its
        files can be reopened; other windows close instead.
        """
        geometry = state.get("geometry")
        if geometry is not None:
            rect = QRect(*geometry)
            if any(screen.availableGeometry().intersects(rect) for screen in QGuiApplication.screens()):
                self.setGeometry(rect)
            else:
                self.resize(rect.size())
        if state["split"]:
            self.set_split(True)
        self._restore_layout = state
        self._restore_keep_open = keep_open
        entries = [(tabs, tab) for tabs, pane in zip((self.tabs, self.split_tabs), state["panes"], strict=True)
                   for tab in pane]
        self._restore_pending += len(entries)
        for tabs, tab in entries:
            if tab["path"] is None:
                # A new document has no file to register, but it queues behind
                # the files registered before it so the tab order is kept.
                self._registration_pool.submit(
                    lambda tabs=tabs, tab=tab: self.registered.emit(None, True, None, tabs, "edit", tab))
            else:
                self.open_file(tab["path"], tabs, tab["mode"], restore=tab)
        if state["maximized"]:
            self.showMaximized()
        else:
            self.show()

    def _finish_restore(self):
        layout, self._restore_layout = self._restore_layout, None
        if layout is None:
            return
        for tabs in (self.tabs, self.split_tabs):
            current = next((tabs.widget(index) for index in range(tabs.count())
                            if tabs.widget(index)._restore_spec and tabs.widget(index)._restore_spec["current"]), None)
            if current is not None:
                tabs.setCurrentWidget(current)
        if self._split and self.split_tabs.count() == 0:
            self.set_split(False)
        if self._split and "splitter" in layout:
            self.splitter.setSizes(layout["splitter"])
        self._set_active_tabs(self.split_tabs if layout["active_pane"] == 1 and self._split else self.tabs)
        for tabs in (self.tabs, self.split_tabs):
            self._open_deferred(tabs.currentWidget())
        missing, self._restore_missing = self._restore_missing, []
        if missing:
            shown = "\n".join(missing[:10]) + ("\n…" if len(missing) > 10 else "")
            self._show_notice(tr("복원하지 못한 파일"),
                              tr("다음 파일을 찾을 수 없거나 열 수 없어 복원하지 않았습니다.\n{files}", files=shown))
        if self._total_tab_count() == 0:
            if self._restore_keep_open:
                self.open_startup_document()
            else:
                QTimer.singleShot(0, self.close)

    def _open_deferred(self, session):
        """Open the file of a restored tab the first time it is shown."""
        if session is None or not session._deferred_open:
            return
        session._deferred_open = False
        spec = session._restore_spec
        if spec.get("backup") is not None:
            self._open_backup_tab(session, spec)
            return
        view = spec.get("view")
        mode = "read" if view == "csv" else spec["mode"]

        def opened():
            session.file_opened.disconnect(opened)
            reader = session.reader
            fingerprint = spec.get("fingerprint")
            from .workspace_session import fingerprint_value

            same = (fingerprint is not None and reader is not None
                    and fingerprint_value(getattr(reader, "source_fingerprint", None)) == fingerprint)
            if view == "csv":
                QTimer.singleShot(0, lambda: session.start_csv(spec["separator"].encode("latin-1")))
                return
            if mode == "edit":
                def edit_loaded():
                    if session._closed or session.edit_controller is None:
                        return
                    if same and "caret" in spec:
                        caret = spec["caret"]
                        session._edit_select(caret, caret, session.edit_canvas.page.revision)
                    if same and "top" in spec:
                        session._edit_seek(spec["top"])
                    if view == "markdown" and not session.markdown_preview_active():
                        session.toggle_markdown_preview()

                session._edit_load_callbacks.append(edit_loaded)
                QTimer.singleShot(0, lambda: session._closed or session.begin_edit())
                return
            if same and spec.get("top"):
                QTimer.singleShot(0, lambda: session.seek(spec["top"]))
            if view == "markdown":
                QTimer.singleShot(0, lambda: session.markdown_preview_active() or session.toggle_markdown_preview())

        session.file_opened.connect(opened)
        session.open_file(spec["path"], spec.get("encoding"))

    def _open_backup_tab(self, session, spec):
        """Rebuild a modified document from its crash backup, falling back to the file on disk."""
        from types import SimpleNamespace

        from .backup import read_manifest

        backups = self.workspace.backups
        manifest = backups.manifest_for(spec["backup"]) if backups is not None else None
        restore = read_manifest(manifest) if manifest is not None else None
        if restore is None or restore.path != spec["path"]:
            self._backup_restore_failed(session, self._document_of(session),
                                        SimpleNamespace(manifest=manifest, path=spec["path"]))
            return

        def loaded():
            if session._closed or session.edit_controller is None or session.edit_canvas.page is None:
                return
            if "caret" in spec:
                caret = min(spec["caret"], session.size)
                session._edit_select(caret, caret, session.edit_canvas.page.revision)
            if "top" in spec:
                session._edit_seek(min(spec["top"], session.size))

        session._edit_load_callbacks.append(loaded)
        if not session.begin_edit_from_backup(restore):
            session._edit_load_callbacks.remove(loaded)
            self._backup_restore_failed(session, self._document_of(session), restore)

    def _sync_tab_width_actions(self, width):
        action = self.tab_width_actions.get(width)
        if action is not None:
            action.setChecked(True)

    def _choose_open_mode(self):
        mode = font_settings().open_mode()
        if mode != "ask":
            return mode
        dialog = QMessageBox(self)
        dialog.setWindowTitle(tr("파일 열기 방식"))
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setText(tr("파일을 어떤 모드로 열까요?"))
        dialog.setInformativeText(tr("이미 열린 파일은 기존 탭으로 이동합니다."))
        read_button = dialog.addButton(tr("읽기 모드"), QMessageBox.ButtonRole.ActionRole)
        edit_button = dialog.addButton(tr("편집 모드"), QMessageBox.ButtonRole.ActionRole)
        cancel_button = dialog.addButton(tr("취소"), QMessageBox.ButtonRole.RejectRole)
        dialog.setDefaultButton(read_button)
        dialog.setEscapeButton(cancel_button)
        remember = QCheckBox(tr("다시는 묻지 않기"), dialog)
        dialog.setCheckBox(remember)
        dialog.exec()
        clicked = dialog.clickedButton()
        mode = "read" if clicked is read_button else "edit" if clicked is edit_button else None
        if mode is not None and remember.isChecked():
            self.set_open_mode(mode)
        return mode

    def show_font_dialog(self):
        from .font_dialog import FontSettingsDialog

        dialog = FontSettingsDialog(font_settings(), self)
        dialog.exec()

    def _call_current(self, method):
        session = self.current_session()
        if session is not None:
            getattr(session, method)()

    def show_find_dialog(self, focus_replace=False):
        session = self.current_session()
        if session is None:
            return None
        from .search import FindReplaceDialog

        if self._find_dialog is None:
            self._find_dialog = FindReplaceDialog(self)
        self._find_dialog.open_with_text(session._search_text, focus_replace=focus_replace,
                                         case_sensitive=session._search_case_sensitive)
        return self._find_dialog

    def replace_current_dialog(self):
        return self.show_find_dialog(focus_replace=True)

    def _update_find_dialog_status(self, message):
        if self._find_dialog is not None:
            self._find_dialog.set_status(message)

    def find_current(self):
        session = self.current_session()
        if session is None:
            return
        if QInputDialog.getText is not _ORIGINAL_GET_TEXT:
            text, ok = QInputDialog.getText(self, tr("찾기"), tr("찾을 텍스트 (UTF-8, 대소문자 구분)"),
                                            text=session._search_text)
            if ok and text:
                session.search(text)
            return
        self.show_find_dialog(focus_replace=False)

    def find_with_text(self, text, *, case_sensitive=True, backward=False):
        session = self.current_session()
        if session is not None and text:
            session.search(text, repeat=True, case_sensitive=case_sensitive, backward=backward)

    def select_all_matches_current(self, text, *, case_sensitive=True):
        session = self.current_session()
        if session is not None and text:
            session.select_all_matches(text, case_sensitive=case_sensitive)

    def replace_current(self, find_text, replace_text, *, case_sensitive=True):
        session = self.current_session()
        if session is not None and find_text:
            session.replace_one(find_text, replace_text, case_sensitive=case_sensitive)

    def replace_all_current(self, find_text, replace_text, *, case_sensitive=True):
        session = self.current_session()
        # Check (and warn) before creating the progress dialog: its timer
        # would otherwise show it while a modal warning is open.
        if session is None or not find_text or session.replace_blocked():
            return False
        try:
            from gavi_core import SaveControl

            from .encoding import ExportProgress

            edit_control = SaveControl()
        except (ImportError, AttributeError):
            QMessageBox.warning(self, tr("바꾸기 오류"), tr("편집 엔진을 사용할 수 없습니다."))
            return False
        conversion_control = ExportProgress()
        return _run_with_progress(
            self, tr("모두 바꾸는 중…"), session.edit_replaced,
            lambda: session.replace_all(find_text, replace_text, conversion_control, edit_control,
                                        case_sensitive=case_sensitive),
            (conversion_control, edit_control),
            lambda: _two_stage_progress(conversion_control, edit_control))

    def find_next(self):
        session = self.current_session()
        if session is None:
            return
        if session._search_text:
            session.search(session._search_text, repeat=True, case_sensitive=session._search_case_sensitive)
        else:
            self.find_current()

    def find_previous(self):
        session = self.current_session()
        if session is None:
            return
        if session._search_text:
            session.search(session._search_text, repeat=True, case_sensitive=session._search_case_sensitive,
                           backward=True)
        else:
            self.find_current()

    def _edit_current(self, command):
        session = self.current_session()
        if session is not None and session.edit_controller is not None and not session.edit_saving:
            session._edit_command(command, None)

    def _table_current(self, separator):
        session = self.current_session()
        if session is not None and session.supports_table_view() and not session.edit_saving:
            session.start_csv(separator)

    def _reopen_allowed(self, session):
        if session is None or session.path is None or session.reader is None:
            return False
        if session.edit_saving:
            QMessageBox.warning(self, tr("인코딩 다시 열기"), tr("진행 중인 변환이 끝난 뒤 다시 시도하세요."))
            return False
        if session.edit_controller is not None:
            QMessageBox.warning(self, tr("인코딩 다시 열기"), tr("편집 중인 문서는 닫은 뒤 다시 열어 주세요."))
            return False
        return True

    def reopen_encoding_current(self):
        session = self.current_session()
        if not self._reopen_allowed(session):
            return
        choices = {tr("자동 감지"): None, "UTF-8": "utf-8", "UTF-16 LE": "utf-16-le",
                   "UTF-16 BE": "utf-16-be", "CP949": "cp949", "EUC-KR": "euc-kr", "ASCII": "ascii"}
        choice, ok = QInputDialog.getItem(self, tr("인코딩 다시 열기"), tr("인코딩"), tuple(choices), 0, False)
        if ok:
            session.open_file(session.path, choices[choice])

    def reopen_same_encoding(self):
        session = self.current_session()
        if self._reopen_allowed(session):
            session.open_file(session.path, session.reader.view_encoding)

    def _seek_current(self, offset):
        session = self.current_session()
        if session is not None:
            if session.edit_controller is not None:
                session._edit_command("document_end" if offset is None else "document_home", False)
            else:
                session.seek(session.size if offset is None else offset)

    def start_edit_current(self):
        session = self.current_session()
        if session is not None:
            document = self._document_of(session)
            if document is not None and document.path is not None and session.reader is None:
                QMessageBox.warning(self, tr("편집"), tr("파일 열기가 끝난 뒤 편집을 시작하세요."))
                return
            session.begin_edit()

    def save_current(self, save_as=False, session=None, close_after=False):
        session = session or self.current_session()
        if session is None or session.edit_controller is None or session.edit_saving:
            return False
        if session.csv_view is not None and not session.csv_view.commit_editor():
            QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 저장하세요."))
            return False
        document = self._document_of(session)
        if document is None:
            return False
        path = document.path
        overwrite = None
        if save_as or path is None:
            selected, _ = QFileDialog.getSaveFileName(self, tr("다른 이름으로 저장"), str(path or ""), "", "",
                                                       QFileDialog.Option.DontConfirmOverwrite)
            if not selected:
                return False
            path = Path(selected)
        try:
            from gavi_core import OverwriteTarget, SaveControl
        except (ImportError, AttributeError):
            QMessageBox.warning(self, tr("저장 오류"), tr("저장 엔진을 사용할 수 없습니다."))
            return False
        if save_as or document.path is None:
            cancelled = threading.Event()
            progress = QProgressDialog(tr("저장 대상 확인 중…"), tr("취소"), 0, 0, self)
            progress.setWindowModality(Qt.WindowModality.NonModal)
            progress.setMinimumDuration(250)
            progress.canceled.connect(cancelled.set)
            show_timer = QTimer(progress)
            show_timer.setSingleShot(True)
            show_timer.timeout.connect(progress.show)
            show_timer.start(250)
            session.edit_pending += 1
            session.edit_saving = True
            session._set_edit_canvas_enabled(False)
            if session.csv_view is not None:
                session.csv_view.setEnabled(False)

            def prepare():
                overwrite = None
                error = None
                try:
                    target_key = self.registry.prepare_save(path)
                    if path.exists() and target_key != document._path_key:
                        overwrite = OverwriteTarget(path)
                except Exception as exc:  # noqa: BLE001 - report worker failures in the UI
                    error = error_text(exc)
                self.save_target_prepared.emit((session, document, path, close_after, progress,
                                                cancelled, overwrite, error))

            try:
                session.pool.submit(prepare)
            except RuntimeError:
                session.edit_pending -= 1
                session.edit_saving = False
                session._set_edit_canvas_enabled(True)
                if session.csv_view is not None:
                    session.csv_view.setEnabled(True)
                progress.deleteLater()
                return False
            return True
        return self._start_save(session, document, path, close_after, overwrite, SaveControl)

    def _save_target_ready(self, result):
        session, document, path, close_after, progress, cancelled, overwrite, error = result
        for timer in progress.findChildren(QTimer):
            timer.stop()
        progress.canceled.disconnect(cancelled.set)
        progress.close()
        progress.deleteLater()
        session.edit_pending = max(0, session.edit_pending - 1)
        session.edit_saving = False
        session._set_edit_canvas_enabled(True)
        if session.csv_view is not None:
            session.csv_view.setEnabled(True)
        if cancelled.is_set():
            self._cancel_pending_window_close(session)
            return
        if error:
            self._cancel_pending_window_close(session)
            QMessageBox.warning(self, tr("저장 오류"), error)
            return
        if overwrite is not None and QMessageBox.question(
                self, tr("덮어쓰기"), tr("이미 존재하는 파일을 덮어쓰시겠습니까?\n{path}", path=path),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            self._cancel_pending_window_close(session)
            return
        from gavi_core import SaveControl

        if not self._start_save(session, document, path, close_after, overwrite, SaveControl):
            self._cancel_pending_window_close(session)

    def _start_save(self, session, document, path, close_after, overwrite, SaveControl):

        def transaction(native, target, control):
            prepared_key = self.registry.prepare_save(target)
            file_key = None
            if overwrite is not None:
                overwrite.check(Path(target).parent.resolve(strict=True) / Path(target).name)
                file_key = self.registry.prepare_open(target)[2]
            with self._registry_lock:
                key = self.registry.reserve_prepared(document, prepared_key, file_key)
            try:
                warning = native.save(target, control, True, overwrite)
                saved_file = self.registry.prepare_open(target)
                with self._registry_lock:
                    self.registry.finish_prepared(document, key, saved_file)
                return warning
            finally:
                with self.workspace.condition:
                    self.registry.release_save(document, key)
                    self.workspace.condition.notify_all()

        if session._edit_converted:
            from .encoding import ExportProgress

            control = ExportProgress()
        else:
            control = SaveControl()
        progress = QProgressDialog(tr("저장 중…"), tr("취소"), 0, 1000, self)
        progress.setWindowModality(Qt.WindowModality.NonModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(250)
        progress.canceled.connect(control.cancel)
        timer = QTimer(progress)
        timer.setInterval(100)
        timer.timeout.connect(lambda: progress.setValue(min(1000, control.done * 1000 // max(1, control.total))))

        def finished(_path, _error):
            timer.stop()
            session.edit_saved.disconnect(finished)
            progress.close()
            progress.deleteLater()

        session.edit_saved.connect(finished)
        if session.save_edit(path, control, transaction):
            session.edit_close_after_save = close_after
            timer.start()
            return True
        session.edit_saved.disconnect(finished)
        progress.deleteLater()
        return False

    def export_current(self, replace_current=False):
        session = self.current_session()
        if session is None or session.edit_saving:
            return False
        if replace_current and not self._reopen_allowed(session):
            return False
        if session.edit_controller is None:
            if session.reader is None:
                return False
            if tr("판별 불가") in session._encoding_label:
                QMessageBox.warning(self, tr("인코딩 변환"), tr("원본 인코딩을 수동으로 선택한 뒤 변환하세요."))
                return False
        if session.csv_view is not None and not session.csv_view.commit_editor():
            QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 저장하세요."))
            return False
        options = ("UTF-8", "UTF-16 LE", "UTF-16 BE", "CP949", "EUC-KR", "ASCII")
        source_label = session._edit_encoding_label if session.edit_controller is not None else session._encoding_label
        destination_label = tr("현재 파일") if replace_current else tr("사본")
        chosen, ok = QInputDialog.getItem(self, tr("인코딩"), tr("원본: {source}\n{destination} 인코딩", source=source_label, destination=destination_label), options, 0, False)
        if not ok:
            return False
        target = dict(zip(options, ("utf-8", "utf-16-le", "utf-16-be", "cp949", "euc-kr", "ascii")))[chosen]
        endings = {tr("유지"): None, "LF": "lf", "CRLF": "crlf", "CR": "cr"}
        ending, ok = QInputDialog.getItem(self, tr("줄바꿈"), tr("{destination} 줄바꿈", destination=destination_label), tuple(endings), 0, False)
        if not ok:
            return False
        bom = False
        if target in ("utf-8", "utf-16-le", "utf-16-be"):
            choice = QMessageBox.question(self, "BOM", tr("{destination}에 BOM을 넣으시겠습니까?", destination=destination_label),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.No)
            if choice == QMessageBox.StandardButton.Cancel:
                return False
            bom = choice == QMessageBox.StandardButton.Yes
        if replace_current:
            path = session.path
            expected_source = getattr(session.reader, "source_fingerprint", None)
            if QMessageBox.question(self, tr("현재 파일 변환"), tr("현재 파일을 변환해 덮어쓰시겠습니까?"),
                                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return False
            document = self._document_of(session)
            if document is None:
                return False
        else:
            path, _ = QFileDialog.getSaveFileName(self, tr("인코딩 변환 사본 저장"))
            if not path:
                return False
        from .encoding import ExportProgress

        control = ExportProgress()
        progress = QProgressDialog(tr("{destination} 변환 중…", destination=destination_label), tr("취소"), 0, 1000, self)
        progress.setWindowModality(Qt.WindowModality.NonModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(250)
        progress.canceled.connect(control.cancel)
        timer = QTimer(progress)
        timer.setInterval(100)
        timer.timeout.connect(lambda: progress.setValue(min(1000, control.done * 1000 // max(1, control.total))))

        def finished(_path, _error):
            timer.stop()
            session.edit_exported.disconnect(finished)
            progress.close()
            progress.deleteLater()
            if replace_current:
                session.viewer.setEnabled(True)
                session.open_file(path, target if _error is None else None)

        session.edit_exported.connect(finished)
        def transaction(reader, destination, encoding, source, source_bom, target_bom, newline, state):
            from gavi_core import OverwriteTarget

            from .encoded_save import _fingerprint
            from .encoding import convert_replace

            if expected_source is None or _fingerprint(Path(destination).stat()) != expected_source:
                raise OSError(tr("열린 뒤 파일이 변경되었습니다. 다시 여세요."))
            overwrite = OverwriteTarget(Path(destination))
            if _fingerprint(Path(destination).stat()) != expected_source:
                raise OSError(tr("열린 뒤 파일이 변경되었습니다. 다시 여세요."))
            key = self.registry.prepare_save(destination)
            prepared = self.registry.prepare_open(destination)
            with self._registry_lock:
                self.registry.reserve_prepared(document, key, prepared[2])
            try:
                warning = convert_replace(reader, destination, encoding, overwrite, source=source, source_bom=source_bom,
                                          target_bom=target_bom, newline=newline, cancelled=state.is_cancelled,
                                          progress=state.update)
                prepared = self.registry.prepare_open(destination)
                with self._registry_lock:
                    self.registry.finish_prepared(document, key, prepared)
                return warning
            finally:
                with self.workspace.condition:
                    self.registry.release_save(document, key)
                    self.workspace.condition.notify_all()

        if replace_current:
            session._search_cancel.set()
            session._read_line_cancel.set()
            session._view_newline_stop.set()
            session._cancel_index()
            session.generation += 1
            session.viewer.setEnabled(False)
            started = session.export_readonly(path, target, bom, endings[ending], control, transaction)
        else:
            export = session.export_edit if session.edit_controller is not None else session.export_readonly
            started = export(path, target, bom, endings[ending], control)
        if started:
            timer.start()
            return True
        if replace_current:
            session.viewer.setEnabled(True)
            session.open_file(path)
        session.edit_exported.disconnect(finished)
        progress.deleteLater()
        return False

    def normalize_current_newlines(self):
        session = self.current_session()
        if session is None or session.edit_controller is None or session.edit_saving:
            return False
        if session.csv_view is not None and not session.csv_view.commit_editor():
            QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 변환하세요."))
            return False
        endings = {"LF": "lf", "CRLF": "crlf", "CR": "cr"}
        chosen, ok = QInputDialog.getItem(self, tr("줄바꿈 변환"), tr("편집 문서 줄바꿈"), tuple(endings), 0, False)
        if not ok:
            return False
        try:
            from gavi_core import SaveControl

            from .encoding import ExportProgress

            edit_control = SaveControl()
        except (ImportError, AttributeError):
            QMessageBox.warning(self, tr("변환 오류"), tr("편집 엔진을 사용할 수 없습니다."))
            return False
        conversion_control = ExportProgress()
        return _run_with_progress(
            self, tr("줄바꿈 변환 중…"), session.edit_exported,
            lambda: session.normalize_edit_newlines(endings[chosen], conversion_control, edit_control),
            (conversion_control, edit_control),
            lambda: _two_stage_progress(conversion_control, edit_control))

    def save_current_with_encoding(self):
        session = self.current_session()
        if session is None or session.edit_controller is None or session.edit_saving:
            return False
        if session.csv_view is not None and not session.csv_view.commit_editor():
            QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 저장하세요."))
            return False
        document = self._document_of(session)
        if document is None or document.path is None:
            QMessageBox.warning(self, tr("인코딩 변환"), tr("먼저 문서를 저장해 파일 경로를 지정하세요."))
            return False
        options = {"UTF-8": "utf-8", "UTF-16 LE": "utf-16-le", "UTF-16 BE": "utf-16-be",
                   "CP949": "cp949", "EUC-KR": "euc-kr", "ASCII": "ascii"}
        chosen, ok = QInputDialog.getItem(self, tr("인코딩"), tr("저장할 인코딩"), tuple(options), 0, False)
        if not ok:
            return False
        encoding = options[chosen]
        bom = False
        if encoding in ("utf-8", "utf-16-le", "utf-16-be"):
            answer = QMessageBox.question(self, "BOM", tr("BOM을 넣으시겠습니까?"),
                                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No |
                                          QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.No)
            if answer == QMessageBox.StandardButton.Cancel:
                return False
            bom = answer == QMessageBox.StandardButton.Yes
        if QMessageBox.question(self, tr("인코딩 변경 저장"), tr("현재 편집 내용을 선택한 인코딩으로 저장하시겠습니까?"),
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return False
        from .encoding import ExportProgress

        control = ExportProgress()
        progress = QProgressDialog(tr("인코딩 변경 저장 중…"), tr("취소"), 0, 1000, self)
        progress.setWindowModality(Qt.WindowModality.NonModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(250)
        progress.canceled.connect(control.cancel)
        timer = QTimer(progress)
        timer.setInterval(100)
        timer.timeout.connect(lambda: progress.setValue(min(1000, control.done * 1000 // max(1, control.total))))

        def transaction(editable, path, target, target_bom, state):
            key = self.registry.prepare_save(path)
            with self._registry_lock:
                self.registry.reserve_prepared(document, key)
            try:
                warning = editable.save_as_encoding(path, state, target, target_bom)
                saved = self.registry.prepare_open(path)
                with self._registry_lock:
                    self.registry.finish_prepared(document, key, saved)
                return warning
            finally:
                with self.workspace.condition:
                    self.registry.release_save(document, key)
                    self.workspace.condition.notify_all()

        def finished(_path, _error):
            timer.stop()
            session.edit_saved.disconnect(finished)
            progress.close()
            progress.deleteLater()

        session.edit_saved.connect(finished)
        if session.save_edit_with_encoding(document.path, encoding, bom, control, transaction):
            timer.start()
            return True
        session.edit_saved.disconnect(finished)
        progress.deleteLater()
        return False

    def _switch_tab(self, delta):
        tabs = self._active_tabs
        if tabs.count():
            tabs.setCurrentIndex((tabs.currentIndex() + delta) % tabs.count())

    def open_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(self, tr("파일 열기"))
        self.open_paths(paths)

    def open_paths(self, paths, tabs=None, mode=None):
        """Open paths in tabs; ``mode`` skips the read/edit question when already chosen."""
        if not paths or self._closing:
            return False
        if mode is None:
            mode = self._choose_open_mode()
        if mode is None:
            return False
        for path in paths:
            self.open_file(path, tabs, mode)
        return True

    def new_window(self):
        window = EditorWindow(self.workspace)
        window.show()
        return window

    def new_document(self):
        self._startup_session = None
        with self._registry_lock:
            document = self.registry.new()
        session = self._create_session(document, tr("새 문서"), self._active_tabs)
        session.first_page = True
        session.viewer.show_page(Page(0, ("",), 0, False, True))
        session.statusBar().showMessage(tr("새 문서 | 읽기 전용: 편집 준비 중"))
        session.begin_edit()
        return session

    def open_startup_document(self):
        """Open the blank tab shown at launch; the first opened file replaces it while untouched."""
        self._startup_session = self.new_document()

    def _replace_startup_document(self):
        """Close the untouched launch tab once a file has actually opened."""
        session = self._startup_session
        if session is None or self._closing:
            return
        if self.tabs_of(session) is None or session.edit_dirty:
            self._startup_session = None
            return
        if session.edit_pending:
            # Edit setup is still running; closing now could cut it off.
            QTimer.singleShot(50, self._replace_startup_document)
            return
        self._startup_session = None
        for document_id, owner in self._sessions.items():
            if owner is session:
                with self._registry_lock:
                    document = next((item for item in self.registry if item.id == document_id), None)
                if document is not None and document.path is None and not document.modified:
                    self._close_document(document)
                return

    def open_file(self, path, tabs=None, mode="read", restore=None):
        """Open path in a tab of tabs. ``restore`` (a session tab) defers reading until the tab is shown."""
        if self._closing:
            return
        # Keep the pane chosen when opening started; registration is async.
        tabs = self._target_tabs(tabs)

        def register():
            try:
                while True:
                    prepared = self.registry.prepare_open(path)
                    with self.workspace.condition:
                        if self._closing:
                            return
                        try:
                            document, created = self.registry.open_prepared(prepared)
                        except RegistrationDeferred:
                            self.workspace.condition.wait(timeout=0.25)
                            continue
                        if self._closing:
                            if created:
                                self.registry.remove(document)
                            return
                        break
            except (OSError, ValueError, RuntimeError) as exc:
                self.registered.emit(None, False, error_text(exc), tabs, mode, restore)
            else:
                self.registered.emit(document, created, None, tabs, mode, restore)
        self._registration_pool.submit(register)

    def _registered(self, document, created, error, tabs, mode, restore=None):
        if restore is None:
            self._open_registered(document, created, error, tabs, mode)
            return
        try:
            if self._closing:
                if created and document is not None:
                    with self._registry_lock:
                        self.registry.remove(document)
            elif restore["path"] is None:
                with self._registry_lock:
                    document = self.registry.new()
                session = self._create_session(document, restore.get("title") or tr("새 문서"), tabs)
                session._restore_spec = restore
                session._deferred_open = True
            elif error:
                self._restore_missing.append(restore["path"])
            elif created:
                session = self._create_session(document, document.path.name, tabs)
                session._restore_spec = restore
                session._deferred_open = True
            # A file listed twice in the session keeps its first tab.
        finally:
            self._restore_pending -= 1
            if self._restore_pending == 0 and not self._closing:
                self._finish_restore()

    def _open_registered(self, document, created, error, tabs, mode):
        if self._closing:
            if created:
                with self._registry_lock:
                    self.registry.remove(document)
            return
        if error:
            QMessageBox.warning(self, tr("파일 오류"), error)
            return
        if not created:
            session = self._sessions.get(document.id)
            if session is not None:
                owner = session.window()
                owner_tabs = owner.tabs_of(session)
                if owner_tabs is not None:
                    owner_tabs.setCurrentWidget(session)
                    owner._set_active_tabs(owner_tabs)
                bring_to_front(owner)
            else:
                # A previous registration may have been closed after this
                # lookup but before its queued result reached the UI thread.
                self.open_file(document.path, tabs, mode)
            return
        session = self._create_session(document, document.path.name, tabs)
        if self._startup_session is not None:
            # Wait for the open to succeed: a failed open closes its own tab,
            # and the window must not be left without the launch tab.
            session.file_opened.connect(self._replace_startup_document)
        from .syntax import MARKDOWN_PREVIEW_LIMIT

        if mode == "edit":
            def start_edit_after_open():
                session.file_opened.disconnect(start_edit_after_open)
                generation, reader = session.generation, session.reader

                def start_if_current():
                    if (not session._closed and session.generation == generation and
                            session.reader is reader and session.edit_controller is None):
                        if (session.supports_markdown_preview() and reader is not None and
                                reader.size <= MARKDOWN_PREVIEW_LIMIT):
                            def open_preview():
                                if (not session._closed and session.edit_controller is not None and
                                        session.supports_markdown_preview() and session.csv_view is None and
                                        not session.markdown_preview_active() and
                                        session.size <= MARKDOWN_PREVIEW_LIMIT):
                                    session.toggle_markdown_preview()

                            session._edit_load_callbacks.append(open_preview)
                            if not session.begin_edit():
                                session._edit_load_callbacks.remove(open_preview)
                        else:
                            session.begin_edit()

                # Let the read-only open finish before its indexing is cancelled.
                QTimer.singleShot(0, start_if_current)

            session.file_opened.connect(start_edit_after_open)
        else:
            def open_default_view():
                session.file_opened.disconnect(open_default_view)
                generation, reader = session.generation, session.reader
                if (session.supports_markdown_preview() and reader is not None and
                        reader.size <= MARKDOWN_PREVIEW_LIMIT):
                    def open_preview_if_current():
                        if (not session._closed and session.generation == generation and
                                session.reader is reader and session.edit_controller is None and
                                session.supports_markdown_preview() and
                                not session.markdown_preview_active() and
                                reader.size <= MARKDOWN_PREVIEW_LIMIT):
                            session.toggle_markdown_preview()

                    QTimer.singleShot(0, open_preview_if_current)

            session.file_opened.connect(open_default_view)
        session.open_file(document.path)

    def _document_of(self, session):
        with self._registry_lock:
            documents = list(self.registry)
        return next((doc for doc in documents if self._sessions.get(doc.id) is session), None)

    def _connect_session(self, session, document):
        self._disconnect_session(session)
        connections = (
            (session.open_failed, lambda: self._close_document(document)),
            (session.modified_changed, lambda modified: self._set_modified(document, modified)),
            (session.edit_saved, lambda path, error: self._saved(document, path, error)),
            (session.edit_close_ready, lambda: self._close_session(session)),
            (session.search_status_changed, self._update_find_dialog_status),
            (session.view_mode_changed, self._sync_toolbar_mode),
            (session.file_opened, self._sync_toolbar_mode),
            (session.backup_restore_failed, lambda spec: self._backup_restore_failed(session, document, spec)),
        )
        for signal, slot in connections:
            signal.connect(slot)
        self._session_connections[session] = connections

    def _disconnect_session(self, session):
        for signal, slot in self._session_connections.pop(session, ()):
            signal.disconnect(slot)

    def _attach_session(self, session, document, label, tooltip="", tabs=None, index=None):
        tabs = self._target_tabs(tabs)
        self._connect_session(session, document)
        if index is None or index < 0 or index >= tabs.count():
            index = tabs.addTab(session, label)
        else:
            index = tabs.insertTab(index, session, label)
        if tooltip:
            tabs.setTabToolTip(index, tooltip)
        tabs.setCurrentIndex(index)
        self._set_active_tabs(tabs)
        self._update_panes()
        return index

    def _create_session(self, document, label, tabs=None):
        session = Window()
        session.menuBar().hide()
        session.statusBar().setSizeGripEnabled(False)
        for action in session.findChildren(QAction):
            action.setShortcut("")
        self._sessions[document.id] = session
        if self.workspace.backups is not None:
            session.scratch_dir = self.workspace.backups.scratch_dir
        tooltip = str(document.path) if document.path is not None else ""
        self._attach_session(session, document, label, tooltip, tabs)
        return session

    def _set_modified(self, document, modified):
        document.modified = modified
        session = self._sessions.get(document.id)
        tabs = self.tabs_of(session)
        if tabs is not None:
            tabs.setTabText(tabs.indexOf(session),
                            (document.path.name if document.path else tr("새 문서")) + (" *" if modified else ""))

    def _saved(self, document, path, error):
        session = self._sessions.get(document.id)
        if error is not None:
            self._cancel_pending_window_close(session)
        if error is None and session is not None:
            session.path = str(document.path)
            self._sync_toolbar_mode()
            tabs = self.tabs_of(session)
            if tabs is not None:
                tabs.setTabToolTip(tabs.indexOf(session), str(document.path))
                self._set_modified(document, False)

    def _close_document(self, document):
        session = self._sessions.pop(document.id, None)
        if session is None:
            return
        if session is self._dragged_session:
            self._clear_tab_drag()
        self._disconnect_session(session)
        tabs = self.tabs_of(session)
        if tabs is not None:
            tabs.removeTab(tabs.indexOf(session))
            self._update_panes()
        with self._registry_lock:
            self.registry.remove(document)
        session.close()
        self._retired.append(session)
        self._cleanup_timer.start()

    def _cancel_pending_window_close(self, session):
        if session is not None and self._close_after_save is session:
            self._close_after_save = None

    def _close_session(self, session):
        tabs = self.tabs_of(session)
        closed = tabs is not None and self.close_tab(tabs.indexOf(session), tabs)
        if self._close_after_save is session:
            self._close_after_save = None
            if closed:
                QTimer.singleShot(0, self.close)
        return closed

    def _total_tab_count(self):
        return self.tabs.count() + self.split_tabs.count()

    def _release_session(self, session, title):
        """Take session out of this window for another window of the workspace.

        Returns (document, label, tooltip), or None when the tab must stay:
        a table cell is still being edited, or an edit or save is running.
        The session keeps its reader, edit model and history; only its tab
        and window signal connections move.
        """
        tabs = self.tabs_of(session)
        document = self._document_of(session) if tabs is not None else None
        if document is None:
            return None
        if session.csv_view is not None and not session.csv_view.commit_editor():
            QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 다시 시도하세요."))
            return None
        if session.edit_saving or session.edit_replacing:
            QMessageBox.warning(self, title, tr("진행 중인 편집 또는 저장이 끝난 뒤 다시 시도하세요."))
            return None
        if self._dragged_session is not None:
            self._clear_tab_drag()
        if session is self._startup_session:
            self._startup_session = None
        index = tabs.indexOf(session)
        label, tooltip = tabs.tabText(index), tabs.tabToolTip(index)
        self._disconnect_session(session)
        tabs.removeTab(index)
        self._update_panes()
        return document, label, tooltip

    def detach_tab(self, index, tabs=None, global_pos=None):
        """Move a tab into its own independent window when more than one tab is open.

        With global_pos (a tab dropped outside every window) the new window
        is placed so that its tab lies under that point.
        """
        tabs = self.tabs if tabs is None else tabs
        if index < 0 or self._total_tab_count() <= 1:
            return None
        session = tabs.widget(index)
        if session is None:
            return None
        hotspot = self._drag_hotspot
        taken = self._release_session(session, tr("새 창으로 열기"))
        if taken is None:
            return None
        window = EditorWindow(self.workspace)
        size = self.normalGeometry().size() if self.isMaximized() else self.size()
        if size.isValid():
            window.resize(size)
        window._attach_session(session, *taken, window.tabs)
        window.show()
        if global_pos is not None:
            window._place_tab_at(global_pos, hotspot)
        bring_to_front(window)
        window._focus_session(session)
        return window

    def _place_tab_at(self, global_pos, hotspot):
        """Move this window so its first tab is under global_pos, keeping it on screen."""
        bar = self.tabs.tabBar()
        if bar.count():
            tab = bar.mapToGlobal(bar.tabRect(0).topLeft() + hotspot)
            self.move(self.pos() + (global_pos - tab))
        screen = QGuiApplication.screenAt(global_pos) or self.screen()
        area = screen.availableGeometry()
        frame = self.frameGeometry()
        # Keep the title bar reachable even when the drop was near a screen edge.
        x = min(max(frame.x(), area.left() - frame.width() + 120), area.right() - 120)
        y = min(max(frame.y(), area.top()), area.bottom() - 60)
        self.move(self.pos() + QPoint(x - frame.x(), y - frame.y()))

    def move_session_to_window(self, session, window, tabs=None, index=None):
        """Move session's tab into another window of the same workspace.

        The source window closes when this was its last tab. An untouched
        launch tab in the target is replaced, like when a file opens there.
        """
        if window is self or window._closing or window.workspace is not self.workspace:
            return False
        taken = self._release_session(session, tr("탭 옮기기"))
        if taken is None:
            return False
        window._attach_session(session, *taken, tabs, index=index)
        if window._startup_session is not None:
            window._replace_startup_document()
        bring_to_front(window)
        window._focus_session(session)
        if self._total_tab_count() == 0:
            QTimer.singleShot(0, self.close)
        return True

    def close_tab(self, index, tabs=None, keep_unsaved=False):
        """Close a tab by index in tabs (the primary pane by default).

        With keep_unsaved, a modified document whose backup was kept for the
        next start closes without asking.
        """
        tabs = self.tabs if tabs is None else tabs
        session = tabs.widget(index) if index >= 0 else None
        if session is not None:
            document = self._document_of(session)
            if document is not None:
                if session.csv_view is not None and not session.csv_view.commit_editor():
                    QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 닫으세요."))
                    return False
                if session.edit_pending and (document.path is not None or session._edit_loaded or
                                             session.edit_dirty or session.edit_saving):
                    QMessageBox.warning(self, tr("문서 닫기"), tr("진행 중인 편집 또는 저장이 끝난 뒤 다시 시도하세요."))
                    return False
                if session.edit_dirty and not (keep_unsaved and session._backup_kept):
                    choice = QMessageBox.question(self, tr("문서 닫기"), tr("변경 내용을 저장하시겠습니까?"),
                        QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                        QMessageBox.StandardButton.Cancel)
                    if choice == QMessageBox.StandardButton.Save:
                        started = self.save_current(False, session, close_after=True)
                        if started and self._window_close_in_progress:
                            self._close_after_save = session
                        return False
                    if choice != QMessageBox.StandardButton.Discard:
                        return False
                self._close_document(document)
                return True
        return False

    def _cleanup_retired(self):
        # Readers can still be used by a running bounded read. Destroy the Qt
        # bridge only after its executor has finished all callbacks.
        pending = []
        for session in self._retired:
            if not session.background_idle():
                pending.append(session)
            else:
                session.reader = None
                session.deleteLater()
        self._retired = pending
        if not pending and (not self._closing or self._registration_pool.idle()):
            self._cleanup_timer.stop()
            if self._closing:
                self.workspace.windows.discard(self)

    @staticmethod
    def _dropped_paths(mime):
        urls = mime.urls() if mime.hasUrls() else []
        return [url.toLocalFile() for url in urls] if urls and all(url.isLocalFile() for url in urls) else []

    def dragEnterEvent(self, event):
        if self._dropped_paths(event.mimeData()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        paths = self._dropped_paths(event.mimeData())
        if paths:
            event.acceptProposedAction()
            tabs = self._tabs_at(event.position().toPoint())
            QTimer.singleShot(0, lambda: self.open_paths(paths, tabs))
        else:
            event.ignore()

    def closeEvent(self, event):
        self._clear_tab_drag()
        # Closing the last window quits: with "reopen previous work" modified
        # documents are backed up and kept instead of asked about, then the
        # session is recorded before the tabs close.
        session, backups = self.workspace.session, self.workspace.backups
        last = self.workspace.ordered_windows() == [self]
        in_quit = session is not None and session.quitting
        keep = backups is not None and session is not None and session.enabled() and (last or in_quit)
        kept_here = keep and not in_quit
        if kept_here:
            backups.keep_for_quit([self])
        quitting = session is not None and last and session.begin_quit([self])
        self._window_close_in_progress = True
        try:
            for tabs in (self.split_tabs, self.tabs):
                for index in range(tabs.count() - 1, -1, -1):
                    if not self.close_tab(index, tabs, keep_unsaved=keep):
                        if quitting:
                            session.cancel_quit()
                        if kept_here:
                            backups.cancel_keep([self])
                        event.ignore()
                        return
        finally:
            self._window_close_in_progress = False
        with self.workspace.condition:
            self._closing = True
            self.workspace.condition.notify_all()
        if self._focus_connected:
            self._focus_connected = False
            QApplication.instance().focusChanged.disconnect(self._focus_changed)
        if self._theme_connected:
            self._theme_connected = False
            font_settings().theme_changed.disconnect(self._on_theme_changed)
        self._registration_pool.shutdown(wait=False, cancel_futures=True)
        self._cleanup_timer.start()
        super().closeEvent(event)


def main():
    from .launcher import main as launch

    return launch()


def run(app, paths, primary=None):
    """Run the editor event loop; ``primary`` receives launches forwarded by later processes.

    Without ``primary`` this process could not join (or chose not to join) the
    running editor, and its windows say so in the title.
    """
    from .i18n import install_qt_translations, set_language

    # The language is fixed for the process: every widget is built with it.
    set_language(font_settings().language())
    install_qt_translations(app)
    apply_application_theme(current_theme())
    workspace = Workspace(standalone=primary is None)
    from .backup import BackupKeeper
    from .paths import runtime_dir

    backups = BackupKeeper(workspace, runtime_dir() / "workspace", app)
    window = EditorWindow(workspace)
    router = _InstanceRouter(workspace, primary) if primary is not None else None
    restored = False
    if primary is not None:
        # Only the primary instance owns the session; a standalone process
        # would overwrite the windows of the running editor.
        from .workspace_session import WorkspaceSession, session_path

        # Edit files left by processes that ended without a backup are orphans.
        backups.remove_ended_without_backups()
        session = WorkspaceSession(workspace, session_path(runtime_dir()), app)
        app.commitDataRequest.connect(session.commit_data, Qt.ConnectionType.DirectConnection)
        restored = session.restore(window, lambda: EditorWindow(workspace))
    if not restored:
        window.show()
    target = workspace.request_target() or window
    if not target.open_paths(list(paths)) and not restored:
        window.open_startup_document()
    try:
        result = app.exec()
    finally:
        if router is not None:
            router.stop()
            primary.close()
    # Keep Qt bridges alive until already-running I/O has returned after the
    # event loop exits. Cancellation is signalled by each window's closeEvent.
    for editor in {window, *window.workspace.windows}:
        editor._registration_pool.shutdown(wait=True, cancel_futures=True)
        for session in editor._retired:
            session.pool.shutdown(wait=True, cancel_futures=True)
            if session.edit_controller is not None:
                session.edit_controller.wait()
            for controller in session._retired_edit_controllers:
                controller.wait()
    backups.release()
    return result


if __name__ == "__main__":
    sys.exit(main())
