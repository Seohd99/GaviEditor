"""Measure the shipped column-filter path in the offscreen Windows desktop."""

import argparse
import json
import os
import random
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(ROOT / "desktop" / "src"))

from gavi_desktop.app import EditorWindow
from gavi_desktop.csv_filter import CsvFilterQuery
from gavi_desktop.csv_table import FILTER_PAGE_ROWS
from materialized_windows import allocation_info
from measure_reader import peak_memory_bytes
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

MIB = 1024 * 1024
HEADER = b"id,status,description\r\n"
ROW_BYTES = 104
PATTERN_ROWS = 16_380


def create_source(path, size):
    rng = random.Random(12639)
    pattern = []
    for number in range(PATTERN_ROWS):
        key = f"{rng.randrange(10**12):012d}"
        status = "match" if number % 10 == 0 else "other"
        pattern.append(f'{key},{status},"data,{"x" * 71}\nnext"\r\n'.encode())
    assert all(len(row) == ROW_BYTES for row in pattern)
    rows, remainder = divmod(size - len(HEADER), ROW_BYTES)
    blocks, tail = divmod(rows - 1, PATTERN_ROWS)
    block = b"".join(pattern)
    with path.open("xb", buffering=MIB) as output:
        output.write(HEADER)
        for _ in range(blocks):
            output.write(block)
        output.write(b"".join(pattern[:tail]))
        last = pattern[tail]
        output.write(last[:-3] + b"x" * remainder + last[-3:])
    assert path.stat().st_size == size
    allocated, sparse = allocation_info(path)
    if sparse or allocated < size:
        raise RuntimeError("source is sparse or incompletely allocated")
    return rows, allocated


def measure(path, rows):
    app = QApplication.instance() or QApplication([])
    errors = []
    QMessageBox.warning = lambda *args: errors.append(str(args[2]))
    QMessageBox.question = lambda *_: QMessageBox.StandardButton.Discard
    window = EditorWindow()
    window.resize(960, 640)
    window.show()
    pane = None

    def wait_for(predicate):
        deadline = time.perf_counter() + 180
        while not predicate() and not errors and time.perf_counter() < deadline:
            app.processEvents()
            time.sleep(.001)
        if errors:
            raise RuntimeError(errors[-1])
        if not predicate():
            raise TimeoutError("CSV filter operation did not complete")

    try:
        window.open_file(path)
        wait_for(lambda: window.tabs.count() == 1 and window.tabs.currentWidget().first_page)
        pane = window.tabs.currentWidget()
        pane.start_csv(b",")
        wait_for(lambda: pane.csv_model is not None and pane.csv_model.rowCount() >= 2)
        model = pane.csv_model
        wait_for(lambda: model.data(model.index(0, 1)) == "match" and not pane.edit_pending)
        memory_before = peak_memory_bytes()
        first_64 = first_cell = None
        ticks = []
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: ticks.append(time.perf_counter()))

        def complete():
            nonlocal first_64, first_cell
            progress = model.filter_progress
            if progress is None:
                return False
            if first_64 is None and progress.count >= 64:
                first_64 = time.perf_counter() - started
            if first_cell is None and model.data(model.index(0, 1)) == "match":
                first_cell = time.perf_counter() - started
            return progress.complete

        timer.start()
        started = time.perf_counter()
        try:
            pane._set_csv_filter(CsvFilterQuery(1, "match", False))
            wait_for(complete)
        finally:
            timer.stop()
        finished = time.perf_counter()
        memory_after = peak_memory_bytes()
        expected = (rows + 9) // 10
        assert model.filter_progress.count == expected
        assert model.filter_progress.scanned == path.stat().st_size
        assert model.rowCount() == min(FILTER_PAGE_ROWS, expected)
        wait_for(lambda: model.data(model.index(0, 1)) == "match")
        if first_cell is None:
            first_cell = time.perf_counter() - started

        # Exercise a result near EOF, including >4 GiB source offsets in that run.
        pane._move_csv_filter_page((expected - 1) // FILTER_PAGE_ROWS)
        last = model.index(model.rowCount() - 1, 0)
        last_offset = len(HEADER) + (expected - 1) * 10 * ROW_BYTES
        with path.open("rb") as source:
            source.seek(last_offset)
            expected_last = source.read(12).decode("ascii")
        wait_for(lambda: model.data(last) == expected_last and
                 model.data(model.index(last.row(), 1)) == "match" and not pane.edit_pending)
        assert model.cache[last.row()].start == last_offset

        return {
            "records": rows,
            "matched_rows": expected,
            "seconds": round(finished - started, 3),
            "first_64_indexed_ms": round(first_64 * 1000, 2),
            "first_cell_ms": round(first_cell * 1000, 2),
            "ui_timer_ticks": len(ticks),
            "ui_timer_max_gap_ms": round(1000 * max(right - left for left, right in
                                                     zip([started, *ticks], [*ticks, finished], strict=True)), 2),
            "index_bytes": expected * 8,
            "peak_before_bytes": memory_before,
            "peak_after_bytes": memory_after,
        }
    finally:
        if pane is not None and pane.csv_view is not None:
            pane.show_text()
            deadline = time.perf_counter() + 10
            while pane.edit_pending and time.perf_counter() < deadline:
                app.processEvents()
                time.sleep(.001)
        window.close()
        window._registration_pool.shutdown(wait=True, cancel_futures=True)
        for retired in window._retired:
            retired.pool.shutdown(wait=True, cancel_futures=True)
            if retired.edit_controller is not None:
                retired.edit_controller.wait()
            retired.reader = None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size-mib", type=int, required=True, help="explicit allocated file size in MiB")
    args = parser.parse_args()
    if not 1 <= args.size_mib <= 10240:
        parser.error("size must be between 1 and 10240 MiB")
    size = args.size_mib * MIB
    if shutil.disk_usage(tempfile.gettempdir()).free < size + (size // ROW_BYTES // 10 + 1) * 8 + 128 * MIB:
        raise OSError("not enough free space for CSV and filter index")
    with tempfile.TemporaryDirectory(prefix="gavi-csv-filter-") as directory:
        temp = Path(directory)
        os.environ["GAVI_EDITOR_CONFIG_DIR"] = str(temp / "config")
        path = temp / "filter.csv"
        rows, allocated = create_source(path, size)
        result = measure(path, rows)
        print(json.dumps({"source_bytes": size, "allocated_bytes": allocated, **result,
                          "note": "offscreen repeated CSV blocks; cache and system load uncontrolled"}))


if __name__ == "__main__":
    main()
