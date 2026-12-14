"""Read-only Markdown preview for files within MARKDOWN_PREVIEW_LIMIT.

Qt lays out the whole document, so the caller limits the size. Parsing into
a document that is not yet shown is several times faster than parsing into
the visible browser, which lays out synchronously; after it is attached the
layout continues in idle steps.
"""

from bisect import bisect_left

from PySide6.QtCore import QEvent, QPoint, QRectF
from PySide6.QtGui import (
    QColor,
    QFontDatabase,
    QImage,
    QPainter,
    QPalette,
    QTextBlockFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextFrameFormat,
    QTextLength,
    QTextTable,
)
from PySide6.QtWidgets import QFrame, QTextBrowser

from .font_settings import font_settings
from .markdown_images import register_image_handler
from .wheel import HorizontalWheel

_READING_WIDTH_EM = 60
# The GUI-side formatting pass has a separate budget from the input byte cap.
# Dense documents keep Qt's native formatting and the same reading column.
_MAX_STYLED_BLOCKS = 4_096
_MAX_STYLED_FRAGMENTS = 12_288
_PROPORTIONAL_HEIGHT = QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
_QUOTE_LEVEL = QTextFormat.Property.BlockQuoteLevel
_HORIZONTAL_RULE = QTextFormat.Property.BlockTrailingHorizontalRulerWidth
_BLOCK_PADDING = 7
_QUOTE_INDENT = 14
_ROLE = QPalette.ColorRole


def _mix(base, foreground, amount):
    return QColor.fromRgbF(
        base.redF() + (foreground.redF() - base.redF()) * amount,
        base.greenF() + (foreground.greenF() - base.greenF()) * amount,
        base.blueF() + (foreground.blueF() - base.blueF()) * amount,
    )


def _format_targets(document):
    """Collect the native blocks and the character ranges that need color."""
    if document.blockCount() > _MAX_STYLED_BLOCKS:
        return [], []
    blocks, spans = [], []
    fragments = 0
    block = document.begin()
    while block.isValid():
        fmt = block.blockFormat()
        blocks.append((block, fmt))
        code = fmt.nonBreakableLines()
        quoted = fmt.intProperty(_QUOTE_LEVEL) > 0
        item = block.begin()
        while not item.atEnd():
            fragment = item.fragment()
            fragments += 1
            if fragments > _MAX_STYLED_FRAGMENTS:
                return [], []
            char_format = fragment.charFormat()
            if code or char_format.fontFixedPitch() or char_format.isAnchor() or quoted:
                spans.append((fragment.position(), fragment.length(), char_format, code, quoted))
            item += 1
        block = block.next()
    return blocks, spans


