"""Prototype cost of syntax highlighting and Markdown preview by file size.

Nothing measured here ships yet. The script compares candidate approaches
before a size cap is chosen; every case runs in a fresh child process so
memory and caches do not leak between cases. JSON goes to stdout.
"""
import argparse
import json
import math
import os
import platform
import re
import statistics
import subprocess
import sys
import tempfile
import time
from collections import OrderedDict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
# Measure with the default editor font, never the user's saved preference.
os.environ["GAVI_EDITOR_CONFIG_DIR"] = str(Path(tempfile.gettempdir()) / "gavi-syntax-preview-config")
sys.path.insert(0, str(ROOT / "desktop" / "src"))

KINDS = ("js", "html", "md")
SIZE_CASES = ("lex", "plain_widget", "highlight_widget", "md_preview", "full_spans", "process_spans")
DEFAULT_CASES = ("lex", "plain_widget", "highlight_widget", "md_preview", "paint")
VIEWPORT = (942, 641)
SCROLL_FRAMES = 100
SCROLL_STEP_LINES = 3
LAYOUT_CACHE = 512

# "@I@" is the block number, "@H@" hex, "@M@" a small number. Templates are
# plain strings so JS "${...}" and Markdown fences stay literal.
JS_HEAD = "'use strict';\nimport { Base } from './base.js';\n\n"
JS_BLOCK = r"""/**
 * Module @I@: 합계를 계산합니다.
 * Multi-line block comment.
 */
export function compute@I@(items, options = {}) {
  const total = items.reduce((sum, item) => sum + item.value * @M@, 0);
  const label = `Result ${total} for module @I@`; // 한국어 주석
  if (options.verbose && total > @I@) {
    console.log("value:", total, 'ok', /\d+\.\d*/g.test(label));
  }
  return { id: @I@, total, label, tags: ["a@I@", "b", "c"] };
}
const multi@I@ = `line one
line two ${1 + @I@}
line three`;
class Widget@I@ extends Base {
  constructor(name) { super(name); this.count = 0x@H@; }
  async load(url) { const res = await fetch(url); return res.json(); }
}

"""
HTML_HEAD = ('<!DOCTYPE html>\n<html lang="ko">\n<head><meta charset="utf-8"><title>Bench</title></head>\n'
             "<body>\n")
HTML_BLOCK = """<!-- section @I@ comment
     spanning two lines -->
<section class="card card-@I@" id="s@I@" data-index="@I@">
  <h2 title="Heading @I@">Heading &amp; title @I@</h2>
  <p>Paragraph with <a href="https://example.com/@I@">link</a>, <strong>bold</strong> and <em>em</em> 한국어 문장 @I@.</p>
  <ul><li>One</li><li>Two @I@</li></ul>
  <img src="img/@I@.png" alt="image @I@">
</section>
"""
HTML_EVERY_10 = """<script>
  window.data@I@ = { id: @I@, name: "item @I@" };
  function handler@I@(event) { /* block */ return event.target.value * 2; }
</script>
<style>
  .card-@I@ { color: #@C@; margin: @M@px 0; }
</style>
"""
MD_HEAD = "# Benchmark document\n\nGenerated Markdown for preview cost.\n\n"
MD_BLOCK = """## Section @I@

Paragraph @I@ with **bold**, *italic*, `inline code`, and a [link](https://example.com/@I@). 한국어 문장도 포함합니다 @I@.

- item one
- item two with [reference][r@I@]
  - nested item @M@
1. ordered
2. list

> quote line @I@
> continues here

```js
function f@I@() { return @I@; }
```

| col a | col b | col c |
|---|---|---|
| @I@ | value | 한글 |

[r@I@]: https://example.com/ref/@I@

"""


def fill(template, i):
    return (template.replace("@I@", str(i)).replace("@H@", f"{i:x}")
            .replace("@M@", str(i % 7)).replace("@C@", f"{(i * 2654435761) & 0xFFFFFF:06x}"))


