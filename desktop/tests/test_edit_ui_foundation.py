import os
import threading
import time

import pytest
from gavi_desktop.edit_canvas import EditCanvas
from gavi_desktop.edit_controller import EditController
from gavi_desktop.edit_page import read_edit_page
from gavi_desktop.editing import Selection
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QColor, QInputMethodEvent, QTextCharFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
from test_editing import MemoryDocument

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def wait_for(app, condition):
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert condition()


def test_canvas_dispatches_input_and_maps_mouse_to_byte_boundaries():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    canvas.resize(500, 200)
    canvas.show()
    canvas.setFocus()
    canvas.show_edit_page(read_edit_page(MemoryDocument("가😀z".encode()), 0, 3), Selection(0, 0))
    commands = []
    selections = []
    canvas.command.connect(lambda *args: commands.append(args))
    canvas.selection_requested.connect(lambda *args: selections.append(args))
    QTest.keyClicks(canvas, "ab")
    QTest.keyClick(canvas, Qt.Key.Key_Left, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClick(canvas, Qt.Key.Key_Tab)
    ime = QInputMethodEvent()
    ime.setCommitString("한")
    QApplication.sendEvent(canvas, ime)
    width = canvas.fontMetrics().horizontalAdvance("가😀")
    QTest.mouseClick(canvas.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(canvas.text_origin() + width, 3))
    app.processEvents()
    assert commands == [("insert", "a"), ("insert", "b"), ("left", True), ("insert", "\t"), ("insert", "한")]
    assert selections[-1] == (7, 7, 0)
    canvas.close()


def test_only_the_viewport_is_opaque_so_frame_margins_are_repainted():
    # The scroll area paints only its frame; marking it opaque left stale
    # pixels (a dragged tab's ghost border) in the margins around the viewport.
    QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    assert not canvas.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    assert canvas.viewport().testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
    canvas.close()


def test_caret_blinks_only_in_focused_canvas_and_respects_system_setting():
    app = QApplication.instance() or QApplication([])
    original_interval = app.cursorFlashTime()
    app.setCursorFlashTime(400)
    window = QWidget()
    layout = QVBoxLayout(window)
    left, right = EditCanvas(), EditCanvas()
    layout.addWidget(left)
    layout.addWidget(right)
    page = read_edit_page(MemoryDocument(b""), 0, 1)
    for canvas in (left, right):
        canvas.show_edit_page(page, Selection(0, 0))
    window.show()
    window.activateWindow()

    def caret_pixel(canvas):
        point = canvas._caret_rect().center()
        return canvas.viewport().grab().toImage().pixelColor(point)

    try:
        left.setFocus()
        wait_for(app, lambda: left.hasFocus() and left._caret_visible)
        assert caret_pixel(left) == left.palette().text().color()
        assert left._caret_timer.isActive()
        wait_for(app, lambda: not left._caret_visible)
        assert caret_pixel(left) == left.palette().base().color()
        QTest.keyClick(left, Qt.Key.Key_Right)
        assert left._caret_visible and caret_pixel(left) == left.palette().text().color()

        right.setFocus()
        wait_for(app, lambda: right.hasFocus() and not left.hasFocus())
        assert not left._caret_timer.isActive()
        assert caret_pixel(left) == left.palette().base().color()
        assert right._caret_visible and right._caret_timer.isActive()

        wait_for(app, lambda: not right._caret_visible)
        QApplication.sendEvent(right, QInputMethodEvent("한", []))
        assert right._caret_visible and right._composition_layout() is not None

        app.setCursorFlashTime(0)
        right._reset_caret_blink()
        assert right._caret_visible and not right._caret_timer.isActive()
    finally:
        window.close()
        app.setCursorFlashTime(original_interval)
        app.processEvents()


def test_horizontal_scroll_exposes_long_line_and_maps_caret_and_mouse():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    canvas.resize(300, 160)
    canvas.show()
    document = MemoryDocument(("a" * 100 + "가😀z").encode())
    page = read_edit_page(document, 0, 3)
    canvas.show_edit_page(page, Selection(0, 0))
    app.processEvents()
    bar = canvas.horizontalScrollBar()
    assert bar.maximum() > 0
    bar.setValue(bar.maximum())
    app.processEvents()
    before_emoji = len(("a" * 100 + "가").encode())
    x = canvas.text_origin() + canvas.fontMetrics().horizontalAdvance("a" * 100 + "가") - bar.value()
    assert canvas._offset_at(QPoint(x, 3)) == before_emoji
    canvas.show_edit_page(page, Selection(before_emoji, before_emoji))
    assert canvas.text_origin() <= canvas._caret_rect().x() < canvas.viewport().width()
    canvas.close()


def test_exact_viewport_rows_and_trailing_empty_line_control_scrollbar():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    canvas.resize(500, 150)
    canvas.show()
    app.processEvents()
    rows = max(1, canvas.viewport().height() // canvas.line_height())
    without_extra_line = MemoryDocument(b"row\n" * (rows - 1) + b"last")
    page = read_edit_page(without_extra_line, 0, rows)
    canvas.show_edit_page(page, Selection(0, 0), without_extra_line.size)
    app.processEvents()
    assert not canvas.verticalScrollBar().isVisible()

    with_extra_line = MemoryDocument(b"row\n" * rows)
    page = read_edit_page(with_extra_line, 0, rows)
    assert page.trailing_empty_unshown
    canvas.show_edit_page(page, Selection(0, 0), with_extra_line.size)
    app.processEvents()
    assert canvas.verticalScrollBar().isVisible()
    canvas.close()


def test_caret_and_ime_use_next_row_at_continuation_boundary():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    canvas.resize(400, 160)
    canvas.show()
    canvas.show_edit_page(read_edit_page(MemoryDocument(b"x" * 5000), 0, 3), Selection(4096, 4096))
    assert canvas._caret_rect().y() == canvas.line_height()
    assert canvas.inputMethodQuery(Qt.InputMethodQuery.ImCursorPosition) == 0
    QApplication.sendEvent(canvas, QInputMethodEvent("z", []))
    assert canvas._composition_layout()[0] == 1
    canvas.close()
    app.processEvents()


def test_line_labels_keep_long_line_fragments_on_same_logical_line():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    data = b"x" * 9000 + b"\r\nnext\n"
    canvas.show_edit_page(read_edit_page(MemoryDocument(data), 0, 8), Selection(0, 0))
    canvas.set_top_line(12)
    assert canvas.visible_line_labels()[:5] == ("12", "", "", "13", "14")
    app.processEvents()
    canvas.close()


def test_canvas_reports_utf16_surrounding_text_and_dispatches_ime_replacement():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    canvas.show_edit_page(read_edit_page(MemoryDocument("가😀나".encode()), 0, 3), Selection(3, 7))
    assert canvas.inputMethodQuery(Qt.InputMethodQuery.ImSurroundingText) == "가😀나"
    assert canvas.inputMethodQuery(Qt.InputMethodQuery.ImCursorPosition) == 3
    assert canvas.inputMethodQuery(Qt.InputMethodQuery.ImAnchorPosition) == 1
    assert canvas.inputMethodQuery(Qt.InputMethodQuery.ImCurrentSelection) == "😀"
    commands = []
    canvas.command.connect(lambda *args: commands.append(args))
    event = QInputMethodEvent()
    event.setCommitString("X", -2, 2)
    QApplication.sendEvent(canvas, event)
    assert commands == [("ime_replace", ("X", -2, 2, 0, 3, 7))]
    app.processEvents()
    canvas.close()


def test_preedit_layout_honors_selection_format_and_utf16_cursor_without_editing():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    canvas.resize(500, 200)
    canvas.show()
    canvas.setFocus()
    canvas.show_edit_page(read_edit_page(MemoryDocument(b"abcd"), 0, 3), Selection(1, 3))
    commands = []
    canvas.command.connect(lambda *args: commands.append(args))
    char_format = QTextCharFormat()
    char_format.setForeground(QColor("red"))
    char_format.setBackground(QColor("yellow"))
    char_format.setFontUnderline(True)
    attributes = [
        QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.TextFormat, 0, 3, char_format),
        QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.Cursor, 2, 1, QColor("blue")),
    ]
    QApplication.sendEvent(canvas, QInputMethodEvent("😀한", attributes))
    composition = canvas._composition_layout()
    assert composition is not None
    assert composition[1].text() == "a😀한d"
    applied = composition[1].formats()
    assert len(applied) == 1 and (applied[0].start, applied[0].length) == (1, 3)
    assert applied[0].format.foreground().color() == QColor("red")
    assert applied[0].format.background().color() == QColor("yellow")
    assert applied[0].format.fontUnderline()
    assert canvas._preedit_cursor == (2, True, QColor("blue"))
    # Painting uses viewport coordinates; Qt expects the focus widget's.
    assert canvas.inputMethodQuery(Qt.InputMethodQuery.ImCursorRectangle) == composition[2].translated(
        canvas.viewport().pos())
    assert not commands
    hidden = [QInputMethodEvent.Attribute(QInputMethodEvent.AttributeType.Cursor, 0, 0)]
    QApplication.sendEvent(canvas, QInputMethodEvent("한", hidden))
    assert canvas._composition_layout()[3] is False
    QApplication.sendEvent(canvas, QInputMethodEvent("", []))
    assert canvas._composition_layout() is None
    assert not commands
    canvas.close()
    app.processEvents()


