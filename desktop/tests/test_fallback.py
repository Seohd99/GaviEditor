import os
import tempfile
import unittest

from gavi_desktop.fallback import FileReader
from gavi_desktop.model import read_page


class FallbackTests(unittest.TestCase):
    def test_real_file_and_change_detection(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "한글.txt")
            with open(path, "wb") as output:
                output.write("첫 줄\r\n끝\n".encode())
            reader = FileReader(path)
            self.assertEqual(read_page(reader, 0, 10).lines, ("첫 줄", "끝"))
            self.assertEqual(reader.read(reader.size, 1), b"")
            with self.assertRaises(ValueError):
                reader.read(0, 1024 * 1024 + 1)
            with open(path, "ab") as output:
                output.write(b"changed")
            self.assertFalse(reader.check_unchanged())
            reader.file.close()
