"""Read view line-ending status comes from the line index pass, not a second read."""

import codecs
import os
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from gavi_desktop import app as app_module
from gavi_desktop import fallback, newline_scan
from gavi_desktop.app import EditorWindow, _index_newline
from gavi_desktop.model import CHUNK, CachedReader

try:
    import gavi_core as native_core
except ImportError:  # the pure Python fallback still runs every other test
    native_core = None

needs_native = pytest.mark.skipif(native_core is None, reason="native gavi_core is not built")
NATIVE_CHUNK = 64 * 1024  # core/src/lib.rs INDEX_CHUNK
MIB2 = 2 * 1024 * 1024


def wait_for(app, predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.002)
    assert predicate()


def _caller():
    frame = sys._getframe(2)
    while frame is not None:
        name = Path(frame.f_code.co_filename).name
        if name == "newline_scan.py":
            return "scanner"
        if name in ("model.py", "encoded_view.py") and frame.f_code.co_name == "build_index":
            return "index"
        frame = frame.f_back
    return "other"


class Reads:
    """Bytes read per caller, and an optional hold on index reads of one file."""

    def __init__(self):
        self.lock = threading.Lock()
        self.bytes = {}
        self.hold_path = None
        self.hold_from = None
        self.held = threading.Event()
        self.release = threading.Event()

    def add(self, caller, count):
        with self.lock:
            self.bytes[caller] = self.bytes.get(caller, 0) + count

    def wait(self, path, offset):
        if path == self.hold_path and offset >= self.hold_from:
            self.held.set()
            assert self.release.wait(10)


class Tracing:
    """Forward to an engine reader while counting what each caller reads."""

    def __init__(self, reader, path, reads):
        self._reader = reader
        self._path = path
        self._reads = reads
        if hasattr(reader, "read_window"):
            self.read_window = self._read_window

    def __getattr__(self, name):
        return getattr(self._reader, name)

    @property
    def size(self):
        return self._reader.size

    def read(self, offset, length):
        caller = _caller()
        if caller == "index":
            self._reads.wait(self._path, offset)
        data = self._reader.read(offset, length)
        self._reads.add(caller, len(data))
        return data

    def _read_window(self, offset, length):
        data, breaks = self._reader.read_window(offset, length)
        self._reads.add(_caller(), len(data))
        return data, breaks


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def scanners(monkeypatch):
    """Every separate NewlineScanner the read view creates."""
    created = []

    class Counted(newline_scan.NewlineScanner):
        def __init__(self, reader, *args, **kwargs):
            created.append(reader)
            super().__init__(reader, *args, **kwargs)

    monkeypatch.setattr(newline_scan, "NewlineScanner", Counted)
    return created


@pytest.fixture
def labels(monkeypatch):
    """Line-ending status texts in the order the GUI thread sets them."""
    shown = []
    original = QLabel.setText

    def record(label, text):
        if text.startswith("줄바꿈"):
            shown.append(text)
        original(label, text)

    monkeypatch.setattr(QLabel, "setText", record)
    return shown


@pytest.fixture
def engine(monkeypatch):
    """Open files with a chosen reader class, wrapped to count reads."""
    reads = Reads()

    def use(factory):
        monkeypatch.setattr(app_module, "file_reader", lambda path, monitor=None: CachedReader(
            Tracing(factory(str(path)), str(path), reads), monitor))
        return reads

    return use