def test_controller_serializes_rapid_input_maps_own_edits_and_rejects_unknown_revisions():
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    app = QApplication.instance() or QApplication([])
    controller = EditController(core.EditableDocument)
    updates = []
    errors = []
    controller.updated.connect(lambda *args: updates.append(args))
    controller.failed.connect(errors.append)
    controller.start()
    wait_for(app, lambda: bool(updates))
    revision = updates[-1][0].revision
    for character in "abc":
        controller.command("insert", character)
    wait_for(app, lambda: len(updates) >= 4 and controller.idle())
    assert updates[-1][0].lines[0].text == "abc"
    assert updates[-1][1] == Selection(3, 3)
    abc_revision = updates[-1][0].revision
    # A page from before the typing: the click at its caret stays after the
    # typed text instead of being rejected or splitting the input order.
    controller.select(0, 0, revision)
    wait_for(app, lambda: controller.idle() and updates[-1][1] == Selection(3, 3))
    controller.select(1, 1, abc_revision)
    controller.command("insert", "X")
    # Clicked before "c" on the "abc" page; "X" was queued before the click.
    controller.select(2, 2, abc_revision)
    wait_for(app, lambda: controller.idle() and updates[-1][0].lines[0].text == "aXbc")
    assert updates[-1][1] == Selection(3, 3) and not errors
    stale = updates[-1][0].revision
    # Undo is not a replacement this session can map: real protection stays.
    controller.command("undo")
    controller.select(1, 1, stale)
    wait_for(app, lambda: bool(errors) and controller.idle())
    assert "변경" in errors[-1] and len(errors) == 1
    assert updates[-1][0].lines[0].text == "abc" and updates[-1][1] == Selection(1, 1)
    # The rest of a drag on that stale page is dropped without more warnings.
    controller.select(None, 2, stale)
    controller.select(3, 3, 10 ** 12)
    wait_for(app, lambda: len(errors) == 2 and controller.idle())
    assert updates[-1][1] == Selection(1, 1)
    controller.command("undo")
    wait_for(app, lambda: updates[-1][0].lines[0].text == "ab")
    controller.close()
    controller.wait()


