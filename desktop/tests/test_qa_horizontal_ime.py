"""QA 8/9: long Hangul rows, horizontal scrolling, clicks during IME input
and the right edge of the edit canvas, in the real editor window."""

import os
import random
import sys
import threading
import time
from math import ceil, floor

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QFont, QInputMethod, QInputMethodEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QStyle, QStyleOptionSlider

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
if not hasattr(core, "EditableDocument"):
    pytest.skip("editable native extension not built", allow_module_level=True)

from gavi_desktop.app import EditorWindow
from gavi_desktop.edit_canvas import CARET_WIDTH, EditCanvas
from gavi_desktop.edit_controller import _NO_PUBLISH
from gavi_desktop.edit_page import EditLine, EditPage
from gavi_desktop.editing import EditingSession, Selection, is_boundary

SHIFT = Qt.KeyboardModifier.ShiftModifier
NONE = Qt.KeyboardModifier.NoModifier
LONG = "가나다라마바사아자차" * 40  # 400 full-width syllables, 1200 bytes


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def wait_for(app, condition, timeout=8):
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert condition()


def wheel(angle, modifiers=NONE):
    return QWheelEvent(QPointF(40, 8), QPointF(40, 8), QPoint(), angle, Qt.MouseButton.NoButton,
                       modifiers, Qt.ScrollPhase.NoScrollPhase, False)


def ime(preedit="", commit="", replace=None, attributes=()):
    event = QInputMethodEvent(preedit, list(attributes))
    if replace is not None:
        event.setCommitString(commit, *replace)
    elif commit:
        event.setCommitString(commit)
    return event


@pytest.fixture
def editor(app, tmp_path, monkeypatch):
    """Open a file for editing in a shown EditorWindow; warnings are recorded."""
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2] if len(args) > 2 else args))
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    windows = []

    def open_edit(data, size=(700, 400)):
        path = tmp_path / f"qa{len(windows)}.txt"
        path.write_bytes(data)
        window = EditorWindow()
        windows.append(window)
        window.resize(*size)
        window.show()
        window.activateWindow()
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        assert pane.begin_edit()
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        pane.edit_canvas.setFocus()
        wait_for(app, lambda: pane.edit_canvas.hasFocus())
        return pane

    yield open_edit, warnings
    for window in windows:
        for index in range(window.tabs.count()):
            pane = window.tabs.widget(index)
            if pane.edit_controller is not None:
                wait_for(app, lambda pane=pane: pane.edit_pending == 0)
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def goto(app, pane, offset):
    pane._edit_command("goto", offset)
    wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == offset)


def document_bytes(pane):
    document = pane.edit_controller._session.document
    return document.read(0, document.size)


def block_worker(pane):
    """Hold the edit worker so later input queues behind the shown page."""
    gate = threading.Event()

    def held():
        assert gate.wait(10)
        return _NO_PUBLISH

    assert pane.edit_controller._submit(held)
    pane.edit_pending += 1
    return gate


def row_x(canvas, units):
    """Viewport x of a UTF-16 cursor position in the caret row as drawn."""
    composition = canvas._composition_layout()
    x = composition[1].lineAt(0).cursorToX(units)[0]
    return round(canvas.text_origin() + x - canvas.horizontalScrollBar().value())


def test_click_and_drag_behind_queued_commit_select_instead_of_warning(app, editor):
    open_edit, warnings = editor
    original = (LONG + "\n짧은 줄\n").encode()
    pane = open_edit(original)
    canvas = pane.edit_canvas
    caret = len(LONG[:150].encode())
    goto(app, pane, caret)
    QApplication.sendEvent(canvas.viewport(), wheel(QPoint(0, -120), SHIFT))
    metrics, bar = canvas.fontMetrics(), canvas.horizontalScrollBar()

    def x_before(index):
        return canvas.text_origin() + metrics.horizontalAdvance(LONG[:index]) - bar.value()

    gate = block_worker(pane)
    try:
        QApplication.sendEvent(canvas, ime(commit="한"))
        # The page on screen still lacks "한": press before character 152,
        # drag to before 154, then click again before 148 with Shift.
        y = canvas.line_height() // 2
        QTest.mousePress(canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x_before(152), y))
        QTest.mouseMove(canvas.viewport(), QPoint(x_before(154), y))
        QTest.mouseRelease(canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x_before(154), y))
        stale = canvas.page.revision
    finally:
        gate.set()
    wait_for(app, lambda: pane.edit_pending == 0)
    # Before: "문서가 변경되어 선택을 적용하지 않았습니다." and no selection.
    assert warnings == []
    assert canvas.page.revision != stale
    assert document_bytes(pane) == original[:caret] + "한".encode() + original[caret:]
    shift = len("한".encode())
    assert (canvas.anchor, canvas.caret) == (len(LONG[:152].encode()) + shift, len(LONG[:154].encode()) + shift)
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, SHIFT, QPoint(x_before(148), y))
    wait_for(app, lambda: pane.edit_pending == 0 and canvas.caret == len(LONG[:148].encode()))
    assert canvas.anchor == len(LONG[:152].encode()) + shift and warnings == []
    assert canvas.hasFocus()


