"""Shift+wheel and horizontal wheels scroll sideways in every text view."""

import os
import sys
import time
from unittest.mock import patch

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QScrollBar

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop.app import Viewer
from gavi_desktop.markdown_preview import MarkdownPreview
from gavi_desktop.model import Page
from gavi_desktop.wheel import HorizontalWheel, horizontal_wheel_delta

SHIFT = Qt.KeyboardModifier.ShiftModifier
NONE = Qt.KeyboardModifier.NoModifier


def wheel(angle, modifiers=NONE, pixels=None):
    pixels = QPoint() if pixels is None else pixels
    return QWheelEvent(QPointF(20, 20), QPointF(20, 20), pixels, angle, Qt.MouseButton.NoButton,
                       modifiers, Qt.ScrollPhase.NoScrollPhase, False)


def notch(line_step):
    return max(1, QApplication.wheelScrollLines()) * line_step


def wait_for(app, condition):
    deadline = time.monotonic() + 8
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert condition()


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def test_shift_and_horizontal_deltas_are_horizontal(app):
    assert horizontal_wheel_delta(wheel(QPoint(0, -120))) is None
    assert horizontal_wheel_delta(wheel(QPoint(0, -120), SHIFT)) == (-120, 0)
    # Tilt wheels and macOS Shift+wheel already arrive on the x axis.
    assert horizontal_wheel_delta(wheel(QPoint(-120, 0))) == (-120, 0)
    assert horizontal_wheel_delta(wheel(QPoint(-120, 0), SHIFT)) == (-120, 0)
    assert horizontal_wheel_delta(wheel(QPoint(0, 0), pixels=QPoint(-8, 2))) == (0, -8)
    assert horizontal_wheel_delta(wheel(QPoint(0, 0), SHIFT)) is None


def test_horizontal_wheel_direction_and_fractions(app):
    bar = QScrollBar(Qt.Orientation.Horizontal)
    bar.setRange(0, 10_000)
    scroller = HorizontalWheel()
    vertical = wheel(QPoint(0, -120))
    assert not scroller.handle(vertical, bar, 20)
    assert bar.value() == 0
    # Wheel down (toward the user) scrolls right, wheel up scrolls left.
    event = wheel(QPoint(0, -120), SHIFT)
    assert scroller.handle(event, bar, 20) and event.isAccepted()
    assert bar.value() == notch(20)
    assert scroller.handle(wheel(QPoint(0, 120), SHIFT), bar, 20)
    assert bar.value() == 0
    # High-resolution wheels add up to the same distance as one notch.
    for _ in range(4):
        scroller.handle(wheel(QPoint(0, -30), SHIFT), bar, 20)
    assert bar.value() == notch(20)
    # Pixel deltas are converted with the bar's pixel unit.
    bar.setValue(0)
    scroller.reset()
    scroller.handle(wheel(QPoint(0, -120), SHIFT, QPoint(0, -250)), bar, 20, pixel_unit=100)
    scroller.handle(wheel(QPoint(0, -120), SHIFT, QPoint(0, -50)), bar, 20, pixel_unit=100)
    assert bar.value() == 3
    # At the start, scrolling further left is consumed without moving.
    bar.setValue(0)
    event = wheel(QPoint(0, 120), SHIFT)
    assert scroller.handle(event, bar, 20) and event.isAccepted()
    assert bar.value() == 0


def test_read_viewer_shift_wheel_scrolls_sideways_not_down(app):
    viewer = Viewer()
    viewer.resize(300, 200)
    viewer.show()
    try:
        lines = []
        viewer.on_wheel = lines.append
        viewer.set_file_size(5000)
        viewer.show_page(Page(0, ("x" * 2000, "short"), 2007, False))
        bar = viewer.horizontalScrollBar()
        assert bar.maximum() > notch(viewer.line_height())
        viewer.wheelEvent(wheel(QPoint(0, -120), SHIFT))
        assert bar.value() == notch(viewer.line_height())
        assert lines == []
        viewer.wheelEvent(wheel(QPoint(0, 120), SHIFT))
        assert bar.value() == 0
        viewer.wheelEvent(wheel(QPoint(0, -120)))
        assert bar.value() == 0 and lines == [max(1, QApplication.wheelScrollLines())]
    finally:
        viewer.close()


