"""Check that the viewport keeps the complete glyph inside its display row."""

import math
import os
from itertools import accumulate

import pytest
from gavi_desktop.app import Viewer
from gavi_desktop.edit_canvas import EditCanvas
from gavi_desktop.edit_page import EditLine, EditPage
from gavi_desktop.editing import Selection
from gavi_desktop.model import Page
from gavi_desktop.text_geometry import TEXT_TOP_MARGIN
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontInfo,
    QFontMetricsF,
    QInputMethodEvent,
    QPainter,
    QPalette,
    QPixmap,
    QStaticText,
)
from PySide6.QtWidgets import QApplication

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.mark.parametrize("view_type", [Viewer, EditCanvas])
@pytest.mark.parametrize("size", [9, 12, 48, 72])
@pytest.mark.parametrize("family", ["Malgun Gothic", "Noto Sans KR", "Consolas"])
@pytest.mark.parametrize("text", ["gqypj", "gqypj가😀"])
@pytest.mark.parametrize("bold_italic", [False, True])
def test_descenders_fit_in_one_display_row(view_type, size, family, text, bold_italic):
    app = QApplication.instance() or QApplication([])
    if family not in QFontDatabase.families():
        pytest.skip(f"{family} is not available to this Qt platform")
    view = view_type()
    view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
    font = QFont(family, size)
    font.setBold(bold_italic)
    font.setItalic(bold_italic)
    view.setFont(font)
    assert QFontInfo(view.font()).family() == family
    view.set_line_numbers(False)
    palette = view.palette()
    palette.setColor(QPalette.ColorRole.Base, QColor("white"))
    palette.setColor(QPalette.ColorRole.Text, QColor("black"))
    view.setPalette(palette)
    view.resize(700, 320)
    view.show()
    byte_offsets = tuple(accumulate((len(char.encode("utf-8")) for char in text), initial=0))
    if view_type is Viewer:
        view.set_file_size(byte_offsets[-1])
        view.show_page(Page(0, (text,), byte_offsets[-1], False, True))
    else:
        line = EditLine(text, byte_offsets, False)
        view.show_edit_page(EditPage(0, (line,), byte_offsets[-1], True), Selection(0, 0), byte_offsets[-1])
    app.processEvents()

    try:
        actual = view.viewport().grab().toImage()
        ratio = actual.devicePixelRatio()
        reference = QPixmap(actual.size())
        reference.setDevicePixelRatio(ratio)
        reference.fill(QColor("white"))
        painter = QPainter(reference)
        painter.setFont(view.font())
        painter.setPen(QColor("black"))
        layout = QStaticText(text)
        layout.setTextFormat(Qt.TextFormat.PlainText)
        painter.drawStaticText(view.text_origin(), TEXT_TOP_MARGIN, layout)
        painter.end()
        expected = reference.toImage()
        left = round(view.text_origin() * ratio)
        right = min(actual.width(), round((view.text_origin() + view.fontMetrics().horizontalAdvance(text) + 4) * ratio))
        row_height = view.line_height()

        def ink_rows(image, bottom):
            rows = []
            for y in range(bottom):
                pixels = tuple(image.pixel(x, y) for x in range(left, right))
                if any(QColor.fromRgba(pixel) != QColor("white") for pixel in pixels):
                    rows.append(pixels)
            return rows

        expected_rows = ink_rows(expected, min(expected.height(), math.ceil((layout.size().height() + TEXT_TOP_MARGIN) * ratio) + 2))
        assert expected_rows
        assert ink_rows(actual, min(actual.height(), round(row_height * ratio))) == expected_rows
    finally:
        view.close()
        app.processEvents()


def test_caret_hit_testing_and_ime_follow_the_same_rows():
    app = QApplication.instance() or QApplication([])
    canvas = EditCanvas()
    canvas.resize(500, 300)
    canvas.show()
    font = QFont(canvas.font())
    font.setPointSize(24)
    canvas.apply_font(font)
    lines = (EditLine("gq", (0, 1, 2), False), EditLine("yp", (3, 4, 5), False))
    canvas.show_edit_page(EditPage(0, lines, 5, True), Selection(3, 3), 5)
    app.processEvents()
    try:
        height = canvas.line_height()
        assert canvas._offset_at(QPoint(canvas.text_origin(), height - 1)) == 0
        assert canvas._offset_at(QPoint(canvas.text_origin(), height)) == 3
        assert canvas._caret_rect().y() == height
        app.sendEvent(canvas, QInputMethodEvent("gq", []))
        composition = canvas._composition_layout()
        assert composition is not None
        assert composition[0] == 1 and composition[2].y() == height
    finally:
        canvas.close()
        app.processEvents()


def test_long_read_line_keeps_descenders_in_its_row():
    app = QApplication.instance() or QApplication([])
    if "Malgun Gothic" not in QFontDatabase.families():
        pytest.skip("Malgun Gothic is not available to this Qt platform")
    view = Viewer()
    view.setFont(QFont("Malgun Gothic", 72))
    view.set_line_numbers(False)
    palette = view.palette()
    palette.setColor(QPalette.ColorRole.Base, QColor("white"))
    palette.setColor(QPalette.ColorRole.Text, QColor("black"))
    view.setPalette(palette)
    view.resize(700, 320)
    view.show()
    text = "gqypj" + "x" * 4096
    view.set_file_size(len(text))
    view.show_page(Page(0, (text,), len(text), False, True))
    app.processEvents()
    try:
        actual = view.viewport().grab().toImage()
        ratio = actual.devicePixelRatio()
        reference = QPixmap(actual.size())
        reference.setDevicePixelRatio(ratio)
        reference.fill(QColor("white"))
        painter = QPainter(reference)
        painter.setFont(view.font())
        painter.setPen(QColor("black"))
        painter.drawText(view.text_origin(), TEXT_TOP_MARGIN + view.fontMetrics().ascent(), text)
        painter.end()
        expected = reference.toImage()
        left = round(view.text_origin() * ratio)
        right = min(actual.width(), round((view.text_origin() + view.fontMetrics().horizontalAdvance("gqypj")) * ratio))
        bottom = min(actual.height(), round(view.line_height() * ratio))
        for y in range(bottom):
            for x in range(left, right):
                assert actual.pixel(x, y) == expected.pixel(x, y)
        # The reference must have no descender pixels below the row either.
        for y in range(bottom, min(expected.height(), bottom + math.ceil(8 * ratio))):
            for x in range(left, right):
                assert expected.pixelColor(x, y) == QColor("white")
    finally:
        view.close()
        app.processEvents()


@pytest.mark.parametrize("view_type", [Viewer, EditCanvas])
def test_display_row_has_room_for_fractional_metrics(view_type):
    app = QApplication.instance() or QApplication([])
    view = view_type()
    try:
        for size in (6, 9, 12, 24, 48, 72):
            font = QFont(view.font())
            font.setPointSize(size)
            view.apply_font(font)
            assert view.line_height() >= math.ceil(QFontMetricsF(view.font(), view).lineSpacing()) + 2
    finally:
        view.close()
        app.processEvents()