def test_click_and_ime_after_queued_commit_on_scrolled_long_hangul_row(app, editor):
    open_edit, warnings = editor
    original = (LONG + "\n짧은 줄\n").encode()
    pane = open_edit(original)
    canvas = pane.edit_canvas
    caret = len(LONG[:150].encode())
    goto(app, pane, caret)
    # Scroll right past the caret, as the user does to reach a visible spot.
    for _ in range(2):
        QApplication.sendEvent(canvas.viewport(), wheel(QPoint(0, -120), SHIFT))
    for preedit in ("ㅎ", "하", "한"):
        QApplication.sendEvent(canvas, ime(preedit))
    gate = block_worker(pane)
    try:
        # Korean IMEs send the finished syllable and the next one together.
        QApplication.sendEvent(canvas, ime("ㄱ", commit="한"))
        QApplication.sendEvent(canvas, ime("글"))
        assert canvas._preedit == "글" and canvas.page.revision == pane.edit_controller._display_revision
        # Click before old character 153 of the row as drawn: 150 characters,
        # the preedit "글", then three more.
        target = 153
        x = row_x(canvas, target + 1)
        assert canvas.text_origin() < x < canvas.viewport().width() - 4
        QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, canvas.line_height() // 2))
        assert canvas._preedit == ""  # finished where it was composed
        QApplication.sendEvent(canvas, ime(commit="다"))
    finally:
        gate.set()
    wait_for(app, lambda: pane.edit_pending == 0)
    clicked = len(LONG[:target].encode())
    expected = original[:caret] + "한글".encode() + original[caret:clicked] + "다".encode() + original[clicked:]
    assert warnings == []
    assert document_bytes(pane) == expected
    assert canvas.caret == canvas.anchor == clicked + len("한글다".encode())
    assert canvas.hasFocus() and QApplication.focusWidget() is canvas

    # An IME replacement queued behind a commit is relative to the caret the
    # commit leaves, exactly as in a synchronous text widget.
    gate = block_worker(pane)
    try:
        QApplication.sendEvent(canvas, ime(commit="마"))
        QApplication.sendEvent(canvas, ime(commit="X", replace=(-1, 1)))
    finally:
        gate.set()
    wait_for(app, lambda: pane.edit_pending == 0)
    assert warnings == []
    at = clicked + len("한글다".encode())
    assert document_bytes(pane) == expected[:at] + b"X" + expected[at:]