def test_markdown_preview_shift_wheel_scrolls_sideways(app):
    preview = MarkdownPreview()
    preview.resize(300, 200)
    preview.show()
    try:
        preview.set_markdown("```\n" + "x" * 2000 + "\n```\n" + "line\n\n" * 200, preview.font())
        hbar, vbar = preview.horizontalScrollBar(), preview.verticalScrollBar()
        wait_for(app, lambda: hbar.maximum() > 0 and vbar.maximum() > 0)
        QApplication.sendEvent(preview.viewport(), wheel(QPoint(0, -120), SHIFT))
        assert hbar.value() == notch(hbar.singleStep())
        assert vbar.value() == 0
    finally:
        preview.close()


def _native_core():
    core = pytest.importorskip("gavi_core")
    if not hasattr(core, "EditableDocument"):
        pytest.skip("editable native extension not built")
    return core


def _close(window):
    app = QApplication.instance()
    with patch.object(QMessageBox, "warning"), patch.object(
        QMessageBox, "question", return_value=QMessageBox.StandardButton.Discard
    ):
        for index in range(window.tabs.count()):
            pane = window.tabs.widget(index)
            if pane.csv_view is not None:
                pane.show_text()
            if pane.edit_controller is not None:
                wait_for(app, lambda pane=pane: pane.edit_pending == 0)
        window.close()
    window._registration_pool.shutdown(wait=True)
    for pane in window._retired:
        pane.pool.shutdown(wait=True)
        if pane.edit_controller is not None:
            pane.edit_controller.wait()


def test_shift_wheel_in_short_file_with_long_line_read_and_edit(app, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", _native_core())
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    from gavi_desktop.app import EditorWindow

    path = tmp_path / "long.txt"
    path.write_bytes(b"x" * 3000 + b"\nshort\n")
    window = EditorWindow()
    window.resize(600, 400)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        viewer = pane.viewer
        QApplication.sendEvent(viewer.viewport(), wheel(QPoint(0, -120), SHIFT))
        assert viewer.horizontalScrollBar().value() == notch(viewer.line_height())
        assert viewer.offset == viewer._first_offset

        viewer.setFocus()
        QTest.keyClick(viewer, Qt.Key.Key_E, Qt.KeyboardModifier.ControlModifier)
        wait_for(app, lambda: pane._edit_loaded and pane.edit_pending == 0)
        canvas = pane.edit_canvas
        bar = canvas.horizontalScrollBar()
        start = bar.value()
        caret = canvas.caret
        # The file fits vertically, which used to swallow every wheel event.
        assert canvas.verticalScrollBar().maximum() == 0
        QApplication.sendEvent(canvas.viewport(), wheel(QPoint(0, -120), SHIFT))
        app.processEvents()
        assert bar.value() == min(bar.maximum(), start + notch(canvas.line_height()))
        assert bar.value() > start
        assert canvas.caret == caret and canvas.page.start_offset == 0
    finally:
        _close(window)


def test_csv_shift_wheel_moves_columns(app, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", _native_core())
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    from gavi_desktop.app import EditorWindow

    path = tmp_path / "wide.csv"
    row = ",".join(f"c{i}" for i in range(40)) + "\n"
    path.write_text(row * 200, encoding="utf-8")
    window = EditorWindow()
    window.resize(600, 400)
    window.show()
    try:
        window.open_file(path)
        wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(app, lambda: pane.csv_model is not None and pane.csv_model.rowCount() >= 64)
        view = pane.csv_view
        hbar, vbar = view.horizontalScrollBar(), view.verticalScrollBar()
        wait_for(app, lambda: hbar.maximum() > notch(hbar.singleStep()))
        QApplication.sendEvent(view.viewport(), wheel(QPoint(0, -120), SHIFT))
        app.processEvents()
        assert hbar.value() == notch(hbar.singleStep())
        assert vbar.value() == 0 and view.pending_lines == 0
        QApplication.sendEvent(view.viewport(), wheel(QPoint(0, 120), SHIFT))
        assert hbar.value() == 0
    finally:
        _close(window)
