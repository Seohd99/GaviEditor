"""Bounded, cancellable UTF-8 literal search and replacement over a document reader.

Find, count and replace share one forward pass of sequential reads of at most
``CHUNK`` bytes. Unit boundaries (UTF-8 characters, single malformed bytes and
CRLF) are decided from bytes already in that pass, so dense matches cost no
extra reads.
"""

import codecs
import re

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTabBar,
    QVBoxLayout,
)

from .editing import _unit_length
from .i18n import tr

CHUNK = 256 * 1024
MAX_PATTERN = 4096
# is_boundary() at an offset depends on at most this many bytes on each side.
_CONTEXT = 3


def insensitive_pattern(text):
    return re.compile(re.escape(text), re.IGNORECASE)


def _boundary_in(data, index):
    """Return editing.is_boundary() for ``data[index]`` without reading again.

    ``data`` must hold the document bytes from ``index - 3`` to ``index + 3``,
    cut short only where the document itself starts or ends.
    """
    if index <= 0 or index >= len(data):
        return True
    after = data[index]
    if not 0x80 <= after <= 0xBF:
        # Only CRLF can span a byte that is not a UTF-8 continuation byte.
        return not (after == 10 and data[index - 1] == 13)
    return not any(i < index < i + _unit_length(data, i) for i in range(max(0, index - _CONTEXT), index))


def _encode_pattern(text):
    needle = text.encode("utf-8", errors="strict")
    if not needle or len(needle) > MAX_PATTERN:
        raise ValueError(tr("검색어는 UTF-8 기준 1~4096바이트여야 합니다."))
    return needle


def _byte_length(text):
    """UTF-8 length of decoded text; each surrogateescape character is one byte."""
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogateescape"))


class _BytesMatcher:
    """Case-sensitive candidates: exact needle bytes at or after ``cursor``."""

    def __init__(self, needle, start):
        self.needle = needle
        self.cursor = start
        self._end = start

    def feed(self, block, block_offset, final):
        pass

    def find(self, buf, base):
        """Move to the leftmost candidate in ``buf``; else past every impossible start."""
        found = buf.find(self.needle, self.cursor - base)
        if found < 0:
            self.cursor = max(self.cursor, base + len(buf) - len(self.needle) + 1)
            return None
        self.cursor = base + found
        self._end = self.cursor + len(self.needle)
        return self.cursor, self._end

    def advance(self, accepted):
        self.cursor = self._end if accepted else self.cursor + 1


class _TextMatcher:
    """Case-insensitive candidates on an incrementally decoded stream.

    Malformed bytes decode to one surrogate each, so every character maps back
    to its original bytes and spans stay exact even when a match differs in
    UTF-8 length from the pattern (for example KELVIN SIGN for ``k``).
    Python's ``re.IGNORECASE`` folds one character to one character, so every
    match has exactly ``len(text)`` characters.
    """

    def __init__(self, text, start):
        self.pattern = insensitive_pattern(text)
        self.keep = len(text) - 1
        self.start = start
        self.cursor = start  # Byte offset of self.text[self.index].
        self.text = ""
        self.index = 0
        self._ascii = True
        self._match = (0, 0)
        self._decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")

    def feed(self, block, block_offset, final):
        if block_offset < self.start:
            block = block[self.start - block_offset:]
        self.text = self.text[self.index:] + self._decoder.decode(block, final)
        self.index = 0
        self._ascii = self.text.isascii()

    def _skip(self, stop):
        part = stop - self.index
        self.cursor += part if self._ascii else _byte_length(self.text[self.index:stop])
        self.index = stop

    def find(self, _buf, _base):
        match = self.pattern.search(self.text, self.index)
        if match is None:
            self._skip(max(self.index, len(self.text) - self.keep))
            return None
        left, right = match.span()
        self._skip(left)
        length = right - left if self._ascii else _byte_length(match.group())
        self._match = (right, length)
        return self.cursor, self.cursor + length

    def advance(self, accepted):
        if accepted:
            self.index, length = self._match
            self.cursor += length
        else:
            self._skip(self.index + 1)


