"""Virtual Qt table backed by asynchronous, bounded CSV record pages."""

from collections import OrderedDict

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemDelegate,
    QAbstractItemView,
    QApplication,
    QFrame,
    QTableView,
)

from .csv_records import MAX_PAGE_ROWS, MAX_RECORD, Field, Record
from .font_settings import current_font, font_settings
from .i18n import error_text, tr
from .wheel import HorizontalWheel

MAX_CACHE_ROWS = 128
MAX_CACHE_BYTES = 2 * 1024 * 1024
MAX_COPY_BYTES = 1024 * 1024
MAX_COPY_CELLS = 100_000
FILTER_PAGE_ROWS = 4096


def _record_weight(record):
    return sum(len(field.value.encode("utf-8")) for field in record.fields)


class CsvTableModel(QAbstractTableModel):
    request_page = Signal(int, object)
    request_edit = Signal(int, int, str, int)
    error = Signal(str)
    page_settled = Signal()

    def __init__(self, generation, parent=None):
        super().__init__(parent)
        self.generation = generation
        self.epoch = 0
        self.revision = None
        self.header = ()
        self.columns = 0
        self.known = 0
        self.complete = False
        self.failed = False
        self.editing = False
        self.cache = OrderedDict()
        self.cache_bytes = 0
        self.pending = set()
        self.stale = set()
        self._edit_backup = None
        self.filter_query = None
        self.sort_query = None
        self.filter_task = None
        self.filter_progress = None
        self.filter_start = 0

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else self.known

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else self.columns

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Vertical:
            return self.filter_start + section + 1
        return self.header[section] if section < len(self.header) else str(section + 1)

    @property
    def indexed(self):
        return self.filter_query is not None or self.sort_query is not None

    def _request(self, start, grow=False):
        if self.failed:
            return
        if grow and any(token[3] for token in self.pending):
            return
        if not grow and any(token[2] <= start < token[2] + MAX_PAGE_ROWS for token in self.pending):
            return
        token = (self.generation, self.epoch, start, grow)
        self.pending.add(token)
        self.request_page.emit(start, token)

    def canFetchMore(self, parent=None):
        return (not self.indexed and (parent is None or not parent.isValid()) and
                not self.complete and not self.failed and not any(t[3] for t in self.pending))

    def fetchMore(self, parent=None):
        if self.canFetchMore(parent):
            self._request(self.known, True)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return None
        row = index.row()
        record = self.cache.get(row)
        if record is None:
            self._request(row)
            return None
        if row in self.stale:
            self._request(row)
        self.cache.move_to_end(row)
        if index.column() >= len(record.fields):
            return ""
        field = record.fields[index.column()]
        return field.value + (tr("… [앞부분만 표시]") if field.truncated else "")

    def flags(self, index):
        flags = super().flags(index)
        row = index.row() if index.isValid() else -1
        record = self.cache.get(row) if row >= 0 and row not in self.stale else None
        if (not self.editing and record is not None and index.column() < len(record.fields) and
                record.fields[index.column()].valid_utf8 and record.next_offset - record.start <= MAX_RECORD):
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def copy_value(self, index):
        """Return complete cell text, or reject lossy display previews."""
        row = index.row()
        record = self.cache.get(row)
        if record is None or row in self.stale:
            # A stale row may hold pre-edit values or a shifted record.
            self._request(row)
            return None
        self.cache.move_to_end(row)
        if index.column() >= len(record.fields):
            return ""
        field = record.fields[index.column()]
        if field.truncated:
            raise ValueError(tr("셀의 앞부분만 표시되어 복사할 수 없습니다. 셀 상세 보기에서 내용을 확인하세요."))
        if not field.valid_utf8:
            raise ValueError(tr("셀에 잘못된 UTF-8이 있어 내용을 정확하게 복사할 수 없습니다."))
        return field.value

    def paste_value(self, index, text):
        """Replace one loaded cell like an in-place edit; return an error or None."""
        row, column = index.row(), index.column()
        record = self.cache.get(row)
        if record is None or row in self.stale:
            self._request(row)
            return tr("셀을 불러온 후 다시 붙여넣으세요.")
        if self.editing:
            return tr("이전 셀 수정을 적용하는 중입니다. 잠시 후 다시 붙여넣으세요.")
        if column < len(record.fields) and not record.fields[column].valid_utf8:
            return tr("셀에 잘못된 UTF-8이 있어 붙여넣을 수 없습니다.")
        if not self.flags(index) & Qt.ItemFlag.ItemIsEditable:
            return tr("이 셀에는 붙여넣을 수 없습니다.")
        self.setData(index, text)  # an unchanged value is a no-op
        return None

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if (role != Qt.ItemDataRole.EditRole or not index.isValid() or self.editing or
                self.revision is None or not (self.flags(index) & Qt.ItemFlag.ItemIsEditable)):
            return False
        row, column = index.row(), index.column()
        record = self.cache.get(row)
        text = str(value)
        if record is None or column >= len(record.fields) or record.fields[column].value == text:
            return False
        field = record.fields[column]
        fields = list(record.fields)
        fields[column] = Field(text, field.start, field.end, True, False)
        updated = Record(record.number, record.start, record.next_offset, tuple(fields))
        self._edit_backup = (row, record)
        self.cache_bytes += _record_weight(updated) - _record_weight(record)
        self.cache[row] = updated
        self.editing = True
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole])
        self.request_edit.emit(row, column, text, self.revision)
        return True

    def receive_page(self, token, page):
        self.pending.discard(token)
        if token[:2] != (self.generation, self.epoch):
            self.page_settled.emit()
            return
        if self.revision is not None and page.revision != self.revision:
            self.reset_revision(page.revision)
            self.page_settled.emit()
            return
        self.revision = page.revision
        old_header = self.header
        self.header = page.header
        columns = max([len(page.header), *(len(row.fields) for row in page.rows)], default=0)
        if columns > self.columns:
            self.beginInsertColumns(QModelIndex(), self.columns, columns - 1)
            self.columns = columns
            self.endInsertColumns()
        elif not self.indexed and page.start == 0 and page.complete and columns < self.columns:
            self.beginRemoveColumns(QModelIndex(), columns, self.columns - 1)
            self.columns = columns
            self.endRemoveColumns()
        if self.columns and self.header != old_header:
            self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, self.columns - 1)
        for row in page.rows:
            number = row.number - 1 - self.filter_start
            self.stale.discard(number)
            previous = self.cache.pop(number, None)
            if previous is not None:
                self.cache_bytes -= _record_weight(previous)
            self.cache[number] = row
            self.cache_bytes += _record_weight(row)
            # A single preview can exceed the byte budget after replacement
            # decoding; keeping it avoids an endless request/eviction cycle.
            while len(self.cache) > 1 and (len(self.cache) > MAX_CACHE_ROWS or self.cache_bytes > MAX_CACHE_BYTES):
                old_key, old = self.cache.popitem(last=False)
                self.stale.discard(old_key)
                self.cache_bytes -= _record_weight(old)
        page_start = page.start - self.filter_start
        end_row = page_start + len(page.rows)
        if not self.indexed:
            if end_row > self.known and ((token[3] and page.start == self.known) or
                                         (page.complete and page.start <= self.known)):
                self._insert_rows(end_row)
            elif page.complete and end_row < self.known:
                self.beginRemoveRows(QModelIndex(), end_row, self.known - 1)
                self.known = end_row
                self.endRemoveRows()
                for key in [row for row in self.cache if row >= end_row]:
                    self.stale.discard(key)
                    self.cache_bytes -= _record_weight(self.cache.pop(key))
            if page.complete and end_row >= self.known:
                self.complete = True
        if self.known and self.columns:
            first = min(page_start, self.known - 1)
            last = min(self.known - 1, page_start + MAX_PAGE_ROWS - 1)
            if first <= last:
                self.dataChanged.emit(self.index(first, 0), self.index(last, self.columns - 1))
        self.page_settled.emit()

    def _insert_rows(self, count):
        self.beginInsertRows(QModelIndex(), self.known, count - 1)
        self.known = count
        self.endInsertRows()

    def set_row_order(self, generation, query, sort):
        self.generation = generation
        self.filter_query = query
        self.sort_query = sort
        self.revision = None
        self.filter_progress = None
        self.filter_start = 0
        self.complete = True  # Wait for the new worker configuration before fetching.
        self.failed = self.editing = False
        self._edit_backup = None
        self._clear_rows()

    def _clear_rows(self):
        previous_count = self.known
        if previous_count:
            self.beginRemoveRows(QModelIndex(), 0, previous_count - 1)
        self.known = 0
        self.filter_task = None
        self.pending.clear()
        self.cache.clear()
        self.stale.clear()
        self.cache_bytes = 0
        if previous_count:
            self.endRemoveRows()

    def receive_filter_progress(self, progress):
        self.reset_revision(progress.revision)
        self.filter_progress = progress
        if progress.header != self.header:
            self.header = progress.header
            if len(self.header) > self.columns:
                self.beginInsertColumns(QModelIndex(), self.columns, len(self.header) - 1)
                self.columns = len(self.header)
                self.endInsertColumns()
            if self.columns:
                self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, self.columns - 1)
        self._reveal_filter_page()
        self.complete = progress.complete
        self.page_settled.emit()

    def _reveal_filter_page(self):
        count = min(FILTER_PAGE_ROWS, self.filter_progress.count - self.filter_start)
        if count > self.known:
            self._insert_rows(count)

    def can_move_filter_page(self, direction):
        start = self.filter_start + direction * FILTER_PAGE_ROWS
        return self.filter_progress is not None and 0 <= start < self.filter_progress.count

    def move_filter_page(self, direction):
        if not self.can_move_filter_page(direction):
            return False
        self.epoch += 1
        self._clear_rows()
        self.filter_start += direction * FILTER_PAGE_ROWS
        self._reveal_filter_page()
        return True

    def receive_error(self, token, message):
        self.pending.discard(token)
        if token[:2] == (self.generation, self.epoch):
            self.failed = True
            self.error.emit(message)
        self.page_settled.emit()

    def edit_failed(self, message):
        self.editing = False
        if self._edit_backup is not None:
            row, record = self._edit_backup
            self._edit_backup = None
            previous = self.cache.get(row)
            if previous is not None:
                self.cache_bytes += _record_weight(record) - _record_weight(previous)
                self.cache[row] = record
                if row < self.known and self.columns:
                    self.dataChanged.emit(self.index(row, 0), self.index(row, self.columns - 1))
        self.error.emit(message)

    def reset_revision(self, revision):
        if revision == self.revision:
            return
        self.epoch += 1
        self.revision = revision
        self.complete = self.failed = self.editing = False
        self._edit_backup = None
        if self.indexed:
            self.filter_progress = None
            self.filter_start = 0
            self._clear_rows()
            return
        self.pending.clear()
        self.stale = set(self.cache)
        if not self.known:
            self.fetchMore()
            return
        starts = []
        for row in reversed(self.cache):
            start = (row // MAX_PAGE_ROWS) * MAX_PAGE_ROWS
            if start not in starts:
                starts.append(start)
                if len(starts) == 2:
                    break
        for start in starts or [0]:
            self._request(start)


class CsvTableView(QTableView):
    copy_error = Signal(str)
    paste_error = Signal(str)
    painted = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("csvTable")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
        self.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.verticalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.pending_lines = 0
        self._wheel_remainder = 0.0
        self._horizontal_wheel = HorizontalWheel()
        self._style_row_height = self.verticalHeader().defaultSectionSize()
        self.apply_font(current_font())

    def apply_font(self, font):
        """Use the editor font for cells and fit the row height to it."""
        self.setFont(font)
        header = self.verticalHeader()
        # Keep the style's row height unless the font needs more room.
        height = max(self._style_row_height, self.fontMetrics().height() + 8)
        header.setMinimumSectionSize(min(header.minimumSectionSize(), height))
        header.setDefaultSectionSize(height)
        self._wheel_remainder = 0.0

    def setModel(self, model):
        super().setModel(model)
        model.rowsInserted.connect(lambda *_: QTimer.singleShot(0, self._drain_wheel))
        model.page_settled.connect(lambda: QTimer.singleShot(0, self._drain_wheel))
        model.modelReset.connect(self._reset_wheel)

    def _reset_wheel(self):
        self.pending_lines = 0

    def paintEvent(self, event):
        super().paintEvent(event)
        self.painted.emit()

    def wheelEvent(self, event):
        if font_settings().handle_wheel(event):
            return
        # Per-item mode moves whole columns, like Qt's own horizontal wheel.
        bar = self.horizontalScrollBar()
        per_item = self.horizontalScrollMode() == QAbstractItemView.ScrollMode.ScrollPerItem
        pixel_unit = self.horizontalHeader().defaultSectionSize() if per_item else 1
        if self._horizontal_wheel.handle(event, bar, bar.singleStep(), pixel_unit):
            return
        pixels = event.pixelDelta().y()
        angle = event.angleDelta().y()
        if pixels:
            self._wheel_remainder -= pixels / max(1, self.verticalHeader().defaultSectionSize())
        elif angle:
            self._wheel_remainder -= angle * max(1, QApplication.wheelScrollLines()) / 120
        else:
            event.ignore()
            return
        lines = int(self._wheel_remainder)
        self._wheel_remainder -= lines
        self.pending_lines = max(-10000, min(10000, self.pending_lines + lines))
        self._drain_wheel()
        event.accept()

    def _drain_wheel(self):
        if not self.pending_lines or self.model() is None:
            return
        bar = self.verticalScrollBar()
        old = bar.value()
        bar.setValue(max(bar.minimum(), min(bar.maximum(), old + self.pending_lines)))
        self.pending_lines -= bar.value() - old
        if self.pending_lines > 0:
            if self.model().canFetchMore():
                self.model().fetchMore()
            elif self.model().complete or self.model().failed:
                self.pending_lines = 0
        elif self.pending_lines < 0 and bar.value() == bar.minimum():
            self.pending_lines = 0

    def commit_editor(self):
        """Commit an active delegate before a mode switch or save."""
        if self.state() != QAbstractItemView.State.EditingState:
            return True
        if self.model().editing:
            return False
        editor = QApplication.focusWidget()
        while editor is not None and editor.parentWidget() is not self.viewport():
            editor = editor.parentWidget()
        if editor is None or not self.currentIndex().isValid():
            return False
        delegate = self.itemDelegateForIndex(self.currentIndex())
        delegate.commitData.emit(editor)
        delegate.closeEditor.emit(editor, QAbstractItemDelegate.EndEditHint.NoHint)
        return True

    def paste(self):
        """Paste clipboard text into one cell; ranges and blocks are rejected."""
        model = self.model()
        if model is None:
            return
        selected = self.selectionModel().selectedIndexes()
        if len(selected) > 1:
            self.paste_error.emit(tr("여러 셀을 선택한 상태에서는 붙여넣을 수 없습니다. 셀 하나를 선택하세요."))
            return
        index = selected[0] if selected else self.currentIndex()
        text = QApplication.clipboard().text()
        if not index.isValid() or not text:
            return
        # Spreadsheets end a copied cell with one line break.
        text = text.removesuffix("\n").removesuffix("\r")
        # A remaining tab or line break may be a cell block; refuse to guess.
        if any(character in text for character in "\t\r\n"):
            self.paste_error.emit(tr("여러 셀이나 여러 줄은 붙여넣을 수 없습니다."))
            return
        if len(text) > MAX_RECORD:
            self.paste_error.emit(tr("붙여넣을 내용이 너무 큽니다."))
            return
        message = model.paste_value(index, text)
        if message:
            self.paste_error.emit(message)

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Paste):
            self.paste()
            event.accept()
            return
        if event.matches(QKeySequence.StandardKey.Copy):
            ranges = self.selectionModel().selection()
            cells = sum(item.width() * item.height() for item in ranges)
            if cells > MAX_COPY_CELLS:
                self.copy_error.emit(tr("복사할 셀이 너무 많습니다."))
                return
            selected = self.selectionModel().selectedIndexes()
            if not selected:
                return
            top = min(index.row() for index in selected)
            bottom = max(index.row() for index in selected)
            left = min(index.column() for index in selected)
            right = max(index.column() for index in selected)
            if (bottom - top + 1) * (right - left + 1) > MAX_COPY_CELLS:
                self.copy_error.emit(tr("복사할 범위가 너무 큽니다."))
                return
            selected_keys = {(index.row(), index.column()) for index in selected}
            lines = []
            length = 0
            for row in range(top, bottom + 1):
                values = []
                for column in range(left, right + 1):
                    try:
                        value = self.model().copy_value(self.model().index(row, column)) if (row, column) in selected_keys else ""
                    except ValueError as exc:
                        self.copy_error.emit(error_text(exc))
                        return
                    if value is None:
                        self.copy_error.emit(tr("셀을 불러온 후 다시 복사하세요."))
                        return
                    if len(selected) > 1 and any(character in value for character in ('\t', '\r', '\n', '"')):
                        value = '"' + value.replace('"', '""') + '"'
                    length += len(value.encode("utf-8")) + 1
                    if length > MAX_COPY_BYTES:
                        self.copy_error.emit(tr("복사할 내용이 너무 큽니다."))
                        return
                    values.append(value)
                lines.append("\t".join(values))
            QApplication.clipboard().setText("\n".join(lines))
            event.accept()
            return
        super().keyPressEvent(event)