def test_edit_seek_cancels_inflight_search(monkeypatch):
    core = pytest.importorskip("gavi_core")
    app = QApplication.instance() or QApplication([])
    entered = threading.Event()
    cancelled = threading.Event()

    def slow_search(_document, _text, _start, is_cancelled, *, case_sensitive=True):
        entered.set()
        deadline = time.monotonic() + 5
        while not is_cancelled() and time.monotonic() < deadline:
            time.sleep(0.005)
        if is_cancelled():
            cancelled.set()
            raise InterruptedError()
        raise TimeoutError("search was not cancelled")

    monkeypatch.setattr("gavi_desktop.search.find_utf8", slow_search)
    controller = EditController(core.EditableDocument)
    errors = []
    controller.failed.connect(errors.append)
    controller.start()
    try:
        wait_for(app, controller.idle)
        assert controller.search("test")
        assert entered.wait(5)
        assert controller.seek(0)
        wait_for(app, lambda: cancelled.is_set() and controller.idle())
        assert not errors
    finally:
        controller.close()
        controller.wait()


def test_edit_input_cancels_stale_background_position(monkeypatch):
    core = pytest.importorskip("gavi_core")
    app = QApplication.instance() or QApplication([])
    entered = threading.Event()
    cancelled = threading.Event()
    controller = EditController(core.EditableDocument)

    def slow_position(_document, _revision, _caret, is_cancelled, *, origin=None, unchanged=None):
        entered.set()
        deadline = time.monotonic() + 5
        while not is_cancelled() and time.monotonic() < deadline:
            time.sleep(0.005)
        if is_cancelled():
            cancelled.set()
            raise InterruptedError()
        raise TimeoutError("position calculation was not cancelled")

    monkeypatch.setattr(controller._position_index, "locate", slow_position)
    updates = []
    controller.updated.connect(lambda *args: updates.append(args))
    controller.start()
    try:
        wait_for(app, lambda: bool(updates))
        controller.locate(updates[-1][0].revision, 0, 0)
        assert entered.wait(5)
        assert controller.command("insert", "x")
        wait_for(app, lambda: cancelled.is_set() and updates[-1][0].lines[0].text == "x")
    finally:
        controller.close()
        controller.wait()