class _Scan:
    """One cancellable forward pass shared by find, count and replace."""

    def __init__(self, reader, text, needle, start, cancelled, *, revision, case_sensitive, cancel_message):
        self.reader = reader
        self.size = reader.size
        if not 0 <= start <= self.size:
            raise ValueError("invalid search offset")
        self.start = start
        self.cancelled = cancelled
        self.revision = revision
        self.cancel_message = cancel_message
        self.matcher = _BytesMatcher(needle, start) if case_sensitive else _TextMatcher(text, start)

    def poll(self):
        if self.cancelled():
            raise InterruptedError(self.cancel_message)

    def check(self):
        """Cancellation plus size, file and revision change detection."""
        self.poll()
        reader = self.reader
        if reader.size != self.size or not reader.check_unchanged():
            raise OSError(tr("검색 중 문서가 변경되었습니다."))
        if self.revision is not None and getattr(reader, "revision", None) != self.revision:
            raise OSError(tr("검색 중 문서가 변경되었습니다."))

    def spans(self, emit=None, progress=None):
        """Yield accepted non-overlapping ``(begin, end)`` byte spans in file order.

        Reads move strictly forward and the buffer keeps only an unfinished tail
        of a few KiB. Every read is followed by ``check()``; cancellation is
        polled per candidate; callers check once more before using the result.
        With ``emit``, every byte outside the yielded spans (bytes before
        ``start`` included) is passed to it in order, and the bytes before a
        span are emitted before the span is yielded.
        """
        reader, size, matcher = self.reader, self.size, self.matcher
        origin = 0 if emit is not None else max(0, self.start - _CONTEXT)
        base = read_end = emitted = origin
        buf = b""
        while True:
            final = read_end == size
            span = matcher.find(buf, base)
            if span is not None and (final or span[1] + _CONTEXT <= read_end):
                self.poll()
                begin, end = span
                accepted = _boundary_in(buf, begin - base) and _boundary_in(buf, end - base)
                matcher.advance(accepted)
                if accepted:
                    if emit is not None:
                        if begin > emitted:
                            emit(buf[emitted - base:begin - base])
                        emitted = end
                    yield span
                continue
            if final:
                break
            # Nothing before the cursor can start a match: release it, keeping
            # the bytes that decide the boundary at the cursor.
            hold = min(matcher.cursor, read_end)
            if emit is not None and hold > emitted:
                emit(buf[emitted - base:hold - base])
                emitted = hold
            keep = max(base, min(matcher.cursor - _CONTEXT, read_end))
            if progress is not None and read_end > origin:
                progress(read_end, size)
            count = min(CHUNK, size - read_end)
            self.check()
            block = reader.read(read_end, count)
            if len(block) != count:
                raise OSError(tr("검색 중 파일 읽기가 중단되었습니다."))
            self.check()
            matcher.feed(block, read_end, read_end + count == size)
            buf = buf[keep - base:] + block
            base = keep
            read_end += count
        if emit is not None and emitted < read_end:
            emit(buf[emitted - base:])


def _revision(reader, expected_revision):
    return expected_revision if expected_revision is not None else getattr(reader, "revision", None)


def iter_insensitive_matches(reader, text, start, cancelled, *, expected_revision=None):
    """Yield case-insensitive matches as original UTF-8 byte spans.

    The caller runs between spans and may change the document, so unlike the
    internal per-chunk checks every span is re-validated (cancellation, size,
    revision and external change) right before it is handed out.
    """
    scan = _Scan(reader, text, _encode_pattern(text), start, cancelled,
                 revision=_revision(reader, expected_revision), case_sensitive=False,
                 cancel_message=tr("검색이 취소되었습니다."))
    scan.check()
    for span in scan.spans():
        scan.check()
        yield span
    scan.check()


def _search_scan(reader, text, start, cancelled, case_sensitive):
    return _Scan(reader, text, _encode_pattern(text), start, cancelled,
                 revision=_revision(reader, None), case_sensitive=case_sensitive,
                 cancel_message=tr("검색이 취소되었습니다."))


def find_utf8(reader, text, start=0, cancelled=lambda: False, *, case_sensitive=True):
    """Return the next byte range, or None, without materializing the file."""
    scan = _search_scan(reader, text, start, cancelled, case_sensitive)
    scan.check()
    found = next(scan.spans(), None)
    scan.check()
    return found


