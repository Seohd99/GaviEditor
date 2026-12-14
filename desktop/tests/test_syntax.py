import os
import sys
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import font_settings as fs
from gavi_desktop import syntax
from gavi_desktop.app import EditorWindow, Viewer, Window
from gavi_desktop.edit_canvas import EditCanvas
from gavi_desktop.model import CachedReader, read_page, read_viewport
from gavi_desktop.text_geometry import tab_text_option
from PySide6.QtCore import QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QColor, QFontMetrics, QImage, QTextDocument, QWheelEvent
from PySide6.QtWidgets import QApplication, QMessageBox

native = pytest.importorskip("gavi_core")
HAS_HIGHLIGHT = hasattr(getattr(native, "FileReader", None), "highlight")
needs_native = pytest.mark.skipif(not HAS_HIGHLIGHT, reason="native highlighter not built")


def wait_for(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


@pytest.fixture
def qt_app(monkeypatch):
    messages = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args))
    # Other UI tests replace the module with fakes; use the real engine here.
    monkeypatch.setitem(sys.modules, "gavi_core", native)
    app = QApplication.instance() or QApplication([])
    yield app
    assert not messages


def close(window):
    window.close()
    window.pool.shutdown(wait=True)


class BytesReader:
    """Python reader without read_window, like the fallback engine."""

    def __init__(self, data):
        self.data = data
        self.size = len(data)

    def check_unchanged(self):
        return True

    def read(self, offset, length):
        return self.data[offset:offset + length]


def test_language_for_path():
    assert syntax.language_for_path("a/B.JS") == "javascript"
    assert syntax.language_for_path("x.tsx") == "typescript"
    assert syntax.language_for_path("README.md") == "markdown"
    assert syntax.language_for_path("page.htm") == "html"
    assert syntax.language_for_path("data.json") == "json"
    assert syntax.language_for_path("notes.txt") is None
    assert syntax.language_for_path(None) is None


def test_line_ranges_clip_and_use_utf16_units():
    # Spans: [0,5) keyword, [6,20) string crossing the line break at 12.
    starts = (0).to_bytes(4, "little") + (6).to_bytes(4, "little")
    ends = (5).to_bytes(4, "little") + (20).to_bytes(4, "little")
    spans = syntax.SyntaxSpans(starts, ends, bytes((syntax.KEYWORD, syntax.STRING)))
    assert spans.line_ranges(0, "const 'abcde") == [(0, 5, syntax.KEYWORD), (6, 6, syntax.STRING)]
    assert spans.line_ranges(13, "fgh';") == [(0, 5, syntax.STRING)]
    assert spans.line_ranges(30, "plain") == []
    # Korean is three UTF-8 bytes but one UTF-16 unit; emoji is four and two.
    text = "가😀b"
    starts = (3).to_bytes(4, "little")
    ends = (8).to_bytes(4, "little")
    spans = syntax.SyntaxSpans(starts, ends, bytes((syntax.NUMBER,)))
    assert spans.line_ranges(0, text) == [(1, 3, syntax.NUMBER)]
    with pytest.raises(ValueError):
        syntax.SyntaxSpans(starts, b"", b"\x01")


@pytest.mark.parametrize("data", [b"a\nbb\r\nccc\rd", b"a\nb\n", b"", b"\n\n\n", "가\r\n나\n".encode()])
def test_page_line_starts_match_lines(data):
    reader = CachedReader(BytesReader(data))
    for offset in range(len(data) + 1):
        page = read_page(reader, offset, 10)
        assert len(page.line_starts) == len(page.lines)
        for start, line in zip(page.line_starts, page.lines, strict=True):
            assert data[start:start + len(line.encode())] == line.encode()
        viewport = read_viewport(reader, offset, 2)
        assert viewport.line_starts == read_page(reader, viewport.offset, 2).line_starts


