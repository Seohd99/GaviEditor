"""Bounded, cancellable UTF-8 literal search and replacement over a document reader."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from .editing import is_boundary
from .i18n import tr

CHUNK = 256 * 1024
MAX_PATTERN = 4096


def find_utf8(reader, text, start=0, cancelled=lambda: False):
    """Return the next byte range, or None, without materializing the file."""
    needle = text.encode("utf-8", errors="strict")
    if not needle or len(needle) > MAX_PATTERN:
        raise ValueError(tr("검색어는 UTF-8 기준 1~4096바이트여야 합니다."))
    size = reader.size
    revision = getattr(reader, "revision", None)
    if not 0 <= start <= size:
        raise ValueError("invalid search offset")

    def check():
        if cancelled():
            raise InterruptedError(tr("검색이 취소되었습니다."))
        if reader.size != size or not reader.check_unchanged():
            raise OSError(tr("검색 중 문서가 변경되었습니다."))
        if revision is not None and reader.revision != revision:
            raise OSError(tr("검색 중 문서가 변경되었습니다."))

    offset = start
    tail = b""
    check()
    while offset < size:
        check()
        count = min(CHUNK, size - offset)
        block = reader.read(offset, count)
        if len(block) != count:
            raise OSError(tr("검색 중 파일 읽기가 중단되었습니다."))
        check()
        data = tail + block
        found = data.find(needle)
        while found >= 0:
            check()
            match = offset - len(tail) + found
            if is_boundary(reader, match) and is_boundary(reader, match + len(needle)):
                check()
                return match, match + len(needle)
            found = data.find(needle, found + 1)
        tail = data[-(len(needle) - 1):] if len(needle) > 1 else b""
        offset += count
    check()
    return None


def count_utf8(reader, text, start=0, cancelled=lambda: False):
    """Count non-overlapping UTF-8 matches and return (count, first_match)."""
    needle = text.encode("utf-8", errors="strict")
    if not needle or len(needle) > MAX_PATTERN:
        raise ValueError(tr("검색어는 UTF-8 기준 1~4096바이트여야 합니다."))
    size = reader.size
    revision = getattr(reader, "revision", None)
    if not 0 <= start <= size:
        raise ValueError("invalid search offset")

    def check():
        if cancelled():
            raise InterruptedError(tr("검색이 취소되었습니다."))
        if reader.size != size or not reader.check_unchanged():
            raise OSError(tr("검색 중 문서가 변경되었습니다."))
        if revision is not None and reader.revision != revision:
            raise OSError(tr("검색 중 문서가 변경되었습니다."))

    offset = start
    tail = b""
    total = 0
    first = None
    next_allowed = start
    check()
    while offset < size:
        check()
        count = min(CHUNK, size - offset)
        block = reader.read(offset, count)
        if len(block) != count:
            raise OSError(tr("검색 중 파일 읽기가 중단되었습니다."))
        check()
        base = offset - len(tail)
        data = tail + block
        found = data.find(needle, max(0, next_allowed - base))
        while found >= 0:
            check()
            match = base + found
            end = match + len(needle)
            if is_boundary(reader, match) and is_boundary(reader, end):
                check()
                total += 1
                if first is None:
                    first = (match, end)
                next_allowed = end
                found = data.find(needle, found + len(needle))
            else:
                found = data.find(needle, found + 1)
        offset += count
        if len(needle) > 1:
            unconsumed = len(data) - max(0, next_allowed - base)
            keep = min(len(needle) - 1, unconsumed)
            tail = data[len(data) - keep:] if keep > 0 else b""
        else:
            tail = b""
    check()
    return total, first


def replace_all_utf8(reader, find_text, replace_text, output, *, start=0,
                     cancelled=lambda: False, progress=lambda _done, _total: None,
                     expected_revision=None):
    """Stream reader into output replacing non-overlapping UTF-8 matches."""
    needle = find_text.encode("utf-8", errors="strict")
    if not needle or len(needle) > MAX_PATTERN:
        raise ValueError(tr("검색어는 UTF-8 기준 1~4096바이트여야 합니다."))
    replacement = replace_text.encode("utf-8", errors="strict")
    if len(replacement) > MAX_PATTERN:
        raise ValueError(tr("바꿀 텍스트는 UTF-8 기준 4096바이트 이하여야 합니다."))
    size = reader.size
    revision = expected_revision if expected_revision is not None else getattr(reader, "revision", None)
    if not 0 <= start <= size:
        raise ValueError("invalid search offset")

    def check():
        if cancelled():
            raise InterruptedError("conversion cancelled")
        if reader.size != size or not reader.check_unchanged():
            raise OSError(tr("검색 중 문서가 변경되었습니다."))
        if revision is not None and getattr(reader, "revision", None) != revision:
            raise OSError(tr("검색 중 문서가 변경되었습니다."))

    check()
    progress(0, size)
    if start:
        prefix = reader.read(0, start)
        if len(prefix) != start:
            raise OSError(tr("검색 중 파일 읽기가 중단되었습니다."))
        check()
        output.write(prefix)
    offset = start
    carry = b""
    replaced = 0
    while offset < size:
        check()
        count = min(CHUNK, size - offset)
        block = reader.read(offset, count)
        if len(block) != count:
            raise OSError(tr("검색 중 파일 읽기가 중단되었습니다."))
        check()
        base = offset - len(carry)
        data = carry + block
        offset += count
        cursor = 0
        found = data.find(needle, cursor)
        while found >= 0:
            check()
            match = base + found
            end = match + len(needle)
            if is_boundary(reader, match) and is_boundary(reader, end):
                check()
                output.write(data[cursor:found])
                output.write(replacement)
                replaced += 1
                cursor = found + len(needle)
                found = data.find(needle, cursor)
            else:
                output.write(data[cursor:found + 1])
                cursor = found + 1
                found = data.find(needle, cursor)
        if offset == size:
            if cursor < len(data):
                output.write(data[cursor:])
            carry = b""
        else:
            keep = len(needle) - 1
            safe = max(cursor, len(data) - keep) if keep > 0 else len(data)
            if safe > cursor:
                output.write(data[cursor:safe])
            carry = data[safe:]
        progress(offset, size)
    if carry:
        output.write(carry)
    output.flush()
    check()
    progress(size, size)
    return replaced


class FindReplaceDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.editor = window
        self.setWindowTitle(tr("찾기 및 바꾸기"))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.resize(480, 150)
        self.find_edit = QLineEdit(self)
        self.replace_edit = QLineEdit(self)
        self.status_label = QLabel(self)
        self.find_next_button = QPushButton(tr("다음 찾기"), self)
        self.find_next_button.setDefault(True)
        self.select_all_button = QPushButton(tr("모두 선택"), self)
        self.replace_button = QPushButton(tr("바꾸기"), self)
        self.replace_all_button = QPushButton(tr("모두 바꾸기"), self)
        self.close_button = QPushButton(tr("닫기"), self)

        form = QFormLayout()
        form.addRow(tr("찾을 텍스트 (UTF-8, 대소문자 구분)"), self.find_edit)
        form.addRow(tr("바꿀 텍스트"), self.replace_edit)

        buttons = QHBoxLayout()
        buttons.addWidget(self.find_next_button)
        buttons.addWidget(self.select_all_button)
        buttons.addWidget(self.replace_button)
        buttons.addWidget(self.replace_all_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self.status_label)
        layout.addLayout(buttons)

        self.find_next_button.clicked.connect(self.find_next)
        self.select_all_button.clicked.connect(self.select_all_matches)
        self.replace_button.clicked.connect(self.replace_one)
        self.replace_all_button.clicked.connect(self.replace_all)
        self.close_button.clicked.connect(self.close)

    def _require_find_text(self):
        text = self.find_edit.text()
        if not text:
            message = tr("검색어를 입력하세요.")
            self.status_label.setText(message)
            session = self.editor.current_session()
            if session is not None:
                session.statusBar().showMessage(message)
            self.find_edit.setFocus()
            return None
        return text

    def find_next(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.find_with_text(text)

    def select_all_matches(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.select_all_matches_current(text)

    def replace_one(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.replace_current(text, self.replace_edit.text())

    def replace_all(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.replace_all_current(text, self.replace_edit.text())

    def open_with_text(self, text="", *, focus_replace=False):
        if text:
            self.find_edit.setText(text)
        self.status_label.setText("")
        self.show()
        self.raise_()
        self.activateWindow()
        target = self.replace_edit if focus_replace else self.find_edit
        target.setFocus()
        target.selectAll()

    def set_status(self, message):
        self.status_label.setText(message or "")

