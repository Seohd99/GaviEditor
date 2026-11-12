"""Read-only, bounded pages of one logical CSV cell."""

from PySide6.QtCore import Qt, Slot
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from .i18n import tr

MAX_PAGE_HISTORY = 1024


class CsvCellDialog(QDialog):
    def __init__(self, controller, request, field, revision, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("셀 내용 보기"))
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(700, 450)
        self.controller = controller
        self.request = request
        self.field = field
        self.revision = revision
        self.positions = [None]
        self.index = 0
        self.base = 0
        self.next_cursor = None
        self.token = None
        self.label = QLabel(self)
        self.text = QPlainTextEdit(self)
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.previous = QPushButton(tr("이전"), self)
        self.next = QPushButton(tr("다음"), self)
        close = QPushButton(tr("닫기"), self)
        self.previous.clicked.connect(self._previous)
        self.next.clicked.connect(self._next)
        close.clicked.connect(self.close)
        buttons = QHBoxLayout()
        buttons.addWidget(self.previous)
        buttons.addWidget(self.next)
        buttons.addStretch()
        buttons.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.label)
        layout.addWidget(self.text)
        layout.addLayout(buttons)
        controller.csv_cell_page_ready.connect(self._received)

    def start(self):
        self._load()
        self.open()

    def _load(self):
        self.token = object()
        self.previous.setEnabled(False)
        self.next.setEnabled(False)
        self.label.setText(tr("셀 내용을 읽는 중…"))
        if not self.request(self.field.start, self.field.end, self.positions[self.index], self.revision, self.token):
            self.label.setText(tr("셀 읽기 작업을 시작할 수 없습니다."))

    @Slot(object, object, object)
    def _received(self, token, page, error):
        if token is not self.token:
            return
        self.token = None
        if error is not None:
            self.label.setText(error)
            return
        text, self.next_cursor, done = page
        self.text.setPlainText(text)
        self.label.setText(tr("{page}쪽 | 최대 64 KiB | 이전 {history}쪽 | 잘못된 UTF-8은 �로 표시", page=self.base + self.index + 1, history=MAX_PAGE_HISTORY - 1))
        self.previous.setEnabled(self.index > 0)
        self.next.setEnabled(not done)

    def _previous(self):
        if self.index:
            self.index -= 1
            self._load()

    def _next(self):
        if self.next_cursor is None:
            return
        self.index += 1
        if self.index == len(self.positions):
            self.positions.append(self.next_cursor)
        else:
            self.positions[self.index] = self.next_cursor
        if len(self.positions) > MAX_PAGE_HISTORY:
            self.positions.pop(0)
            self.index -= 1
            self.base += 1
        self._load()