def test_viewer_scroll_reuse_follows_byte_positions():
    # Identical text lines must not hide a three-row move.
    assert Viewer._position_shift((0, 4, 8, 12, 16), (12, 16, 20, 24, 28)) == 3
    assert Viewer._position_shift((12, 16, 20, 24, 28), (0, 4, 8, 12, 16)) == -3
    assert Viewer._position_shift((0, 4, 8), (4, 9, 12)) is None
    assert Viewer._position_shift((0, 4, 8), (0, 4, 8)) is None
    assert Viewer._position_shift((0, 4), (100, 104)) is None
    assert Viewer._position_shift((), (0,)) is None
    assert Viewer._overlap_shift(("x",) * 5, ("x",) * 5) == 1  # why text alone is not enough


@needs_native
def test_native_highlight_limits_and_encoding(tmp_path):
    path = tmp_path / "a.js"
    path.write_bytes(b"const a = 1; // x\n")
    reader = native.FileReader(str(path))
    spans = syntax.SyntaxSpans(*reader.highlight("javascript", syntax.SYNTAX_LIMIT))
    assert spans.line_ranges(0, "const a = 1; // x") == [
        (0, 5, syntax.KEYWORD), (10, 1, syntax.NUMBER), (13, 4, syntax.COMMENT)]
    with pytest.raises(ValueError):
        reader.highlight("javascript", 4)
    with pytest.raises(ValueError):
        reader.highlight("python", syntax.SYNTAX_LIMIT)
    control = native.SaveControl()
    control.cancel()
    assert reader.highlight("javascript", syntax.SYNTAX_LIMIT, control) is None
    invalid = tmp_path / "b.js"
    invalid.write_bytes(b"let a = '\xff';")
    assert native.FileReader(str(invalid)).highlight("javascript", syntax.SYNTAX_LIMIT) is None
    path.write_bytes(b"changed by another program")
    with pytest.raises(OSError):
        reader.highlight("javascript", syntax.SYNTAX_LIMIT)


def coloured_pixels(widget):
    image = QImage(widget.viewport().size(), QImage.Format.Format_ARGB32)
    widget.viewport().render(image)
    count = 0
    for y in range(0, image.height(), 2):
        for x in range(0, image.width(), 2):
            colour = QColor(image.pixel(x, y))
            if colour.hsvSaturation() > 90 and colour.value() > 40:
                count += 1
    return count


@needs_native
def test_read_view_colours_small_source_and_skips_edit_mode(qt_app, tmp_path):
    path = tmp_path / "sample.js"
    path.write_bytes(b"function main() {\n  return 'text' + 42; // done\n}\n" * 20)
    window = Window()
    try:
        window.resize(700, 400)
        window.show()
        window.open_file(str(path))
        wait_for(qt_app, lambda: window.viewer._syntax is not None and window.viewer.lines)
        assert window._syntax_label.isVisible() and window._syntax_label.text() == "JavaScript"
        window.viewer.viewport().repaint()
        assert window.viewer._color_layouts
        assert coloured_pixels(window.viewer) > 20
        window.seek(len("function main() {\n"))
        wait_for(qt_app, lambda: window.viewer.offset == len("function main() {\n"))
        assert window.viewer.line_starts[0] == window.viewer.offset
        window.begin_edit()
        assert window.viewer._syntax is None and window._syntax_label.isHidden()
        wait_for(qt_app, lambda: window._edit_loaded or window.edit_controller.idle())
    finally:
        close(window)
        if window.edit_controller is not None:
            window.edit_controller.wait()