def find_previous_utf8(reader, text, end=None, cancelled=lambda: False, *, start=0, case_sensitive=True):
    """Return the rightmost valid byte range in ``[start, end)``, or None.

    Reads backwards in bounded ``CHUNK`` blocks, checking cancellation, size,
    external changes and revision around every read.
    """
    needle = _encode_pattern(text)
    size = reader.size
    if end is None:
        end = size
    if not 0 <= start <= end <= size:
        raise ValueError("invalid search offset")
    revision = _revision(reader, None)

    def poll():
        if cancelled():
            raise InterruptedError(tr("검색이 취소되었습니다."))

    def check():
        poll()
        if reader.size != size or not reader.check_unchanged():
            raise OSError(tr("검색 중 문서가 변경되었습니다."))
        if revision is not None and getattr(reader, "revision", None) != revision:
            raise OSError(tr("검색 중 문서가 변경되었습니다."))

    check()
    if start == end:
        return None
    rev_pattern = None if case_sensitive else re.compile(re.escape(text[::-1]), re.IGNORECASE)
    # Python's re.IGNORECASE folds one code point to one code point (at most 4 UTF-8 bytes).
    max_match_bytes = len(needle) if case_sensitive else len(text) * 4
    origin = max(0, start - _CONTEXT)
    read_start = min(size, end + _CONTEXT)
    search_end = end
    buf = b""
    base = read_start
    while True:
        block_start = max(origin, read_start - CHUNK)
        count = read_start - block_start
        check()
        block = reader.read(block_start, count)
        if len(block) != count:
            raise OSError(tr("검색 중 파일 읽기가 중단되었습니다."))
        check()
        buf = block + buf
        base = block_start
        read_start = block_start
        final = read_start == origin
        safe_begin = start if final else max(start, base + _CONTEXT)
        lo = max(0, safe_begin - base)
        hi = min(len(buf), search_end - base)
        if lo < hi:
            if case_sensitive:
                pos = buf.rfind(needle, lo, hi)
                while pos >= 0:
                    poll()
                    if _boundary_in(buf, pos) and _boundary_in(buf, pos + len(needle)):
                        check()
                        return base + pos, base + pos + len(needle)
                    pos = buf.rfind(needle, lo, pos + len(needle) - 1)
            else:
                decoded = buf[lo:hi].decode("utf-8", "surrogateescape")
                rev_decoded = decoded[::-1]
                pos = cursor_rev = tail_bytes = 0
                while (match := rev_pattern.search(rev_decoded, pos)) is not None:
                    poll()
                    r_start, r_end = match.span()
                    tail_bytes += _byte_length(rev_decoded[cursor_rev:r_start])
                    cursor_rev = r_start
                    match_bytes = _byte_length(rev_decoded[r_start:r_end])
                    finish = base + hi - tail_bytes
                    begin = finish - match_bytes
                    if _boundary_in(buf, begin - base) and _boundary_in(buf, finish - base):
                        check()
                        return begin, finish
                    pos = r_start + 1
        if final:
            check()
            return None
        search_end = min(search_end, safe_begin - 1 + max_match_bytes)
        keep_end = min(base + len(buf), search_end + _CONTEXT)
        if keep_end < base + len(buf):
            buf = buf[:keep_end - base]


def count_utf8(reader, text, start=0, cancelled=lambda: False, *, case_sensitive=True):
    """Count non-overlapping UTF-8 matches and return (count, first_match)."""
    scan = _search_scan(reader, text, start, cancelled, case_sensitive)
    scan.check()
    total = 0
    first = None
    for span in scan.spans():
        if first is None:
            first = span
        total += 1
    scan.check()
    return total, first


def replace_all_utf8(reader, find_text, replace_text, output, *, start=0,
                     cancelled=lambda: False, progress=lambda _done, _total: None,
                     expected_revision=None, case_sensitive=True):
    """Stream reader into output replacing non-overlapping UTF-8 matches."""
    needle = _encode_pattern(find_text)
    replacement = replace_text.encode("utf-8", errors="strict")
    if len(replacement) > MAX_PATTERN:
        raise ValueError(tr("바꿀 텍스트는 UTF-8 기준 4096바이트 이하여야 합니다."))
    scan = _Scan(reader, find_text, needle, start, cancelled,
                 revision=_revision(reader, expected_revision), case_sensitive=case_sensitive,
                 cancel_message="conversion cancelled")
    size = scan.size
    write = output.write
    scan.check()
    progress(0, size)
    replaced = 0
    for _span in scan.spans(emit=write, progress=progress):
        write(replacement)
        replaced += 1
    output.flush()
    scan.check()
    progress(size, size)
    return replaced


