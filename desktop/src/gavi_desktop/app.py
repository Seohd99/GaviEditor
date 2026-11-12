import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QIcon,
    QKeySequence,
    QPainter,
    QPalette,
    QPixmap,
    QRegion,
    QStaticText,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QFileDialog,
    QFrame,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QSplitter,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .documents import DocumentRegistry, RegistrationDeferred
from .font_settings import current_font, font_settings
from .i18n import LANGUAGES, N_, RESTART_NOTICE, error_text, tr
from .i18n import language as ui_language
from .model import (
    CachedReader,
    Page,
    ScrollCancelled,
    build_index,
    move_lines,
    read_viewport,
)
from .performance import PerformanceMonitor, PerformanceOverlay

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


class Viewer(QAbstractScrollArea):
    painted = Signal()
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(current_font())
        self.lines = ()
        self.offset = 0
        self.next_offset = 0
        self.size = 0
        self.truncated = False
        self.boundary_uncertain = False
        self.at_end = False
        self.top_line = None
        self.on_seek = lambda offset: None
        self.on_resize = lambda: self.on_seek(self.offset)
        self.on_wheel = lambda lines: None
        self.on_release = lambda: None
        self.wheel_remainder = 0.0
        self.monitor = None
        self._last_paint = None
        self._metrics = self.fontMetrics()
        self._layouts = OrderedDict()
        self._number_layouts = OrderedDict()
        self._gutter_cache = None
        self._widths = OrderedDict()
        self._long_widths = {}
        self._pending_scroll = None
        self.highlight_pattern = ""
        self.show_line_numbers = font_settings().line_numbers()
        self.viewport().setMouseTracking(True)
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.verticalScrollBar().setRange(0, 0)
        self.verticalScrollBar().valueChanged.connect(self._scroll)
        self.verticalScrollBar().sliderReleased.connect(self._released)
        self.horizontalScrollBar().setRange(0, 0)
        self.horizontalScrollBar().valueChanged.connect(self.viewport().update)

    def _scroll(self, value):
        if self.size:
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

    def set_file_size(self, size):
        bar = self.verticalScrollBar()
        self.size = 0
        bar.setRange(0, 0)
        self.size = size
        if size:
            bar.setRange(0, SCROLL_MAX)
        if not size:
            self.horizontalScrollBar().setRange(0, 0)

    def scrollContentsBy(self, dx, dy):
        # The bars select document positions, not pixel offsets in this widget.
        # Page reads and horizontal valueChanged schedule the needed repaint.
        pass

    def show_page(self, page):
        self.boundary_uncertain = getattr(page, "boundary_uncertain", False)
        old_lines, old_truncated = self.lines, self.truncated
        old_horizontal = self.horizontalScrollBar().value()
        old_origin = self.text_origin()
        old_top_line = self.top_line
        if page.offset != self.offset:
            self.top_line = None
        self.lines, self.offset = page.lines, page.offset
        self.next_offset, self.truncated = page.next_offset, page.truncated
        self.at_end = page.at_end
        self.sync_scrollbar()
        self._update_horizontal_range()
        shift = self._overlap_shift(old_lines, self.lines)
        height = self._metrics.height()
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

    def set_highlight_pattern(self, pattern):
        pattern = pattern or ""
        if self.highlight_pattern == pattern:
            return
        self.highlight_pattern = pattern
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
        height = self.viewport().height()
        ratio = self.devicePixelRatioF()
        key = (self.top_line, len(self.lines), width, height, ratio, self.font().toString(),
               self.palette().alternateBase().color().rgba(), self.palette().mid().color().rgba())
        if self._gutter_cache is not None and self._gutter_cache[0] == key:
            return self._gutter_cache[1]
        pixmap = QPixmap(max(1, round(width * ratio)), max(1, round(height * ratio)))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(self.palette().alternateBase().color())
        painter = QPainter(pixmap)
        painter.setFont(self.font())
        painter.setPen(self.palette().mid().color())
        for i, label in enumerate(self.visible_line_labels()):
            layout = self._number_layouts.get(label)
            if layout is None:
                layout = QStaticText(label)
                layout.setTextFormat(Qt.TextFormat.PlainText)
                self._number_layouts[label] = layout
                if len(self._number_layouts) > 512:
                    self._number_layouts.popitem(last=False)
            self._number_layouts.move_to_end(label)
            painter.drawStaticText(origin - 16 - self._metrics.horizontalAdvance(label), i * self._metrics.height(), layout)
        painter.end()
        self._gutter_cache = (key, pixmap)
        return pixmap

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
                width = self._metrics.horizontalAdvance(line)
                self._long_widths = {key: value for key, value in self._long_widths.items() if key in self.lines}
                self._long_widths[line] = width
            return width
        if line not in self._widths:
            self._widths[line] = self._metrics.horizontalAdvance(line)
            if len(self._widths) > 512:
                self._widths.popitem(last=False)
        self._widths.move_to_end(line)
        return self._widths[line]

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, '_layouts'):
            self._metrics = self.fontMetrics()
            self._layouts.clear()
            self._number_layouts.clear()
            self._gutter_cache = None
            self._widths.clear()
            self._long_widths = {}

    def _draw_line(self, painter, x, y, line):
        if len(line) > 4096:
            painter.drawText(x, y + self._metrics.ascent(), line)
            return
        layout = self._layouts.get(line)
        if layout is None:
            layout = QStaticText(line)
            layout.setTextFormat(Qt.TextFormat.PlainText)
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
        origin = self.text_origin()
        gutter = origin - 8
        gutter_rect = QRect(0, 0, gutter, self.viewport().height())
        text_rect = QRect(gutter, 0, max(0, self.viewport().width() - gutter), self.viewport().height())
        gutter_dirty = event.region().intersected(QRegion(gutter_rect)).boundingRect()
        text_dirty = event.region().intersected(QRegion(text_rect)).boundingRect()
        first = max(0, text_dirty.top() // metrics.height()) if not text_dirty.isEmpty() else 0
        last = min(len(self.lines), text_dirty.bottom() // metrics.height() + 1) if not text_dirty.isEmpty() else 0
        render_started = time.perf_counter() if measured else 0
        if not gutter_dirty.isEmpty():
            painter.drawPixmap(0, 0, self._gutter_pixmap(origin))
        painter.save()
        painter.setClipRect(text_rect, Qt.ClipOperation.IntersectClip)
        painter.setPen(self.palette().text().color())
        x = origin - self.horizontalScrollBar().value()
        if self.highlight_pattern:
            from .edit_canvas import EditCanvas
        for i in range(first, last):
            y = i * metrics.height()
            if self.highlight_pattern:
                for start_char, end_char in EditCanvas._match_spans(self.lines[i], self.highlight_pattern):
                    left = x + metrics.horizontalAdvance(self.lines[i][:start_char])
                    right = x + metrics.horizontalAdvance(self.lines[i][:end_char])
                    painter.fillRect(QRect(left, y, max(2, right - left), metrics.height()),
                                     self.palette().highlight())
            self._draw_line(painter, x, y, self.lines[i])
        painter.restore()
        if measured:
            self.monitor.record('render_ms', (time.perf_counter() - render_started) * 1000)
            self.monitor.record('lines', max(0, last - first))
        if self.lines:
            self.painted.emit()
        if self.truncated and len(self.lines) * metrics.height() < self.viewport().height():
            painter.drawText(origin, (len(self.lines) + 1) * metrics.height(), tr("… (긴 줄 일부)"))
        painter.end()
        if measured:
            self.monitor.record('paint_ms', (time.perf_counter() - started) * 1000)
            self.monitor.increment('paint_count')

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.size:
            self.on_resize()

    def _update_cursor(self, x):
        shape = Qt.CursorShape.IBeamCursor if x >= self.text_origin() - 8 else Qt.CursorShape.ArrowCursor
        if self.viewport().cursor().shape() != shape:
            self.viewport().setCursor(shape)

    def mouseMoveEvent(self, event):
        self._update_cursor(event.position().x())
        super().mouseMoveEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.highlight_pattern:
            self.set_highlight_pattern("")
            event.accept()
            return
        super().keyPressEvent(event)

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
        pixels = event.pixelDelta().y()
        angle = event.angleDelta().y()
        if pixels:
            self.wheel_remainder -= pixels / max(1, self.fontMetrics().height())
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
    modified_changed = Signal(bool)
    edit_saved = Signal(object, object)
    edit_exported = Signal(object, object)
    edit_replaced = Signal(int, object, object)
    edit_close_ready = Signal()
    search_status_changed = Signal(str)
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Gavi Editor")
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
        self.pool = TrackedExecutor(max_workers=3, thread_name_prefix="gavi")
        self.generation = 0
        self.request = 0
        self.stop = threading.Event()
        self._search_cancel = threading.Event()
        self._search_request = 0
        self._search_text = ""
        self._search_next = None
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
        self._view_newline_label = QLabel(tr("줄바꿈 확인 중"), self)
        self.statusBar().addPermanentWidget(self._view_newline_label)
        self._boundary_label = QLabel(tr("문자 경계 미확인"), self)
        self._boundary_label.setToolTip(tr("긴 줄에서 문자 경계를 확정하지 못해 일부 문자가 다르게 보일 수 있습니다."))
        self._boundary_label.hide()
        self.statusBar().addPermanentWidget(self._boundary_label)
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
        self.edit_close_after_save = False
        self.edit_save_succeeded = False
        self._edit_loaded = False
        self._edit_open_failed = False
        self._retired_edit_controllers = []
        self._edit_encoding_label = "UTF-8"
        self._edit_source_encoding = "utf-8"
        self._edit_converted = False
        self._position_key = None
        self._viewport_key = None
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
        font_settings().changed.connect(self.apply_font)
        font_settings().line_numbers_changed.connect(self.apply_line_numbers)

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

    def apply_font(self, font):
        """Apply the display font without reopening or re-indexing the file."""
        if self._closed:
            return
        self.viewer.apply_font(font)
        if self.edit_canvas is not None:
            self.edit_canvas.apply_font(font)
        if self.csv_view is not None:
            self.csv_view.apply_font(font)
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
        if self._font_reflow_pending:
            self._reflow_font()
        elif self._layout_pending:
            self._layout_pending = False
            self.viewer.refresh_layout()

    def _action(self, menu, name, shortcut, callback):
        action = QAction(name, self)
        action.setShortcut(shortcut)
        action.triggered.connect(callback)
        menu.addAction(action)

    def begin_edit(self):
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

        self._resize_pending = False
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
        if self.performance.enabled:
            self.performance_overlay.set_enabled(False)
        self.generation += 1
        self.request += 1
        self._pending_seek = None
        self.pending_lines = 0
        self.wheel_request = None
        canvas = EditCanvas(self.viewer.viewport())
        canvas.monitor = self.performance
        self.viewer.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.viewer.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        canvas.setGeometry(self.viewer.viewport().rect())
        canvas.setEnabled(False)
        self.viewer.viewport().installEventFilter(self)
        self._manual_edit_utf8 = bool(self.reader and getattr(self.reader, "manual_utf8", False))
        self._edit_source_encoding = self.reader.view_encoding if self.reader is not None else "utf-8"
        self._edit_converted = self.path is not None and self._edit_source_encoding != "utf-8"
        open_control = None
        if self._edit_converted:
            from .encoding import ExportProgress

            open_control = ExportProgress()
        controller = EditController(EditableDocument, self.path, self, manual_utf8=self._manual_edit_utf8,
                                    view_encoding=self._edit_source_encoding,
                                    manual_encoding=bool(self.reader and self.reader.manual_encoding),
                                    open_control=open_control,
                                    expected_source=self.reader.source_fingerprint if self.reader else None)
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
        controller.csv_page_ready.connect(self._csv_page_ready)
        controller.csv_page_failed.connect(self._csv_page_failed)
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
        self._edit_rows(max(1, canvas.viewport().height() // max(1, canvas.fontMetrics().height())))
        self.statusBar().showMessage(tr("편집 문서 여는 중…"))
        return True

    def eventFilter(self, watched, event):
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

    def _edit_updated(self, page, selection, modified, size):
        self.first_page = True
        self._edit_loaded = True
        self.size = size
        self.edit_canvas.show_edit_page(page, selection, size)
        self.edit_canvas.setEnabled(not self.edit_saving)
        if self.csv_model is not None:
            self.csv_model.reset_revision(page.revision)
            self.csv_view.setEnabled(not self.edit_saving)
        if not self.edit_saving and self.isVisible() and self.csv_view is None:
            self.edit_canvas.setFocus()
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
            self._viewport_key = viewport_key
            self.edit_canvas.set_top_line(None)
            changed = True
        if changed:
            self._position_timer.start()
        self._render_edit_status()

    def _request_position(self):
        if (self.edit_controller is not None and self._position_key is not None and
                self._viewport_key is not None and self._position_key[0] == self._viewport_key[0]):
            self.edit_controller.locate(*self._position_key, self._viewport_key[1])

    def _edit_position_ready(self, revision, caret, line, column):
        if self._position_key != (revision, caret):
            return
        self._position_value = (line, column)
        self._render_edit_status()

    def _edit_viewport_line_ready(self, revision, offset, line):
        if self._viewport_key == (revision, offset) and self.edit_canvas is not None:
            self.edit_canvas.set_top_line(line)

    def _edit_newline_ready(self, revision, newline, complete):
        if revision == self._newline_revision:
            self._newline_value = (newline, complete)
            self._render_edit_status()

    def _render_edit_status(self):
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
            self.statusBar().showMessage(tr("읽기 전용 | 인코딩을 확인하세요."))
            self._boundary_label.setVisible(self.viewer.boundary_uncertain)
            self._view_newline_label.show()
            self._view_newline_stop = threading.Event()
            self._start_view_newline()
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
            self.edit_canvas.setEnabled(True)
            if self.csv_view is not None:
                self.csv_view.setEnabled(True)
        self.edit_saved.emit(path, error)

    def _edit_export_finished(self, path, error):
        self.edit_saving = False
        if error is not None:
            self.edit_canvas.setEnabled(True)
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
            self.edit_canvas.setEnabled(False)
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
            self.edit_canvas.setEnabled(False)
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
            self.edit_canvas.setEnabled(False)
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
            self.edit_canvas.setEnabled(False)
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

    def search(self, text, repeat=False):
        if self.edit_saving:
            return
        if self.csv_view is not None:
            QMessageBox.warning(self, tr("찾기"), tr("텍스트 보기로 전환한 뒤 검색하세요."))
            return
        self._search_cancel.set()
        self._search_cancel = threading.Event()
        self._search_request += 1
        self._search_text = text
        self._search_status = None
        self.viewer.set_highlight_pattern("")
        if self.edit_canvas is not None:
            self.edit_canvas.set_highlight_pattern("")
        if self.edit_controller is not None:
            if self.edit_controller.search(text):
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
        start = self._search_next if repeat and self._search_next is not None else self.viewer.offset
        self.statusBar().showMessage(tr("검색 중…"))

        def run():
            try:
                from .search import find_utf8

                found = find_utf8(reader, text, start, cancel.is_set)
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
            self._search_next = None
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        else:
            self._search_next = found[1]
            self.seek(found[0])
            message = tr("검색 결과: 바이트 {offset}", offset=f"{found[0]:,}")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)

    def _edit_search_finished(self, found, error):
        if error is not None:
            QMessageBox.warning(self, tr("찾기 오류"), error)
            self.search_status_changed.emit(error)
        elif found is None:
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        else:
            self.search_status_changed.emit(tr("검색 결과: 바이트 {offset}", offset=f"{found[0]:,}"))

    def select_all_matches(self, text):
        if self.edit_saving:
            return
        if self.csv_view is not None:
            QMessageBox.warning(self, tr("찾기"), tr("텍스트 보기로 전환한 뒤 검색하세요."))
            return
        self._search_cancel.set()
        self._search_cancel = threading.Event()
        self._search_request += 1
        self._search_text = text
        if self.edit_controller is not None:
            if self.edit_controller.select_all_matches(text):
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

                count, first = count_utf8(reader, text, 0, cancel.is_set)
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
            message = tr("검색 결과가 없습니다.")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)
        else:
            self.viewer.set_highlight_pattern(text)
            if first is not None:
                self._search_next = first[1]
                self.seek(first[0])
            message = tr("모두 선택: {count}개 일치", count=f"{count:,}")
            self.statusBar().showMessage(message)
            self.search_status_changed.emit(message)

    def _edit_select_all_finished(self, text, count, _first, error):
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
                self.edit_canvas.set_highlight_pattern(text)
            message = tr("모두 선택: {count}개 일치", count=f"{count:,}")
            self._search_status = message
            self._render_edit_status()
            self.search_status_changed.emit(message)

    def _clear_search_highlight(self):
        self._search_status = None
        if self.edit_controller is not None:
            self.edit_controller.clear_selected_matches()
            self._render_edit_status()

    def replace_one(self, find_text, replace_text):
        if self.edit_saving:
            return False
        if self.csv_view is not None:
            QMessageBox.warning(self, tr("바꾸기"), tr("텍스트 보기로 전환한 뒤 검색하세요."))
            return False
        if self.edit_controller is None:
            QMessageBox.warning(self, tr("바꾸기"), tr("편집 모드(Ctrl+E)에서 바꾸기를 사용할 수 있습니다."))
            return False
        self._search_text = find_text
        self._search_status = None
        if self.edit_canvas is not None:
            self.edit_canvas.set_highlight_pattern("")
        if self.edit_controller.replace_one(find_text, replace_text):
            self.edit_pending += 1
            if self._newline_value is None or not self._newline_value[1]:
                self._position_timer.start()
            return True
        return False

    def replace_all(self, find_text, replace_text, conversion_control=None, edit_control=None):
        if self.edit_saving:
            return False
        if self.csv_view is not None:
            QMessageBox.warning(self, tr("바꾸기"), tr("텍스트 보기로 전환한 뒤 검색하세요."))
            return False
        if self.edit_controller is None:
            QMessageBox.warning(self, tr("바꾸기"), tr("편집 모드(Ctrl+E)에서 바꾸기를 사용할 수 있습니다."))
            return False
        self._search_text = find_text
        self._search_status = None
        if self.edit_canvas is not None:
            self.edit_canvas.set_highlight_pattern("")
        if self.edit_controller.replace_all(find_text, replace_text, conversion_control, edit_control):
            self.edit_pending += 1
            self.edit_saving = True
            self.edit_canvas.setEnabled(False)
            if self._newline_value is None or not self._newline_value[1]:
                self._position_timer.start()
            return True
        return False

    def _edit_replace_finished(self, count, next_found, error):
        if self.edit_saving:
            self.edit_saving = False
            if self.edit_canvas is not None:
                self.edit_canvas.setEnabled(True)
                if self.isVisible() and self.csv_view is None:
                    self.edit_canvas.setFocus()
        self.edit_replaced.emit(count, next_found, error)
        if error is not None:
            QMessageBox.warning(self, tr("바꾸기 오류"), error)
            self.search_status_changed.emit(error)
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
        model.request_page.connect(self._csv_request_page)
        model.request_edit.connect(self._csv_request_edit)
        model.error.connect(lambda message: QMessageBox.warning(self, tr("표 오류"), message))
        view.copy_error.connect(lambda message: QMessageBox.warning(self, tr("복사 오류"), message))
        self.csv_model, self.csv_view = model, view
        self.edit_canvas.hide()
        view.show()
        view.setFocus()
        if self.edit_controller.csv_configure(separator, generation):
            self.edit_pending += 1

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
            self.edit_canvas.show()
            self.edit_canvas.setFocus()
        return True

    def _csv_ready(self, generation, separator):
        if self.csv_model is not None and self.csv_model.generation == generation:
            self.statusBar().showMessage(tr("CSV 표 | 구분자: ") + (tr("탭") if separator == b"\t" else tr("쉼표")))
            self.csv_model.fetchMore()

    def _csv_request_page(self, start, token):
        if self.edit_controller.csv_page(start, token):
            self.edit_pending += 1

    def _csv_request_edit(self, row, column, value, revision):
        if self.edit_controller.csv_edit(row, column, value, revision):
            self.edit_pending += 1

    def _csv_page_ready(self, token, page):
        if self.csv_model is not None:
            self.csv_model.receive_page(token, page)

    def _csv_page_failed(self, token, message):
        if self.csv_model is not None:
            self.csv_model.receive_error(token, message)

    def _csv_edited(self, revision):
        if self.csv_model is not None:
            self.csv_model.reset_revision(revision)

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
                for path in paths:
                    owner.open_file(path, tabs)
            else:
                self.open_file(paths[0])
        else:
            event.ignore()

    def open_file(self, path, encoding=None):
        self._resize_pending = False
        self._search_cancel.set()
        self._view_newline_stop.set()
        self._view_newline_stop = threading.Event()
        self._view_newline_label.setText(tr("줄바꿈 확인 중"))
        self._view_newline_label.show()
        self._boundary_label.hide()
        self._read_line_cancel.set()
        self._read_line_timer.stop()
        self._read_line_request += 1
        self._read_line_pending = False
        self._search_next = None
        self._search_status = None
        self.viewer.set_highlight_pattern("")
        self._cancel_index()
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
        self.viewer.set_file_size(reader.size)
        self.setWindowTitle(f"{path} — Gavi Editor")
        self.seek(0)
        self._start_view_newline()
        if reader.view_encoding in ("cp949", "euc-kr"):
            self._start_boundary_index(generation, reader, self.stop)
        if reader.view_encoding not in ("utf-16-le", "utf-16-be") and all(hasattr(reader, name) for name in ('start_indexing', 'index_status', 'cancel_indexing')):
            try:
                reader.start_indexing()
                self.index_timer.start()
            except Exception as exc:  # noqa: BLE001 - report native indexing failures
                self._error(generation, tr("인덱싱 오류: {error}", error=error_text(exc)))
            return
        stop = self.stop
        view_encoding = reader.view_encoding
        def index():
            try:
                reader = file_reader(path, self.performance)
                progress = lambda done, total: self.bridge.progress.emit(generation, done, total)
                if view_encoding in ("utf-16-le", "utf-16-be"):
                    from .encoded_view import build_index as build_encoded_index
                    result = build_encoded_index(reader, view_encoding, stop.is_set, progress)
                else:
                    result = build_index(reader, stop.is_set, progress)
                if not stop.is_set():
                    self.bridge.indexed.emit(generation, result, None)
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.error.emit(generation, tr("인덱싱 오류: {error}", error=error_text(exc)))
        self.pool.submit(index)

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

    def _start_view_newline(self):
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
        self._view_newline_label.setText(_newline_text(newline) + (tr(" (확인 중)") if not complete else ""))

    def seek(self, offset):
        if self.path is None:
            return
        self.pending_lines = 0
        self.wheel_request = None
        self.request += 1
        request, generation, reader = self.request, self.generation, self.reader
        count = max(1, self.viewer.viewport().height() // max(1, self.viewer.fontMetrics().height()) + 1)
        self._pending_seek = (generation, request, reader, offset, count)
        self._start_seek()

    def _viewer_resized(self):
        if getattr(self, "_closed", False) or getattr(self, "edit_controller", None) is not None:
            return
        if not hasattr(self, "_seek_running"):
            return
        if self._seek_running or self._pending_seek is not None or self.wheel_request is not None:
            self._resize_pending = True
        else:
            self.seek(self.viewer.offset)

    def _finish_deferred_resize(self):
        if self._closed or self.edit_controller is not None:
            self._resize_pending = False
            return
        if (self._resize_pending and not self._seek_running and self._pending_seek is None and
                self.wheel_request is None and not self.pending_lines):
            self._resize_pending = False
            self.seek(self.viewer.offset)

    def _start_seek(self):
        if self._seek_running or self._pending_seek is None:
            return
        generation, request, reader, offset, count = self._pending_seek
        self._pending_seek = None
        self._seek_running = True

        def read():
            try:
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
        if self.path is None:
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
        offset = self.viewer.offset
        count = max(1, self.viewer.viewport().height() // max(1, self.viewer.fontMetrics().height()) + 1)

        def read():
            try:
                target = _move_lines(reader, offset, lines,
                                    lambda: generation != self.generation or request != self.request)
                page = _read_viewport(reader, target, count)
                self.bridge.page.emit(generation, request, page, None)
            except ScrollCancelled:
                return
            except Exception as exc:  # noqa: BLE001 - report worker failures to the UI
                self.bridge.page_error.emit(generation, request, tr("읽기 오류: {error}", error=error_text(exc)))
        self.pending_read = self.pool.submit(read)

    def _page(self, generation, request, page, _):
        if generation != self.generation or request != self.request:
            return
        if not self.first_page and self._first_page_hidden is None:
            self._first_page_hidden = not self.viewer.isVisible()
        self._boundary_label.setVisible(bool(getattr(page, "boundary_uncertain", False)))
        changed = page.offset != self.viewer.offset or self.viewer.top_line is None
        self.viewer.show_page(page)
        if changed:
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
                self._error(self.generation, tr("인덱싱 오류: {error}", error=error_text(state['error'])))
            elif state['complete']:
                self.index_timer.stop()
                self._index_complete_status = self._indexed_text(state['lines'])
                self.statusBar().showMessage(self._index_complete_status)
            else:
                self._progress(self.generation, state['scanned_bytes'], self.size)
        except Exception as exc:  # noqa: BLE001 - stop polling and report native failures
            self.index_timer.stop()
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
        self._resize_pending = False
        self._position_timer.stop()
        self._search_cancel.set()
        self._read_line_cancel.set()
        self._view_newline_stop.set()
        self._read_line_timer.stop()
        self.generation += 1
        self._cancel_index()
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self.edit_controller is not None:
            self.edit_controller.close()
        for controller in self._retired_edit_controllers:
            controller.close()
        super().closeEvent(event)


class Workspace:
    """Share document identity and session ownership between editor windows."""

    def __init__(self):
        self.registry = DocumentRegistry()
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.sessions = {}
        self.windows = set()


class EditorWindow(QMainWindow):
    """Own independent viewer sessions until their background workers stop."""

    registered = Signal(object, bool, object, object)
    save_target_prepared = Signal(object)

    def __init__(self, workspace=None):
        super().__init__()
        self.setWindowTitle("Gavi Editor")
        self.setWindowIcon(QIcon(str(Path(__file__).with_name("icon.ico"))))
        self.resize(1000, 700)
        self.setAcceptDrops(True)
        self.workspace = workspace or Workspace()
        self.workspace.windows.add(self)
        self.registry = self.workspace.registry
        self._registry_lock = self.workspace.lock
        self._registration_pool = TrackedExecutor(max_workers=1, thread_name_prefix="gavi-open")
        self._sessions = self.workspace.sessions
        self._retired = []
        self._closing = False
        self._find_dialog = None
        # Split view: ``tabs`` is the primary (left) pane and ``split_tabs``
        # the right pane shown only in split mode. Each session lives in
        # exactly one pane; panes only move widgets and never reopen files.
        self._split = False
        self._pane_parts = {}
        self._dragged_session = None
        self._drag_start = None
        self._drag_badge = QLabel(self)
        self._drag_badge.setObjectName("tabDragBadge")
        self._drag_badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._drag_badge.setFrameStyle(QFrame.Shape.Box | QFrame.Shadow.Plain)
        self._drag_badge.setLineWidth(1)
        self._drag_badge.setMargin(4)
        self._drag_badge.setAutoFillBackground(True)
        self._drag_badge.setBackgroundRole(QPalette.ColorRole.ToolTipBase)
        self._drag_badge.setForegroundRole(QPalette.ColorRole.ToolTipText)
        self._drag_badge.hide()
        self._drop_indicator = QFrame(self)
        self._drop_indicator.setObjectName("tabDropIndicator")
        self._drop_indicator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._drop_indicator.setFrameStyle(QFrame.Shape.Box | QFrame.Shadow.Plain)
        self._drop_indicator.setLineWidth(2)
        self._drop_indicator.setForegroundRole(QPalette.ColorRole.Highlight)
        self._drop_indicator.hide()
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
        save_action = self._action(file_menu, tr("저장"), "Ctrl+S", lambda: self.save_current(False))
        self._action(file_menu, tr("다른 이름으로 저장…"), "Ctrl+Shift+S", lambda: self.save_current(True))
        self._action(file_menu, tr("다른 인코딩으로 사본 저장…"), "", self.export_current)
        self._action(file_menu, tr("새 창"), "Ctrl+Shift+N", self.new_window)
        self._action(file_menu, tr("현재 탭 닫기"), "Ctrl+W",
                     lambda: self.close_tab(self._active_tabs.currentIndex(), self._active_tabs))
        edit_menu = self.menuBar().addMenu(tr("편집"))
        self._action(edit_menu, tr("편집 시작"), "Ctrl+E", self.start_edit_current)
        undo_action = self._action(edit_menu, tr("실행 취소"), "Ctrl+Z", lambda: self._edit_current("undo"))
        redo_action = self._action(edit_menu, tr("다시 실행"), "Ctrl+Y", lambda: self._edit_current("redo"))
        search_menu = self.menuBar().addMenu(tr("검색"))
        self._action(search_menu, tr("찾기…"), "Ctrl+F", self.find_current)
        self._action(search_menu, tr("다음 찾기"), "F3", self.find_next)
        self._action(search_menu, tr("바꾸기…"), "Ctrl+H", self.replace_current_dialog)
        move_menu = self.menuBar().addMenu(tr("이동"))
        self._action(move_menu, tr("파일 처음"), "Ctrl+Home", lambda: self._seek_current(0))
        self._action(move_menu, tr("파일 끝"), "Ctrl+End", lambda: self._seek_current(None))
        self._action(move_menu, tr("바이트 오프셋…"), "Ctrl+G", lambda: self._call_current("goto_dialog"))
        view_menu = self.menuBar().addMenu(tr("보기"))
        text_action = self._action(view_menu, tr("텍스트 보기"), "", lambda: self._call_current("show_text"))
        table_action = self._action(view_menu, tr("표 보기 (구분자 자동 감지)"), "", lambda: self._table_current(b"auto"))
        self._action(view_menu, tr("CSV 표 보기"), "", lambda: self._table_current(b","))
        self._action(view_menu, tr("TSV 표 보기"), "", lambda: self._table_current(b"\t"))
        self._action(view_menu, tr("선택한 셀 전체 보기…"), "", lambda: self._call_current("show_csv_cell"))
        self._action(view_menu, tr("다른 인코딩으로 다시 열기…"), "", self.reopen_encoding_current)
        self._action(view_menu, tr("현재 인코딩으로 다시 열기"), "", self.reopen_same_encoding)
        view_menu.addSeparator()
        self.line_numbers_action = QAction(tr("줄 번호 표시"), self)
        self.line_numbers_action.setCheckable(True)
        self.line_numbers_action.setChecked(font_settings().line_numbers())
        self.line_numbers_action.toggled.connect(font_settings().set_line_numbers)
        font_settings().line_numbers_changed.connect(self.line_numbers_action.setChecked)
        view_menu.addAction(self.line_numbers_action)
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
        self._action(help_menu, tr("Gavi Editor 정보"), "", self.show_about)
        toolbar = self.addToolBar(tr("주요 기능"))
        toolbar.setObjectName("mainToolbar")
        toolbar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        for action in (new_action, open_action, save_action, undo_action, redo_action, text_action, table_action,
                       self.split_action):
            toolbar.addAction(action)
        self._action(self, tr("다음 탭"), "Ctrl+Tab", lambda: self._switch_tab(1))
        self._action(self, tr("이전 탭"), "Ctrl+Shift+Tab", lambda: self._switch_tab(-1))

    def _action(self, parent, name, shortcut, callback):
        action = QAction(name, self)
        action.setShortcut(shortcut)
        action.triggered.connect(callback)
        parent.addAction(action)
        return action

    def _new_tabs(self):
        tabs = QTabWidget()
        tabs.setMovable(True)
        tabs.setTabsClosable(True)
        tabs.tabBar().installEventFilter(self)
        tabs.tabCloseRequested.connect(lambda index, tabs=tabs: self.close_tab(index, tabs))
        tabs.tabBarDoubleClicked.connect(lambda index, tabs=tabs: self.close_tab(index, tabs))
        tabs.tabBarClicked.connect(lambda _index, tabs=tabs: self._set_active_tabs(tabs))
        return tabs

    def _pane_frame(self, tabs):
        frame = QWidget()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        # The marker keeps a fixed height in split mode; only its color changes
        # with the active pane so switching panes never resizes a viewer.
        marker = QFrame(frame)
        marker.setFixedHeight(2)
        marker.setAutoFillBackground(True)
        hint = QLabel(tr("파일을 열거나 이곳에 끌어 놓으세요."), frame)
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
            marker.setBackgroundRole(QPalette.ColorRole.Highlight if tabs is self._active_tabs
                                     else QPalette.ColorRole.Midlight)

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
                    self._set_active_tabs(tabs)
                elif watched is tabs.tabBar() and event.button() == Qt.MouseButton.LeftButton:
                    index = watched.tabAt(event.position().toPoint())
                    self._dragged_session = tabs.widget(index) if index >= 0 else None
                    self._drag_start = event.position().toPoint() if self._dragged_session is not None else None
        elif event.type() == QEvent.Type.MouseMove and self._dragged_session is not None:
            for tabs in self._pane_parts:
                if watched is tabs.tabBar():
                    if not (event.buttons() & Qt.MouseButton.LeftButton):
                        self._clear_tab_drag(watched)
                    else:
                        point = event.position().toPoint()
                        if self._drag_badge.isVisible() or (
                                self._drag_start is not None
                                and (point - self._drag_start).manhattanLength() >= QApplication.startDragDistance()):
                            self._update_tab_drag(watched, tabs, watched.mapTo(self, point))
                    break
        elif event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            for tabs in self._pane_parts:
                if watched is tabs.tabBar():
                    session = self._dragged_session
                    self._clear_tab_drag(watched)
                    if session is not None and self._split:
                        self._drop_tab_at(session, tabs, watched.mapTo(self, event.position().toPoint()))
                    break
        return super().eventFilter(watched, event)

    def _update_tab_drag(self, bar, source, pos):
        index = source.indexOf(self._dragged_session)
        if index < 0:
            self._clear_tab_drag(bar)
            return
        bar.setCursor(Qt.CursorShape.ClosedHandCursor)
        self._drag_badge.setText(source.tabText(index))
        self._drag_badge.adjustSize()
        x = min(max(0, pos.x() + 14), max(0, self.width() - self._drag_badge.width()))
        y = min(max(0, pos.y() + 14), max(0, self.height() - self._drag_badge.height()))
        self._drag_badge.move(x, y)
        self._drag_badge.raise_()
        self._drag_badge.show()
        target = self._tabs_at(pos) if self._split else None
        if target is not None and target is not source:
            frame = self._pane_parts[target][0]
            top_left = frame.mapTo(self, frame.rect().topLeft())
            self._drop_indicator.setGeometry(top_left.x(), top_left.y(), frame.width(), frame.height())
            self._drop_indicator.raise_()
            self._drop_indicator.show()
            self._drag_badge.raise_()
        else:
            self._drop_indicator.hide()

    def _clear_tab_drag(self, bar=None):
        self._dragged_session = None
        self._drag_start = None
        if bar is not None:
            bar.unsetCursor()
        self._drag_badge.hide()
        self._drop_indicator.hide()

    def _drop_tab_at(self, session, source, pos):
        target = self._tabs_at(pos)
        if target is None or target is source:
            return False
        bar = target.tabBar()
        index = None
        if target.isVisible() and bar.isVisible():
            bar_pos = bar.mapFrom(self, pos)
            if 0 <= bar_pos.y() <= bar.height():
                for candidate in range(bar.count()):
                    rect = bar.tabRect(candidate)
                    if bar_pos.x() < rect.center().x():
                        index = candidate
                        break
        return self._move_session(session, target, index=index)

    def _tabs_at(self, pos):
        widget = self.childAt(pos)
        for tabs, (frame, _marker, _hint) in self._pane_parts.items():
            if widget is not None and (widget is frame or frame.isAncestorOf(widget)):
                return tabs
        return None

    def set_split(self, enabled):
        """Show two panes side by side at 5:5, or merge them back into one."""
        enabled = bool(enabled)
        if enabled != self._split:
            if enabled:
                self._split = True
                self._pane_parts[self.split_tabs][0].show()
                self.equalize_split()
                if self.tabs.count() > 1:
                    self._move_session(self.tabs.currentWidget(), self.split_tabs)
                else:
                    self._set_active_tabs(self.split_tabs)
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
                        self._focus_session(current)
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
        for widget in (session.csv_view, session.edit_canvas, session.viewer):
            if widget is not None and not widget.isHidden():
                widget.setFocus()
                return

    def show_about(self):
        QMessageBox.about(self, "Gavi Editor", tr("Gavi Editor\n대용량 텍스트 편집기 · Phase 2 개발 중"))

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
        self._find_dialog.open_with_text(session._search_text, focus_replace=focus_replace)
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

    def find_with_text(self, text):
        session = self.current_session()
        if session is not None and text:
            session.search(text)

    def select_all_matches_current(self, text):
        session = self.current_session()
        if session is not None and text:
            session.select_all_matches(text)

    def replace_current(self, find_text, replace_text):
        session = self.current_session()
        if session is not None and find_text:
            session.replace_one(find_text, replace_text)

    def replace_all_current(self, find_text, replace_text):
        session = self.current_session()
        if session is None or not find_text or session.edit_saving:
            return False
        if session.edit_controller is None:
            QMessageBox.warning(self, tr("바꾸기"), tr("편집 모드(Ctrl+E)에서 바꾸기를 사용할 수 있습니다."))
            return False
        try:
            from gavi_core import SaveControl

            from .encoding import ExportProgress

            edit_control = SaveControl()
        except (ImportError, AttributeError):
            QMessageBox.warning(self, tr("바꾸기 오류"), tr("편집 엔진을 사용할 수 없습니다."))
            return False
        conversion_control = ExportProgress()
        progress = QProgressDialog(tr("모두 바꾸는 중…"), tr("취소"), 0, 1000, self)
        progress.setWindowModality(Qt.WindowModality.NonModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(250)
        progress.canceled.connect(conversion_control.cancel)
        progress.canceled.connect(edit_control.cancel)
        timer = QTimer(progress)
        timer.setInterval(100)

        def update_progress():
            if edit_control.total:
                value = 500 + edit_control.done * 500 // edit_control.total
            else:
                value = conversion_control.done * 500 // max(1, conversion_control.total)
            progress.setValue(min(1000, value))

        timer.timeout.connect(update_progress)

        def finished(_count, _next_found, _error):
            timer.stop()
            session.edit_replaced.disconnect(finished)
            progress.close()
            progress.deleteLater()

        session.edit_replaced.connect(finished)
        if session.replace_all(find_text, replace_text, conversion_control, edit_control):
            timer.start()
            return True
        session.edit_replaced.disconnect(finished)
        progress.deleteLater()
        return False

    def find_next(self):
        session = self.current_session()
        if session is None:
            return
        if session._search_text:
            session.search(session._search_text, repeat=True)
        else:
            self.find_current()

    def _edit_current(self, command):
        session = self.current_session()
        if session is not None and session.edit_controller is not None and not session.edit_saving:
            session._edit_command(command, None)

    def _table_current(self, separator):
        session = self.current_session()
        if session is not None and not session.edit_saving:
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
            with self._registry_lock:
                documents = list(self.registry)
            document = next((doc for doc in documents if self._sessions.get(doc.id) is session), None)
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
        with self._registry_lock:
            documents = list(self.registry)
        document = next((doc for doc in documents if self._sessions.get(doc.id) is session), None)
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
            session.edit_canvas.setEnabled(False)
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
                session.edit_canvas.setEnabled(True)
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
        session.edit_canvas.setEnabled(True)
        if session.csv_view is not None:
            session.csv_view.setEnabled(True)
        if cancelled.is_set():
            return
        if error:
            QMessageBox.warning(self, tr("저장 오류"), error)
            return
        if overwrite is not None and QMessageBox.question(
                self, tr("덮어쓰기"), tr("이미 존재하는 파일을 덮어쓰시겠습니까?\n{path}", path=path),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        from gavi_core import SaveControl

        self._start_save(session, document, path, close_after, overwrite, SaveControl)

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
            with self._registry_lock:
                document = next((doc for doc in self.registry if self._sessions.get(doc.id) is session), None)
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
        progress = QProgressDialog(tr("줄바꿈 변환 중…"), tr("취소"), 0, 1000, self)
        progress.setWindowModality(Qt.WindowModality.NonModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(250)
        progress.canceled.connect(conversion_control.cancel)
        progress.canceled.connect(edit_control.cancel)
        timer = QTimer(progress)
        timer.setInterval(100)

        def update_progress():
            if edit_control.total:
                value = 500 + edit_control.done * 500 // edit_control.total
            else:
                value = conversion_control.done * 500 // max(1, conversion_control.total)
            progress.setValue(min(1000, value))

        timer.timeout.connect(update_progress)

        def finished(_path, _error):
            timer.stop()
            session.edit_exported.disconnect(finished)
            progress.close()
            progress.deleteLater()

        session.edit_exported.connect(finished)
        if session.normalize_edit_newlines(endings[chosen], conversion_control, edit_control):
            timer.start()
            return True
        session.edit_exported.disconnect(finished)
        progress.deleteLater()
        return False

    def save_current_with_encoding(self):
        session = self.current_session()
        if session is None or session.edit_controller is None or session.edit_saving:
            return False
        if session.csv_view is not None and not session.csv_view.commit_editor():
            QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 저장하세요."))
            return False
        with self._registry_lock:
            document = next((doc for doc in self.registry if self._sessions.get(doc.id) is session), None)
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
        for path in paths:
            self.open_file(path)

    def new_window(self):
        window = EditorWindow(self.workspace)
        window.show()
        return window

    def new_document(self):
        with self._registry_lock:
            document = self.registry.new()
        session = self._create_session(document, tr("새 문서"), self._active_tabs)
        session.first_page = True
        session.viewer.show_page(Page(0, ("",), 0, False, True))
        session.statusBar().showMessage(tr("새 문서 | 읽기 전용: 편집 준비 중"))
        session.begin_edit()

    def open_file(self, path, tabs=None):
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
                self.registered.emit(None, False, error_text(exc), tabs)
            else:
                self.registered.emit(document, created, None, tabs)
        self._registration_pool.submit(register)

    def _registered(self, document, created, error, tabs=None):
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
                owner.showNormal()
                owner.raise_()
                owner.activateWindow()
            else:
                # A previous registration may have been closed after this
                # lookup but before its queued result reached the UI thread.
                self.open_file(document.path, tabs)
            return
        session = self._create_session(document, document.path.name, tabs)
        session.open_file(document.path)

    def _create_session(self, document, label, tabs=None):
        tabs = self._target_tabs(tabs)
        session = Window()
        session.menuBar().hide()
        for action in session.findChildren(QAction):
            action.setShortcut("")
        self._sessions[document.id] = session
        session.open_failed.connect(lambda: self._close_document(document))
        session.modified_changed.connect(lambda modified: self._set_modified(document, modified))
        session.edit_saved.connect(lambda path, error: self._saved(document, path, error))
        session.edit_close_ready.connect(lambda: self._close_session(session))
        session.search_status_changed.connect(self._update_find_dialog_status)
        index = tabs.addTab(session, label)
        if document.path is not None:
            tabs.setTabToolTip(index, str(document.path))
        tabs.setCurrentIndex(index)
        self._set_active_tabs(tabs)
        self._update_panes()
        return session

    def _set_modified(self, document, modified):
        document.modified = modified
        session = self._sessions.get(document.id)
        tabs = self.tabs_of(session)
        if tabs is not None:
            tabs.setTabText(tabs.indexOf(session),
                            (document.path.name if document.path else tr("새 문서")) + (" *" if modified else ""))

    def _saved(self, document, path, error):
        if error is None:
            session = self._sessions.get(document.id)
            if session is not None:
                session.path = str(document.path)
                tabs = self.tabs_of(session)
                if tabs is not None:
                    tabs.setTabToolTip(tabs.indexOf(session), str(document.path))
                    self._set_modified(document, False)

    def _close_document(self, document):
        session = self._sessions.pop(document.id, None)
        if session is None:
            return
        tabs = self.tabs_of(session)
        if tabs is not None:
            tabs.removeTab(tabs.indexOf(session))
            self._update_panes()
        with self._registry_lock:
            self.registry.remove(document)
        session.close()
        self._retired.append(session)
        self._cleanup_timer.start()

    def _close_session(self, session):
        tabs = self.tabs_of(session)
        return tabs is not None and self.close_tab(tabs.indexOf(session), tabs)

    def close_tab(self, index, tabs=None):
        """Close a tab by index in tabs (the primary pane by default)."""
        tabs = self.tabs if tabs is None else tabs
        session = tabs.widget(index) if index >= 0 else None
        if session is not None:
            with self._registry_lock:
                documents = list(self.registry)
            for document in documents:
                if self._sessions.get(document.id) is session:
                    if session.csv_view is not None and not session.csv_view.commit_editor():
                        QMessageBox.warning(self, tr("표 편집"), tr("셀 편집을 완료한 뒤 닫으세요."))
                        return False
                    if session.edit_pending:
                        QMessageBox.warning(self, tr("문서 닫기"), tr("진행 중인 편집 또는 저장이 끝난 뒤 다시 시도하세요."))
                        return False
                    if session.edit_dirty:
                        choice = QMessageBox.question(self, tr("문서 닫기"), tr("변경 내용을 저장하시겠습니까?"),
                            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                            QMessageBox.StandardButton.Cancel)
                        if choice == QMessageBox.StandardButton.Save:
                            self.save_current(False, session, close_after=True)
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
            for path in paths:
                self.open_file(path, tabs)
        else:
            event.ignore()

    def closeEvent(self, event):
        for tabs in (self.split_tabs, self.tabs):
            for index in range(tabs.count() - 1, -1, -1):
                if not self.close_tab(index, tabs):
                    event.ignore()
                    return
        with self.workspace.condition:
            self._closing = True
            self.workspace.condition.notify_all()
        if self._focus_connected:
            self._focus_connected = False
            QApplication.instance().focusChanged.disconnect(self._focus_changed)
        self._registration_pool.shutdown(wait=False, cancel_futures=True)
        self._cleanup_timer.start()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv)
    from .i18n import install_qt_translations, set_language

    # The language is fixed for the process: every widget is built with it.
    set_language(font_settings().language())
    install_qt_translations(app)
    window = EditorWindow()
    window.show()
    for path in sys.argv[1:]:
        window.open_file(path)
    result = app.exec()
    # Keep Qt bridges alive until already-running I/O has returned after the
    # event loop exits. Cancellation is signalled by each window's closeEvent.
    for editor in tuple(window.workspace.windows):
        editor._registration_pool.shutdown(wait=True, cancel_futures=True)
        for session in editor._retired:
            session.pool.shutdown(wait=True, cancel_futures=True)
            if session.edit_controller is not None:
                session.edit_controller.wait()
            for controller in session._retired_edit_controllers:
                controller.wait()
    return result


if __name__ == "__main__":
    sys.exit(main())
