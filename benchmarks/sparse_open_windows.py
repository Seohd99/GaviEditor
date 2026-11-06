"""Measure one offscreen open/end seek of a 1 GiB Windows sparse file."""

import argparse
import ctypes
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

from gavi_desktop.app import EditorWindow, Window
from measure_reader import peak_memory_bytes
from PySide6.QtWidgets import QApplication


def make_sparse(stream):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    control = kernel.DeviceIoControl
    control.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
    control.restype = wintypes.BOOL
    returned = wintypes.DWORD()
    if not control(msvcrt.get_osfhandle(stream.fileno()), 0x900C4, None, 0, None, 0,
                   ctypes.byref(returned), None):
        raise OSError(ctypes.get_last_error(), "FSCTL_SET_SPARSE failed")
    stream.write(b"first line\n" * 128)
    tail = b"last line\n" * 128
    stream.seek((1 << 30) - len(tail))
    stream.write(tail)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--edit-save", action="store_true",
                      help="also write about 1 GiB to disk to measure an edited save")
    mode.add_argument("--multi-tab", action="store_true", help="also open three 1 GiB sparse tabs")
    args = parser.parse_args()
    fd, path = tempfile.mkstemp(prefix="gavi-1g-sparse-", suffix=".txt")
    reader = None
    window = None
    editor = None
    extra_paths = []
    try:
        with os.fdopen(fd, "w+b") as stream:
            make_sparse(stream)
        app = QApplication.instance() or QApplication([])
        window = Window()
        window.show()
        started = time.perf_counter()
        window.open_file(path)
        deadline = time.monotonic() + 25

        def wait_for(predicate):
            while not predicate() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(.002)
            if not predicate():
                raise TimeoutError("open or end seek")

        wait_for(lambda: window.first_page)
        first_ms = (time.perf_counter() - started) * 1000
        reader = window.reader
        index_state = reader.index_status() if hasattr(reader, "index_status") else None
        started = time.perf_counter()
        window.seek(window.size)
        wait_for(lambda: window.viewer.lines and window.viewer.lines[-1] == "last line")
        result = {
            "logical_bytes": os.path.getsize(path),
            "first_page_ms": round(first_ms, 2),
            "end_page_ms": round((time.perf_counter() - started) * 1000, 2),
            "peak_process_rss_bytes": peak_memory_bytes(),
            "index_at_first_page": index_state,
            "end_lines": len(window.viewer.lines),
            "sparse": True,
            "note": "offscreen sparse file; not representative storage or display performance",
        }
        if args.edit_save or args.multi_tab:
            if args.edit_save and shutil.disk_usage(Path(path).parent).free < (1 << 30) + 128 * 1024 * 1024:
                raise OSError("at least 1 GiB plus 128 MiB free space is required")
            window.close()
            window.pool.shutdown(wait=True, cancel_futures=True)
            if reader is not None and hasattr(reader, "index_status"):
                until = time.monotonic() + 5
                while reader.index_status()["running"] and time.monotonic() < until:
                    time.sleep(.01)
            window.reader = None
            reader = None
        if args.edit_save:
            import gavi_core

            document = gavi_core.EditableDocument(path)
            document.replace(0, 0, b"X")
            after_edit = peak_memory_bytes()
            started = time.perf_counter()
            document.save(path, None, True)
            elapsed = (time.perf_counter() - started) * 1000
            with open(path, "rb") as result_file:
                if result_file.read(12) != b"Xfirst line\n":
                    raise RuntimeError("saved prefix mismatch")
                result_file.seek(-10, os.SEEK_END)
                if result_file.read() != b"last line\n":
                    raise RuntimeError("saved suffix mismatch")
            if document.modified:
                raise RuntimeError("saved document remains modified")
            result["edit_save"] = {
                "saved_bytes": os.path.getsize(path),
                "save_ms": round(elapsed, 2),
                "peak_process_rss_after_edit_bytes": after_edit,
                "peak_process_rss_after_save_bytes": peak_memory_bytes(),
                "note": "writes about 1 GiB; includes whole process and uncontrolled filesystem cache",
            }
            del document
        if args.multi_tab:
            for _ in range(2):
                extra_fd, extra_path = tempfile.mkstemp(prefix="gavi-1g-sparse-", suffix=".txt")
                extra_paths.append(extra_path)
                with os.fdopen(extra_fd, "w+b") as stream:
                    make_sparse(stream)
            editor = EditorWindow()
            editor.show()
            started = time.perf_counter()
            for item in [path, *extra_paths]:
                editor.open_file(item)
            deadline = time.monotonic() + 25
            wait_for(lambda: editor.tabs.count() == 3)
            for index in range(3):
                editor.tabs.setCurrentIndex(index)
                wait_for(lambda index=index: editor.tabs.widget(index).first_page)
            result["multi_tab"] = {
                "tabs": editor.tabs.count(),
                "logical_bytes_per_tab": 1 << 30,
                "first_pages_ms": round((time.perf_counter() - started) * 1000, 2),
                "peak_process_rss_bytes": peak_memory_bytes(),
                "note": "three sparse files; includes whole process and uncontrolled filesystem cache",
            }
        print(json.dumps(result))
    finally:
        if editor is not None:
            editor.close()
            editor._registration_pool.shutdown(wait=True, cancel_futures=True)
            for pane in editor._retired:
                pane.pool.shutdown(wait=True, cancel_futures=True)
                if pane.reader is not None and hasattr(pane.reader, "index_status"):
                    until = time.monotonic() + 5
                    while pane.reader.index_status()["running"] and time.monotonic() < until:
                        time.sleep(.01)
                pane.reader = None
        if window is not None:
            window.close()
            window.pool.shutdown(wait=True, cancel_futures=True)
            if reader is not None and hasattr(reader, "index_status"):
                deadline = time.monotonic() + 5
                while reader.index_status()["running"] and time.monotonic() < deadline:
                    time.sleep(.01)
            window.reader = None
        reader = None
        if os.path.exists(path):
            os.unlink(path)
        for extra_path in extra_paths:
            if os.path.exists(extra_path):
                os.unlink(extra_path)


if __name__ == "__main__":
    main()