FIND_SHORTCUT = "Ctrl+F"
REPLACE_SHORTCUT = "Ctrl+H"
# Keys that answer a prompt.
_ANSWER_KEYS = frozenset((Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape))


class _HeldAnswerKeys(QObject):
    """Ignore auto-repeat of Enter and Escape around a modal prompt.

    A key held since before the prompt appeared (for example Enter held to
    repeat "find next") must not answer it unseen, and the key that answered
    it must not repeat into the window that regains focus, where an editor
    would replace its selection with new lines. Repeats are swallowed until,
    after the prompt has closed, a key is freshly pressed or released or a
    mouse button is pressed.
    """

    def __init__(self, parent):
        super().__init__(parent)
        self._prompt_open = True
        self._active = True
        QApplication.instance().installEventFilter(self)

    def prompt_closed(self):
        self._prompt_open = False

    def eventFilter(self, _watched, event):
        kind = event.type()
        if kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            if event.isAutoRepeat():
                return event.key() in _ANSWER_KEYS
            if not self._prompt_open:
                self._finish()
        elif kind == QEvent.Type.MouseButtonPress and not self._prompt_open:
            self._finish()
        return False

    def _finish(self):
        if self._active:
            self._active = False
            QApplication.instance().removeEventFilter(self)
            self.deleteLater()


def ask_search_from_start(owner, *, backward=False):
    """Ask, owned by ``owner``, whether to wrap around at the document boundary.

    OK is the default button and has keyboard focus; Escape and Cancel close
    the prompt only when chosen. Returns True for OK.
    """
    prompt = (tr("문서 처음에 도달했습니다. 끝에서부터 다시 찾으시겠습니까?")
              if backward else tr("문서 끝에 도달했습니다. 처음부터 다시 찾으시겠습니까?"))
    held = _HeldAnswerKeys(owner)
    try:
        choice = QMessageBox.question(
            owner, tr("찾기"), prompt,
            QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Ok,
        )
    finally:
        held.prompt_closed()
    return choice == QMessageBox.StandardButton.Ok