@pytest.fixture
def window(app, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    window = EditorWindow()
    window.warnings = warnings
    window.show()
    yield window
    window.close()
    window._registration_pool.shutdown(wait=True)
    for pane in window._retired:
        pane.pool.shutdown(wait=True)
        for controller in pane._retired_edit_controllers:
            controller.wait()


def open_pane(app, window, path):
    window.open_file(path)
    wait_for(app, lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
    return window.tabs.currentWidget()


def label_of(pane):
    return pane._view_newline_label.text()


def final_label(app, pane, expected):
    wait_for(app, lambda: label_of(pane) == expected and pane._index_complete_status is not None)


def lf_file(path, size=MIB2):
    line = b"0123456789 abcdefghijklmnopqrstuvwxyz ABCDEFGHIJKLMNOPQRSTUVWXYZ 0123456789\n"
    body = line * (size // len(line))
    path.write_bytes(body + b"x" * (size - len(body) - 1) + b"\n")
    return path


def polled_reader(with_kinds=True):
    """A native-like reader whose index state each test sets itself."""
    instances = []

    class Polled(fallback.FileReader):
        def __init__(self, path):
            super().__init__(path)
            self.state = {"scanned_bytes": 0, "lines": 1, "running": True, "complete": False,
                          "cancelled": False, "error": None}
            if with_kinds:
                self.state["newline_kinds"] = []
            instances.append(self)

        def start_indexing(self):
            return True

        def cancel_indexing(self):
            pass

        def index_status(self):
            return dict(self.state)

        def line_checkpoint(self, offset):
            return (0, 0) if offset == 0 else None

    return Polled, instances


class Refused:
    """An edit engine that cannot open the file, so edit mode is abandoned."""

    def __init__(self, path):
        raise OSError("edit open refused for test")


def test_index_newline_maps_kinds_to_provisional_and_final_labels():
    assert _index_newline(frozenset(), False) == (None, False)
    assert _index_newline(frozenset(), True) == ("없음", True)
    assert _index_newline(frozenset({"LF"}), False) == ("LF", False)
    assert _index_newline(frozenset({"CRLF"}), True) == ("CRLF", True)
    # Kinds only accumulate, so a second kind is final before the pass ends.
    assert _index_newline(frozenset({"CR", "LF"}), False) == ("혼합", True)


MODES = [pytest.param("native", marks=needs_native), pytest.param("utf16", marks=needs_native), "fallback"]


@pytest.mark.parametrize("mode", MODES)
def test_default_open_reads_the_file_once_for_index_and_newlines(app, window, engine, scanners, tmp_path, mode):
    """2 MiB LF: before, the index pass and a separate scanner each read 2 MiB."""
    path = tmp_path / f"{mode}.txt"
    if mode == "utf16":
        text = lf_file(tmp_path / "source.txt", MIB2 // 2 - 1).read_bytes().decode()
        path.write_bytes(codecs.BOM_UTF16_LE + text.encode("utf-16-le"))
    else:
        lf_file(path)
    reads = engine(fallback.FileReader if mode == "fallback" else native_core.FileReader)
    pane = open_pane(app, window, path)
    final_label(app, pane, "줄바꿈 LF")
    wait_for(app, pane.pool.idle)
    size = path.stat().st_size
    assert size == MIB2
    assert scanners == []
    assert "scanner" not in reads.bytes
    if mode == "native":
        state = pane.reader.index_status()
        assert state["complete"] and state["scanned_bytes"] == size and state["newline_kinds"] == ["LF"]
        assert "index" not in reads.bytes  # the native pass reads with its own handle
    else:
        assert reads.bytes["index"] == size
    assert window.warnings == []


def _boundary_crlf(encoding):
    """Only CRLF line endings, two of them split across index chunk boundaries."""
    unit = 2 if encoding.startswith("utf-16") else 1
    bom = codecs.BOM_UTF16_LE if encoding == "utf-16-le" else b""
    size = CHUNK + 4 * NATIVE_CHUNK
    chars = ["x"] * ((size - len(bom)) // unit)
    for chunk_end in (NATIVE_CHUNK, CHUNK):
        cr = (chunk_end - len(bom)) // unit - 1  # the last code unit of the chunk
        chars[cr], chars[cr + 1] = "\r", "\n"
    return bom + "".join(chars).encode(encoding)


CASES = {
    "LF": ("a\nb\n", "줄바꿈 LF"),
    "CRLF": ("a\r\nb\r\n", "줄바꿈 CRLF"),
    "CR": ("a\rb\r", "줄바꿈 CR"),
    "none": ("no line ending", "줄바꿈 없음"),
    "empty": ("", "줄바꿈 없음"),
    "mixed": ("a\r\nb\nc\r", "줄바꿈 혼합"),
    "trailing CR": ("a\r\nb\r", "줄바꿈 혼합"),
}


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", [*CASES, "chunk CRLF"])
def test_open_shows_final_newline_kinds_from_the_index(app, window, engine, scanners, tmp_path, mode, case):
    encoding = "utf-16-le" if mode == "utf16" else "utf-8"
    path = tmp_path / "kinds.txt"
    if case == "chunk CRLF":
        raw, expected = _boundary_crlf(encoding), "줄바꿈 CRLF"
    else:
        text, expected = CASES[case]
        raw = (codecs.BOM_UTF16_LE if mode == "utf16" else b"") + text.encode(encoding)
    path.write_bytes(raw)
    reads = engine(fallback.FileReader if mode == "fallback" else native_core.FileReader)
    pane = open_pane(app, window, path)
    final_label(app, pane, expected)
    assert scanners == [] and "scanner" not in reads.bytes
    assert pane.reader.view_encoding == encoding


@needs_native
def test_cp949_read_view_uses_the_native_byte_index(app, window, engine, scanners, tmp_path):
    path = tmp_path / "korean.txt"
    path.write_bytes(("한글 줄\r\n" * 20000).encode("cp949"))
    reads = engine(native_core.FileReader)
    pane = open_pane(app, window, path)
    pane.open_file(str(path), "cp949")
    wait_for(app, lambda: pane.first_page and pane.reader is not None)
    final_label(app, pane, "줄바꿈 CRLF")
    assert pane.reader.view_encoding == "cp949"
    assert pane.reader.index_status()["newline_kinds"] == ["CRLF"]
    assert scanners == [] and "scanner" not in reads.bytes and "index" not in reads.bytes


def test_native_poll_shows_provisional_then_final_kinds(app, window, engine, scanners, labels, tmp_path):
    reader_class, readers = polled_reader()
    engine(reader_class)
    path = tmp_path / "polled.txt"
    path.write_bytes(b"a\r\nb\nc\n")
    pane = open_pane(app, window, path)
    state = readers[-1].state
    app.processEvents()
    assert label_of(pane) == "줄바꿈 확인 중"
    state["newline_kinds"] = ["CRLF"]
    wait_for(app, lambda: label_of(pane) == "줄바꿈 CRLF (확인 중)")
    state["newline_kinds"] = ["LF", "CRLF"]
    wait_for(app, lambda: label_of(pane) == "줄바꿈 혼합")  # final while the pass still runs
    state.update(complete=True, running=False, scanned_bytes=path.stat().st_size, lines=4)
    wait_for(app, lambda: pane._index_complete_status is not None)
    assert label_of(pane) == "줄바꿈 혼합"
    assert not pane.index_timer.isActive()
    # Unchanged polls do not rewrite the label.
    assert labels == ["줄바꿈 확인 중", "줄바꿈 CRLF (확인 중)", "줄바꿈 혼합"]
    assert scanners == []


@pytest.mark.parametrize("kinds,expected", [([], "줄바꿈 없음"), (["CR"], "줄바꿈 CR")])
def test_native_poll_final_single_kind_or_none(app, window, engine, scanners, tmp_path, kinds, expected):
    reader_class, readers = polled_reader()
    engine(reader_class)
    path = tmp_path / "polled.txt"
    path.write_bytes(b"x")
    pane = open_pane(app, window, path)
    readers[-1].state.update(newline_kinds=kinds, complete=True, running=False, scanned_bytes=1)
    final_label(app, pane, expected)
    assert scanners == []


def test_native_index_error_leaves_kinds_unknown_but_keeps_settled_ones(app, window, engine, scanners, tmp_path):
    reader_class, readers = polled_reader()
    engine(reader_class)
    path = tmp_path / "polled.txt"
    path.write_bytes(b"a\nb\n")
    pane = open_pane(app, window, path)
    readers[-1].state.update(newline_kinds=["LF"], error="file changed during indexing")
    wait_for(app, lambda: window.warnings)
    assert label_of(pane) == "줄바꿈 미확인"

    pane.open_file(str(path))
    wait_for(app, lambda: pane.reader is not None and len(readers) == 2)
    readers[-1].state["newline_kinds"] = ["LF", "CR"]
    wait_for(app, lambda: label_of(pane) == "줄바꿈 혼합")
    readers[-1].state["error"] = "file changed during indexing"
    wait_for(app, lambda: len(window.warnings) == 2)
    assert label_of(pane) == "줄바꿈 혼합"
    assert scanners == []


def test_older_native_engine_without_kinds_uses_the_fallback_scan(app, window, engine, scanners, tmp_path):
    """Compatibility: an engine whose index_status lacks newline_kinds."""
    reader_class, readers = polled_reader(with_kinds=False)
    reads = engine(reader_class)
    path = tmp_path / "old.txt"
    path.write_bytes(b"a\r\nb\r\n" * 1000)
    pane = open_pane(app, window, path)
    wait_for(app, lambda: label_of(pane) == "줄바꿈 CRLF")
    assert len(scanners) == 1
    assert reads.bytes["scanner"] == path.stat().st_size
    readers[-1].state.update(complete=True, running=False)
    wait_for(app, lambda: pane._index_complete_status is not None)
    assert label_of(pane) == "줄바꿈 CRLF"


def _hold_index(reads, path):
    reads.hold_path, reads.hold_from = str(path), CHUNK
    reads.held.clear()
    reads.release.clear()


def test_python_index_reports_provisional_kinds_and_mixed_before_it_ends(app, window, engine, scanners, labels, tmp_path):
    reads = engine(fallback.FileReader)
    path = tmp_path / "held.txt"
    path.write_bytes(b"a\r\n" * (CHUNK // 3) + b"b\n" * CHUNK)
    _hold_index(reads, path)
    pane = open_pane(app, window, path)
    assert reads.held.wait(5)
    wait_for(app, lambda: label_of(pane) == "줄바꿈 CRLF (확인 중)")
    assert pane._index_complete_status is None
    reads.release.set()
    final_label(app, pane, "줄바꿈 혼합")
    # The pass reports provisional kinds first and its final kinds last.
    assert labels == ["줄바꿈 확인 중", "줄바꿈 CRLF (확인 중)", "줄바꿈 혼합"]
    assert scanners == [] and reads.bytes["index"] == path.stat().st_size


def test_slider_lookups_run_while_the_index_pass_is_held(app, window, engine, scanners, tmp_path):
    reads = engine(fallback.FileReader)
    path = lf_file(tmp_path / "slider.txt")
    _hold_index(reads, path)
    pane = open_pane(app, window, path)
    assert reads.held.wait(5)
    wait_for(app, lambda: label_of(pane) == "줄바꿈 LF (확인 중)")
    bar = pane.viewer.verticalScrollBar()
    offsets = []
    for fraction in (0.9, 0.2, 0.75, 0.5, 0.99, 0.33):
        bar.setValue(int(bar.maximum() * fraction))
        wait_for(app, lambda: not pane._seek_running and pane._pending_seek is None, timeout=5)
        offsets.append(pane.viewer.offset)
        app.processEvents()
    assert len(set(offsets)) == len(offsets) and min(offsets) > CHUNK
    # Lookups do not touch the status; the held pass still owns it.
    assert label_of(pane) == "줄바꿈 LF (확인 중)" and pane._index_complete_status is None
    reads.release.set()
    final_label(app, pane, "줄바꿈 LF")
    assert scanners == [] and reads.bytes["index"] == path.stat().st_size


def test_reopen_drops_the_older_pass_and_keeps_generation_order(app, window, engine, scanners, labels, tmp_path):
    reads = engine(fallback.FileReader)
    first = tmp_path / "first.txt"
    # The held second chunk adds LF, so the old pass reports "혼합" once released.
    first.write_bytes(b"a\r\n" * (CHUNK // 3 + 1) + b"b\n" * 1000)
    second = tmp_path / "second.txt"
    second.write_bytes(b"b\n" * 1000)
    _hold_index(reads, first)
    pane = open_pane(app, window, first)
    assert reads.held.wait(5)
    wait_for(app, lambda: label_of(pane) == "줄바꿈 CRLF (확인 중)")
    old_generation = pane.generation
    pane.open_file(str(second))
    wait_for(app, lambda: pane.path == str(second))
    final_label(app, pane, "줄바꿈 LF")
    assert pane.generation > old_generation
    reads.release.set()
    wait_for(app, pane.pool.idle)
    app.processEvents()
    assert label_of(pane) == "줄바꿈 LF"
    # Nothing from the dropped generation lands after the reopen reset.
    assert labels == ["줄바꿈 확인 중", "줄바꿈 CRLF (확인 중)",
                      "줄바꿈 확인 중", "줄바꿈 LF (확인 중)", "줄바꿈 LF"]
    assert scanners == []


def test_edit_start_failure_after_complete_native_index_needs_no_scan(app, window, engine, scanners, monkeypatch, tmp_path):
    reader_class, readers = polled_reader()
    reads = engine(reader_class)
    monkeypatch.setitem(sys.modules, "gavi_core", types.SimpleNamespace(FileReader=reader_class, EditableDocument=Refused))
    path = tmp_path / "done.txt"
    path.write_bytes(b"a\r\nb\r\n")
    pane = open_pane(app, window, path)
    # The pass finished, but the edit start cancelled polling before it was seen.
    readers[-1].state.update(newline_kinds=["CRLF"])
    wait_for(app, lambda: label_of(pane) == "줄바꿈 CRLF (확인 중)")
    pane.begin_edit()
    assert pane._view_newline_label.isHidden()
    readers[-1].state.update(complete=True, running=False, scanned_bytes=path.stat().st_size)
    wait_for(app, lambda: pane.edit_controller is None and window.warnings)
    assert not pane._view_newline_label.isHidden()
    assert label_of(pane) == "줄바꿈 CRLF"
    assert scanners == [] and "scanner" not in reads.bytes


def test_edit_start_failure_keeps_a_final_python_index_result(app, window, engine, scanners, monkeypatch, tmp_path):
    reads = engine(fallback.FileReader)
    monkeypatch.setitem(sys.modules, "gavi_core", types.SimpleNamespace(
        FileReader=fallback.FileReader, EditableDocument=Refused))
    path = tmp_path / "done.txt"
    path.write_bytes(b"a\rb\r")
    pane = open_pane(app, window, path)
    final_label(app, pane, "줄바꿈 CR")
    pane.begin_edit()
    wait_for(app, lambda: pane.edit_controller is None and window.warnings)
    assert label_of(pane) == "줄바꿈 CR" and not pane._view_newline_label.isHidden()
    assert scanners == [] and "scanner" not in reads.bytes


def test_edit_start_failure_during_the_index_uses_the_fallback_scan(app, window, engine, scanners, monkeypatch, tmp_path):
    reads = engine(fallback.FileReader)
    monkeypatch.setitem(sys.modules, "gavi_core", types.SimpleNamespace(
        FileReader=fallback.FileReader, EditableDocument=Refused))
    path = tmp_path / "held.txt"
    path.write_bytes(b"a\n" * CHUNK + b"b\r\n")
    _hold_index(reads, path)
    pane = open_pane(app, window, path)
    assert reads.held.wait(5)
    wait_for(app, lambda: label_of(pane) == "줄바꿈 LF (확인 중)")
    pane.begin_edit()
    wait_for(app, lambda: pane.edit_controller is None and window.warnings)
    # The cancelled pass cannot finish, so only this path reads separately.
    wait_for(app, lambda: label_of(pane) == "줄바꿈 혼합")
    assert len(scanners) == 1 and reads.bytes["scanner"] == path.stat().st_size
    reads.release.set()
    wait_for(app, pane.pool.idle)
    app.processEvents()
    assert label_of(pane) == "줄바꿈 혼합"
