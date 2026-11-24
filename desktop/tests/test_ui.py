import os
import sys
import threading
import time
import types
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from gavi_desktop.app import Viewer, Window
from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication


class Reader:
    def __init__(self, path):
        if path == "missing":
            raise OSError("missing")
        self.data = b"first\r\nsecond\nlast"
        self.size = len(self.data)

    def check_unchanged(self):
        return True

    def read(self, offset, length):
        return self.data[offset:offset + length]


class UiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        # Keep the fake engine scoped to this class so later real-engine tests see the original.
        missing = object()
        previous = sys.modules.get("gavi_core", missing)

        def restore_core():
            if previous is missing:
                sys.modules.pop("gavi_core", None)
            else:
                sys.modules["gavi_core"] = previous

        cls.addClassCleanup(restore_core)
        sys.modules["gavi_core"] = types.SimpleNamespace(FileReader=Reader)

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.assertTrue(predicate())

    def test_reused_viewport_overlap(self):
        self.assertEqual(Viewer._overlap_shift(('a', 'b', 'c'), ('b', 'c', 'd')), 1)
        self.assertEqual(Viewer._overlap_shift(('b', 'c', 'd'), ('a', 'b', 'c')), -1)
        self.assertIsNone(Viewer._overlap_shift(('a', 'b'), ('unrelated',)))

    def test_scrollbar_hidden_when_file_fits_viewport(self):
        w = Window()
        try:
            w.show()
            self.app.processEvents()
            self.assertFalse(w.viewer.verticalScrollBar().isVisible())
            w.open_file('example')
            self.wait_for(lambda: w.first_page)
            self.assertFalse(w.viewer.verticalScrollBar().isVisible())
            w.viewer.set_file_size(0)
            self.app.processEvents()
            self.assertFalse(w.viewer.verticalScrollBar().isVisible())
        finally:
            w.close()

    def test_performance_overlay_toggle_and_samples(self):
        w = Window()
        try:
            w.show()
            w.activateWindow()
            self.app.processEvents()
            self.assertFalse(w.performance.enabled)
            QTest.keyClick(w, Qt.Key.Key_F12)
            self.app.processEvents()
            self.assertTrue(w.performance.enabled)
            w.viewer.viewport().update()
            self.app.processEvents()
            snapshot = w.performance.snapshot()
            self.assertIsNotNone(snapshot['samples']['paint_ms'])
            self.assertEqual(snapshot['counts']['cache_hits'], 0)
            QTest.keyClick(w, Qt.Key.Key_F12)
            self.app.processEvents()
            self.assertFalse(w.performance.enabled)
            self.assertFalse(w.performance_overlay.isVisible())
        finally:
            w.close()

    def test_keyboard_home_end_and_scrollbar_seek(self):
        class ManyLines(Reader):
            def __init__(self, path):
                self.data = b''.join(f'{i:04d}\n'.encode() for i in range(300))
                self.size = len(self.data)

        sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=ManyLines)
        w = Window()
        try:
            w.show()
            w.activateWindow()
            w.open_file('example')
            self.wait_for(lambda: w.first_page)
            QTest.keyClick(w, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
            self.wait_for(lambda: w.viewer.at_end and w.viewer.lines[-1] == '0299')
            QTest.keyClick(w, Qt.Key.Key_Home, Qt.KeyboardModifier.ControlModifier)
            self.wait_for(lambda: w.viewer.offset == 0)
            for value in (200000, 500000, 800000, 1000000):
                w.viewer.verticalScrollBar().setValue(value)
            self.wait_for(lambda: w.viewer.at_end and w.viewer.lines[-1] == '0299')
        finally:
            w.close()
            sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=Reader)

    def test_rapid_seek_coalesces_to_latest_without_parallel_reads(self):
        from gavi_desktop import app as app_module

        gate = threading.Event()
        started = threading.Event()
        calls = []
        original = app_module.read_viewport
        w = Window()
        try:
            w.show()
            w.open_file('example')
            self.wait_for(lambda: w.first_page)

            def delayed(reader, offset, count):
                calls.append(offset)
                started.set()
                gate.wait(2)
                return original(reader, offset, count)

            with patch('gavi_desktop.app.read_viewport', side_effect=delayed):
                w.seek(1)
                self.assertTrue(started.wait(1))
                for offset in range(2, 17):
                    w.seek(offset)
                time.sleep(0.1)
                self.assertEqual(len(calls), 1)
                gate.set()
                self.wait_for(lambda: w.viewer.offset == 14)
                self.assertEqual(calls, [1, 16])
        finally:
            gate.set()
            w.close()

    def test_loaded_page_does_not_move_thumb_during_drag(self):
        from gavi_desktop.model import Page

        w = Window()
        try:
            w.viewer.set_file_size(1000)
            w.viewer.show_page(Page(0, ('line',), 500, False))
            bar = w.viewer.verticalScrollBar()
            bar.setSliderDown(True)
            bar.setValue(500000)
            w.viewer.show_page(Page(450, ('line',), 1000, False, True))
            self.assertEqual(bar.value(), 500000)
            bar.setSliderDown(False)
            self.assertEqual(bar.value(), 1000000)
        finally:
            w.close()

    def test_high_resolution_wheel_preserves_fractional_input(self):
        w = Window()
        try:
            steps = []
            w.viewer.on_wheel = steps.append
            for _ in range(4):
                event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(),
                                    QPoint(0, -30), Qt.MouseButton.NoButton,
                                    Qt.KeyboardModifier.NoModifier,
                                    Qt.ScrollPhase.NoScrollPhase, False)
                w.viewer.wheelEvent(event)
            self.assertEqual(sum(steps), max(1, QApplication.wheelScrollLines()))
        finally:
            w.close()

    def test_open_seek_and_reopen(self):
        w = Window()
        w.show()
        w.open_file("example")
        self.wait_for(lambda: w.first_page)
        self.assertEqual(w.viewer.lines, ("first", "second", "last"))
        w.seek(7)
        self.wait_for(lambda: w.viewer.offset == 7)
        self.assertEqual(w.viewer.lines[0], "second")
        w.seek(w.size)
        self.wait_for(lambda: w.viewer.offset == 14)
        self.assertEqual(w.viewer.lines[0], "last")
        w.open_file("other")
        self.wait_for(lambda: w.first_page and w.path == "other")
        self.assertEqual(w.viewer.offset, 0)
        w.close()

    def test_open_error_is_reported(self):
        w = Window()
        with patch('gavi_desktop.app.QMessageBox.warning') as warning:
            w.open_file('missing')
            self.wait_for(lambda: warning.called)
            self.assertIn('missing', w.statusBar().currentMessage())
        w.close()

    def test_drop_local_file_and_reject_web_url(self):
        w = Window()
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile('C:/한글 파일.txt')])
        drag = QDragEnterEvent(QPoint(10, 10), Qt.DropAction.CopyAction, mime,
                               Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        w.dragEnterEvent(drag)
        self.assertTrue(drag.isAccepted())
        drop = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                          Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        with patch.object(w, 'open_file') as opened:
            w.dropEvent(drop)
            opened.assert_called_once_with('C:/한글 파일.txt')
        self.assertTrue(drop.isAccepted())
        mime.setUrls([QUrl('https://example.com/file.txt')])
        drag = QDragEnterEvent(QPoint(10, 10), Qt.DropAction.CopyAction, mime,
                               Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        w.dragEnterEvent(drag)
        self.assertFalse(drag.isAccepted())
        w.close()

    def test_optional_rust_index_cancelled_on_reopen(self):
        class IndexedReader(Reader):
            def __init__(self, path):
                super().__init__(path)
                self.cancelled = False

            def start_indexing(self):
                return True

            def cancel_indexing(self):
                self.cancelled = True

            def index_status(self):
                return {"error": None, "complete": False, "scanned_bytes": 0}

        sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=IndexedReader)
        w = Window()
        w.show()
        w.open_file('first')
        self.wait_for(lambda: w.reader is not None)
        old = w.reader
        w.open_file('second')
        self.assertTrue(old.cancelled)
        self.wait_for(lambda: w.path == 'second')
        w.close()
        sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=Reader)

    def test_fast_wheel_accumulates_before_page_read_finishes(self):
        class ManyLines(Reader):
            def __init__(self, path):
                self.data = b''.join(f'{i:04d}\n'.encode() for i in range(300))
                self.size = len(self.data)

        sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=ManyLines)
        w = Window()
        try:
            w.show()
            w.open_file('many')
            self.wait_for(lambda: w.first_page)
            for _ in range(4):
                event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(),
                                    QPoint(0, -120), Qt.MouseButton.NoButton,
                                    Qt.KeyboardModifier.NoModifier,
                                    Qt.ScrollPhase.NoScrollPhase, False)
                w.viewer.wheelEvent(event)
            expected = 4 * QApplication.wheelScrollLines() * 5
            self.wait_for(lambda: w.viewer.offset == expected and w.wheel_request is None)
            self.assertEqual(w.viewer.lines[0], f'{expected // 5:04d}')
            for _ in range(4):
                event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(),
                                    QPoint(0, 120), Qt.MouseButton.NoButton,
                                    Qt.KeyboardModifier.NoModifier,
                                    Qt.ScrollPhase.NoScrollPhase, False)
                w.viewer.wheelEvent(event)
            self.wait_for(lambda: w.viewer.offset == 0 and w.wheel_request is None)
            self.assertEqual(w.viewer.lines[0], '0000')
        finally:
            w.close()
            sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=Reader)

    def test_bottom_keeps_last_screen_and_scrollbar_position(self):
        class ManyLines(Reader):
            def __init__(self, path):
                self.data = b''.join(f'{i:04d}\n'.encode() for i in range(300))
                self.size = len(self.data)

        sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=ManyLines)
        w = Window()
        try:
            w.show()
            w.open_file('many')
            self.wait_for(lambda: w.first_page)
            w.viewer.verticalScrollBar().setValue(1000000)
            self.wait_for(lambda: w.viewer.lines and w.viewer.lines[-1] == '0299')
            self.assertGreater(len(w.viewer.lines), 1)
            self.assertEqual(w.viewer.verticalScrollBar().value(), 1000000)
            previous = w.viewer.offset
            w.scroll_lines(-3)
            self.wait_for(lambda: w.wheel_request is None and w.viewer.offset < previous)
            self.assertLess(w.viewer.verticalScrollBar().value(), 1000000)
        finally:
            w.close()
            sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=Reader)

    def test_end_view_does_not_wait_for_line_index(self):
        class UnindexedReader(Reader):
            def __init__(self, path):
                self.data = b"row\n" * 524288
                self.size = len(self.data)
                self.lookups = []

            def start_indexing(self):
                return True

            def cancel_indexing(self):
                pass

            def index_status(self):
                return {"error": None, "complete": False, "scanned_bytes": 0, "lines": 1}

            def line_checkpoint(self, offset):
                self.lookups.append(offset)
                return (0, 0) if offset == 0 else None

        sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=UnindexedReader)
        w = Window()
        try:
            w.show()
            w.open_file('unindexed')
            self.wait_for(lambda: w.first_page)
            w.seek(w.size)
            self.wait_for(lambda: w.viewer.at_end and w.viewer.lines)
            self.wait_for(lambda: any(offset > 65536 for offset in w.reader.reader.lookups))
            self.assertIsNone(w.viewer.top_line)
            self.assertEqual(w.viewer.lines[-1], 'row')
        finally:
            w.close()
            w.pool.shutdown(wait=True)
            sys.modules['gavi_core'] = types.SimpleNamespace(FileReader=Reader)


if __name__ == "__main__":
    unittest.main()