class FindReplaceDialog(QDialog):
    """Non-modal find and replace window with a "Find" and a "Replace" tab.

    Both tabs share one set of inputs, so switching never clears the search
    text, the case option or the replacement; each tab only shows its own
    inputs and actions. Enter, also when held down, always runs the default
    "find next": the other actions are never auto-default, so replacing
    happens only when a replace button is chosen explicitly.
    """

    FIND_TAB = 0
    REPLACE_TAB = 1

    def __init__(self, window):
        super().__init__(window)
        self.editor = window
        self.setWindowTitle(tr("찾기 및 바꾸기"))
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.mode_tabs = QTabBar(self)
        self.mode_tabs.setExpanding(False)
        for label, keys in ((tr("찾기"), FIND_SHORTCUT), (tr("바꾸기"), REPLACE_SHORTCUT)):
            index = self.mode_tabs.addTab(label)
            shortcut = QKeySequence(keys).toString(QKeySequence.SequenceFormat.NativeText)
            self.mode_tabs.setTabToolTip(index, tr("{label} ({shortcut})", label=label, shortcut=shortcut))
        self.find_edit = QLineEdit(self)
        self.replace_edit = QLineEdit(self)
        self.match_case = QCheckBox(tr("대소문자 일치(&C)"), self)
        self.match_case.setChecked(True)
        self.status_label = QLabel(self)
        self.find_prev_button = QPushButton(tr("이전 찾기(&P)"), self)
        self.find_next_button = QPushButton(tr("다음 찾기(&F)"), self)
        self.find_next_button.setDefault(True)
        self.select_all_button = QPushButton(tr("모두 선택(&A)"), self)
        self.replace_button = QPushButton(tr("바꾸기(&R)"), self)
        self.replace_all_button = QPushButton(tr("모두 바꾸기(&A)"), self)
        self.close_button = QPushButton(tr("닫기"), self)
        # A clicked button keeps focus; Enter must still mean "find next".
        for button in (self.find_prev_button, self.select_all_button, self.replace_button, self.replace_all_button, self.close_button):
            button.setAutoDefault(False)

        self._form = QFormLayout()
        self._form.addRow(tr("찾을 텍스트"), self.find_edit)
        self._form.addRow(tr("바꿀 텍스트"), self.replace_edit)
        self._form.addRow("", self.match_case)

        buttons = QHBoxLayout()
        buttons.addWidget(self.find_prev_button)
        buttons.addWidget(self.find_next_button)
        buttons.addWidget(self.select_all_button)
        buttons.addWidget(self.replace_button)
        buttons.addWidget(self.replace_all_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)

        layout = QVBoxLayout(self)
        layout.addWidget(self.mode_tabs)
        layout.addLayout(self._form)
        layout.addWidget(self.status_label)
        layout.addStretch(1)
        layout.addLayout(buttons)

        self.mode_tabs.currentChanged.connect(self._show_mode)
        self.find_prev_button.clicked.connect(self.find_previous)
        self.find_next_button.clicked.connect(self.find_next)
        QShortcut(QKeySequence("F3"), self).activated.connect(self.find_next)
        QShortcut(QKeySequence("Shift+F3"), self).activated.connect(self.find_previous)
        QShortcut(QKeySequence(FIND_SHORTCUT), self).activated.connect(lambda: self.switch_mode(False))
        QShortcut(QKeySequence(REPLACE_SHORTCUT), self).activated.connect(lambda: self.switch_mode(True))
        for key in ("Ctrl+Tab", "Ctrl+Shift+Tab"):
            QShortcut(QKeySequence(key), self).activated.connect(lambda: self.switch_mode(not self.is_replace_mode()))
        self.select_all_button.clicked.connect(self.select_all_matches)
        self.replace_button.clicked.connect(self.replace_one)
        self.replace_all_button.clicked.connect(self.replace_all)
        self.close_button.clicked.connect(self.close)
        # Size for the taller tab so switching tabs does not resize the window.
        self._show_mode(self.REPLACE_TAB)
        hint = self.sizeHint()
        self.resize(max(480, hint.width()), hint.height())
        self._show_mode(self.FIND_TAB)

    def is_replace_mode(self):
        return self.mode_tabs.currentIndex() == self.REPLACE_TAB

    def _show_mode(self, index):
        replace = index == self.REPLACE_TAB
        focus = self.focusWidget()
        self._form.setRowVisible(self.replace_edit, replace)
        self.select_all_button.setVisible(not replace)
        self.replace_button.setVisible(replace)
        self.replace_all_button.setVisible(replace)
        if focus is not None and not focus.isVisibleTo(self):
            self.find_edit.setFocus()

    def switch_mode(self, replace):
        """Show the find or replace tab and focus its input, keeping every input."""
        self.mode_tabs.setCurrentIndex(self.REPLACE_TAB if replace else self.FIND_TAB)
        target = self.replace_edit if replace and self.find_edit.text() else self.find_edit
        target.setFocus()
        target.selectAll()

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
            self.editor.find_with_text(text, case_sensitive=self.match_case.isChecked())

    def find_previous(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.find_with_text(text, case_sensitive=self.match_case.isChecked(), backward=True)

    def select_all_matches(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.select_all_matches_current(text, case_sensitive=self.match_case.isChecked())

    def replace_one(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.replace_current(text, self.replace_edit.text(), case_sensitive=self.match_case.isChecked())

    def replace_all(self):
        text = self._require_find_text()
        if text is not None:
            self.editor.replace_all_current(text, self.replace_edit.text(), case_sensitive=self.match_case.isChecked())

    def open_with_text(self, text="", *, focus_replace=False, case_sensitive=True):
        """Show the find or the replace tab.

        A hidden dialog starts from the document's last search; an open one
        keeps what was entered and only switches tabs.
        """
        if not self.isVisible():
            if text:
                self.find_edit.setText(text)
            self.match_case.setChecked(case_sensitive)
            self.status_label.setText("")
        self.show()
        self.raise_()
        self.activateWindow()
        self.find_next_button.setDefault(True)
        self.switch_mode(focus_replace)

    def set_status(self, message):
        self.status_label.setText(message or "")
