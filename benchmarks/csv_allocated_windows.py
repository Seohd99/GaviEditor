"""Opt-in large allocated CSV edit/save check with a full output hash."""

import argparse
import faulthandler
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(ROOT / "desktop" / "src"))

from gavi_desktop.app import EditorWindow
from materialized_windows import allocation_info
from measure_reader import peak_memory_bytes
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", required=True, type=int, help="minimum source size, explicitly selected")
    parser.add_argument("--trace-stalls", action="store_true", help="print thread traces every 500ms during save")
    args = parser.parse_args()
    if not 1 <= args.size_mib <= 10240:
        parser.error("size must be 1 to 10240 MiB")
    size = args.size_mib * 1024 * 1024
    if shutil.disk_usage(tempfile.gettempdir()).free < 2 * size + 256 * 1024 * 1024:
        raise OSError("not enough free space for source and staged output")
    header = b"id,value\r\n"
    suffix = b',"alpha,""quoted""\r\ngamma"\r\n'
    first = b"0000000000" + suffix
    block = b"".join(f"{number:010d}".encode("ascii") + suffix for number in range(4096))
    blocks = (size - len(header) + len(block) - 1) // len(block)
    expected = hashlib.sha256()
    expected.update(header + b"0000000000,edited\r\n" + block[len(first):])
    with tempfile.TemporaryDirectory(prefix="gavi-csv-allocated-") as directory:
        path = Path(directory) / "data.csv"
        with path.open("xb") as output:
            output.write(header)
            for index in range(blocks):
                output.write(block)
                if index:
                    expected.update(block)
        source_size = path.stat().st_size
        allocated, sparse = allocation_info(path)
        if sparse or allocated < source_size:
            raise RuntimeError("source is sparse or incompletely allocated")
        app = QApplication.instance() or QApplication([])
        errors = []
        QMessageBox.warning = lambda *_args: errors.append(str(_args[2]))
        QMessageBox.question = lambda *_args: QMessageBox.StandardButton.Discard
        window = EditorWindow()
        window.show()

        def wait_for(predicate):
            deadline = time.monotonic() + 180
            while not predicate() and time.monotonic() < deadline and not errors:
                app.processEvents()
                time.sleep(.002)
            if errors:
                raise RuntimeError(errors[-1])
            if not predicate():
                raise TimeoutError("CSV operation did not complete")

        try:
            window.open_file(path)
            wait_for(lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
            pane = window.tabs.currentWidget()
            pane.start_csv(b",")
            wait_for(lambda: pane.csv_model is not None and pane.csv_model.rowCount() >= 2)
            model = pane.csv_model
            wait_for(lambda: model.data(model.index(0, 1)) is not None)
            if (model.headerData(0, Qt.Orientation.Horizontal) != "id" or
                    model.data(model.index(0, 0)) != "0000000000" or
                    model.data(model.index(0, 1)) != 'alpha,"quoted"\r\ngamma' or
                    model.data(model.index(1, 0)) != "0000000001"):
                raise RuntimeError("CSV header or quoted multiline values do not match")
            if not model.setData(model.index(0, 1), "edited"):
                raise RuntimeError("CSV cell edit did not start")
            wait_for(lambda: pane.edit_pending == 0 and pane.edit_dirty)
            ticks = []
            timer = QTimer()
            timer.setInterval(10)
            timer.timeout.connect(lambda: ticks.append(time.perf_counter()))
            timer.start()
            started = time.perf_counter()
            trace = tempfile.TemporaryFile(mode="w+t", encoding="utf-8") if args.trace_stalls else None  # noqa: SIM115 - closed in finally
            if trace is not None:
                faulthandler.dump_traceback_later(.5, repeat=True, file=trace)
            try:
                if not window.save_current():
                    raise RuntimeError("save did not start")
                save_start_ms = (time.perf_counter() - started) * 1000
                wait_for(lambda: pane.edit_pending == 0 and not pane.edit_saving and not pane.edit_dirty)
            finally:
                timer.stop()
                if trace is not None:
                    faulthandler.cancel_dump_traceback_later()
                    trace.seek(0)
                    print(trace.read(), file=sys.stderr)
                    trace.close()
            finished = time.perf_counter()
            save_ms = (finished - started) * 1000
            gaps = [1000 * (right - left) for left, right in zip([started, *ticks], [*ticks, finished], strict=True)]
            digest = hashlib.sha256()
            with path.open("rb") as saved:
                for chunk in iter(lambda: saved.read(1024 * 1024), b""):
                    digest.update(chunk)
            if digest.digest() != expected.digest():
                raise RuntimeError("saved output hash does not match expected cell edit")
            print(json.dumps({"source_bytes": source_size, "allocated_bytes": allocated,
                              "source_sparse": sparse, "logical_records": blocks * 4096,
                              "loaded_rows": model.known, "cached_rows": len(model.cache),
                              "saved_bytes": path.stat().st_size, "save_ms": round(save_ms, 2),
                              "save_start_handler_ms": round(save_start_ms, 2),
                              "save_ui_timer_ticks": len(ticks),
                              "save_ui_timer_max_gap_ms": round(max(gaps), 2),
                              "peak_process_working_set_bytes": peak_memory_bytes(),
                              "saved_sha256": digest.hexdigest(),
                              "note": "offscreen repeated CSV blocks; cache and system load uncontrolled"}))
        finally:
            window.close()
            window._registration_pool.shutdown(wait=True, cancel_futures=True)
            for pane in window._retired:
                pane.pool.shutdown(wait=True, cancel_futures=True)
                if pane.edit_controller is not None:
                    pane.edit_controller.wait()
                pane.reader = None


if __name__ == "__main__":
    main()