def generate(kind, size, path):
    head, tail = {"js": (JS_HEAD, ""), "html": (HTML_HEAD, "</body>\n</html>\n"), "md": (MD_HEAD, "")}[kind]
    with path.open("wb") as stream:
        written = stream.write(head.encode("utf-8"))
        i = 0
        while written < size:
            if kind == "js":
                block = fill(JS_BLOCK, i)
            elif kind == "html":
                block = fill(HTML_BLOCK, i) + (fill(HTML_EVERY_10, i) if i % 10 == 0 else "")
            else:
                block = fill(MD_BLOCK, i)
            written += stream.write(block.encode("utf-8"))
            i += 1
        stream.write(tail.encode("utf-8"))


def memory():
    """Return the current and peak working set in bytes (Windows only)."""
    if sys.platform != "win32":
        return None, None
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return counters.WorkingSetSize, counters.PeakWorkingSetSize


def summary(values):
    if not values:
        return {"count": 0, "mean_ms": None, "p95_ms": None, "p99_ms": None}
    ordered = sorted(values)
    return {"count": len(values), "mean_ms": statistics.mean(values),
            "p95_ms": ordered[math.ceil(len(values) * .95) - 1],
            "p99_ms": ordered[math.ceil(len(values) * .99) - 1]}


def ms_since(start):
    return (time.perf_counter() - start) * 1000


def read_text(path):
    start = time.perf_counter()
    text = path.read_text(encoding="utf-8")
    if any(ord(char) > 0xFFFF for char in text):
        # Regex and Pygments offsets are code points; Qt formats use UTF-16.
        raise RuntimeError("prototype offsets assume BMP-only text")
    return text, ms_since(start)


def pygments_lexer(kind):
    from pygments.lexers import HtmlLexer, JavascriptLexer, MarkdownLexer

    return {"js": JavascriptLexer, "html": HtmlLexer, "md": MarkdownLexer}[kind]()


def warm_lexer(kind, text):
    """Import Pygments and compile lazily built (also nested) lexers outside timings."""
    start = time.perf_counter()
    lexer = pygments_lexer(kind)
    sum(1 for _ in lexer.get_tokens_unprocessed(text[:20000]))
    return lexer, ms_since(start)


# --- child cases --------------------------------------------------------------

def case_lex(kind, path):
    """Whole-file Pygments pass: an upper bound for a Python background state scan."""
    text, read_ms = read_text(path)
    lexer, warm_ms = warm_lexer(kind, text)
    before, _ = memory()
    start = time.perf_counter()
    tokens = sum(1 for _ in lexer.get_tokens_unprocessed(text))
    elapsed = ms_since(start)
    after, peak = memory()
    return {"read_ms": read_ms, "warm_ms": warm_ms, "lex_ms": elapsed, "tokens": tokens,
            "lines": text.count("\n") + 1,
            "mib_per_s": path.stat().st_size / 1048576 / (elapsed / 1000) if elapsed else None,
            "working_set_delta": after - before if before is not None else None, "peak_working_set": peak}


def color_formats():
    from PySide6.QtGui import QColor, QFont, QTextCharFormat

    def fmt(color, bold=False, italic=False):
        item = QTextCharFormat()
        item.setForeground(QColor(color))
        if bold:
            item.setFontWeight(QFont.Weight.Bold)
        if italic:
            item.setFontItalic(True)
        return item

    return {"keyword": fmt("#0000c0", bold=True), "string": fmt("#a31515"), "comment": fmt("#008000", italic=True),
            "number": fmt("#098658"), "function": fmt("#795e26"), "tag": fmt("#800000"),
            "attribute": fmt("#e50000"), "heading": fmt("#0451a5", bold=True), "emphasis": fmt("#6f42c1"),
            "code": fmt("#a31515")}


