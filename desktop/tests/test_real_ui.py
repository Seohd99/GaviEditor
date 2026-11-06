import os
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from gavi_desktop.app import Window
from PySide6.QtWidgets import QApplication


class RealFileUiTest(unittest.TestCase):
    def test_open_and_seek_real_file(self):
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "한글.txt")
            with open(path, "wb") as output:
                output.write("처음\r\n끝".encode())
            window = Window()
            window.show()
            window.open_file(path)
            deadline = time.monotonic() + 5
            while not window.first_page and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            self.assertTrue(window.first_page)
            self.assertEqual(window.viewer.lines, ("처음", "끝"))
            window.seek(window.size)
            while window.viewer.lines != ("끝",) and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.005)
            self.assertEqual(window.viewer.lines, ("끝",))
            window.close()
            window.pool.shutdown(wait=True)
            window.reader = None
