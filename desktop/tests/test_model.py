import unittest
from unittest.mock import patch

from gavi_desktop import model


class Reader:
    def __init__(self, data):
        self.data = data
        self.size = len(data)
        self.requests = []
        self.unchanged = True

    def check_unchanged(self):
        return self.unchanged

    def read(self, offset, length):
        self.requests.append((offset, length))
        return self.data[offset:offset + length]


class ModelTests(unittest.TestCase):
    def test_mixed_endings_utf8_and_invalid(self):
        reader = Reader("가\r\n나\r다\n".encode() + b"\xff")
        page = model.read_page(reader, 0, 10)
        self.assertEqual(page.lines, ("가", "나", "다", "�"))
        self.assertEqual(page.next_offset, reader.size)

    def test_chunk_boundary_crlf_index(self):
        reader = Reader(b"a\r\nb\rc\nd\r")
        with patch.object(model, "CHUNK", 2):
            points, lines = model.build_index(reader, lambda: False, lambda *_: None, stride=1)
        self.assertEqual(lines, 5)
        self.assertEqual(points, [(0, 0), (1, 3), (2, 5), (3, 7), (4, 9)])

    def test_empty_and_eof(self):
        self.assertEqual(model.read_page(Reader(b""), 0, 2).lines, ("",))
        self.assertEqual(model.read_page(Reader(b"a\n"), 2, 2).lines, ("",))

    def test_end_viewport_shows_last_lines_instead_of_blank(self):
        reader = Reader(b''.join(f'{i:03d}\n'.encode() for i in range(20)))
        page = model.read_viewport(reader, reader.size, 5)
        self.assertEqual(page.lines[-1], '019')
        self.assertGreaterEqual(len(page.lines), 4)
        self.assertEqual(page.next_offset, reader.size)

    def test_end_viewport_with_and_without_final_newline(self):
        for ending in (b'\n', b'\r\n', b''):
            reader = Reader(b'\r\n'.join(str(i).encode() for i in range(20)) + ending)
            page = model.read_viewport(reader, reader.size, 5)
            self.assertEqual(page.lines, ('15', '16', '17', '18', '19'))
            self.assertTrue(page.at_end)

    def test_reads_are_bounded_for_long_line(self):
        reader = Reader(b"x" * (model.MAX_READ * 3))
        page = model.read_page(reader, model.MAX_READ, 10)
        self.assertTrue(page.truncated)
        self.assertTrue(all(n <= model.MAX_READ for _, n in reader.requests))

    def test_modified_file(self):
        reader = Reader(b"foo")
        reader.unchanged = False
        with self.assertRaises(OSError):
            model.read_page(reader, 0, 2)

    def test_cancel_index(self):
        reader = Reader(b"abc")
        self.assertEqual(model.build_index(reader, lambda: True, lambda *_: None), ([(0, 0)], 1))
        self.assertEqual(reader.requests, [])

    def test_move_lines_mixed_newlines(self):
        reader = Reader(b'a\r\nb\rc\nd')
        self.assertEqual(model.move_lines(reader, 0, 2), 5)
        self.assertEqual(model.move_lines(reader, 5, -2), 0)
        self.assertEqual(model.move_lines(reader, 5, 1), 7)
        self.assertEqual(model.move_lines(reader, 7, -1), 5)

    def test_move_over_line_longer_than_window(self):
        first = b'x' * (model.MAX_READ + 500) + b'\r\n'
        reader = Reader(first + b'end')
        self.assertEqual(model.move_lines(reader, 0, 1), len(first))
        self.assertEqual(model.move_lines(reader, len(first), -1), 0)

    def test_move_cancelled_during_long_line(self):
        reader = Reader(b'x' * (model.MAX_READ * 3))
        with self.assertRaises(model.ScrollCancelled):
            model.move_lines(reader, 0, 1, lambda: True)

    def test_crlf_crossing_forward_window(self):
        first = b'x' * (model.MAX_READ - 1) + b'\r\n'
        reader = Reader(first + b'end')
        self.assertEqual(model.move_lines(reader, 0, 1), len(first))

    def test_cached_windows_reused_and_changed_files_rejected(self):
        source = Reader(b'line\r\n' * 100)
        reader = model.CachedReader(source)
        self.assertEqual(model.read_page(reader, 0, 3).lines, ('line',) * 3)
        self.assertEqual(model.read_page(reader, 6, 3).lines, ('line',) * 3)
        self.assertEqual(len(source.requests), 1)
        source.unchanged = False
        with self.assertRaises(OSError):
            model.read_page(reader, 6, 3)

    def test_crlf_crossing_aligned_window_start(self):
        data = b'a' * (65536 - 1) + b'\r\n' + b'line\n' * 110000
        reader = model.CachedReader(Reader(data))
        page = model.read_page(reader, 65536 + 1 + 524288, 3)
        self.assertEqual(page.lines, ('line',) * 3)


if __name__ == "__main__":
    unittest.main()