def test_horizontal_moves_keep_selection_revision_focus_then_insert_hangul(app, editor):
    open_edit, warnings = editor
    original = (LONG + "\n짧은 줄\n").encode()
    pane = open_edit(original)
    canvas = pane.edit_canvas
    caret = len(LONG[:150].encode())
    goto(app, pane, caret)
    bar = canvas.horizontalScrollBar()
    wait_for(app, bar.isVisible)
    session = pane.edit_controller._session
    state = (canvas.anchor, canvas.caret, canvas.page.revision, session.selection, session.document.revision)
    emitted = []
    canvas.command.connect(lambda *args: emitted.append(args))
    canvas.selection_requested.connect(lambda *args: emitted.append(args))

    def unchanged():
        app.processEvents()
        assert (canvas.anchor, canvas.caret, canvas.page.revision, session.selection,
                session.document.revision) == state
        assert canvas.hasFocus() and QApplication.focusWidget() is canvas
        assert emitted == [] and pane.edit_pending == 0

    values = [bar.value()]
    QApplication.sendEvent(canvas.viewport(), wheel(QPoint(0, 120), SHIFT))
    values.append(bar.value())
    unchanged()
    QApplication.sendEvent(canvas.viewport(), wheel(QPoint(-120, 0)))  # tilt wheel right
    values.append(bar.value())
    unchanged()
    QTest.mouseClick(bar, Qt.MouseButton.LeftButton, pos=QPoint(12 + bar.height(), bar.height() // 2))
    values.append(bar.value())
    unchanged()
    option = QStyleOptionSlider()
    bar.initStyleOption(option)
    handle = bar.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, option,
                                        QStyle.SubControl.SC_ScrollBarSlider, bar).center()
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=handle)
    QTest.mouseMove(bar, handle + QPoint(40, 0))
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=handle + QPoint(40, 0))
    values.append(bar.value())
    unchanged()
    assert len(set(values)) >= 3

    # Scrolling sideways during composition keeps the preedit uncommitted.
    QApplication.sendEvent(canvas, ime("한"))
    emitted.clear()
    QApplication.sendEvent(canvas.viewport(), wheel(QPoint(0, -120), SHIFT))
    unchanged()
    assert canvas._preedit == "한"

    # A manual position survives page updates that keep the selection.
    QApplication.sendEvent(canvas, ime(""))
    bar.setValue(0)
    manual = bar.value()
    rows = max(1, canvas.viewport().height() // canvas.line_height())
    pane._edit_rows(rows - 1)
    wait_for(app, lambda: pane.edit_pending == 0)
    pane._edit_rows(rows)
    wait_for(app, lambda: pane.edit_pending == 0)
    assert bar.value() == manual and canvas.caret == caret

    # Typing brings the caret back and still inserts Hangul at the caret.
    QApplication.sendEvent(canvas, ime("한"))
    assert canvas.text_origin() <= canvas._caret_rect().x() < canvas.viewport().width()
    QApplication.sendEvent(canvas, ime(commit="한"))
    wait_for(app, lambda: pane.edit_pending == 0 and canvas.caret == caret + 3)
    assert document_bytes(pane) == original[:caret] + "한".encode() + original[caret:]
    assert warnings == [] and canvas.hasFocus()


def ink_columns(canvas, row):
    """Logical x positions of ink, sampling the captured row in device pixels."""
    pixmap = canvas.viewport().grab()
    image = pixmap.toImage()
    scale = pixmap.devicePixelRatioF()
    height = canvas.line_height()
    top = ceil((row * height + 1) * scale)
    bottom = floor(((row + 1) * height - 1) * scale)
    background = image.pixelColor(image.width() - 1, (top + bottom) // 2)
    ink = [x / scale for x in range(ceil(canvas.text_origin() * scale), image.width())
           if any(image.pixelColor(x, y) != background for y in range(top, bottom))]
    return canvas.viewport().width(), ink


def assert_focus_inside(canvas, row=0):
    """The caret and any preedit are drawn inside the viewport with room for one wide character."""
    margin = canvas.fontMetrics().horizontalAdvance("가")
    width = canvas.viewport().width()
    rect = canvas._caret_rect()
    assert canvas.text_origin() <= rect.x() and rect.x() + CARET_WIDTH + margin <= width
    ime_rect = canvas.inputMethodQuery(Qt.InputMethodQuery.ImCursorRectangle)
    assert ime_rect == rect.translated(canvas.viewport().pos())
    assert canvas.viewport().geometry().contains(ime_rect)
    composition = canvas._composition_geometry()
    if composition is not None:
        left = canvas.text_origin() + composition.left - canvas.horizontalScrollBar().value()
        right = canvas.text_origin() + composition.right - canvas.horizontalScrollBar().value()
        assert canvas.text_origin() <= left < right and right + margin <= width
    canvas._caret_visible = True
    image_width, ink = ink_columns(canvas, row)
    # Pixel evidence with the Windows font: the rightmost glyph or caret
    # pixel leaves (about) one wide character of background.
    assert ink and image_width - 1 - ink[-1] >= margin - 2
    if composition is not None:
        assert any(left <= x < right for x in ink)
    return ink


def test_preedit_and_caret_stay_inside_the_right_edge(app, editor):
    open_edit, warnings = editor
    tabbed = "\t".join(["가나다"] * 120)
    pane = open_edit((LONG + "\n" + tabbed + "\n").encode())
    canvas = pane.edit_canvas
    end = len(LONG.encode())
    goto(app, pane, end)
    assert canvas.horizontalScrollBar().value() > 0
    assert_focus_inside(canvas)
    for preedit in ("ㄱ", "그", "글"):
        QApplication.sendEvent(canvas, ime(preedit))
        assert_focus_inside(canvas)
    # Some IMEs keep the caret at the start of the syllable being composed.
    cursor_first = [QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.Cursor, 0, 1)]
    QApplication.sendEvent(canvas, ime("글", attributes=cursor_first))
    assert_focus_inside(canvas)
    QApplication.sendEvent(canvas, ime("ㄷ", commit="글"))
    wait_for(app, lambda: pane.edit_pending == 0 and canvas.caret == end + 3)
    assert_focus_inside(canvas)
    QApplication.sendEvent(canvas, ime("다"))
    assert_focus_inside(canvas)
    QApplication.sendEvent(canvas, ime(commit="다"))
    wait_for(app, lambda: pane.edit_pending == 0 and canvas.caret == end + 6)
    assert_focus_inside(canvas)

    # Tab stops and a larger font measure the row as drawn.
    tab_end = end + 6 + 1 + len(tabbed.encode())
    goto(app, pane, tab_end)
    QApplication.sendEvent(canvas, ime("글"))
    assert_focus_inside(canvas, row=1)
    QApplication.sendEvent(canvas, ime(""))
    font = QFont(canvas.font())
    font.setPointSizeF(font.pointSizeF() * 1.6)
    canvas.apply_font(font)
    QApplication.sendEvent(canvas, ime("글"))
    assert_focus_inside(canvas, row=1)
    QApplication.sendEvent(canvas, ime(""))
    assert warnings == []


def test_short_rows_get_no_horizontal_range_from_ime(app, editor):
    open_edit, warnings = editor
    pane = open_edit("짧은 줄\n두 번째 줄\n".encode())
    canvas = pane.edit_canvas
    goto(app, pane, len("짧은 줄".encode()))
    bar = canvas.horizontalScrollBar()
    assert bar.maximum() == 0
    QApplication.sendEvent(canvas, ime("글"))
    assert bar.maximum() == 0 and bar.value() == 0
    assert_focus_inside(canvas)
    QApplication.sendEvent(canvas, ime(commit="글"))
    wait_for(app, lambda: pane.edit_pending == 0 and canvas.caret == len("짧은 줄글".encode()))
    assert bar.maximum() == 0 and warnings == []


def bare_canvas(app, text, start=0, revision=7):
    canvas = EditCanvas()
    canvas.resize(500, 120)
    canvas.show()
    canvas.activateWindow()
    canvas.setFocus()
    offsets, position = [start], start
    for character in text:
        position += len(character.encode())
        offsets.append(position)
    page = EditPage(revision, (EditLine(text, tuple(offsets), False),), position, True, start)
    canvas.show_edit_page(page, Selection(start, start), position)
    wait_for(app, canvas.hasFocus)
    requests = []
    canvas.command.connect(lambda *args: requests.append(args))
    canvas.selection_requested.connect(lambda *args: requests.append(("select", *args)))
    return canvas, offsets, requests


def test_selection_requests_keep_64_bit_offsets(app):
    start = 5_000_000_000
    canvas, offsets, requests = bare_canvas(app, "가나다", start, revision=2 ** 40)
    x = canvas.text_origin() + canvas.fontMetrics().horizontalAdvance("가나")
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, 5))
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, SHIFT, QPoint(canvas.text_origin(), 5))
    assert requests == [("select", offsets[2], offsets[2], 2 ** 40), ("select", None, offsets[0], 2 ** 40)]
    canvas.close()