class MarkdownPreview(QTextBrowser):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("markdownPreview")
        self._horizontal_wheel = HorizontalWheel()
        self._color_spans = []
        self._decoration_positions = []
        self._tables = []
        self.setBackgroundRole(QPalette.ColorRole.Base)
        self.setFrameShape(QFrame.Shape.NoFrame)
        # Links are shown but never followed: no browser and no file access.
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)

    def set_markdown(self, text, font):
        self.setFont(font)
        document = QTextDocument(self)
        document.setDefaultFont(font)
        document.setUndoRedoEnabled(False)
        document.setLayoutEnabled(False)
        document.setMarkdown(text)
        register_image_handler(document)
        self._set_reading_column(document)
        self._set_block_spacing(document)
        self._set_code_font()
        self._apply_document_colors(document)
        document.setLayoutEnabled(True)
        # QTextEdit deletes the default document it owned.
        self.setDocument(document)

    def apply_font(self, font):
        self.setFont(font)
        self.document().setDefaultFont(font)
        self._set_reading_column(self.document())

    def _set_reading_column(self, document):
        # Work in the actual viewport so split panes and scrollbar changes
        # keep the same centered column. The em follows the selected font.
        width = self.viewport().width()
        font = document.defaultFont()
        em = font.pixelSize() if font.pixelSize() > 0 else font.pointSizeF() * self.logicalDpiY() / 72
        measure = _READING_WIDTH_EM * em
        padding = max(min(32, width * 0.06), (width - measure) / 2)
        root = document.rootFrame()
        fmt = root.frameFormat()
        if (fmt.leftMargin(), fmt.topMargin()) != (padding, 24):
            fmt.setTopMargin(24)
            fmt.setBottomMargin(28)
            fmt.setLeftMargin(padding)
            fmt.setRightMargin(padding)
            root.setFrameFormat(fmt)

    def _set_block_spacing(self, document):
        self._decoration_positions = []
        self._tables = []
        blocks, self._color_spans = _format_targets(document)
        if not blocks:
            return
        document.setIndentWidth(24)
        self._tables = [
            frame for frame in document.rootFrame().childFrames() if isinstance(frame, QTextTable)
        ]
        cell_ranges = iter((table.firstPosition(), table.lastPosition()) for table in self._tables)
        table_start, table_end = next(cell_ranges, (document.characterCount(), 0))
        cursor = QTextCursor(document)
        previous_code = False
        for i, (block, fmt) in enumerate(blocks):
            if block.position() > table_end and block.position() >= table_start:
                table_start, table_end = next(cell_ranges, (document.characterCount(), 0))
            in_table = table_start <= block.position() <= table_end
            code = fmt.nonBreakableLines()
            quote_level = fmt.intProperty(_QUOTE_LEVEL)
            if code:
                next_code = i + 1 < len(blocks) and blocks[i + 1][1].nonBreakableLines()
                top, bottom, line_height = (0 if previous_code else 14), (0 if next_code else 14), 145
                fmt.setLeftMargin(14)
                fmt.setRightMargin(14)
                self._decoration_positions.append(block.position())
            elif quote_level:
                top, bottom, line_height = 13, 13, 145
                fmt.setLeftMargin(min(quote_level, 6) * _QUOTE_INDENT)
                fmt.setRightMargin(12)
                self._decoration_positions.append(block.position())
            elif fmt.headingLevel():
                top, bottom, line_height = 22, 9, 125
            elif fmt.hasProperty(_HORIZONTAL_RULE):
                top, bottom, line_height = 16, 16, 100
            elif in_table or block.textList():
                top, bottom, line_height = 2, 2, 135
            else:
                top, bottom, line_height = 8, 8, 150
            fmt.setTopMargin(top if i or code or quote_level else 0)
            fmt.setBottomMargin(bottom)
            fmt.setLineHeight(line_height, _PROPORTIONAL_HEIGHT)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(fmt)
            previous_code = code

    def _set_code_font(self):
        if not self._color_spans:
            return
        fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()
        family = "Consolas" if "Consolas" in QFontDatabase.families() else fixed
        for _, _, char_format, code, _ in self._color_spans:
            if code or char_format.fontFixedPitch():
                char_format.setFontFamilies([family])

    def _apply_document_colors(self, document):
        palette = self.palette()
        base, text = palette.color(_ROLE.Base), palette.color(_ROLE.Text)
        code = _mix(base, text, 0.075)
        grid = _mix(base, text, 0.18)
        muted = _mix(text, base, 0.29)
        cursor = QTextCursor(document)
        for start, length, char_format, _, quoted in self._color_spans:
            if char_format.fontFixedPitch():
                char_format.setBackground(code)
            if char_format.isAnchor():
                char_format.setForeground(palette.color(_ROLE.Link))
                char_format.setFontUnderline(True)
            elif quoted:
                char_format.setForeground(muted)
            cursor.setPosition(start)
            cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.setCharFormat(char_format)
        for table in self._tables:
            fmt = table.format()
            fmt.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
            fmt.setCellPadding(8)
            fmt.setTopMargin(10)
            fmt.setBottomMargin(12)
            fmt.setBorderBrush(grid)
            fmt.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
            table.setFormat(fmt)
            for column in range(table.columns()):
                cell = table.cellAt(0, column)
                cell_format = cell.format()
                cell_format.setBackground(code)
                cell.setFormat(cell_format)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._set_reading_column(self.document())

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() != QEvent.Type.PaletteChange or not (self._color_spans or self._tables):
            return
        hbar, vbar = self.horizontalScrollBar(), self.verticalScrollBar()
        x, y = hbar.value(), vbar.value()
        document = self.document()
        document.setLayoutEnabled(False)
        self._apply_document_colors(document)
        document.setLayoutEnabled(True)
        hbar.setValue(x)
        vbar.setValue(y)

    def paintEvent(self, event):
        if self._decoration_positions:
            self._paint_block_backgrounds(event.rect())
        super().paintEvent(event)

    def _paint_block_backgrounds(self, rect):
        # The native background stops at each line box. Paint continuous
        # padding and the quote rail from the native positions before text.
        first = self.cursorForPosition(QPoint(0, rect.top() - _BLOCK_PADDING)).block().position()
        last = self.cursorForPosition(QPoint(0, rect.bottom() + _BLOCK_PADDING)).block().position()
        start = bisect_left(self._decoration_positions, first)
        document = self.document()
        layout = document.documentLayout()
        frame = document.rootFrame().frameFormat()
        x = frame.leftMargin() - self.horizontalScrollBar().value()
        y = -self.verticalScrollBar().value()
        width = self.viewport().width() - frame.leftMargin() - frame.rightMargin()
        palette = self.palette()
        base, text = palette.color(_ROLE.Base), palette.color(_ROLE.Text)
        code = _mix(base, text, 0.075)
        quote = _mix(base, text, 0.035)
        rail = _mix(base, text, 0.29)
        with QPainter(self.viewport()) as painter:
            for i in range(start, len(self._decoration_positions)):
                position = self._decoration_positions[i]
                if position > last:
                    break
                block = document.findBlock(position)
                bounds = layout.blockBoundingRect(block)
                top = bounds.top() - _BLOCK_PADDING
                bottom = bounds.bottom() + _BLOCK_PADDING
                fmt = block.blockFormat()
                if fmt.nonBreakableLines():
                    previous, following = block.previous(), block.next()
                    if previous.isValid() and previous.blockFormat().nonBreakableLines():
                        top = bounds.top()
                    if following.isValid() and following.blockFormat().nonBreakableLines():
                        bottom = layout.blockBoundingRect(following).top()
                    line = block.layout().lineAt(0)
                    code_width = max(width, line.naturalTextWidth() + 2 * fmt.leftMargin())
                    painter.fillRect(QRectF(x, top + y, code_width, bottom - top), code)
                else:
                    painter.fillRect(QRectF(x, top + y, width, bottom - top), quote)
                    for depth in range(min(fmt.intProperty(_QUOTE_LEVEL), 6)):
                        painter.fillRect(QRectF(x + depth * _QUOTE_INDENT, top + y, 3, bottom - top), rail)

    def loadResource(self, kind, name):
        # Returning a non-null value stops QTextDocument from reading local
        # image files itself; images are not shown in this preview.
        if kind == QTextDocument.ResourceType.ImageResource.value:
            return QImage()
        return ""

    def wheelEvent(self, event):
        # Ctrl+wheel changes the shared editor font like the text views.
        if font_settings().handle_wheel(event):
            return
        # Qt's default Shift+wheel pages vertically; scroll sideways instead.
        bar = self.horizontalScrollBar()
        if self._horizontal_wheel.handle(event, bar, bar.singleStep()):
            return
        super().wheelEvent(event)