REGEX_RULES = {
    "js": [
        (r"\b(?:const|let|var|function|return|if|else|class|extends|async|await|export|import|new|this|for|while)\b",
         "keyword"),
        (r"\b[A-Za-z_]\w*(?=\()", "function"),
        (r"\b(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?)\b", "number"),
        (r"\"[^\"\\]*(?:\\.[^\"\\]*)*\"|'[^'\\]*(?:\\.[^'\\]*)*'|`[^`]*`", "string"),
        (r"//[^\n]*", "comment"),
    ],
    "html": [
        (r"</?[A-Za-z][\w-]*|/?>", "tag"),
        (r"\b[\w-]+(?==)", "attribute"),
        (r"\"[^\"]*\"", "string"),
        (r"&\w+;", "keyword"),
    ],
    "md": [
        (r"^#{1,6} .*", "heading"),
        (r"\*\*[^*]+\*\*|(?<!\*)\*[^*]+\*(?!\*)", "emphasis"),
        (r"`[^`]+`", "code"),
        (r"\[[^\]]+\]\([^)]*\)|\[[^\]]+\]\[[^\]]*\]", "function"),
        (r"^\s*(?:[-*+]|\d+\.)\s|^>", "keyword"),
    ],
}
# Multi-line constructs whose state crosses lines: (start, end, format key).
REGEX_MULTILINE = {"js": (r"/\*", r"\*/", "comment"), "html": (r"<!--", r"-->", "comment"),
                   "md": (r"^```", r"^```", "code")}


def make_highlighter(kind, document):
    from PySide6.QtGui import QSyntaxHighlighter

    formats = color_formats()

    class RegexHighlighter(QSyntaxHighlighter):
        """Typical hand-written Python highlighter: per-block regexes plus block state."""

        def __init__(self, doc):
            self.rules = [(re.compile(pattern), formats[key]) for pattern, key in REGEX_RULES[kind]]
            start, end, key = REGEX_MULTILINE[kind]
            self.start_re, self.end_re, self.multi_format = re.compile(start), re.compile(end), formats[key]
            self.calls = 0
            super().__init__(doc)

        def highlightBlock(self, text):
            self.calls += 1
            for regex, char_format in self.rules:
                for match in regex.finditer(text):
                    self.setFormat(match.start(), match.end() - match.start(), char_format)
            self.setCurrentBlockState(0)
            if self.previousBlockState() == 1:
                start, skip = 0, 0
            else:
                match = self.start_re.search(text)
                start, skip = (match.start(), match.end() - match.start()) if match else (-1, 0)
            while start >= 0:
                end = self.end_re.search(text, start + skip)
                if end is None:
                    self.setCurrentBlockState(1)
                    self.setFormat(start, len(text) - start, self.multi_format)
                    break
                self.setFormat(start, end.end() - start, self.multi_format)
                match = self.start_re.search(text, end.end())
                start, skip = (match.start(), match.end() - match.start()) if match else (-1, 0)

    return RegexHighlighter(document)