def test_text_area_shows_ibeam_cursor_while_gutter_and_table_use_arrow_cursor():
    from gavi_desktop.app import Viewer
    from gavi_desktop.csv_table import CsvTableView

    app = QApplication.instance() or QApplication([])
    viewer = Viewer()
    viewer.resize(500, 200)
    viewer.show()
    canvas = EditCanvas(viewer.viewport())
    canvas.resize(500, 200)
    canvas.hide()
    table = CsvTableView(viewer.viewport())
    table.resize(500, 200)
    table.hide()
    try:
        for widget in (viewer, canvas):
            if widget is canvas:
                canvas.show()
            widget.set_line_numbers(True)
            assert widget.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor
            assert widget.verticalScrollBar().cursor().shape() == Qt.CursorShape.ArrowCursor
            assert widget.horizontalScrollBar().cursor().shape() == Qt.CursorShape.ArrowCursor
            QTest.mouseMove(widget.viewport(), QPoint(2, 10))
            app.processEvents()
            assert widget.viewport().cursor().shape() == Qt.CursorShape.ArrowCursor
            QTest.mouseMove(widget.viewport(), QPoint(widget.text_origin() + 10, 10))
            app.processEvents()
            assert widget.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor
            QTest.mouseMove(widget.viewport(), QPoint(2, 10))
            app.processEvents()
            assert widget.viewport().cursor().shape() == Qt.CursorShape.ArrowCursor
            widget.set_line_numbers(False)
            assert widget.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor
            QTest.mouseMove(widget.viewport(), QPoint(2, 10))
            app.processEvents()
            assert widget.viewport().cursor().shape() == Qt.CursorShape.IBeamCursor
        canvas.hide()
        table.show()
        assert table.viewport().cursor().shape() == Qt.CursorShape.ArrowCursor
        assert table.verticalScrollBar().cursor().shape() == Qt.CursorShape.ArrowCursor
    finally:
        viewer.close()
        app.processEvents()