@needs_native
def test_large_or_non_utf8_sources_stay_plain(qt_app, tmp_path):
    big = tmp_path / "big.js"
    with big.open("wb") as stream:
        stream.truncate(syntax.SYNTAX_LIMIT + 1)
    window = Window()
    try:
        window.open_file(str(big))
        wait_for(qt_app, lambda: window.reader is not None)
        assert window._syntax_control is None and window.viewer._syntax is None
        assert "강조 꺼짐" in window._syntax_label.text()
        invalid = tmp_path / "bad.css"
        invalid.write_bytes(b"a { content: '\xff'; }\n" + b"b {}\n" * 40)
        window.open_file(str(invalid), "utf-8")
        wait_for(qt_app, lambda: window.reader is not None and window._syntax_control is None)
        wait_for(qt_app, lambda: "강조 꺼짐" in window._syntax_label.text())
        assert window.viewer._syntax is None
        plain = tmp_path / "notes.txt"
        plain.write_text("const x = 1;\n", encoding="utf-8")
        window.open_file(str(plain))
        wait_for(qt_app, lambda: window.reader is not None)
        assert window._syntax_label.isHidden() and window.viewer._syntax is None
    finally:
        close(window)


def test_tab_stops_follow_setting_in_read_and_edit_views(qt_app):
    settings = fs.font_settings()
    viewer = Viewer()
    canvas = EditCanvas()
    try:
        space = QFontMetrics(viewer.font(), viewer).horizontalAdvance(" ")
        metrics = viewer._metrics
        width_x = metrics.horizontalAdvance("x")
        assert settings.tab_width() == fs.DEFAULT_TAB_WIDTH == 4
        assert abs(viewer._line_width("\tx") - (4 * space + width_x)) <= 2
        # Qt's default stop (80 px) no longer applies.
        assert viewer._line_width("\tx") < metrics.horizontalAdvance("\tx")
        assert viewer.set_tab_width(8) and canvas.set_tab_width(8)
        assert not viewer.set_tab_width(8)
        assert settings.set_tab_width(8)
        assert abs(viewer._line_width("\tx") - (8 * space + width_x)) <= 2
        option = tab_text_option(canvas, 8)
        assert option.tabStopDistance() == pytest.approx(8 * QFontMetrics(canvas.font(), canvas)
                                                         .horizontalAdvance(" "), abs=1)
        assert not settings.set_tab_width(8)
        with pytest.raises(ValueError):
            settings.set_tab_width(0)
    finally:
        viewer.deleteLater()
        canvas.deleteLater()


def test_tab_width_is_saved_and_invalid_values_fall_back(qt_app):
    settings = fs.FontSettings()
    assert settings.set_tab_width(2)
    assert settings.save()
    assert fs.FontSettings().tab_width() == 2
    raw = settings._settings()
    raw.setValue("view/tab_width", "wide")
    raw.sync()
    loaded = fs.FontSettings()
    assert loaded.tab_width() == fs.DEFAULT_TAB_WIDTH
    assert "tab_width" in loaded.load_problems


def test_tab_width_menu_updates_open_views(qt_app):
    window = EditorWindow()
    session = Window()
    try:
        assert window.tab_width_actions[4].isChecked()
        window.tab_width_actions[8].trigger()
        assert fs.font_settings().tab_width() == 8
        assert session.viewer.tab_width == 8
        assert window.tab_width_actions[8].isChecked()
        fs.font_settings().set_tab_width(2)
        assert window.tab_width_actions[2].isChecked() and session.viewer.tab_width == 2
    finally:
        close(session)
        window.close()
        window._registration_pool.shutdown(wait=True)