def render_stats(app, viewport, bar, image, step_px):
    """Paint the viewport at top, end and while scrolling from the middle."""
    def paint():
        start = time.perf_counter()
        viewport.render(image)
        return ms_since(start)

    bar.setValue(0)
    app.processEvents()
    top_ms = paint()
    start = time.perf_counter()
    bar.setValue(bar.maximum())
    app.processEvents()
    end_ms = ms_since(start) + paint()
    bar.setValue(bar.maximum() // 2)
    app.processEvents()
    paint()
    samples = []
    for _ in range(SCROLL_FRAMES):
        start = time.perf_counter()
        bar.setValue(min(bar.maximum(), bar.value() + step_px))
        app.processEvents()
        viewport.render(image)
        samples.append(ms_since(start))
    return {"first_paint_ms": top_ms, "jump_end_ms": end_ms, "scroll": summary(samples),
            "scroll_maximum": bar.maximum()}


def resize_cost(app, widget, image, layout=None):
    """Narrow the widget (as a window resize or font change would) and repaint."""
    start = time.perf_counter()
    widget.resize(VIEWPORT[0] - 120, VIEWPORT[1])
    app.processEvents()
    if layout is not None:
        layout.documentSize()
    widget.viewport().render(image)
    return ms_since(start)


def case_widget(kind, path, highlight):
    """Whole file inside QPlainTextEdit (the simple Qt approach), optionally highlighted."""
    from gavi_desktop.font_settings import default_font
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication, QPlainTextEdit

    app = QApplication([])
    text, read_ms = read_text(path)
    editor = QPlainTextEdit()
    editor.setReadOnly(True)
    editor.setFont(default_font())
    editor.resize(*VIEWPORT)
    editor.show()
    app.processEvents()
    before, _ = memory()
    highlighter = make_highlighter(kind, editor.document()) if highlight else None
    app.processEvents()
    start = time.perf_counter()
    editor.setPlainText(text)
    set_ms = ms_since(start)
    start = time.perf_counter()
    app.processEvents()
    settle_ms = ms_since(start)
    image = QImage(editor.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
    # QPlainTextEdit scrolls by lines, not pixels.
    paints = render_stats(app, editor.viewport(), editor.verticalScrollBar(), image, SCROLL_STEP_LINES)
    paints["resize_ms"] = resize_cost(app, editor, image)
    after, peak = memory()
    return {"read_ms": read_ms, "set_text_ms": set_ms, "settle_ms": settle_ms,
            "blocks": editor.document().blockCount(), "highlight_calls": highlighter.calls if highlighter else None,
            "working_set_delta": after - before if before is not None else None, "peak_working_set": peak,
            **paints}


def case_md_preview(path):
    """Markdown parsed by Qt (md4c) into QTextBrowser; the document is laid out whole."""
    from gavi_desktop.font_settings import default_font
    from PySide6.QtGui import QFontMetrics, QImage, QTextDocument
    from PySide6.QtWidgets import QApplication, QTextBrowser

    app = QApplication([])
    text, read_ms = read_text(path)
    font = default_font()
    browser = QTextBrowser()
    browser.setOpenLinks(False)
    browser.setFont(font)
    browser.resize(*VIEWPORT)
    browser.show()
    app.processEvents()
    before, _ = memory()
    start = time.perf_counter()
    document = QTextDocument()
    document.setDefaultFont(font)
    document.setMarkdown(text)
    parse_ms = ms_since(start)
    start = time.perf_counter()
    browser.setDocument(document)
    app.processEvents()
    attach_ms = ms_since(start)
    start = time.perf_counter()
    size = document.documentLayout().documentSize()
    layout_ms = ms_since(start)
    image = QImage(browser.viewport().size(), QImage.Format.Format_ARGB32_Premultiplied)
    step_px = SCROLL_STEP_LINES * QFontMetrics(font).lineSpacing()
    paints = render_stats(app, browser.viewport(), browser.verticalScrollBar(), image, step_px)
    paints["resize_ms"] = resize_cost(app, browser, image, document.documentLayout())
    # Ctrl+wheel zoom changes the font, which relays the whole document out.
    height_before_zoom = document.documentLayout().documentSize().height()
    start = time.perf_counter()
    browser.zoomIn(1)
    app.processEvents()
    zoomed = document.documentLayout().documentSize().height()
    browser.viewport().render(image)
    paints["zoom_ms"] = ms_since(start)
    paints["zoom_height_px"] = [height_before_zoom, zoomed]
    after, peak = memory()
    return {"read_ms": read_ms, "parse_ms": parse_ms, "attach_ms": attach_ms, "layout_ms": layout_ms,
            "blocks": document.blockCount(), "document_height_px": size.height(),
            "working_set_delta": after - before if before is not None else None, "peak_working_set": peak,
            **paints}


def token_key(ttype):
    from pygments.token import Comment, Generic, Keyword, Literal, Name, String

    for parent, key in ((Comment, "comment"), (String, "string"), (Keyword, "keyword"),
                        (Literal.Number, "number"), (Name.Tag, "tag"), (Name.Attribute, "attribute"),
                        (Name.Function, "function"), (Generic.Heading, "heading"), (Generic.Subheading, "heading"),
                        (Generic.Strong, "emphasis"), (Generic.Emph, "emphasis"), (Literal, "code")):
        if ttype in parent:
            return key
    return None


COLOR_KEYS = ("keyword", "string", "comment", "number", "function", "tag", "attribute", "heading", "emphasis",
              "code")


def build_flat_spans(kind, text, should_stop=None):
    """Lex the whole text into compact arrays a capped-size viewer could keep.

    ``line_first[n]`` is the index of line n's first span; ``spans`` holds
    (column, length, colour id) triples. Returns (line_first, spans, chars)
    where chars is how far lexing got before ``should_stop`` returned true.
    """
    from array import array

    key_ids = {key: number for number, key in enumerate(COLOR_KEYS)}
    ids = {}
    line_first = array("I", [0])
    spans = array("I")
    line_start = 0
    reached = 0
    for count, (index, ttype, value) in enumerate(pygments_lexer(kind).get_tokens_unprocessed(text)):
        if should_stop is not None and not count & 4095 and should_stop():
            return line_first, spans, index
        kid = ids.get(ttype)
        if kid is None:
            key = token_key(ttype)
            kid = ids[ttype] = key_ids[key] if key is not None else -1
        position = index
        for number, part in enumerate(value.split("\n")):
            if number:
                position += 1
                line_start = position
                line_first.append(len(spans) // 3)
            if part and kid >= 0:
                column = position - line_start
                if (len(spans) > line_first[-1] * 3 and spans[-1] == kid
                        and spans[-3] + spans[-2] == column):
                    spans[-2] += len(part)
                else:
                    spans.extend((column, len(part), kid))
            position += len(part)
        reached = position
    return line_first, spans, reached


def case_full_spans(kind, path):
    """Whole-file spans on the current thread: the background job's own cost."""
    text, read_ms = read_text(path)
    warm_lexer(kind, text)
    before, _ = memory()
    start = time.perf_counter()
    line_first, spans, chars = build_flat_spans(kind, text)
    elapsed = ms_since(start)
    after, peak = memory()
    if chars != len(text) or len(line_first) != text.count("\n") + 1:
        raise RuntimeError("span builder lost characters or lines")
    stored = line_first.itemsize * len(line_first) + spans.itemsize * len(spans)
    return {"read_ms": read_ms, "spans_ms": elapsed, "lines": len(line_first), "spans": len(spans) // 3,
            "stored_bytes": stored, "mib_per_s": path.stat().st_size / 1048576 / (elapsed / 1000),
            "working_set_delta": after - before if before is not None else None, "peak_working_set": peak}


def spans_process_worker(kind, path, connection):
    started = time.perf_counter()
    text, _ = read_text(Path(path))
    line_first, spans, _ = build_flat_spans(kind, text)
    connection.send_bytes(line_first.tobytes())
    connection.send_bytes(spans.tobytes())
    connection.send(ms_since(started))
    connection.close()


def case_process_spans(kind, path):
    """Spans built in a spawned process (no GIL sharing) and copied back to the UI process."""
    import multiprocessing
    from array import array

    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    start = time.perf_counter()
    process = context.Process(target=spans_process_worker, args=(kind, str(path), sender))
    process.start()
    sender.close()
    first = receiver.recv_bytes()
    received = time.perf_counter()
    rest = receiver.recv_bytes()
    worker_ms = receiver.recv()
    unpack = time.perf_counter()
    line_first, spans = array("I"), array("I")
    line_first.frombytes(first)
    spans.frombytes(rest)
    unpack_ms = ms_since(unpack)
    total_ms = ms_since(start)
    process.join(30)
    return {"total_ms": total_ms, "worker_ms": worker_ms, "first_bytes_ms": (received - start) * 1000,
            "unpack_ms": unpack_ms, "transfer_bytes": len(first) + len(rest), "lines": len(line_first),
            "spans": len(spans) // 3}


def background_lex_loop(kind, path, stop, ready, progress=None):
    """Repeatedly build spans until stopped; ``progress`` collects throughput in a thread."""
    text, _ = read_text(Path(path))
    warm_lexer(kind, text)
    ready.set()
    while not stop.is_set():
        start = time.perf_counter()
        _, _, chars = build_flat_spans(kind, text, stop.is_set)
        if progress is not None:
            progress["chars"] += chars
            progress["seconds"] += time.perf_counter() - start
            progress["passes"] += 1


def case_scroll_background(kind, path, mode, native_path):
    """Real read viewer wheel scroll (scroll_latency.py) while spans are built in the background."""
    import contextlib
    import io
    import threading

    import scroll_latency

    worker = process = None
    progress = {"chars": 0, "seconds": 0.0, "passes": 0}
    if mode == "thread":
        stop, ready = threading.Event(), threading.Event()
        worker = threading.Thread(target=background_lex_loop, args=(kind, path, stop, ready, progress), daemon=True)
        worker.start()
    elif mode == "process":
        import multiprocessing

        context = multiprocessing.get_context("spawn")
        stop, ready = context.Event(), context.Event()
        process = context.Process(target=background_lex_loop, args=(kind, str(path), stop, ready), daemon=True)
        process.start()
    elif mode != "none":
        raise ValueError(mode)
    if mode != "none" and not ready.wait(120):
        raise RuntimeError("background lexer did not start")
    argv = sys.argv
    sys.argv = ["scroll_latency.py"] + (["--native-path", native_path] if native_path else [])
    output = io.StringIO()
    try:
        with contextlib.redirect_stdout(output):
            scroll_latency.main()
        still_running = (worker is not None and worker.is_alive()) or (process is not None and process.is_alive())
    finally:
        sys.argv = argv
        if mode != "none":
            stop.set()
        if worker is not None:
            worker.join(30)
        if process is not None:
            process.join(30)
    result = json.loads(output.getvalue())
    measured = result["measurements"]
    keys = ("wheel_send_event_handler_ms", "paint_handler_ms", "oldest_input_to_next_paint_ms",
            "paint_to_paint_interval_ms", "paint_count", "drain_after_last_input_ms", "inputs_without_next_paint")
    return {"mode": mode, "engine": result["environment"]["engine"], "background_alive_at_end": still_running,
            "background_mib_per_s": (progress["chars"] / 1048576 / progress["seconds"]) if progress["seconds"] else None,
            "background_passes": progress["passes"], **{key: measured[key] for key in keys}}


def line_spans(kind, lines):
    """Lex lines from the root state and split tokens into merged per-line spans."""
    spans = [[] for _ in lines]
    text = "\n".join(lines)
    starts = [0]
    for line in lines[:-1]:
        starts.append(starts[-1] + len(line) + 1)
    row = 0
    for index, ttype, value in pygments_lexer(kind).get_tokens_unprocessed(text):
        key = token_key(ttype)
        end = index + len(value)
        while row + 1 < len(starts) and starts[row + 1] <= index:
            row += 1
        position, current = index, row
        while position < end and current < len(lines):
            line_end = starts[current] + len(lines[current])
            stop = min(end, line_end)
            if key is not None and stop > position:
                target = spans[current]
                left = position - starts[current]
                if target and target[-1][2] == key and target[-1][0] + target[-1][1] == left:
                    target[-1] = (target[-1][0], target[-1][1] + stop - position, key)
                else:
                    target.append((left, stop - position, key))
            position = max(stop + 1, position + 1) if stop >= line_end else stop
            if stop >= line_end:
                current += 1
    return spans


def case_paint(kind, path):
    """Viewport-only painting as in the current canvas: plain QStaticText vs coloured QTextLayout."""
    from gavi_desktop.font_settings import default_font
    from gavi_desktop.text_geometry import TEXT_TOP_MARGIN, font_line_height
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QImage, QPainter, QStaticText, QTextLayout
    from PySide6.QtWidgets import QApplication, QWidget

    _app = QApplication([])  # keep the application alive for the case
    font = default_font()
    probe = QWidget()
    probe.setFont(font)
    height = font_line_height(probe)
    visible = VIEWPORT[1] // height + 1
    text, _ = read_text(path)
    lines = text.split("\n")
    middle = len(lines) // 2
    region = lines[middle:middle + SCROLL_FRAMES * SCROLL_STEP_LINES + visible]
    if len(region) < SCROLL_FRAMES * SCROLL_STEP_LINES + visible:
        raise RuntimeError("file too small for the paint case")
    lexer, _ = warm_lexer(kind, text)
    start = time.perf_counter()
    spans = line_spans(kind, region)
    region_lex_ms = ms_since(start)
    jump_lex, step_lex = [], []
    for frame in range(SCROLL_FRAMES):
        first = frame * SCROLL_STEP_LINES
        start = time.perf_counter()
        sum(1 for _ in lexer.get_tokens_unprocessed("\n".join(region[first:first + visible])))
        jump_lex.append(ms_since(start))
        start = time.perf_counter()
        sum(1 for _ in lexer.get_tokens_unprocessed("\n".join(region[first + visible - SCROLL_STEP_LINES:
                                                                      first + visible])))
        step_lex.append(ms_since(start))
    formats = color_formats()
    image = QImage(*VIEWPORT, QImage.Format.Format_ARGB32_Premultiplied)
    pen = QColor("#202020")

    def static_text(row):
        item = QStaticText(region[row])
        item.setTextFormat(Qt.TextFormat.PlainText)
        return item

    def text_layout(row):
        layout = QTextLayout(region[row], font)
        ranges = []
        for left, length, key in spans[row]:
            item = QTextLayout.FormatRange()
            item.start, item.length, item.format = left, length, formats[key]
            ranges.append(item)
        layout.setFormats(ranges)
        layout.beginLayout()
        line = layout.createLine()
        if line.isValid():
            line.setLineWidth(1_000_000_000)
        layout.endLayout()
        return layout

    def run(build, draw, cached):
        cache = OrderedDict()
        samples = []
        for frame in range(SCROLL_FRAMES):
            first = frame * SCROLL_STEP_LINES
            started = time.perf_counter()
            painter = QPainter(image)
            painter.fillRect(image.rect(), QColor("white"))
            painter.setFont(font)
            painter.setPen(pen)
            for offset in range(visible):
                row = first + offset
                item = cache.get(row) if cached else None
                if item is None:
                    item = build(row)
                    if cached:
                        cache[row] = item
                        if len(cache) > LAYOUT_CACHE:
                            cache.popitem(last=False)
                if cached:
                    cache.move_to_end(row)
                draw(painter, offset * height + TEXT_TOP_MARGIN, item)
            painter.end()
            samples.append(ms_since(started))
        return summary(samples)

    def draw_static(painter, y, item):
        painter.drawStaticText(8, y, item)

    def draw_layout(painter, y, item):
        item.draw(painter, QPointF(8, y))

    return {"visible_lines": visible, "line_height": height, "region_lex_ms": region_lex_ms,
            "spans_per_line": statistics.mean(len(item) for item in spans),
            "lex_viewport": summary(jump_lex), "lex_scroll_step": summary(step_lex),
            "plain_cached": run(static_text, draw_static, True),
            "plain_uncached": run(static_text, draw_static, False),
            "color_cached": run(text_layout, draw_layout, True),
            "color_uncached": run(text_layout, draw_layout, False)}


def child(case, kind, path, native_path=None):
    path = Path(path)
    if case == "lex":
        return case_lex(kind, path)
    if case == "plain_widget":
        return case_widget(kind, path, False)
    if case == "highlight_widget":
        return case_widget(kind, path, True)
    if case == "md_preview":
        return case_md_preview(path)
    if case == "paint":
        return case_paint(kind, path)
    if case == "full_spans":
        return case_full_spans(kind, path)
    if case == "process_spans":
        return case_process_spans(kind, path)
    if case == "scroll_bg":
        kind, mode = kind.split(":")
        return case_scroll_background(kind, path, mode, native_path)
    raise ValueError(case)


# --- orchestration ------------------------------------------------------------

def run_child(case, kind, path, timeout, native_path=None):
    command = [sys.executable, str(Path(__file__).resolve()), "--child", case, kind, str(path)]
    if native_path:
        command += ["--native-path", native_path]
    try:
        done = subprocess.run(command, check=False, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"error": f"timeout after {timeout}s"}
    if done.returncode != 0:
        return {"error": (done.stderr or done.stdout).strip()[-2000:]}
    return json.loads(done.stdout.strip().splitlines()[-1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", default="0.25,1,4,16", help="comma-separated MiB")
    parser.add_argument("--kinds", default=",".join(KINDS))
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--paint-size", type=float, default=1, help="MiB file used for the size-independent paint case")
    parser.add_argument("--cases", default=",".join(DEFAULT_CASES),
                        help=f"comma-separated subset of {', '.join(SIZE_CASES + ('paint', 'scroll_bg'))}")
    parser.add_argument("--scroll-kind", default="js", choices=KINDS, help="file lexed during scroll_bg")
    parser.add_argument("--scroll-size", type=float, default=4, help="MiB file lexed during scroll_bg")
    parser.add_argument("--scroll-modes", default="none,thread,process")
    parser.add_argument("--native-path", help="explicit native extension for scroll_bg")
    parser.add_argument("--child", nargs=3, metavar=("CASE", "KIND", "PATH"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.child:
        print(json.dumps(child(*args.child, native_path=args.native_path)))
        return

    import pygments
    import PySide6

    kinds = [kind for kind in args.kinds.split(",") if kind]
    sizes = [float(value) for value in args.sizes.split(",") if value]
    cases = [case for case in args.cases.split(",") if case]
    unknown = set(cases) - set(SIZE_CASES + ("paint", "scroll_bg"))
    if unknown:
        parser.error(f"unknown cases: {', '.join(sorted(unknown))}")
    results = {"conditions": {
        "python": sys.version.split()[0], "pyside6": PySide6.__version__, "pygments": pygments.__version__,
        "platform": platform.platform(), "processor": platform.processor(), "logical_cpus": os.cpu_count(),
        "qpa": "offscreen", "viewport": VIEWPORT, "repeat": args.repeat, "cases": cases,
        "scroll": {"frames": SCROLL_FRAMES, "step_lines": SCROLL_STEP_LINES}}, "files": {}, "runs": []}
    with tempfile.TemporaryDirectory(prefix="gavi-syntax-preview-") as folder:
        wanted = {(kind, mib) for kind in kinds for mib in sizes}
        if "paint" in cases:
            wanted |= {(kind, args.paint_size) for kind in kinds}
        if "scroll_bg" in cases:
            wanted.add((args.scroll_kind, args.scroll_size))
        files = {}
        for kind, mib in sorted(wanted):
            path = Path(folder) / f"bench-{mib:g}MiB.{kind}"
            generate(kind, int(mib * 1048576), path)
            files[(kind, mib)] = path
            results["files"][path.name] = path.stat().st_size

        def record(case, kind, mib, repeat, label, native_path=None):
            result = run_child(case, label, files[(kind, mib)], args.timeout, native_path)
            results["runs"].append({"case": case, "kind": label, "mib": mib, "repeat": repeat, **result})
            print(f"{case} {label} {mib:g}MiB #{repeat}", file=sys.stderr, flush=True)

        for repeat in range(args.repeat):
            for kind in kinds:
                if "paint" in cases:
                    record("paint", kind, args.paint_size, repeat, kind)
                for mib in sizes:
                    for case in SIZE_CASES:
                        if case in cases and (case != "md_preview" or kind == "md"):
                            record(case, kind, mib, repeat, kind)
            if "scroll_bg" in cases:
                for mode in args.scroll_modes.split(","):
                    record("scroll_bg", args.scroll_kind, args.scroll_size, repeat, f"{args.scroll_kind}:{mode}",
                           args.native_path)
    print(json.dumps(results, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
