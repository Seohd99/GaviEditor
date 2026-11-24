"""Shared geometry for the read and edit text viewports."""

import math

from PySide6.QtGui import QFontMetricsF, QTextLayout, QTextOption

TEXT_TOP_MARGIN = 1
TEXT_BOTTOM_MARGIN = 1
_METRICS_SAMPLE = "Agjpqy가漢😀द़ญ่"


def font_line_height(widget):
    # Integer QFontMetrics.height() can round down while Qt's text layout
    # rounds up. Mixed scripts can also select taller fallback fonts.
    font = widget.font()
    key = (font.key(), widget.logicalDpiY(), widget.devicePixelRatioF())
    cached = getattr(widget, "_gavi_line_height", None)
    if cached is not None and cached[0] == key:
        return cached[1]

    spacing = QFontMetricsF(font, widget).lineSpacing()
    layout = QTextLayout(_METRICS_SAMPLE, font, widget)
    layout.beginLayout()
    line = layout.createLine()
    if line.isValid():
        line.setLineWidth(1_000_000)
        spacing = max(spacing, line.height())
    layout.endLayout()
    height = max(1, math.ceil(spacing) + TEXT_TOP_MARGIN + TEXT_BOTTOM_MARGIN)
    widget._gavi_line_height = (key, height)
    return height


def tab_text_option(widget, tab_width):
    """Tab stops ``tab_width`` space widths apart, without wrapping.

    Qt's default tab stops are 80 pixels apart regardless of the font, so
    drawing and every horizontal measurement must use the same option.
    """
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapMode.NoWrap)
    space = QFontMetricsF(widget.font(), widget).horizontalAdvance(" ")
    option.setTabStopDistance(max(1.0, tab_width * space))
    return option


def text_advance(metrics, text, option):
    # The overload without an option is faster and identical without tabs.
    return metrics.horizontalAdvance(text, option) if "	" in text else metrics.horizontalAdvance(text)
