"""Opt-in offscreen edit/end check for one 1 GiB sparse logical line."""

import ctypes
import json
import msvcrt
import os
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(ROOT / "desktop" / "src"))

from gavi_desktop.app import EditorWindow
from measure_reader import peak_memory_bytes
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox


def main():
    fd, path = tempfile.mkstemp(prefix="gavi-long-line-", suffix=".txt")
    window = None
    app = None
    size = 1 << 30
    try:
        with os.fdopen(fd, "w+b") as stream:
            control = ctypes.WinDLL("kernel32", use_last_error=True).DeviceIoControl
            control.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
            control.restype = wintypes.BOOL
            returned = wintypes.DWORD()
            if not control(msvcrt.get_osfhandle(stream.fileno()), 0x900C4, None, 0, None, 0,
                           ctypes.byref(returned), None):
                raise OSError(ctypes.get_last_error(), "FSCTL_SET_SPARSE failed")
            stream.write(b"start")
            stream.seek(size - 4)
            stream.write(b"end!")
        app = QApplication.instance() or QApplication([])
        errors = []
        QMessageBox.warning = lambda *_args: errors.append(str(_args[2]))
        QMessageBox.question = lambda *_args: QMessageBox.StandardButton.Discard
        window = EditorWindow()
        window.show()

        def wait_for(predicate):
            deadline = time.monotonic() + 60
            while not predicate() and time.monotonic() < deadline and not errors:
                app.processEvents()
                time.sleep(.002)
            if errors:
                raise RuntimeError(errors[-1])
            if not predicate():
                raise TimeoutError("long-line operation did not complete")

        started = time.perf_counter()
        window.open_file(path)
        wait_for(lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        open_ms = (time.perf_counter() - started) * 1000
        pane = window.tabs.currentWidget()
        index_before_edit = pane.reader.index_status()
        if not pane.begin_edit():
            raise RuntimeError("edit mode did not start")
        wait_for(lambda: pane.edit_pending == 0 and pane.edit_canvas.isEnabled())
        ticks = []
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
        timer.start()
        started = time.perf_counter()
        pane._edit_command("document_end", False)
        wait_for(lambda: pane.edit_pending == 0 and pane.edit_canvas.caret == size)
        finished = time.perf_counter()
        timer.stop()
        gaps = [1000 * (right - left) for left, right in zip([started, *ticks], [*ticks, finished], strict=True)]
        pane._edit_command("insert", "X")
        wait_for(lambda: pane.edit_pending == 0 and pane.edit_dirty)
        document = pane.edit_controller._session.document
        if document.size != size + 1 or document.read(size - 4, 5) != b"end!X":
            raise RuntimeError("edit did not preserve the long-line tail")
        with open(path, "rb") as source:
            source.seek(-4, os.SEEK_END)
            if source.read() != b"end!":
                raise RuntimeError("source changed before save")
        print(json.dumps({"logical_bytes": size, "open_ms": round(open_ms, 2),
                          "edit_end_ms": round((finished - started) * 1000, 2),
                          "index_before_edit": index_before_edit,
                          "read_index_after_end": pane.reader.index_status(),
                          "end_timer_ticks": len(ticks), "end_timer_max_gap_ms": round(max(gaps), 2),
                          "caret_at_end": True, "inserted_tail_checked": True,
                          "peak_process_working_set_bytes": peak_memory_bytes(),
                          "note": "offscreen sparse NUL-filled line; not physical input or regular-file performance"}))
    finally:
        if window is not None:
            window.close()
            window._registration_pool.shutdown(wait=True, cancel_futures=True)
            for pane in window._retired:
                pane.pool.shutdown(wait=True, cancel_futures=True)
                if pane.edit_controller is not None:
                    pane.edit_controller.wait()
                pane.reader = None
        if os.path.exists(path):
            os.unlink(path)


if __name__ == "__main__":
    main()
