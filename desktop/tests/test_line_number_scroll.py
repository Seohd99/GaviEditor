"""Line numbers stay visible while the view scrolls (no "…" between pages)."""

import codecs
import os
import re
import sys
import time

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

core = pytest.importorskip("gavi_core")
if not hasattr(core, "EditableDocument"):
    pytest.skip("editable native extension not built", allow_module_level=True)

from gavi_desktop.app import EditorWindow

_NEWLINES = re.compile(rb"\r\n|\r|\n")


def wait_for(app, predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert predicate()


def expected_line(document, offset):
    return len(_NEWLINES.findall(document.read(0, offset))) + 1


def close(window):
    window.close()
    window._registration_pool.shutdown(wait=True)
    for pane in window._retired:
        pane.pool.shutdown(wait=True)
        if pane.edit_controller is not None:
            pane.edit_controller.wait()


@pytest.fixture
def window(monkeypatch):
    monkeypatch.setitem(sys.modules, "gavi_core", core)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Discard)
    app = QApplication.instance() or QApplication([])
    window = EditorWindow()
    window.show()
    yield app, window
    close(window)


def open_edit(app, window, path):
    window.open_file(path)
    wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
    pane = window.tabs.currentWidget()
    assert pane.begin_edit()
    wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
    return pane


def record_edit_tops(pane):
    observed = []
    pane.edit_controller.updated.connect(
        lambda page, *args: observed.append((page.lines[0].offsets[0], pane.edit_canvas.top_line)))
    return observed


def assert_top_matches_document(pane):
    top = pane.edit_canvas.page.lines[0].offsets[0]
    assert pane.edit_canvas.top_line == expected_line(pane.edit_controller.document(), top)


def test_edit_wheel_keeps_line_numbers_on_every_page(tmp_path, window):
    app, window = window
    path = tmp_path / "lines.txt"
    path.write_bytes(b"".join(f"row{i:05d}\r\n".encode() for i in range(3000)))
    pane = open_edit(app, window, path)
    wait_for(app, lambda: pane.edit_canvas.top_line == 1)
    observed = record_edit_tops(pane)
    for _ in range(20):
        pane._edit_command("wheel", 3)
        wait_for(app, lambda: pane.edit_pending == 0)
    for _ in range(7):
        pane._edit_command("wheel", -2)
        wait_for(app, lambda: pane.edit_pending == 0)
    assert observed and all(line is not None for _, line in observed), observed
    assert pane.edit_canvas.top_line == 1 + 60 - 14
    assert pane.edit_canvas.visible_line_labels()[:2] == ("47", "48")
    assert_top_matches_document(pane)


def test_edit_enter_at_bottom_keeps_line_numbers_and_status(tmp_path, window):
    app, window = window
    path = tmp_path / "lines.txt"
    lines = [f"line{i:04d}\n".encode() for i in range(400)]
    path.write_bytes(b"".join(lines))
    pane = open_edit(app, window, path)
    pane._edit_seek(sum(map(len, lines[:200])))
    wait_for(app, lambda: pane.edit_canvas.top_line == 201)
    last = pane.edit_canvas.page.lines[-1]
    pane._edit_select(last.offsets[-1], last.offsets[-1], pane.edit_canvas.page.revision)
    wait_for(app, lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == last.offsets[-1])
    observed = record_edit_tops(pane)
    first_top = pane.edit_canvas.page.lines[0].offsets[0]
    for _ in range(5):
        pane._edit_command("newline", None)
        wait_for(app, lambda: pane.edit_pending == 0)
    assert len(observed) == 5
    assert all(line is not None for _, line in observed), observed
    assert pane.edit_canvas.page.lines[0].offsets[0] != first_top
    assert_top_matches_document(pane)
    caret = pane.edit_canvas.caret
    caret_line = expected_line(pane.edit_controller.document(), caret)
    wait_for(app, lambda: f"{caret_line}줄 1열" in pane.statusBar().currentMessage())


def test_edit_scroll_up_into_long_line_shows_line_number(tmp_path, window):
    app, window = window
    path = tmp_path / "long.txt"
    head = b"".join(f"h{i:03d}\n".encode() for i in range(10))
    long_line = "가".encode() * 3 + b"x" * 20_000 + b"\n"
    path.write_bytes(head + long_line + b"".join(f"t{i:03d}\n".encode() for i in range(200)))
    pane = open_edit(app, window, path)
    pane._edit_seek(len(head) + len(long_line))
    wait_for(app, lambda: pane.edit_canvas.top_line == 12)
    observed = record_edit_tops(pane)
    for _ in range(3):
        pane._edit_command("wheel", -1)
        wait_for(app, lambda: pane.edit_pending == 0)
    assert len({top for top, _ in observed}) == 3
    assert {line for _, line in observed} == {11}
    assert pane.edit_canvas.page.lines[0].continued
    assert pane.edit_canvas.visible_line_labels()[:3] == ("11", "", "")
    # The caret did not move: its status still comes from the background index.
    wait_for(app, lambda: pane._viewport_position is not None and pane._viewport_position[1] is not None)
    top = pane.edit_canvas.page.lines[0].offsets[0]
    data = pane.edit_controller.document().read(len(head), top - len(head))
    assert pane._viewport_position == (11, 1 + len(data.decode()))
    for _ in range(4):
        pane._edit_command("wheel", 1)
        wait_for(app, lambda: pane.edit_pending == 0)
    assert all(line is not None for _, line in observed), observed
    assert_top_matches_document(pane)


@pytest.mark.parametrize("encoding,bom", [
    ("utf-8", b""), ("utf-16-le", codecs.BOM_UTF16_LE),
    ("utf-16-be", codecs.BOM_UTF16_BE), ("cp949", b""),
])
def test_read_wheel_keeps_line_numbers_on_every_page(tmp_path, window, encoding, bom):
    app, window = window
    path = tmp_path / "read.txt"
    path.write_bytes(bom + b"".join(f"가{i:05d}\r\n".encode(encoding) for i in range(5000)))
    window.open_file(path)
    wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
    pane = window.tabs.currentWidget()
    wait_for(app, lambda: pane.viewer.top_line == 1)
    observed = []
    pane.bridge.page.connect(lambda *args: observed.append(
        (pane.viewer.lines[0], pane.viewer.top_line)))
    for _ in range(15):
        pane.scroll_lines(4)
        wait_for(app, lambda: pane.wheel_request is None and not pane.pending_lines)
    for _ in range(5):
        pane.scroll_lines(-3)
        wait_for(app, lambda: pane.wheel_request is None and not pane.pending_lines)
    assert observed
    # Every shown page already had the number of its first line, and it matched the text.
    assert all(line is not None and text == f"가{line - 1:05d}" for text, line in observed), observed
    assert pane.viewer.top_line == 1 + 60 - 15
    assert pane.viewer.visible_line_labels()[:2] == ("46", "47")
