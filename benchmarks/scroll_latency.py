"""Reproducible offscreen wheel/paint benchmark; outputs JSON to stdout."""
import argparse
import hashlib
import importlib.util
import itertools
import json
import math
import os
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path

from measure_reader import peak_memory_bytes

ROOT = Path(__file__).resolve().parents[1]
os.environ["QT_QPA_PLATFORM"] = "offscreen"
# Measure with the default editor font, never the user's saved preference.
os.environ["GAVI_EDITOR_CONFIG_DIR"] = str(Path(tempfile.gettempdir()) / "gavi-scroll-latency-config")
sys.path.insert(0, str(ROOT / "desktop" / "src"))


def native_module(selected=None):
    candidates = [Path(selected)] if selected else sorted((ROOT / "build").glob("portable-*/native/gavi_core/gavi_core*.pyd"))
    if not selected:
        candidates += sorted((ROOT / "dist").glob("*/_internal/gavi_core/gavi_core*.pyd"))
    for path in candidates:
        try:
            spec = importlib.util.spec_from_file_location("gavi_core", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            sys.modules["gavi_core"] = module
            return str(path)
        except (ImportError, OSError, PermissionError):
            continue
    if selected:
        raise RuntimeError(f"cannot load requested native extension: {selected}")
    return None


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def summary(values):
    if not values:
        return {"count": 0, "mean_ms": None, "p95_ms": None, "p99_ms": None}
    ordered = sorted(values)
    return {"count": len(values), "mean_ms": statistics.mean(values),
            "p95_ms": ordered[math.ceil(len(values) * .95) - 1],
            "p99_ms": ordered[math.ceil(len(values) * .99) - 1]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=100)
    parser.add_argument("--interval-ms", type=int, default=20)
    parser.add_argument("--lines", type=int, default=50000)
    parser.add_argument("--line-bytes", type=int, default=80, help="including LF")
    parser.add_argument("--index", choices=("complete", "concurrent"), default="complete")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--native-path", help="explicit native extension to measure")
    parser.add_argument("--baseline-exe", help="load original Python modules from a PyInstaller exe")
    parser.add_argument("--overlay", action="store_true", help="enable the F12 performance overlay")
    parser.add_argument("--edit", action="store_true", help="measure the editable canvas")
    parser.add_argument("--utf16", action="store_true", help="use UTF-16 LE BOM input with --edit")
    parser.add_argument("--cp949", action="store_true", help="use CP949 Korean text in read mode")
    parser.add_argument("--utf8-korean", action="store_true", help="use UTF-8 Korean text in edit mode")
    parser.add_argument("--csv", action="store_true", help="measure the virtual CSV table")
    parser.add_argument("--csv-original-wheel", action="store_true", help="use Qt's original CSV wheel handling")
    parser.add_argument("--syntax-js", action="store_true",
                        help="read a JavaScript file and wait for syntax colours before scrolling")
    args = parser.parse_args()
    if args.utf16 and not args.edit:
        parser.error("--utf16 requires --edit")
    if args.cp949 and (args.edit or args.csv or args.utf16 or args.line_bytes < 3):
        parser.error("--cp949 requires read mode and at least three bytes per line")
    if args.utf8_korean and (not args.edit or args.utf16 or args.cp949 or args.csv or args.line_bytes < 4):
        parser.error("--utf8-korean requires edit mode and at least four bytes per line")
    if args.csv and (args.edit or args.baseline_exe or args.overlay):
        parser.error("--csv cannot be combined with --edit, --baseline-exe or --overlay")
    if args.csv_original_wheel and not args.csv:
        parser.error("--csv-original-wheel requires --csv")
    if args.syntax_js and (args.csv or args.utf16 or args.cp949 or args.utf8_korean or args.line_bytes < 40):
        parser.error("--syntax-js requires UTF-8 read or edit mode and at least 40 bytes per line")
    if args.csv and args.line_bytes < 3:
        parser.error("CSV lines need at least three bytes")
    if min(args.events, args.interval_ms, args.lines, args.line_bytes) < 1 or args.timeout <= 0:
        parser.error("all numeric options must be positive")
    native = native_module(args.native_path)
    from PySide6 import __version__ as qt_version
    from PySide6.QtCore import QPoint, QPointF, Qt, QTimer
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication, QTableView
    if args.baseline_exe:
        import importlib.abc

        from PyInstaller.archive.readers import CArchiveReader
        archive = CArchiveReader(args.baseline_exe).open_embedded_archive('PYZ.pyz')
        if args.edit and not all(name in archive.toc for name in ('gavi_desktop.edit_canvas', 'gavi_desktop.edit_controller')):
            parser.error("baseline executable does not contain the editable canvas")

        class ArchivedModules(importlib.abc.MetaPathFinder, importlib.abc.Loader):
            def find_spec(self, fullname, _path=None, _target=None):
                if fullname == 'gavi_desktop' or fullname.startswith('gavi_desktop.'):
                    entry = archive.toc.get(fullname)
                    if entry is not None:
                        return importlib.util.spec_from_loader(fullname, self, is_package=entry[0] == 1)
                return None

            def create_module(self, _spec):
                return None

            def exec_module(self, module):
                module.__file__ = str(ROOT / 'desktop' / 'src' / 'gavi_desktop' / (module.__name__.split('.')[-1] + '.py'))
                if module.__name__ == 'gavi_desktop':
                    module.__path__ = [str(ROOT / 'desktop' / 'src' / 'gavi_desktop')]
                exec(archive.extract(module.__name__), module.__dict__)  # noqa: S102 - requested local baseline executable

        sys.meta_path.insert(0, ArchivedModules())
    from gavi_desktop.app import Viewer, Window
    from gavi_desktop.csv_table import CsvTableView
    from gavi_desktop.edit_canvas import EditCanvas

    paint_durations = []
    canvas_type = CsvTableView if args.csv else EditCanvas if args.edit else Viewer
    if args.csv_original_wheel:
        CsvTableView.wheelEvent = QTableView.wheelEvent
    original_paint = canvas_type.paintEvent
    def measured_paint(viewer, event):
        started = time.perf_counter()
        try:
            return original_paint(viewer, event)
        finally:
            paint_durations.append((time.perf_counter() - started) * 1000)
    canvas_type.paintEvent = measured_paint

    app = QApplication([])
    with tempfile.TemporaryDirectory(prefix="gavi-scroll-") as directory:
        path = Path(directory) / ("input.js" if args.syntax_js else "input.txt")
        if args.csv:
            left = (args.line_bytes - 2) // 2
            line = b"x" * left + b"," + b"y" * (args.line_bytes - left - 2) + b"\n"
        elif args.cp949:
            body = "가".encode("cp949") * ((args.line_bytes - 1) // 2)
            line = body + b" " * (args.line_bytes - 1 - len(body)) + b"\n"
        elif args.utf8_korean:
            body = "가".encode() * ((args.line_bytes - 1) // 3)
            line = body + b" " * (args.line_bytes - 1 - len(body)) + b"\n"
        elif args.syntax_js:
            body = b"  const value = call('text', 42); // note"
            line = body + b" " * (args.line_bytes - 1 - len(body)) + b"\n"
        else:
            line = b"x" * (args.line_bytes - 1) + b"\n"
        with path.open("wb") as stream:
            if args.utf16:
                stream.write(b"\xff\xfe")
                line = line.decode("ascii").encode("utf-16-le")
            for _ in range(args.lines):
                stream.write(line)
        window = Window()
        window.show()
        window.open_file(path, "cp949" if args.cp949 else "utf-8" if args.utf8_korean else None)
        deadline = time.monotonic() + args.timeout

        def wait_until(predicate):
            while not predicate():
                if time.monotonic() > deadline:
                    raise TimeoutError("waiting for open/index/scroll")
                app.processEvents()
                time.sleep(.001)

        wait_until(lambda: window.first_page)
        if args.index == "complete":
            if hasattr(window.reader, "index_status") and not args.utf16:
                wait_until(lambda: window.reader.index_status()["complete"])
            else:
                wait_until(lambda: bool(window.checkpoints))

        syntax_spans = None
        if args.syntax_js:
            if not hasattr(window.reader, "highlight"):
                raise RuntimeError("native highlighter unavailable")
            wait_until(lambda: window.viewer._syntax is not None)
            syntax_spans = len(window.viewer._syntax)
        if args.edit or args.csv:
            if not window.begin_edit():
                raise RuntimeError("editable native engine unavailable")
            wait_until(lambda: window.edit_pending == 0 and window.edit_canvas.isEnabled())
        if args.syntax_js and args.edit:
            def coloured():
                state = window.edit_canvas._syntax
                return state is not None and state.valid and state.current == window.edit_canvas.page.revision

            wait_until(coloured)
            syntax_spans = len(window.edit_canvas._syntax.spans)
        if args.csv:
            window.start_csv(b",")
            wait_until(lambda: window.csv_model is not None and window.csv_model.rowCount() >= 1
                       and window.edit_pending == 0)
        if args.overlay:
            window.toggle_performance()
        canvas = window.csv_view if args.csv else window.edit_canvas if args.edit else window.viewer

        def scroll_offset():
            if args.csv:
                return canvas.verticalScrollBar().value()
            if args.edit:
                return canvas.page.lines[0].offsets[0]
            return canvas.offset

        def scroll_settled():
            if args.csv:
                return window.edit_pending == 0 and window.edit_controller.idle() and canvas.pending_lines == 0
            if args.edit:
                return window.edit_pending == 0 and window.edit_controller.idle()
            return window.wheel_request is None and window.pending_lines == 0

        def index_state():
            if args.utf16:
                return {"complete": bool(window.checkpoints), "kind": "encoded reader"}
            if hasattr(window.reader, "index_status"):
                return dict(window.reader.index_status())
            return {"complete": bool(window.checkpoints), "kind": "python fallback"}

        start_index = index_state()
        durations, paint_times, input_to_paint, queued, input_times = [], [], [], [], []
        def painted():
            now = time.perf_counter()
            paint_times.append(now)
            if queued:
                input_to_paint.append((now - queued[0]) * 1000)
                queued.clear()
        canvas.painted.connect(painted)
        paint_durations.clear()
        start = time.perf_counter()
        last_input_state = {}

        def send():
            event = QWheelEvent(QPointF(50, 50), QPointF(50, 50), QPoint(0, 0),
                                QPoint(0, -120), Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
            before = time.perf_counter()
            queued.append(before)
            input_times.append(before)
            app.sendEvent(canvas.viewport(), event)
            durations.append((time.perf_counter() - before) * 1000)
            if len(durations) < args.events:
                QTimer.singleShot(args.interval_ms, send)
            else:
                last_input_state.update(
                    time=time.perf_counter(), pending_lines=canvas.pending_lines if args.csv else None if args.edit else window.pending_lines,
                    wheel_request_active=not scroll_settled(),
                    offset=scroll_offset(), paints=len(paint_times),
                )

        QTimer.singleShot(0, send)
        wait_until(lambda: len(durations) == args.events)
        send_end = time.perf_counter()
        wait_until(scroll_settled)
        app.processEvents()
        settled_at = time.perf_counter()
        csv_validation = None
        if args.csv:
            row = scroll_offset()
            model = window.csv_model
            wait_until(lambda: all(model.data(model.index(row, column)) is not None for column in (0, 1)))
            values = [model.data(model.index(row, column)) for column in (0, 1)]
            expected = ["x" * left, "y" * (args.line_bytes - left - 2)]
            if values != expected:
                raise RuntimeError(f"CSV row {row} does not match the generated data")
            csv_validation = {"row": row, "fields_match": True, "known_rows": model.known,
                              "cached_rows": len(model.cache), "cached_text_bytes": model.cache_bytes}
        end_index = index_state()
        frame_intervals = [(b - a) * 1000 for a, b in itertools.pairwise(paint_times)]
        result = {
            "environment": {"platform": platform.platform(), "python": platform.python_version(),
                            "pyside": qt_version, "qt_platform": "offscreen",
                            "engine": "native" if native else "python fallback", "native_path": native,
                            "native_sha256": file_sha256(native) if native else None,
                            "app_source_sha256": file_sha256(args.baseline_exe or ROOT / "desktop/src/gavi_desktop/app.py"),
                            "model_source_sha256": None if args.baseline_exe else file_sha256(ROOT / "desktop/src/gavi_desktop/model.py"),
                            "edit_canvas_sha256": file_sha256(ROOT / "desktop/src/gavi_desktop/edit_canvas.py") if (args.edit or args.csv) and not args.baseline_exe else None,
                            "edit_controller_sha256": file_sha256(ROOT / "desktop/src/gavi_desktop/edit_controller.py") if (args.edit or args.csv) and not args.baseline_exe else None,
                            "edit_page_sha256": file_sha256(ROOT / "desktop/src/gavi_desktop/edit_page.py") if (args.edit or args.csv) and not args.baseline_exe else None,
                            "csv_table_sha256": file_sha256(ROOT / "desktop/src/gavi_desktop/csv_table.py") if args.csv else None,
                            "csv_records_sha256": file_sha256(ROOT / "desktop/src/gavi_desktop/csv_records.py") if args.csv else None,
                            "csv_original_wheel": args.csv_original_wheel,
                            "baseline_exe": args.baseline_exe},
            "workload": {"bytes": path.stat().st_size, "lines": args.lines,
                         "line_bytes_including_lf": len(line), "newline": "LF",
                         "source_encoding": "utf-16-le-bom" if args.utf16 else "cp949" if args.cp949 else "utf-8",
                         "korean_utf8": args.utf8_korean,
                         "syntax_js_spans": syntax_spans,
                         "viewport": [canvas.viewport().width(), canvas.viewport().height()],
                         "mode": "csv" if args.csv else "edit" if args.edit else "read",
                         "offset_unit": "rows" if args.csv else "bytes",
                         "requested_events": args.events, "interval_ms": args.interval_ms,
                         "overlay_enabled": args.overlay,
                         "angle_delta_y": -120, "index_mode": args.index,
                         "index_at_start": start_index, "index_at_end": end_index,
                         "final_offset": scroll_offset(), "csv_validation": csv_validation},
            "measurements": {"wheel_send_event_handler_ms": summary(durations),
                             "peak_process_rss_bytes": peak_memory_bytes(),
                             "paint_handler_ms": summary(paint_durations),
                             "oldest_input_to_next_paint_ms": summary(input_to_paint),
                             "paint_to_paint_interval_ms": summary(frame_intervals),
                             "input_interval_ms": summary([(b - a) * 1000 for a, b in itertools.pairwise(input_times)]),
                             "paint_count": len(paint_times),
                             "event_delivery_elapsed_ms": (send_end - start) * 1000,
                             "last_input_state": {key: value for key, value in last_input_state.items() if key != "time"},
                             "drain_after_last_input_ms": (settled_at - last_input_state["time"]) * 1000,
                             "paints_after_last_input": len(paint_times) - last_input_state["paints"],
                             "offset_after_drain": scroll_offset(),
                             "inputs_without_next_paint": len(queued)},
            "notes": ["sendEvent is synchronous handler time, not input-to-display latency",
                      "oldest input to next paint is not necessarily that input's completed scroll or display presentation",
                      "paint intervals include timer pacing and asynchronous reads; offscreen is not display presentation",
                      "synthetic QWheelEvent inputs are not physical mouse measurements",
                      "drain means no tracked wheel request or pending lines after processEvents, not display presentation",
                      "events may coalesce into fewer paints; OS file cache is uncontrolled",
                      "percentiles use nearest rank; warmup includes file open and first paint"]}
        print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
        window.close()
        window.pool.shutdown(wait=True)
        if args.edit or args.csv:
            window.edit_controller.wait()
            window.edit_controller._session = None
        window.reader = None
        app.processEvents()


if __name__ == "__main__":
    main()