@pytest.mark.parametrize("platform", ["none", "commit", "reset"])
def test_click_finishes_the_preedit_once(app, monkeypatch, platform):
    canvas, offsets, requests = bare_canvas(app, "가나다라")
    calls = []

    def deliver(name):
        def method(_self):
            calls.append(name)
            if name == platform and canvas._preedit:
                QApplication.sendEvent(canvas, ime(commit=canvas._preedit))
        return method

    # "commit": most platforms; "reset": Windows (QWindowsInputContext).
    monkeypatch.setattr(QInputMethod, "commit", deliver("commit"))
    monkeypatch.setattr(QInputMethod, "reset", deliver("reset"))
    QApplication.sendEvent(canvas, ime("한"))
    requests.clear()
    calls.clear()
    # Click after "가나다" as drawn: "한" is composed before "가", so
    # the row reads 한가나다라 and that boundary is 4 characters in.
    x = round(canvas.text_origin() + canvas._composition_geometry().layout.lineAt(0).cursorToX(4)[0])
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, 5))
    assert requests == [("insert", "한"), ("select", offsets[3], offsets[3], 7)]
    assert calls == (["commit"] if platform == "commit" else ["commit", "reset"])
    assert canvas._preedit == ""
    # Without a preedit a click commits nothing and maps the plain row:
    # the same x is now the boundary after 가나다라.
    calls.clear()
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, 5))
    assert calls == [] and requests[-1] == ("select", offsets[4], offsets[4], 7)
    canvas.close()


