"""Explicitly measure UTF-16 edit preparation and full save on Windows."""

import argparse
import ctypes
import hashlib
import json
import msvcrt
import os
import shutil
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(ROOT / "desktop" / "src"))

from gavi_desktop.app import EditorWindow
from materialized_windows import allocation_info
from measure_reader import peak_memory_bytes
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox


def make_file(stream, size):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    control = kernel.DeviceIoControl
    control.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    control.restype = wintypes.BOOL
    returned = wintypes.DWORD()
    if not control(msvcrt.get_osfhandle(stream.fileno()), 0x900C4, None, 0, None, 0,
                   ctypes.byref(returned), None):
        raise OSError(ctypes.get_last_error(), "FSCTL_SET_SPARSE failed")
    stream.write(b"\xff\xfe" + "first line\n".encode("utf-16-le") * 128)
    tail = "last line\n".encode("utf-16-le") * 128
    stream.seek(size - len(tail))
    stream.write(tail)


def make_materialized_file(stream, size):
    prefix = b"\xff\xfe" + "first line\n".encode("utf-16-le") * 128
    tail = "last line\n".encode("utf-16-le") * 128
    pattern = "한글 내용 테스트 line\n".encode("utf-16-le")
    block = pattern * (1024 * 1024 // len(pattern))
    stream.write(prefix)
    remaining = size - len(prefix) - len(tail)
    while remaining:
        count = min(remaining, len(block))
        stream.write(block[:count])
        remaining -= count
    stream.write(tail)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=int, required=True,
                        help="logical source size; also writes a full output and UTF-8 snapshot")
    parser.add_argument("--materialized", action="store_true", help="write allocated UTF-16 input instead of sparse")
    parser.add_argument("--verify-full", action="store_true", help="hash the entire input and saved output")
    args = parser.parse_args()
    if not 1 <= args.size_mib <= 16384:
        parser.error("size must be 1 to 16384 MiB")
    size = args.size_mib * 1024 * 1024
    required = (4 if args.materialized else 2) * size + 128 * 1024 * 1024
    if shutil.disk_usage(tempfile.gettempdir()).free < required:
        raise OSError("not enough free disk space for the requested benchmark")
    fd, path = tempfile.mkstemp(prefix="gavi-encoded-sparse-", suffix=".txt")
    window = None
    snapshot = None
    try:
        with os.fdopen(fd, "w+b") as stream:
            (make_materialized_file if args.materialized else make_file)(stream, size)
        allocated, sparse = allocation_info(Path(path))
        if args.materialized and (sparse or allocated < size):
            raise RuntimeError("source is sparse or incompletely allocated")
        expected_digest = None
        if args.verify_full:
            digest = hashlib.sha256()
            with open(path, "rb") as source_file:
                digest.update(source_file.read(2))
                digest.update("X".encode("utf-16-le"))
                for block in iter(lambda: source_file.read(1024 * 1024), b""):
                    digest.update(block)
            expected_digest = digest.hexdigest()
        app = QApplication.instance() or QApplication([])
        errors = []
        QMessageBox.warning = lambda *_args: errors.append(str(_args[2]))
        QMessageBox.question = lambda *_args: QMessageBox.StandardButton.Discard
        window = EditorWindow()
        window.show()
        deadline = time.monotonic() + 600

        def wait_for(predicate):
            next_report = time.monotonic() + 10
            while not predicate() and time.monotonic() < deadline and not errors:
                app.processEvents()
                time.sleep(0.005)
                if time.monotonic() >= next_report:
                    print("waiting for background operation", file=sys.stderr, flush=True)
                    next_report = time.monotonic() + 10
            if errors:
                raise RuntimeError(errors[-1])
            if not predicate():
                raise TimeoutError("encoded edit benchmark timed out")

        window.open_file(path)
        wait_for(lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        ticks = []
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
        timer.start()
        started = time.perf_counter()
        if not pane.begin_edit():
            raise RuntimeError("encoded edit did not start")
        wait_for(lambda: pane.edit_pending == 0 and pane.edit_canvas is not None and pane.edit_canvas.isEnabled())
        prepared_at = time.perf_counter()
        prepare_ms = (prepared_at - started) * 1000
        prepare_ticks = len(ticks)
        prepare_gaps = [1000 * (right - left) for left, right in
                        zip([started, *ticks], [*ticks, prepared_at], strict=True)]
        snapshot = pane.edit_controller._session.document.snapshot.path
        snapshot_bytes = snapshot.stat().st_size
        pane._edit_command("insert", "X")
        wait_for(lambda: pane.edit_pending == 0 and pane.edit_dirty)
        ticks.clear()
        started = time.perf_counter()
        if not window.save_current():
            raise RuntimeError("encoded save did not start")
        wait_for(lambda: pane.edit_pending == 0 and not pane.edit_dirty)
        saved_at = time.perf_counter()
        save_ms = (saved_at - started) * 1000
        save_ticks = len(ticks)
        save_gaps = [1000 * (right - left) for left, right in
                     zip([started, *ticks], [*ticks, saved_at], strict=True)]
        timer.stop()
        with open(path, "rb") as result_file:
            if result_file.read(24) != b"\xff\xfe" + "Xfirst line".encode("utf-16-le"):
                raise RuntimeError("saved prefix mismatch")
            result_file.seek(-20, os.SEEK_END)
            if result_file.read() != "last line\n".encode("utf-16-le"):
                raise RuntimeError("saved suffix mismatch")
        saved_digest = None
        if args.verify_full:
            digest = hashlib.sha256()
            with open(path, "rb") as result_file:
                for block in iter(lambda: result_file.read(1024 * 1024), b""):
                    digest.update(block)
            saved_digest = digest.hexdigest()
            if saved_digest != expected_digest:
                raise RuntimeError("full saved content does not match the expected edit")
        print(json.dumps({"logical_source_bytes": size, "saved_bytes": os.path.getsize(path),
                          "snapshot_bytes": snapshot_bytes, "prepare_ms": round(prepare_ms, 2),
                          "save_ms": round(save_ms, 2), "peak_process_rss_bytes": peak_memory_bytes(),
                          "source_allocated_bytes": allocated, "source_sparse": sparse,
                          "prepare_ui_timer_ticks": prepare_ticks, "save_ui_timer_ticks": save_ticks,
                          "prepare_ui_timer_max_gap_ms": round(max(prepare_gaps), 2),
                          "save_ui_timer_max_gap_ms": round(max(save_gaps), 2),
                          "full_saved_sha256": saved_digest,
                          "note": "offscreen generated input; full output; uncontrolled cache and filesystem"}))
    finally:
        if window is not None:
            for index in range(window.tabs.count()):
                pane = window.tabs.widget(index)
                if pane.edit_controller is not None and pane.edit_pending:
                    pane.edit_controller.close()
                    pane.edit_controller.wait()
                    app.processEvents()
            window.close()
            window._registration_pool.shutdown(wait=True, cancel_futures=True)
            for pane in window._retired:
                pane.pool.shutdown(wait=True, cancel_futures=True)
                if pane.edit_controller is not None:
                    pane.edit_controller.wait()
                pane.reader = None
        snapshot_left = snapshot is not None and snapshot.exists()
        if os.path.exists(path):
            os.unlink(path)
        if snapshot_left:
            raise OSError("encoded snapshot was not removed")


if __name__ == "__main__":
    main()
