"""Virtual Qt table backed by asynchronous, bounded CSV record pages."""

from collections import OrderedDict

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QTimer, Signal
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemDelegate,
    QAbstractItemView,
    QApplication,
    QTableView,
)

from .csv_records import MAX_PAGE_ROWS, MAX_RECORD
from .font_settings import current_font, font_settings

MAX_CACHE_ROWS = 128
MAX_CACHE_BYTES = 2 * 1024 * 1024
MAX_COPY_BYTES = 1024 * 1024
MAX_COPY_CELLS = 100_000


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

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else self.known

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else self.columns

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Vertical:
            return section + 1
        return self.header[section] if section < len(self.header) else str(section + 1)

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
        return (parent is None or not parent.isValid()) and not self.complete and not self.failed and not any(t[3] for t in self.pending)

    def fetchMore(self, parent=None):
        if self.canFetchMore(parent):
            self._request(self.known, True)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return None
        record = self.cache.get(index.row())
        if record is None:
            self._request(index.row())
            return None
        self.cache.move_to_end(index.row())
        if index.column() >= len(record.fields):
            return ""
        field = record.fields[index.column()]
        return field.value + ("… [앞부분만 표시]" if field.truncated else "")

    def flags(self, index):
        flags = super().flags(index)
        record = self.cache.get(index.row()) if index.isValid() else None
        if (not self.editing and record is not None and index.column() < len(record.fields) and
                record.fields[index.column()].valid_utf8 and record.next_offset - record.start <= MAX_RECORD):
            flags |= Qt.ItemFlag.ItemIsEditable
        return flags

    def copy_value(self, index):
        """Return complete cell text, or reject lossy display previews."""
        record = self.cache.get(index.row())
        if record is None:
            self._request(index.row())
            return None
        self.cache.move_to_end(index.row())
        if index.column() >= len(record.fields):
            return ""
        field = record.fields[index.column()]
        if field.truncated:
            raise ValueError("셀의 앞부분만 표시되어 복사할 수 없습니다. 셀 상세 보기에서 내용을 확인하세요.")
        if not field.valid_utf8:
            raise ValueError("셀에 잘못된 UTF-8이 있어 내용을 정확하게 복사할 수 없습니다.")
        return field.value

    def setData(self, index, value, role=Qt.ItemDataRole.EditRole):
        if (role != Qt.ItemDataRole.EditRole or not index.isValid() or self.editing or
                self.revision is None or not (self.flags(index) & Qt.ItemFlag.ItemIsEditable)):
            return False
        self.editing = True
        self.request_edit.emit(index.row(), index.column(), str(value), self.revision)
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
        self.header = page.header
        columns = max([len(page.header), *(len(row.fields) for row in page.rows)], default=0)
        if columns > self.columns:
            self.beginInsertColumns(QModelIndex(), self.columns, columns - 1)
            self.columns = columns
            self.endInsertColumns()
        if self.columns:
            self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, self.columns - 1)
        for row in page.rows:
            number = row.number - 1
            previous = self.cache.pop(number, None)
            if previous is not None:
                self.cache_bytes -= _record_weight(previous)
            self.cache[number] = row
            self.cache_bytes += _record_weight(row)
            # A single preview can exceed the byte budget after replacement
            # decoding; keeping it avoids an endless request/eviction cycle.
            while len(self.cache) > 1 and (len(self.cache) > MAX_CACHE_ROWS or self.cache_bytes > MAX_CACHE_BYTES):
                _, old = self.cache.popitem(last=False)
                self.cache_bytes -= _record_weight(old)
        if token[3] and page.start == self.known:
            if page.rows:
                self.beginInsertRows(QModelIndex(), self.known, self.known + len(page.rows) - 1)
                self.known += len(page.rows)
                self.endInsertRows()
            self.complete = page.complete
        if self.known and self.columns:
            first = min(page.start, self.known - 1)
            last = min(self.known - 1, page.start + MAX_PAGE_ROWS - 1)
            if first <= last:
                self.dataChanged.emit(self.index(first, 0), self.index(last, self.columns - 1))
        self.page_settled.emit()

    def receive_error(self, token, message):
        self.pending.discard(token)
        if token[:2] == (self.generation, self.epoch):
            self.failed = True
            self.error.emit(message)
        self.page_settled.emit()

    def edit_failed(self, message):
        self.editing = False
        self.error.emit(message)

    def reset_revision(self, revision):
        if revision == self.revision:
            return
        self.beginResetModel()
        self.epoch += 1
        self.revision = revision
        self.header = ()
        self.columns = self.known = 0
        self.complete = self.failed = self.editing = False
        self.cache.clear()
        self.cache_bytes = 0
        self.pending.clear()
        self.endResetModel()
        self.fetchMore()


class CsvTableView(QTableView):
    copy_error = Signal(str)
    painted = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerItem)
        self.pending_lines = 0
        self._wheel_remainder = 0.0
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

    def keyPressEvent(self, event):
        if event.matches(QKeySequence.StandardKey.Copy):
            ranges = self.selectionModel().selection()
            cells = sum(item.width() * item.height() for item in ranges)
            if cells > MAX_COPY_CELLS:
                self.copy_error.emit("복사할 셀이 너무 많습니다.")
                return
            selected = self.selectionModel().selectedIndexes()
            if not selected:
                return
            top = min(index.row() for index in selected)
            bottom = max(index.row() for index in selected)
            left = min(index.column() for index in selected)
            right = max(index.column() for index in selected)
            if (bottom - top + 1) * (right - left + 1) > MAX_COPY_CELLS:
                self.copy_error.emit("복사할 범위가 너무 큽니다.")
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
                        self.copy_error.emit(str(exc))
                        return
                    if value is None:
                        self.copy_error.emit("셀을 불러온 후 다시 복사하세요.")
                        return
                    if len(selected) > 1 and any(character in value for character in ('\t', '\r', '\n', '"')):
                        value = '"' + value.replace('"', '""') + '"'
                    length += len(value.encode("utf-8")) + 1
                    if length > MAX_COPY_BYTES:
                        self.copy_error.emit("복사할 내용이 너무 큽니다.")
                        return
                    values.append(value)
                lines.append("\t".join(values))
            QApplication.clipboard().setText("\n".join(lines))
            event.accept()
            return
        super().keyPressEvent(event)