def test_double_click_while_a_hangul_commit_is_queued(app, editor):
    open_edit, warnings = editor
    prefix = LONG + " "
    pane = open_edit((prefix + "찾을단어 끝").encode())
    canvas = pane.edit_canvas
    goto(app, pane, len(prefix.encode()))
    bar = canvas.horizontalScrollBar()
    bar.setValue(bar.maximum())
    metrics = canvas.fontMetrics()
    x = (canvas.text_origin() - bar.value() + metrics.horizontalAdvance(prefix + "찾")
         + metrics.horizontalAdvance("을") * 3 // 4)
    point = QPoint(x, canvas.line_height() // 2)
    assert canvas.viewport().rect().contains(point)
    gate = block_worker(pane)
    try:
        QApplication.sendEvent(canvas, ime(commit="한 "))
        QTest.mouseDClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=point)
    finally:
        gate.set()
    wait_for(app, lambda: pane.edit_pending == 0)
    assert warnings == []
    first, last = sorted((canvas.anchor, canvas.caret))
    assert document_bytes(pane)[first:last].decode() == "찾을단어"
    QApplication.sendEvent(canvas, ime(commit="입력"))
    wait_for(app, lambda: pane.edit_pending == 0)
    assert document_bytes(pane).decode() == prefix + "한 입력 끝"


@pytest.mark.parametrize("target, inside", [("조합", 1), ("다른", 3), ("다음단어", 6)])
@pytest.mark.parametrize("first_click", [False, True])
def test_double_click_hit_tests_the_composed_row(app, editor, target, inside, first_click):
    open_edit, warnings = editor
    prefix = LONG + " "
    pane = open_edit((prefix + " 다음단어").encode())
    canvas = pane.edit_canvas
    goto(app, pane, len(prefix.encode()))
    preedit = "조합 다른"
    QApplication.sendEvent(canvas, ime(preedit))
    canvas.horizontalScrollBar().setValue(canvas.horizontalScrollBar().maximum())
    units = len(prefix) + inside
    left, right = row_x(canvas, units), row_x(canvas, units + 1)
    point = QPoint((left + 3 * right) // 4, canvas.line_height() // 2)
    assert canvas.viewport().rect().contains(point)
    gate = block_worker(pane)
    try:
        if first_click:
            QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=point - QPoint(1, 0))
        QTest.mouseDClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=point)
    finally:
        gate.set()
    wait_for(app, lambda: pane.edit_pending == 0)
    assert warnings == []
    data = document_bytes(pane)
    assert data.decode() == prefix + preedit + " 다음단어"
    first, last = sorted((canvas.anchor, canvas.caret))
    assert data[first:last].decode() == target


