"""Opt-in offscreen benchmark using an allocated, non-sparse text file."""

import argparse
import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(ROOT / "desktop" / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import gavi_core
from gavi_desktop.app import EditorWindow, Window
from generate_data import write_pattern
from measure_reader import peak_memory_bytes
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox


def allocation_info(path):
    if sys.platform != "win32":
        raise RuntimeError("this benchmark requires Windows")
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_size = kernel.GetCompressedFileSizeW
    get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    get_size.restype = wintypes.DWORD
    high = wintypes.DWORD()
    ctypes.set_last_error(0)
    low = get_size(str(path), ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    sparse = bool(getattr(path.stat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_SPARSE_FILE)
    return (high.value << 32) | low, sparse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=int, required=True, help="explicit materialized file size in MiB")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--edit-save", action="store_true", help="also write a full additional file when saving")
    mode.add_argument("--multi-tab", action="store_true", help="also open three distinct allocated files in tabs")
    mode.add_argument("--multi-tab-edit-save", action="store_true", help="edit and save one of three tabs")
    args = parser.parse_args()
    if not 1 <= args.size_mib <= 10240:
        parser.error("size must be between 1 and 10240 MiB")
    size = args.size_mib * 1024 * 1024
    required = size * (4 if args.multi_tab_edit_save else 3 if args.multi_tab else 2 if args.edit_save else 1) + 128 * 1024 * 1024
    if shutil.disk_usage(tempfile.gettempdir()).free < required:
        raise OSError("not enough free disk space for the requested benchmark")
    with tempfile.TemporaryDirectory(prefix="gavi-materialized-") as directory:
        path = Path(directory) / "data.txt"
        started = time.perf_counter()
        write_pattern(path, size)
        generation_ms = (time.perf_counter() - started) * 1000
        allocated, sparse = allocation_info(path)
        if sparse:
            raise RuntimeError("generated file unexpectedly has the sparse attribute")
        app = QApplication.instance() or QApplication([])
        window = Window()
        reader = None
        try:
            window.show()
            started = time.perf_counter()
            window.open_file(path)

            def wait_for(predicate):
                deadline = time.monotonic() + 60
                while not predicate() and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(.002)
                if not predicate():
                    raise TimeoutError("first or end page did not load")

            wait_for(lambda: window.first_page)
            first_ms = (time.perf_counter() - started) * 1000
            reader = window.reader
            index_state = reader.index_status() if hasattr(reader, "index_status") else None
            started = time.perf_counter()
            window.seek(window.size)
            wait_for(lambda: window.viewer.at_end and window.viewer.offset > size - 1024 * 1024)
            result = {"logical_bytes": size, "generated_ms": round(generation_ms, 2),
                      "first_page_ms": round(first_ms, 2),
                      "end_page_ms": round((time.perf_counter() - started) * 1000, 2),
                      "index_at_first_page": index_state, "peak_process_working_set_bytes": peak_memory_bytes(),
                      "sparse": sparse, "allocated_bytes": allocated,
                      "note": "offscreen repetitive generated UTF-8; cache and system load uncontrolled"}
        finally:
            window.close()
            window.pool.shutdown(wait=True, cancel_futures=True)
            if reader is not None and hasattr(reader, "index_status"):
                deadline = time.monotonic() + 10
                while reader.index_status()["running"] and time.monotonic() < deadline:
                    time.sleep(.01)
            window.reader = None
            reader = None
        if args.multi_tab or args.multi_tab_edit_save:
            paths = [path, Path(directory) / "data-2.txt", Path(directory) / "data-3.txt"]
            for other in paths[1:]:
                write_pattern(other, size)
            for marker, item in zip(b"ABC", paths, strict=True):
                with item.open("r+b") as stream:
                    stream.write(bytes([marker]))
            allocations = [allocation_info(item) for item in paths]
            if any(sparse or allocated < size for allocated, sparse in allocations):
                raise RuntimeError("a generated tab file is sparse or incompletely allocated")
            editor = EditorWindow()
            errors = []
            QMessageBox.warning = lambda *_args: errors.append(str(_args[2]))
            QMessageBox.question = lambda *_args: QMessageBox.StandardButton.Discard
            editor.show()
            try:
                started = time.perf_counter()
                for item in paths:
                    editor.open_file(item)
                wait_for(lambda: editor.tabs.count() == len(paths))
                sessions = {}
                for index in range(editor.tabs.count()):
                    editor.tabs.setCurrentIndex(index)
                    pane = editor.tabs.currentWidget()
                    wait_for(lambda pane=pane: pane.first_page)
                    sessions[Path(pane.path)] = pane
                if set(sessions) != set(paths):
                    raise RuntimeError("tab paths do not match the generated files")
                for marker, item in zip("ABC", paths, strict=True):
                    pane = sessions[item]
                    editor.tabs.setCurrentWidget(pane)
                    if not pane.viewer.lines[0].startswith(marker):
                        raise RuntimeError("tab contents do not match the generated file")
                first, second = sessions[paths[0]], sessions[paths[1]]
                editor.tabs.setCurrentWidget(first)
                first.seek(size)
                wait_for(lambda: first.viewer.at_end and first.viewer.offset > size - 1024 * 1024)
                end_offset = first.viewer.offset
                editor.tabs.setCurrentWidget(second)
                app.processEvents()
                wait_for(lambda: second.viewer.offset == 0)
                editor.tabs.setCurrentWidget(first)
                app.processEvents()
                wait_for(lambda: first.viewer.offset == end_offset)
                result["multi_tab"] = {
                    "tabs": editor.tabs.count(), "logical_bytes_per_tab": size,
                    "allocated_bytes_per_tab": [allocated for allocated, _ in allocations],
                    "first_tab_end_offset": end_offset, "second_tab_offset": second.viewer.offset,
                    "marker_checks_passed": True,
                    "index_states": [sessions[item].reader.index_status() for item in paths],
                    "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
                    "peak_process_working_set_bytes": peak_memory_bytes(),
                }
                if args.multi_tab_edit_save:
                    with paths[0].open("rb") as stream:
                        stream.seek(-16, os.SEEK_END)
                        original_tail = stream.read()
                    if not first.begin_edit():
                        raise RuntimeError("edit mode did not start")
                    wait_for(lambda: errors or (first.edit_pending == 0 and first.edit_canvas.isEnabled()))
                    if errors:
                        raise RuntimeError(f"edit open failed: {errors[-1]}")
                    first._edit_command("document_home", False)
                    first._edit_command("insert", "X")
                    wait_for(lambda: errors or (first.edit_pending == 0 and first.edit_dirty))
                    if errors:
                        raise RuntimeError(f"edit failed: {errors[-1]}")
                    edit_peak = peak_memory_bytes()
                    ticks = []
                    timer = QTimer()
                    timer.setInterval(10)
                    timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
                    started_save = time.perf_counter()
                    timer.start()
                    try:
                        if not editor.save_current():
                            raise RuntimeError("save did not start")
                        wait_for(lambda: errors or (first.edit_pending == 0 and not first.edit_saving and not first.edit_dirty))
                    finally:
                        timer.stop()
                    if errors:
                        raise RuntimeError(f"save failed: {errors[-1]}")
                    save_ms = (time.perf_counter() - started_save) * 1000
                    with paths[0].open("rb") as stream:
                        prefix = stream.read(7)
                        stream.seek(-16, os.SEEK_END)
                        tail = stream.read()
                    if prefix != b"XAlpha " or tail != original_tail or paths[0].stat().st_size != size + 1:
                        raise RuntimeError("edited file does not match the expected content")
                    for marker, item in zip(b"BC", paths[1:], strict=True):
                        with item.open("rb") as stream:
                            if stream.read(1) != bytes([marker]) or item.stat().st_size != size:
                                raise RuntimeError("a different tab's file was modified")
                    editor.tabs.setCurrentWidget(second)
                    app.processEvents()
                    wait_for(lambda: second.viewer.offset == 0)
                    result["multi_tab_edit_save"] = {
                        "save_ms": round(save_ms, 2), "saved_bytes": size + 1,
                        "peak_after_edit_bytes": edit_peak,
                        "peak_after_save_bytes": peak_memory_bytes(),
                        "ui_timer_ticks_during_save": len(ticks),
                        "other_files_unchanged_at_prefix_and_size": True,
                        "second_tab_offset": second.viewer.offset,
                    }
            finally:
                editor.close()
                editor._registration_pool.shutdown(wait=True, cancel_futures=True)
                for pane in editor._retired:
                    pane.pool.shutdown(wait=True, cancel_futures=True)
                    if pane.reader is not None and hasattr(pane.reader, "index_status"):
                        deadline = time.monotonic() + 10
                        while pane.reader.index_status()["running"] and time.monotonic() < deadline:
                            time.sleep(.01)
                    pane.reader = None
                    if pane.edit_controller is not None:
                        pane.edit_controller.wait()
        if args.edit_save:
            with path.open("rb") as stream:
                stream.seek(-16, os.SEEK_END)
                original_tail = stream.read()
            document = gavi_core.EditableDocument(path)
            document.replace(0, 0, b"X")
            after_edit = peak_memory_bytes()
            started = time.perf_counter()
            document.save(path, None, True)
            elapsed = (time.perf_counter() - started) * 1000
            with path.open("rb") as stream:
                first = stream.read(6)
                stream.seek(-16, os.SEEK_END)
                tail = stream.read()
            if first != b"Xalpha" or tail != original_tail or path.stat().st_size != size + 1 or document.modified:
                raise RuntimeError("saved file or state mismatch")
            result["edit_save"] = {"save_ms": round(elapsed, 2), "saved_bytes": size + 1,
                                   "peak_after_edit_bytes": after_edit,
                                   "peak_after_save_bytes": peak_memory_bytes(), "tail_hex": tail.hex()}
            del document
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
