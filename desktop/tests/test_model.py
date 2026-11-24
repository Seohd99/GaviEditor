import os
import re
import tempfile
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


def page_through(reader, count=1):
    """Follow next_offset from 0; return the shown text and the visited page offsets."""
    parts, offsets, offset = [], [], 0
    while offset < reader.size:
        page = model.read_page(reader, offset, count)
        assert page.offset == offset, (page.offset, offset)
        assert page.next_offset > offset, (page.next_offset, offset)
        for index, line in enumerate(page.lines):
            parts.append(line)
            if index < len(page.lines) - 1 or not page.truncated:
                parts.append("\n")
        offsets.append(offset)
        offset = page.next_offset
    return "".join(parts), offsets


def shown(data):
    """Expected text of page_through: replaced invalid UTF-8, one LF per line ending."""
    text = re.sub("\r\n|\r", "\n", data.decode("utf-8", errors="replace"))
    return text if text.endswith("\n") else text + "\n"


def kinds_of(text):
    return frozenset({"\r\n": "CRLF", "\r": "CR", "\n": "LF"}[match.group()]
                     for match in re.finditer("\r\n|\r|\n", text))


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

    def test_valid_characters_split_by_window_end_page_without_loss(self):
        for character in ("é", "가", "😀"):
            width = len(character.encode())
            for prefix in range(width):
                with self.subTest(character=character, prefix=prefix):
                    data = b"x" * prefix + character.encode() * (2_600_000 // width) + b"\nend"
                    reader = Reader(data)
                    first = model.read_page(reader, 0, 1)
                    self.assertEqual(first.next_offset, model.MAX_READ - (model.MAX_READ - prefix) % width)
                    self.assertTrue(first.truncated)
                    self.assertNotIn("�", first.lines[0])
                    self.assertEqual(model.read_viewport(reader, 0, 3).lines, first.lines)
                    text, offsets = page_through(reader)
                    self.assertEqual(text, shown(data))
                    self.assertGreater(len(offsets), 4)
                    for offset in offsets:
                        data[:offset].decode()  # every page starts on a character boundary
                    self.assertTrue(all(length <= model.MAX_READ for _, length in reader.requests))

    def test_crlf_split_by_window_end_continues_at_next_line(self):
        for wrap in (Reader, lambda data: model.CachedReader(Reader(data))):
            data = b"x" * (model.MAX_READ - 1) + b"\r\nnext\r\nlast"
            reader = wrap(data)
            first = model.read_page(reader, 0, 3)
            self.assertEqual(first.lines, ("x" * (model.MAX_READ - 1),))
            self.assertFalse(first.truncated)
            self.assertEqual(first.next_offset, model.MAX_READ + 1)
            self.assertEqual(model.read_page(reader, first.next_offset, 3).lines, ("next", "last"))
            self.assertEqual(page_through(reader, 3)[0], shown(data))

    def test_lone_cr_and_final_crlf_at_window_end(self):
        reader = Reader(b"x" * (model.MAX_READ - 1) + b"\rnext")
        first = model.read_page(reader, 0, 3)
        self.assertEqual(first.next_offset, model.MAX_READ)
        self.assertEqual(model.read_page(reader, first.next_offset, 3).lines, ("next",))
        reader = Reader(b"x" * (model.MAX_READ - 1) + b"\r\n")
        self.assertEqual(model.read_page(reader, 0, 3).next_offset, reader.size)
        page = model.read_viewport(reader, 0, 3)
        self.assertEqual((page.lines, page.next_offset), (("x" * (model.MAX_READ - 1),), reader.size))

    def test_character_after_newline_at_window_end_moves_to_next_page(self):
        data = b"x" * (model.MAX_READ - 2) + b"\n" + "가".encode() + b"\nend"
        reader = Reader(data)
        first = model.read_page(reader, 0, 5)
        self.assertEqual(first.lines, ("x" * (model.MAX_READ - 2),))
        self.assertFalse(first.truncated)
        self.assertEqual(first.next_offset, model.MAX_READ - 1)
        self.assertEqual(model.read_page(reader, first.next_offset, 5).lines, ("가", "end"))
        self.assertEqual(page_through(reader, 5)[0], shown(data))

    def test_invalid_or_eof_incomplete_utf8_is_still_replaced(self):
        cases = (
            b"x" * (model.MAX_READ - 1) + b"\xff" + b"y" * 10,
            b"x" * (model.MAX_READ - 1) + b"\xea" + b"y" * 10,
            b"x" * (model.MAX_READ - 2) + b"\xed\xa0\x80tail",
            b"x" * (model.MAX_READ - 2) + b"\xf4\x90\x80\x80tail",
            b"abc" + "가".encode()[:2],
        )
        for data in cases:
            with self.subTest(tail=data[-12:]):
                text, _ = page_through(Reader(data))
                self.assertEqual(text, shown(data))
                self.assertIn("�", text)
        self.assertEqual(model.read_page(Reader(b"abc" + "가".encode()[:2]), 0, 2).lines, ("abc�",))

    def test_seek_inside_long_line_aligns_without_hiding_invalid_bytes(self):
        data = b"x" * 600_000 + b"\x80" * 10 + "가".encode() * 10 + b"\r\n" + b"y" * 600_000
        reader = Reader(data)
        page = model.read_page(reader, 600_005, 1)
        self.assertEqual(page.offset, 600_005)
        self.assertEqual(page.lines, ("�" * 5 + "가" * 10,))
        page = model.read_page(reader, 600_011, 1)
        self.assertEqual((page.offset, page.lines), (600_013, ("가" * 9,)))
        page = model.read_page(reader, 600_041, 1)  # between CR and LF
        self.assertEqual(page.offset, 600_042)
        self.assertTrue(page.lines[0].startswith("yyy"))

    def test_next_offset_advances_without_loss_when_line_start_is_in_lookback(self):
        # read_page realigns to a line start found in its look-back window, so a
        # page may begin before the requested offset, but never after it.
        data = b"h" * 600_000 + b"\n" + "가😀é".encode() * 300_000 + b"\nend"
        reader = Reader(data)
        offset = pages = realigned = 0
        while offset < reader.size:
            page = model.read_page(reader, offset, 1)
            self.assertLessEqual(page.offset, offset)
            self.assertGreater(page.next_offset, offset)
            realigned += page.offset < offset
            source = data[page.offset:page.next_offset].decode()
            self.assertEqual(page.lines[0], source.rstrip("\n"))
            self.assertEqual(page.truncated, not source.endswith("\n") and page.next_offset < reader.size)
            offset, pages = page.next_offset, pages + 1
        self.assertEqual(realigned, 1)
        self.assertLess(pages, 12)
        self.assertTrue(all(length <= model.MAX_READ for _, length in reader.requests))

    def test_native_reader_pages_split_characters_and_crlf_without_loss(self):
        try:
            import gavi_core
        except ImportError:
            self.skipTest("gavi_core is not built")
        samples = (b"x" * (model.MAX_READ - 1) + b"\r\nnext\r\nlast",
                   "가😀é".encode() * 300_000 + b"\nend")
        results = []
        with tempfile.TemporaryDirectory() as directory:
            for index, data in enumerate(samples):
                path = os.path.join(directory, f"split{index}.txt")
                with open(path, "wb") as file:
                    file.write(data)
                native = gavi_core.FileReader(path)
                reader = model.CachedReader(native)
                try:
                    results.append(page_through(reader, 2))
                finally:
                    del reader, native
        self.assertEqual(results[0][1], [0, model.MAX_READ + 1])
        for data, (text, offsets) in zip(samples, results):
            self.assertEqual(text, shown(data))
        self.assertGreater(len(results[1][1]), 4)

    def test_index_reports_newline_kinds_from_the_same_pass(self):
        cases = (b"", b"abc", b"a\nb\n", b"a\r\nb", b"a\rb", b"a\nb\r", b"a\r\nb\rc\nd\r",
                 "가\r\n나\r\n".encode(), b"\r", b"\r\n")
        for chunk in (1, 2, 3, model.CHUNK):
            for data in cases:
                with self.subTest(chunk=chunk, data=data):
                    calls = []
                    reader = Reader(data)
                    with patch.object(model, "CHUNK", chunk):
                        result = model.build_index(reader, lambda: False, lambda *_: None, stride=1,
                                                   newline_progress=calls.append)
                        plain = model.build_index(Reader(data), lambda: False, lambda *_: None, stride=1)
                    expected = kinds_of(data.decode())
                    self.assertEqual(result, plain)
                    self.assertEqual(calls[-1], expected)
                    self.assertTrue(all(type(kinds) is frozenset and kinds <= expected for kinds in calls))
                    updates = calls[:-1]
                    self.assertTrue(all(old < new for old, new in zip([frozenset()] + updates, updates)))
                    # One sequential pass: each byte is requested exactly once.
                    self.assertEqual(reader.requests,
                                     [(offset, min(chunk, len(data) - offset)) for offset in range(0, len(data), chunk)])

    def test_index_newline_progress_has_no_final_set_after_cancel_or_change(self):
        data = b"a\nb\r\nc\rd"
        reader = Reader(data)
        calls, done = [], []
        with patch.object(model, "CHUNK", 2):
            model.build_index(reader, lambda: bool(done), lambda offset, _total: done.append(offset),
                              newline_progress=calls.append)
        self.assertEqual(calls, [frozenset({"LF"})])
        self.assertEqual(reader.requests, [(0, 2)])

        reader = Reader(data)
        calls = []

        def change(_offset, _total):
            reader.unchanged = False

        with patch.object(model, "CHUNK", 2), self.assertRaises(OSError):
            model.build_index(reader, lambda: False, change, newline_progress=calls.append)
        self.assertEqual(calls, [frozenset({"LF"})])

    def test_index_positional_arguments_and_progress_are_unchanged(self):
        progress = []
        result = model.build_index(Reader(b"a\nb\r\nc"), lambda: False, lambda *args: progress.append(args), 1)
        self.assertEqual(result, ([(0, 0), (1, 2), (2, 5)], 3))
        self.assertEqual(progress, [(6, 6)])

    def test_sparse_checkpoints_are_unchanged_by_newline_progress(self):
        data = b"\n" * 40_000 + b"\r\n" * 20_000 + b"\r" * 10_000 + b"x"
        reader = Reader(data)
        calls = []
        points, lines = model.build_index(reader, lambda: False, lambda *_: None, stride=1,
                                          newline_progress=calls.append)
        self.assertEqual((points, lines), model.build_index(Reader(data), lambda: False, lambda *_: None, stride=1))
        self.assertEqual(lines, 70_001)
        self.assertLessEqual(len(points), 65_536)
        stride = points[1][0]
        self.assertGreater(stride, 1)
        line_starts = [0, *(match.end() for match in re.finditer(rb"\r\n|\r|\n", data))]
        self.assertTrue(all(line % stride == 0 and line_starts[line] == offset for line, offset in points))
        self.assertEqual(calls[-1], frozenset({"LF", "CRLF", "CR"}))
        self.assertEqual(reader.requests, [(0, len(data))])


if __name__ == "__main__":
    unittest.main()