def test_preedit_before_trailing_text_widens_horizontal_range(app, editor):
    open_edit, warnings = editor
    prefix = LONG + " "
    suffix = " 끝부분단어\n"
    pane = open_edit((prefix + suffix).encode())
    canvas = pane.edit_canvas
    goto(app, pane, len(prefix.encode()))
    preedit = "조합 중인 긴 한글 문구"
    QApplication.sendEvent(canvas, ime(preedit))
    bar = canvas.horizontalScrollBar()
    bar.setValue(bar.maximum())
    combined_line = prefix + preedit + " 끝부분단어"
    end_x = row_x(canvas, len(combined_line))
    assert canvas.viewport().rect().contains(QPoint(end_x, canvas.line_height() // 2))
    assert end_x + CARET_WIDTH <= canvas.viewport().width()
    units = len(prefix) + len(preedit) + 2
    left, right = row_x(canvas, units), row_x(canvas, units + 1)
    point = QPoint((left + right) // 2, canvas.line_height() // 2)
    assert canvas.viewport().rect().contains(point)
    QTest.mouseDClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=point)
    wait_for(app, lambda: pane.edit_pending == 0)
    assert warnings == []
    data = document_bytes(pane)
    assert data.decode() == prefix + preedit + suffix
    first, last = sorted((canvas.anchor, canvas.caret))
    assert data[first:last].decode() == "끝부분단어"


def test_edit_scrollbar_preserves_offsets_above_two_gibibytes(editor, monkeypatch):
    open_edit, _ = editor
    pane = open_edit(b"small file")
    offsets = []
    monkeypatch.setattr(pane.edit_controller, "seek", offsets.append)
    canvas = pane.edit_canvas
    canvas.document_size = 5 * 1024 ** 3
    canvas.verticalScrollBar().setRange(0, 1_000_000)
    canvas.verticalScrollBar().setValue(750_000)
    assert offsets == [canvas.document_size * 3 // 4]


@pytest.mark.parametrize("size", [3 * 1024 ** 3 + 11, 5 * 1024 ** 3 + 7])
def test_controller_signals_preserve_document_size_above_two_gibibytes(app, editor, monkeypatch, size):
    """Both updated and status signals keep 64-bit sizes from worker to scrollbar."""
    open_edit, warnings = editor
    pane = open_edit(b"small file")
    canvas, controller = pane.edit_canvas, pane.edit_controller
    received = []
    controller.updated.connect(lambda *args: received.append(("updated", args[3])))
    controller.status.connect(lambda *args: received.append(("status", args[1])))
    page, selection = canvas.page, controller._session.selection
    real_doc = controller._session.document

    class BigDoc:
        def __getattr__(self, name):
            return getattr(real_doc, name)

        @property
        def size(self):
            return size

    def publish_big():
        controller._session.document = BigDoc()
        controller.updated.emit(page, selection, False, size)
        return _NO_PUBLISH

    try:
        assert controller._submit(publish_big)
        pane.edit_pending += 1
        wait_for(app, lambda: pane.edit_pending == 0 and len(received) >= 2)
        assert received == [("updated", size), ("status", size)]
        assert canvas.document_size == size
        assert pane.size == size
        offsets = []
        monkeypatch.setattr(controller, "seek", offsets.append)
        canvas.verticalScrollBar().setRange(0, 1_000_000)
        canvas.verticalScrollBar().setValue(750_000)
        assert offsets == [size * 3 // 4]
        assert warnings == []
    finally:
        def restore_doc():
            controller._session.document = real_doc
            return _NO_PUBLISH

        if controller._submit(restore_doc):
            pane.edit_pending += 1
            wait_for(app, lambda: pane.edit_pending == 0)


@pytest.mark.parametrize("mode", ["fallback", "windows-reset"])
@pytest.mark.parametrize("path", ["widget", "window"])
@pytest.mark.parametrize("target, inside", [("조합", 1), ("다른", 3)])
@pytest.mark.parametrize("blocked", [True, False])
def test_double_click_on_preedit_at_end_of_widest_row(app, editor, monkeypatch, mode, path, target, inside, blocked):
    """Windows reset() commits synchronously on first press without shifting double-click hit-test."""
    open_edit, warnings = editor
    pane = open_edit((LONG + " \n짧은 줄\n").encode())
    canvas = pane.edit_canvas
    goto(app, pane, len(LONG.encode()) + 1)
    QApplication.sendEvent(canvas, ime("조합 다른"))
    bar = canvas.horizontalScrollBar()
    bar.setValue(bar.maximum())
    if mode == "windows-reset":
        def reset(_self):
            if canvas._preedit:
                QApplication.sendEvent(canvas, ime(commit=canvas._preedit))

        monkeypatch.setattr(QInputMethod, "commit", lambda _self: None)
        monkeypatch.setattr(QInputMethod, "reset", reset)
    units = len(LONG) + 1 + inside
    left, right = row_x(canvas, units), row_x(canvas, units + 1)
    point = QPoint((left + 3 * right) // 4, canvas.line_height() // 2)
    assert canvas.viewport().rect().contains(point)
    gate = block_worker(pane) if blocked else None
    try:
        if path == "widget":
            QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=point)
            if not blocked:
                wait_for(app, lambda: pane.edit_pending == 0)
            QTest.mouseDClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=point)
        else:
            window = canvas.window()
            QTest.mouseDClick(window.windowHandle(), Qt.MouseButton.LeftButton, NONE,
                              canvas.viewport().mapTo(window, point))
    finally:
        if gate is not None:
            gate.set()
    wait_for(app, lambda: pane.edit_pending == 0)
    data = document_bytes(pane)
    first, last = sorted((canvas.anchor, canvas.caret))
    assert warnings == []
    assert data.decode().startswith(LONG + " 조합 다른\n")
    assert data[first:last].decode() == target
    # Typing Hangul afterwards replaces the selected word without warnings.
    QApplication.sendEvent(canvas, ime(commit="새"))
    wait_for(app, lambda: pane.edit_pending == 0)
    expected = (LONG + " 조합 다른\n짧은 줄\n").replace(target, "새", 1)
    assert document_bytes(pane).decode() == expected
    assert warnings == []


def test_session_maps_only_its_own_replacements():
    document = core.EditableDocument()
    document.replace(0, 0, "가나\r다라".encode())
    session = EditingSession(document)
    shown = document.revision
    session.move(3)  # after 가
    session.replace("X")  # insertion at the caret
    session.select(len("가X나".encode()), len("가X나\r".encode()))
    session.replace("")  # delete the CR
    assert document.read(0, 100) == "가X나다라".encode()
    assert session.map_offsets((0, 3, 6, 7, 10), shown) == (0, 4, 7, 7, 10)
    assert session.map_offsets((4,), document.revision) == (4,)
    # Replacing "a" of "a\nb" by CR joins CR+LF: the offset that was between
    # "a" and LF would now split it, so the whole request is refused.
    document = core.EditableDocument()
    document.replace(0, 0, b"a\nb")
    session = EditingSession(document)
    shown = document.revision
    session.select(0, 1)
    session.replace("\r")
    assert document.read(0, 10) == b"\r\nb" and not is_boundary(document, 1)
    assert session.map_offsets((0, 2), shown) == (0, 2)
    assert session.map_offsets((0, 1), shown) is None
    # Undo/redo and unknown revisions are never guessed.
    joined = document.revision
    assert session.undo()
    assert session.map_offsets((0,), joined) is None
    assert session.map_offsets((0,), 10 ** 12) is None
    assert session.map_offsets((1,), shown) == (1,)  # undo restored that revision
    assert session.redo()
    assert session.map_offsets((0, 2), shown) == (0, 2)


def test_mapped_offsets_keep_pointing_at_the_same_characters():
    rng = random.Random(1123)
    alphabet = "ab가나😀\n"
    for _ in range(40):
        text = "".join(rng.choice(alphabet) for _ in range(30))
        document = core.EditableDocument()
        document.replace(0, 0, text.encode())
        session = EditingSession(document)
        shown, shown_text = document.revision, text
        touched = []
        for _ in range(rng.randrange(1, 6)):
            data = document.read(0, document.size).decode()
            first, last = sorted(rng.randrange(len(data) + 1) for _ in range(2))
            insert = "".join(rng.choice("xy한") for _ in range(rng.randrange(3)))
            start = len(data[:first].encode())
            session.select(start, len(data[:last].encode()))
            session.replace(insert)
            touched.append((first, last, len(insert)))
        # Characters of the shown page that no replacement touched.
        current = document.read(0, document.size).decode()
        for index, character in enumerate(shown_text):
            position = index
            survived = True
            for first, last, inserted in touched:
                if first <= position < last:
                    survived = False
                    break
                if position >= last:
                    position += inserted - (last - first)
            if not survived:
                continue
            mapped = session.map_offsets((len(shown_text[:index].encode()),), shown)
            assert mapped is not None
            assert current.encode()[mapped[0]:].decode().startswith(character)