@needs_native
def test_markdown_preview_toggle_limits_and_font(qt_app, tmp_path):
    picture = tmp_path / "pic.png"
    image = QImage(8, 8, QImage.Format.Format_RGB32)
    image.fill(0xff0000)
    assert image.save(str(picture))
    path = tmp_path / "README.md"
    path.write_text(f"# Title\n\nSome *text* and `code`.\n\n- item\n\n![pic]({picture.as_uri()})\n", encoding="utf-8")
    window = Window()
    try:
        window.resize(700, 400)
        window.show()
        window.open_file(str(path))
        wait_for(qt_app, lambda: window.reader is not None)
        assert window.toggle_markdown_preview()
        wait_for(qt_app, lambda: window._markdown_view is not None)
        view = window._markdown_view
        assert view.geometry() == window.viewer.rect()
        assert "Title" in view.toPlainText() and "item" in view.toPlainText()
        assert view.document().defaultFont() == window.viewer.font()
        # Images are never read from disk; returning None would let Qt load it.
        resource = view.document().resource(QTextDocument.ResourceType.ImageResource.value, QUrl(picture.as_uri()))
        assert isinstance(resource, QImage) and resource.isNull()
        # Ctrl+wheel changes the shared font, which the preview follows.
        before = fs.font_settings().point_size()
        fs.font_settings().wheel.reset()
        QApplication.sendEvent(view.viewport(), QWheelEvent(
            QPointF(10, 10), QPointF(10, 10), QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False))
        assert fs.font_settings().point_size() == before + 1
        assert view.document().defaultFont().pointSize() == before + 1
        window.resize(640, 380)
        qt_app.processEvents()
        assert view.geometry() == window.viewer.rect()
        assert not window.toggle_markdown_preview()
        assert window._markdown_view is None and not window.markdown_preview_active()
        big = tmp_path / "big.md"
        big.write_bytes(b"x\n" * (syntax.MARKDOWN_PREVIEW_LIMIT // 2 + 1))
        window.open_file(str(big))
        wait_for(qt_app, lambda: window.reader is not None)
        assert not window.toggle_markdown_preview()
        assert "1 MiB" in window.statusBar().currentMessage()
        text = tmp_path / "a.txt"
        text.write_text("# not markdown", encoding="utf-8")
        window.open_file(str(text))
        wait_for(qt_app, lambda: window.reader is not None)
        assert not window.toggle_markdown_preview()
    finally:
        close(window)


@pytest.mark.parametrize("dimensions", ['width="88"', 'height="88"', 'width="99999" height="99999"'])
def test_blocked_markdown_image_keeps_following_heading_visible(qt_app, dimensions):
    from gavi_desktop.markdown_preview import MarkdownPreview

    view = MarkdownPreview()
    view.resize(480, 320)
    try:
        view.set_markdown(
            f'<div><img src="icon.png" alt="Project icon" {dimensions} /></div>\n\n# Heading\n',
            fs.default_font(),
        )
        view.show()
        qt_app.processEvents()
        document = view.document()
        heading = document.find("Heading")
        assert not heading.isNull()
        assert document.begin().begin().fragment().charFormat().isImageFormat()
        assert view.viewport().rect().contains(view.cursorRect(heading))
        assert view.horizontalScrollBar().maximum() == view.verticalScrollBar().maximum() == 0
        resource = document.resource(QTextDocument.ResourceType.ImageResource.value, QUrl("icon.png"))
        assert isinstance(resource, QImage) and resource.isNull()
    finally:
        view.close()


@needs_native
def test_markdown_preview_closes_on_edit_and_open(qt_app, tmp_path):
    path = tmp_path / "doc.markdown"
    path.write_text("## Head\n", encoding="utf-8")
    window = Window()
    try:
        window.open_file(str(path))
        wait_for(qt_app, lambda: window.reader is not None)
        window.toggle_markdown_preview()
        # A new open before the text arrives drops the stale preview.
        window.open_file(str(path))
        wait_for(qt_app, lambda: window.reader is not None)
        qt_app.processEvents()
        assert window._markdown_view is None and not window._markdown_pending
        window.toggle_markdown_preview()
        wait_for(qt_app, lambda: window._markdown_view is not None)
        window.begin_edit()
        assert window._markdown_view is None
    finally:
        close(window)
        if window.edit_controller is not None:
            window.edit_controller.wait()


def test_edit_syntax_follows_single_replacements():
    # "aa\nbb\ncc": spans on every line; insert 2 bytes at 3 (start of "bb").
    data = [(0, 2), (3, 5), (6, 8)]
    spans = syntax.SyntaxSpans(b"".join(s.to_bytes(4, "little") for s, _ in data),
                               b"".join(e.to_bytes(4, "little") for _, e in data),
                               bytes((syntax.KEYWORD, syntax.STRING, syntax.NUMBER)))
    state = syntax.EditSyntax(spans, 7)
    assert state.line_ranges(3, "bb") == [(0, 2, syntax.STRING)]
    state.follow(8, (7, 3, 2))
    assert state.current == 8 and state.valid
    assert state.line_ranges(0, "aa") == [(0, 2, syntax.KEYWORD)]  # before the edit
    assert state.line_ranges(3, "xxbb") is None  # contains the edit: plain until refreshed
    assert state.line_ranges(8, "cc") == [(0, 2, syntax.NUMBER)]  # shifted by the size change
    state.follow(8, None)  # same revision: no change
    assert state.valid
    state.follow(9, None)  # undo or another change without a recorded replacement
    assert not state.valid and state.line_ranges(0, "aa") is None


@needs_native
def test_native_document_highlight_reports_revision(tmp_path):
    path = tmp_path / "doc.css"
    path.write_bytes(b"a { color: red; }\n")
    document = native.EditableDocument(path)
    revision, starts, ends, kinds = document.highlight("css", syntax.SYNTAX_LIMIT)
    assert revision == document.revision
    assert syntax.SyntaxSpans(starts, ends, kinds).line_ranges(0, "a { color: red; }")[0] == (0, 1, syntax.TAG)
    document.replace(0, 0, b"p ")
    revision2, *_ = document.highlight("css", syntax.SYNTAX_LIMIT)
    assert revision2 == document.revision != revision
    with pytest.raises(ValueError):
        document.highlight("css", 4)
    document.replace(0, 0, b"\xff")
    assert document.highlight("css", syntax.SYNTAX_LIMIT) is None


def edit_window(qt_app, path):
    window = Window()
    window.resize(700, 400)
    window.show()
    window.open_file(str(path))
    wait_for(qt_app, lambda: window.reader is not None)
    assert window.begin_edit()
    wait_for(qt_app, lambda: window._edit_loaded and window.edit_canvas.isEnabled())
    return window


def close_edit(window):
    close(window)
    if window.edit_controller is not None:
        window.edit_controller.close()
        window.edit_controller.wait()


def canvas_coloured(window):
    canvas = window.edit_canvas
    state = canvas._syntax
    return state is not None and state.valid and state.current == canvas.page.revision


@needs_native
def test_edit_mode_colours_follow_typing(qt_app, tmp_path):
    path = tmp_path / "main.js"
    path.write_bytes(b"const a = 1;\nfunction f() { return 'x'; }\n" * 30)
    window = edit_window(qt_app, path)
    try:
        wait_for(qt_app, lambda: canvas_coloured(window))
        assert window._syntax_label.isVisible() and window._syntax_label.text() == "JavaScript"
        window.edit_canvas.viewport().repaint()
        assert coloured_pixels(window.edit_canvas) > 20
        for character in "let ":
            window._edit_command("insert", character)
            # Every displayed revision keeps colours on the lines the edit did not touch.
        wait_for(qt_app, lambda: window.edit_canvas.page.lines[0].text.startswith("let const"))
        wait_for(qt_app, lambda: canvas_coloured(window)
                 and window._edit_syntax.revision == window.edit_canvas.page.revision)
        ranges = window._edit_syntax.line_ranges(0, window.edit_canvas.page.lines[0].text)
        assert ranges[0] == (0, 3, syntax.KEYWORD) and ranges[1] == (4, 5, syntax.KEYWORD)
        window._edit_command("undo", False)
        wait_for(qt_app, lambda: canvas_coloured(window)
                 and window._edit_syntax.revision == window.edit_canvas.page.revision
                 and window.edit_canvas.page.lines[0].text.startswith("letconst"))
    finally:
        close_edit(window)


@needs_native
def test_edit_mode_markdown_preview_shows_unsaved_text(qt_app, tmp_path):
    path = tmp_path / "notes.md"
    path.write_bytes(b"# Saved\n")
    window = edit_window(qt_app, path)
    try:
        window._edit_command("insert", "Unsaved line ")
        wait_for(qt_app, lambda: window.edit_canvas.page.lines[0].text.startswith("Unsaved"))
        assert window.toggle_markdown_preview()
        wait_for(qt_app, lambda: window._markdown_view is not None)
        assert "Unsaved line" in window._markdown_view.toPlainText()
        assert path.read_bytes() == b"# Saved\n"
        assert not window.toggle_markdown_preview()
        assert window.edit_canvas.isVisible()
    finally:
        close_edit(window)


@needs_native
def test_always_edit_mode_tab_is_coloured(qt_app, tmp_path):
    path = tmp_path / "style.css"
    path.write_bytes(b"body { margin: 0; }\n")
    fs.font_settings().set_open_mode("edit")
    window = EditorWindow()
    try:
        window.open_paths([str(path)])
        wait_for(qt_app, lambda: window.current_session() is not None
                 and window.current_session().edit_canvas is not None)
        session = window.current_session()
        wait_for(qt_app, lambda: canvas_coloured(session))
        assert session._syntax_label.text() == "CSS"
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()


def test_toolbar_preview_segment_follows_markdown_tabs(qt_app, tmp_path):
    from PySide6.QtWidgets import QToolBar

    notes = tmp_path / "notes.md"
    notes.write_bytes(b"# Title\n\nbody\n")
    plain = tmp_path / "plain.txt"
    plain.write_bytes(b"# not markdown\n")
    fs.font_settings().set_open_mode("read")
    window = EditorWindow()
    window.resize(900, 400)
    window.show()
    try:
        toolbar = window.findChild(QToolBar, "mainToolbar")
        preview_button = toolbar.widgetForAction(window.markdown_action)
        table_button = toolbar.widgetForAction(window._table_action)
        text_button = toolbar.widgetForAction(window._text_action)
        assert preview_button.property("segPos") == "right"
        assert window.markdown_action.iconText() == "미리보기"
        assert not text_button.isVisible() and not table_button.isVisible() and not preview_button.isVisible()
        window.open_paths([str(plain)])
        wait_for(qt_app, lambda: window.current_session() is not None and window.current_session().first_page)
        assert not window.markdown_action.isEnabled()
        assert not text_button.isVisible() and not table_button.isVisible() and not preview_button.isVisible()
        window.open_paths([str(notes)])
        wait_for(qt_app, lambda: window.current_session().path == str(notes)
                 and window.current_session().first_page
                 and window.current_session()._markdown_view is not None)
        session = window.current_session()
        assert window.markdown_action.isEnabled() and window.markdown_action.isChecked()
        assert text_button.isVisible() and preview_button.isVisible() and not table_button.isVisible()
        assert text_button.property("segPos") == "left" and preview_button.property("segPos") == "right"
        assert preview_button.property("segActive") is True
        assert text_button.property("segActive") is False
        window._text_action.trigger()
        assert session._markdown_view is None
        assert text_button.property("segActive") is True
        assert preview_button.property("segActive") is False
        window.markdown_action.trigger()
        wait_for(qt_app, lambda: session._markdown_view is not None)
        assert preview_button.property("segActive") is True
        assert text_button.property("segActive") is False
        assert window.markdown_action.isChecked()
        window._text_action.trigger()
        assert session._markdown_view is None
        # Switching to the plain tab disables and hides the mode segment again.
        window.tabs.setCurrentIndex(0)
        assert not window.markdown_action.isEnabled()
        assert not text_button.isVisible() and not table_button.isVisible() and not preview_button.isVisible()
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@needs_native
def test_oversized_markdown_opens_in_text_view_without_warning(qt_app, tmp_path):
    big = tmp_path / "big.md"
    big.write_bytes(b"# Title\n" + b"x\n" * (syntax.MARKDOWN_PREVIEW_LIMIT // 2 + 1))
    fs.font_settings().set_open_mode("read")
    window = EditorWindow()
    window.resize(900, 400)
    window.show()
    try:
        window.open_paths([str(big)])
        wait_for(qt_app, lambda: window.current_session() is not None and window.current_session().first_page)
        qt_app.processEvents()
        session = window.current_session()
        assert not session.markdown_preview_active()
        assert not window.markdown_action.isChecked()
        assert window.markdown_action.isEnabled()
        assert "1 MiB" not in session.statusBar().currentMessage()
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)


@needs_native
@pytest.mark.parametrize("open_mode", ("read", "edit"))
def test_markdown_preview_split_hides_underlying_view_and_restores(qt_app, tmp_path, open_mode):
    if open_mode == "edit" and not hasattr(native, "EditableDocument"):
        pytest.skip("editable native extension not built")
    md_path = tmp_path / "notes.md"
    md_path.write_bytes(b"# Heading\n\nSome paragraph text.\n")
    other_path = tmp_path / "other.md"
    other_path.write_bytes(b"# Other\n\nSecond tab.\n")
    fs.font_settings().set_open_mode(open_mode)
    window = EditorWindow()
    window.resize(960, 540)
    window.show()
    try:
        window.open_paths([str(md_path)])
        wait_for(qt_app, lambda: window.current_session() is not None
                 and window.current_session().path == str(md_path)
                 and window.current_session().first_page
                 and (open_mode == "read" or window.current_session()._edit_loaded)
                 and window.current_session()._markdown_view is not None)
        session = window.current_session()
        qt_app.processEvents()

        def assert_preview_state():
            view = session._markdown_view
            assert view is not None
            assert view.isVisible()
            assert view.geometry() == session.viewer.rect()
            assert view.testAttribute(Qt.WidgetAttribute.WA_StyledBackground) is True
            assert session.viewer.viewport().isHidden() is True
            assert session.viewer.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            assert session.viewer.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            if session.edit_canvas is not None:
                assert not session.edit_canvas.hasFocus()
            assert not session.viewer.hasFocus()

        assert_preview_state()

        # 1-tab split keeps the tab in the left pane and resizes cleanly.
        window.set_split(True)
        qt_app.processEvents()
        assert window.tabs_of(session) is window.tabs
        assert_preview_state()

        window.set_split(False)
        qt_app.processEvents()
        assert window.tabs_of(session) is window.tabs
        assert_preview_state()

        # 2-tab split moves the active markdown preview tab to split_tabs and back.
        window.open_paths([str(other_path)])
        wait_for(qt_app, lambda: window.current_session() is not None
                 and window.current_session().path == str(other_path)
                 and window.current_session().first_page)
        window.tabs.setCurrentWidget(session)
        qt_app.processEvents()
        window.set_split(True)
        qt_app.processEvents()
        assert window.tabs_of(session) is window.split_tabs
        assert_preview_state()

        window.set_split(False)
        qt_app.processEvents()
        assert window.tabs_of(session) is window.tabs
        assert_preview_state()

        # Closing preview restores the underlying viewer/canvas and scrollbar policies.
        assert not session.toggle_markdown_preview()
        qt_app.processEvents()
        assert session._markdown_view is None
        assert session.viewer.viewport().isHidden() is False
        if open_mode == "read":
            assert session.viewer.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
            assert session.viewer.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
        else:
            assert session.viewer.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            assert session.viewer.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            assert session.edit_canvas.geometry() == session.viewer.viewport().rect()
    finally:
        window.close()
        window._registration_pool.shutdown(wait=True)
        for pane in window._retired:
            pane.pool.shutdown(wait=True)
            if pane.edit_controller is not None:
                pane.edit_controller.wait()
