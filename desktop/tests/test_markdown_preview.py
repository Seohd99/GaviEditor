import os

from gavi_desktop import markdown_preview
from gavi_desktop.markdown_preview import MarkdownPreview
from gavi_desktop.theme import THEMES, build_palette
from PySide6.QtGui import QFont, QTextCursor, QTextFormat, QTextTable
from PySide6.QtWidgets import QApplication

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


_MARKDOWN = """# Preview

A paragraph with `inline` and a [link](https://example.com).

> A comment

```
code first
code second
```

| Header | Details |
| ------ | ------- |
| Row    | Value   |
"""


def test_reading_column_follows_pane_size_and_shared_zoom():
    app = QApplication.instance() or QApplication([])
    view = MarkdownPreview()
    font = QFont("Malgun Gothic", 10)
    view.resize(1200, 640)
    view.show()
    try:
        view.set_markdown(_MARKDOWN, font)
        app.processEvents()
        document = view.document()
        root = document.rootFrame()
        padding = root.frameFormat().leftMargin()
        assert padding == root.frameFormat().rightMargin()
        assert padding > 32
        assert document.find("A paragraph").blockFormat().lineHeight() == 150
        assert view.horizontalScrollBar().maximum() == 0

        font.setPointSize(14)
        view.apply_font(font)
        app.processEvents()
        assert root.frameFormat().leftMargin() < padding
        assert document.defaultFont() == font
        assert view.document() is document

        view.resize(360, 640)
        app.processEvents()
        assert 0 < root.frameFormat().leftMargin() < 32
        assert view.horizontalScrollBar().maximum() == 0
    finally:
        view.close()


def test_colors_follow_each_palette_and_code_background_has_no_gap():
    app = QApplication.instance() or QApplication([])
    view = MarkdownPreview()
    view.resize(700, 680)
    view.show()
    try:
        view.set_markdown(_MARKDOWN, QFont("Malgun Gothic", 10))
        document = view.document()
        table = next(frame for frame in document.rootFrame().childFrames() if isinstance(frame, QTextTable))
        plain_text = document.toPlainText()
        view.setTextCursor(document.find("inline"))
        for theme in THEMES.values():
            view.setPalette(build_palette(theme))
            app.processEvents()
            assert document.toPlainText() == plain_text
            assert view.textCursor().selectedText() == "inline"
            assert document.find("link").charFormat().foreground().color().name() == theme.accent
            assert not view.openLinks() and not view.openExternalLinks()

            fill = document.find("inline").charFormat().background().color()
            assert fill.name() != theme.canvas_bg
            assert table.cellAt(0, 0).format().background().color() == fill
            assert table.format().cellPadding() > 4

            first = document.find("code first").block()
            second = document.find("code second").block()
            assert first.blockFormat().hasProperty(QTextFormat.Property.BlockCodeFence)
            assert first.blockFormat().nonBreakableLines()
            layout = document.documentLayout()
            top = layout.blockBoundingRect(first).top()
            bottom = layout.blockBoundingRect(second).bottom()
            screenshot = view.viewport().grab().toImage()
            scale = screenshot.devicePixelRatio()
            x = round((document.rootFrame().frameFormat().leftMargin() + 4) * scale)
            # Stay within the panel, to the left of both lines of text.
            assert all(
                screenshot.pixelColor(x, y).name() == fill.name()
                for y in range(round(top * scale), round(bottom * scale))
            )
    finally:
        view.close()


def test_dense_markdown_keeps_native_blocks_when_styling_budget_is_exceeded(monkeypatch):
    app = QApplication.instance() or QApplication([])
    view = MarkdownPreview()
    monkeypatch.setattr(markdown_preview, "_MAX_STYLED_FRAGMENTS", 3)
    view.set_markdown("one `two` three `four` five", QFont("Malgun Gothic", 10))
    document = view.document()
    assert document.toPlainText() == "one two three four five"
    assert QTextCursor(document.begin()).blockFormat().lineHeight() == 0
    assert view.document().rootFrame().frameFormat().topMargin() == 24
    view.close()
    app.processEvents()
