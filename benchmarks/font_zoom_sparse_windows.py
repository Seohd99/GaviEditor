"""Offscreen Ctrl+wheel font changes on a 1 GiB Windows sparse file.

Checks that each font step keeps the first visible offset, reads only the new
number of visible lines and never reopens or re-indexes the file.
"""

import json
import math
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
_config = tempfile.TemporaryDirectory(prefix="gavi-font-config-")
os.environ["GAVI_EDITOR_CONFIG_DIR"] = _config.name
sys.path.insert(0, str(ROOT / "desktop" / "src"))

from gavi_desktop import app as app_module
from gavi_desktop.font_settings import font_settings
from measure_reader import peak_memory_bytes
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication
from sparse_open_windows import make_sparse

STEPS = 6


def summary(values):
    ordered = sorted(values)
    return {"count": len(values), "mean_ms": round(statistics.mean(values), 3),
            "p95_ms": round(ordered[math.ceil(len(values) * .95) - 1], 3),
            "max_ms": round(ordered[-1], 3)}


def main():
    fd, path = tempfile.mkstemp(prefix="gavi-1g-font-", suffix=".txt")
    window = None
    opened = []
    original_reader = app_module.file_reader
    app_module.file_reader = lambda *args: opened.append(args) or original_reader(*args)
    try:
        with os.fdopen(fd, "w+b") as stream:
            make_sparse(stream)
        app = QApplication.instance() or QApplication([])
        window = app_module.EditorWindow()
        window.resize(1000, 700)
        window.show()
        window.open_file(path)

        def wait_for(predicate, what, seconds=15):
            deadline = time.monotonic() + seconds
            while not predicate() and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(.001)
            if not predicate():
                raise TimeoutError(f"{what}: offset={pane.viewer.offset} lines={len(pane.viewer.lines)} "
                                   f"seek_running={pane._seek_running} pending={pane._pending_seek is not None} "
                                   f"at_end={pane.viewer.at_end} truncated={pane.viewer.truncated}")

        pane = None
        deadline = time.monotonic() + 30
        while not (window.tabs.count() == 1 and window.tabs.widget(0).first_page) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(.001)
        pane = window.tabs.widget(0)
        if pane is None or not pane.first_page:
            raise TimeoutError("open")
        reader, generation = pane.reader, pane.generation
        status = reader.index_status if hasattr(reader, "index_status") else (lambda: None)
        index_at_start = status()
        settings = font_settings()
        positions = {}
        def visible_count():
            return pane.viewer.viewport().height() // pane.viewer.fontMetrics().height() + 1

        def settled():
            # Expected lines follow the current viewport, which can change
            # when the horizontal bar appears or disappears after a read.
            return (not pane._seek_running and pane._pending_seek is None and not pane._resize_pending and
                    (len(pane.viewer.lines) == visible_count() or pane.viewer.at_end or pane.viewer.truncated))

        def settle(what):
            wait_for(settled, what)
            # Let a resize caused by the scroll bar layout run, then recheck.
            for _ in range(5):
                app.processEvents()
            wait_for(settled, what)

        for name, offset in (("start", 0), ("middle", pane.size // 2), ("end", pane.size)):
            pane.seek(offset)
            settle(f"seek {name}")
            top, first = pane.viewer.offset, pane.viewer.lines[0]
            timings, counts = [], [len(pane.viewer.lines)]
            for direction in [1] * STEPS + [-1] * STEPS:
                settings.wheel.reset()
                event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(), QPoint(0, 120 * direction),
                                    Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier,
                                    Qt.ScrollPhase.NoScrollPhase, False)
                started = time.perf_counter()
                QApplication.sendEvent(pane.viewer.viewport(), event)
                wait_for(settled, f"font step {name} size={settings.point_size()} steps_done={len(timings)}")
                timings.append((time.perf_counter() - started) * 1000)
                counts.append(len(pane.viewer.lines))
                if pane.viewer.offset != top or pane.viewer.lines[0] != first:
                    raise RuntimeError(f"first visible line moved at {name}")
            positions[name] = {
                "offset": top,
                "truncated_long_line": pane.viewer.truncated,
                "line_counts": counts,
                "font_change_to_page_ms": summary(timings),
            }
        if pane.reader is not reader or pane.generation != generation or len(opened) != 1:
            raise RuntimeError("file was reopened or the view generation changed")
        index_at_end = status()
        if index_at_start and index_at_end and index_at_end["scanned_bytes"] < index_at_start["scanned_bytes"]:
            raise RuntimeError("index restarted")
        print(json.dumps({
            "logical_bytes": os.path.getsize(path),
            "sparse": True,
            "steps_per_position": STEPS * 2,
            "font_family": settings.font().family(),
            "font_points": f"{settings.default_point_size()}..{settings.default_point_size() + STEPS}",
            "reader_opens": len(opened),
            "index_at_start": index_at_start,
            "index_at_end": index_at_end,
            "positions": positions,
            "peak_process_rss_bytes": peak_memory_bytes(),
            "note": "offscreen sparse file; time is until the re-read page is shown, not display latency",
        }, indent=2))
    finally:
        app_module.file_reader = original_reader
        if window is not None:
            window.close()
            window._registration_pool.shutdown(wait=True, cancel_futures=True)
            for pane in window._retired:
                pane.pool.shutdown(wait=True, cancel_futures=True)
                if pane.reader is not None and hasattr(pane.reader, "index_status"):
                    until = time.monotonic() + 5
                    while pane.reader.index_status()["running"] and time.monotonic() < until:
                        time.sleep(.01)
                pane.reader = None
        if os.path.exists(path):
            os.unlink(path)
        _config.cleanup()


if __name__ == "__main__":
    main()
