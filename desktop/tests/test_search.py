import io
import random
import re

import pytest
from gavi_desktop import search
from gavi_desktop.editing import is_boundary
from gavi_desktop.search import (
    CHUNK,
    MAX_PATTERN,
    _boundary_in,
    count_utf8,
    find_previous_utf8,
    find_utf8,
    iter_insensitive_matches,
    replace_all_utf8,
)


class Reader:
    def __init__(self, data, *, max_read=None):
        self.data = data
        self.size = len(data)
        self.revision = 0
        self.requests = []
        self.calls = []
        self.checks = 0
        self.max_read = max_read

    def read(self, offset, length):
        if self.max_read is not None and length > self.max_read:
            raise ValueError("read length must not exceed the reader limit")
        self.requests.append(length)
        self.calls.append((offset, length))
        return self.data[offset:offset + length]

    def check_unchanged(self):
        self.checks += 1
        return True


def assert_forward_reads(calls, first, end, chunk=CHUNK):
    """Every byte from first to end is read once, in order, in bounded blocks."""
    position = first
    for offset, length in calls:
        assert offset == position
        assert 0 < length <= chunk
        position += length
    assert position == end


def test_search_crosses_chunk_and_moves_forward():
    data = b"a" * (CHUNK - 1) + "한글".encode() + b" / " + "한글".encode()
    reader = Reader(data)
    first = find_utf8(reader, "한글")
    assert first == (CHUNK - 1, CHUNK + 5)
    assert find_utf8(reader, "한글", first[1]) == (CHUNK + 8, CHUNK + 14)
    assert find_utf8(reader, "missing") is None
    assert max(reader.requests) <= CHUNK


def test_insensitive_search_preserves_original_byte_spans_across_chunks():
    prefix = b"x" * (CHUNK - 1)
    first = "Kelvin".encode()
    second = b"KELVIN"
    data = prefix + first + b"\xff/" + second + b"\r\n"
    reader = Reader(data)
    start = len(prefix)
    end = start + len(first)
    assert find_utf8(reader, "kelvin") is None
    assert find_utf8(reader, "kelvin", case_sensitive=False) == (start, end)
    assert find_utf8(reader, "kelvin", end, case_sensitive=False) == (end + 2, end + 8)
    assert count_utf8(reader, "kelvin", case_sensitive=False) == (2, (start, end))
    assert count_utf8(reader, "\n", case_sensitive=False) == (0, None)

    output = io.BytesIO()
    assert replace_all_utf8(reader, "kelvin", "unit", output, case_sensitive=False) == 2
    assert output.getvalue() == prefix + b"unit\xff/unit\r\n"
    assert max(reader.requests) <= CHUNK


def test_search_cancellation_boundaries_and_limits():
    reader = Reader(b"a\r\nb\n")
    assert find_utf8(reader, "\n") == (4, 5)
    with pytest.raises(InterruptedError):
        find_utf8(reader, "a", cancelled=lambda: True)
    with pytest.raises(ValueError):
        find_utf8(reader, "")
    with pytest.raises(ValueError):
        find_utf8(reader, "x" * (MAX_PATTERN + 1))


def test_search_detects_revision_change():
    reader = Reader(b"a" * (CHUNK + 1))
    original = reader.read

    def mutate(offset, length):
        data = original(offset, length)
        reader.revision += 1
        return data

    reader.read = mutate
    with pytest.raises(OSError, match="변경"):
        find_utf8(reader, "z")


def test_count_utf8_crosses_chunk_and_checks_boundaries():
    data = b"a" * (CHUNK - 1) + "한글".encode() + b" / " + "한글".encode() + b"\r\n"
    reader = Reader(data)
    count, first = count_utf8(reader, "한글")
    assert count == 2
    assert first == (CHUNK - 1, CHUNK + 5)
    assert max(reader.requests) <= CHUNK

    # A bare '\n' inside '\r\n' is not a valid match boundary.
    assert count_utf8(Reader(b"a\r\nb\n"), "\n") == (1, (4, 5))


def test_replace_all_utf8_streams_across_chunks_and_preserves_bom():
    prefix = b"\xef\xbb\xbf"
    body = b"x" * (CHUNK - 2) + "한글".encode() + b" mid " + "한글".encode() + b"\r\ntail\n"
    reader = Reader(prefix + body)
    output = io.BytesIO()
    count = replace_all_utf8(reader, "한글", "KOR", output, start=len(prefix))
    assert count == 2
    assert output.getvalue() == prefix + b"x" * (CHUNK - 2) + b"KOR mid KOR\r\ntail\n"
    assert max(reader.requests) <= CHUNK

    # Does not split CRLF when replacing '\n'.
    crlf_reader = Reader(b"a\r\nb\n")
    crlf_out = io.BytesIO()
    assert replace_all_utf8(crlf_reader, "\n", "<LF>", crlf_out) == 1
    assert crlf_out.getvalue() == b"a\r\nb<LF>"


def reference_spans(data, text, start, case_sensitive):
    """Whole-buffer search with editing.is_boundary as the boundary oracle."""
    document = Reader(data)
    spans = []
    if case_sensitive:
        needle = text.encode()
        position = data.find(needle, start)
        while position >= 0:
            end = position + len(needle)
            if is_boundary(document, position) and is_boundary(document, end):
                spans.append((position, end))
                position = data.find(needle, end)
            else:
                position = data.find(needle, position + 1)
        return spans
    decoded = data[start:].decode("utf-8", "surrogateescape")
    pattern = re.compile(re.escape(text), re.IGNORECASE)
    index = 0
    while match := pattern.search(decoded, index):
        begin = start + len(decoded[:match.start()].encode("utf-8", "surrogateescape"))
        end = begin + len(match.group().encode("utf-8", "surrogateescape"))
        if is_boundary(document, begin) and is_boundary(document, end):
            spans.append((begin, end))
            index = match.end()
        else:
            index = match.start() + 1
    return spans


def reference_replace(data, spans, replacement):
    parts = []
    last = 0
    for begin, end in spans:
        parts += [data[last:begin], replacement]
        last = end
    return b"".join(parts) + data[last:]


def reference_previous_span(data, text, start, end, case_sensitive):
    """Rightmost valid match in ``data[start:end]`` (allowing overlapping starts)."""
    document = Reader(data)
    spans = []
    if case_sensitive:
        needle = text.encode()
        position = data.find(needle, start, end)
        while position >= 0:
            finish = position + len(needle)
            if finish <= end and is_boundary(document, position) and is_boundary(document, finish):
                spans.append((position, finish))
            position = data.find(needle, position + 1, end)
        return spans[-1] if spans else None
    decoded = data[start:end].decode("utf-8", "surrogateescape")
    pattern = re.compile(re.escape(text), re.IGNORECASE)
    index = 0
    while match := pattern.search(decoded, index):
        begin = start + len(decoded[:match.start()].encode("utf-8", "surrogateescape"))
        finish = begin + len(match.group().encode("utf-8", "surrogateescape"))
        if is_boundary(document, begin) and is_boundary(document, finish):
            spans.append((begin, finish))
        index = match.start() + 1
    return spans[-1] if spans else None


KELVIN = chr(0x212A)  # KELVIN SIGN: 3 UTF-8 bytes that match "k" ignoring case.
BOUNDARY_TOKENS = [
    b"\r", b"\n", b"a", "é".encode(), "가".encode(), "😀".encode(), "\U0010ffff".encode(),
    b"\xed\xa0\x80", b"\xe0\x80\x80", b"\xf4\x90\x80\x80", b"\xc0\xaf", b"\xe3\x81", b"\xf0\x9f\x98",
]


def test_boundary_in_agrees_with_is_boundary_from_its_minimal_window():
    rng = random.Random(7)
    for _ in range(3000):
        data = b"".join(rng.choice(BOUNDARY_TOKENS) if rng.random() < 0.7 else bytes([rng.randrange(256)])
                        for _ in range(rng.randrange(0, 8)))
        document = Reader(data)
        for offset in range(len(data) + 1):
            expected = is_boundary(document, offset)
            left = max(0, offset - 3)
            assert _boundary_in(data[left:offset + 3], offset - left) == expected, (data, offset)
            assert _boundary_in(data, offset) == expected, (data, offset)


STREAM_TOKENS = [
    b"a", b"A", b"aa", b"aAa", b"\r", b"\n", b"\r\n", "가".encode(), b"\xea", b"\xb0", b"\x80", b"\xff",
    b"\xf0\x9f", KELVIN.encode(), "ſ".encode(), b"s", b"k", b"K", "😀".encode(),
]
STREAM_PATTERNS = ["a", "aa", "aa", "A\r", "\n", "\r", "\r\n", "\na", "가", "k", "sk", "가a", "😀", "a" + KELVIN]


@pytest.mark.parametrize("chunk", [1, 2, 5, 11])
def test_streaming_matches_whole_buffer_reference_at_every_seam(monkeypatch, chunk):
    monkeypatch.setattr(search, "CHUNK", chunk)
    rng = random.Random(chunk)
    for _ in range(300):
        data = b"".join(rng.choice(STREAM_TOKENS) for _ in range(rng.randrange(0, 24)))
        text = rng.choice(STREAM_PATTERNS)
        start = rng.randrange(0, len(data) + 1)
        for case_sensitive in (True, False):
            expected = reference_spans(data, text, start, case_sensitive)
            first = expected[0] if expected else None
            context = (data, text, start, case_sensitive)

            reader = Reader(data)
            assert find_utf8(reader, text, start, case_sensitive=case_sensitive) == first, context
            assert max(reader.requests, default=0) <= chunk

            reader = Reader(data)
            assert count_utf8(reader, text, start, case_sensitive=case_sensitive) == (len(expected), first), context
            assert_forward_reads(reader.calls, max(0, start - 3), len(data), chunk)

            reader = Reader(data)
            output = io.BytesIO()
            replaced = replace_all_utf8(reader, text, "<>", output, start=start, case_sensitive=case_sensitive)
            assert (replaced, output.getvalue()) == (len(expected), reference_replace(data, expected, b"<>")), context
            assert_forward_reads(reader.calls, 0, len(data), chunk)

            if not case_sensitive:
                assert list(iter_insensitive_matches(Reader(data), text, start, lambda: False)) == expected

            prev_expected = reference_previous_span(data, text, 0, start, case_sensitive)
            reader = Reader(data)
            assert find_previous_utf8(reader, text, start, case_sensitive=case_sensitive) == prev_expected, context
            assert max(reader.requests, default=0) <= chunk


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_dense_matches_read_once_and_check_changes_per_chunk(case_sensitive):
    data = b"a" * 1024
    reader = Reader(data)
    assert count_utf8(reader, "a", case_sensitive=case_sensitive) == (1024, (0, 1))
    assert reader.calls == [(0, 1024)]
    assert reader.checks <= 4

    reader = Reader(data)
    output = io.BytesIO()
    assert replace_all_utf8(reader, "a", "bc", output, case_sensitive=case_sensitive) == 1024
    assert output.getvalue() == b"bc" * 1024
    assert reader.calls == [(0, 1024)]
    assert reader.checks <= 4

    reader = Reader(data)
    assert find_utf8(reader, "a", 512, case_sensitive=case_sensitive) == (512, 513)
    assert reader.calls == [(509, 515)]

    # Multi-byte characters, CRLF and malformed bytes are judged from the same read.
    mixed = ("가a\r\n".encode() + b"\xff") * 128
    reader = Reader(mixed)
    assert count_utf8(reader, "a", case_sensitive=case_sensitive) == (128, (3, 4))
    assert count_utf8(reader, "\n", case_sensitive=case_sensitive) == (0, None)
    output = io.BytesIO()
    assert replace_all_utf8(reader, "가", "A", output, case_sensitive=case_sensitive) == 128
    assert output.getvalue() == b"Aa\r\n\xff" * 128
    assert reader.calls == [(0, len(mixed))] * 3


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_find_returns_after_the_first_chunk_with_a_match(case_sensitive):
    reader = Reader(b"x" * 10 + b"a" + b"x" * (3 * CHUNK))
    assert find_utf8(reader, "a", case_sensitive=case_sensitive) == (10, 11)
    assert reader.calls == [(0, CHUNK)]


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_replace_from_large_start_copies_prefix_in_bounded_reads(case_sensitive):
    start = 1024 * 1024 + 1
    data = b"a" * start + b"aAa\r\n"
    reader = Reader(data, max_read=CHUNK)
    progress = []
    output = io.BytesIO()
    count = replace_all_utf8(reader, "a", "b", output, start=start, case_sensitive=case_sensitive,
                             progress=lambda done, total: progress.append((done, total)))
    assert count == (2 if case_sensitive else 3)
    assert output.getvalue() == b"a" * start + (b"bAb\r\n" if case_sensitive else b"bbb\r\n")
    assert_forward_reads(reader.calls, 0, len(data))
    assert progress[0] == (0, len(data))
    assert progress[-1] == (len(data), len(data))
    assert [done for done, _ in progress] == sorted(done for done, _ in progress)


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_search_from_large_start_reads_forward_with_three_bytes_of_context(case_sensitive):
    start = 3 * CHUNK + 1
    data = b"x" * (start - 1) + b"\r\nz\n"
    reader = Reader(data)
    assert find_utf8(reader, "\n", start, case_sensitive=case_sensitive) == (start + 2, start + 3)
    assert reader.calls == [(start - 3, len(data) - start + 3)]
    reader = Reader(data)
    assert count_utf8(reader, "\n", start, case_sensitive=case_sensitive) == (1, (start + 2, start + 3))
    assert count_utf8(reader, "\r\n", start - 1, case_sensitive=case_sensitive) == (1, (start - 1, start + 1))


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_crlf_split_by_chunk_seam_is_never_matched_in_half(case_sensitive):
    # CRLF straddles the first seam; the first "b\r" needs the next chunk to be rejected.
    data = b"x" * (CHUNK - 2) + b"b\r" + b"\nb\r!"
    reader = Reader(data)
    assert find_utf8(reader, "b\r", case_sensitive=case_sensitive) == (CHUNK + 1, CHUNK + 3)
    assert count_utf8(reader, "\n", case_sensitive=case_sensitive) == (0, None)
    assert count_utf8(reader, "\r", case_sensitive=case_sensitive) == (1, (CHUNK + 2, CHUNK + 3))
    assert count_utf8(reader, "\r\n", case_sensitive=case_sensitive) == (1, (CHUNK - 1, CHUNK + 1))
    output = io.BytesIO()
    assert replace_all_utf8(reader, "b\r", "B", output, case_sensitive=case_sensitive) == 1
    assert output.getvalue() == b"x" * (CHUNK - 2) + b"b\r\nB!"
    output = io.BytesIO()
    assert replace_all_utf8(reader, "\n", "<LF>", output, case_sensitive=case_sensitive) == 0
    assert output.getvalue() == data
    assert max(reader.requests) <= CHUNK


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_matches_do_not_overlap(case_sensitive):
    reader = Reader(b"aaaaa")
    assert count_utf8(reader, "aa", case_sensitive=case_sensitive) == (2, (0, 2))
    output = io.BytesIO()
    assert replace_all_utf8(reader, "aa", "b", output, case_sensitive=case_sensitive) == 2
    assert output.getvalue() == b"bba"
    reader = Reader(b"aAaaA")
    assert count_utf8(reader, "AA", case_sensitive=False) == (2, (0, 2))
    assert count_utf8(reader, "AA", case_sensitive=True) == (0, None)


def test_insensitive_matches_of_other_byte_lengths_cross_seams():
    # LATIN SMALL LETTER LONG S is split by the seam and matches "s" in 2 bytes.
    data = b"x" * (CHUNK - 1) + "ſK".encode() + b"\r\n"
    reader = Reader(data)
    span = (CHUNK - 1, CHUNK + 2)
    assert find_utf8(reader, "sk", case_sensitive=False) == span
    assert count_utf8(reader, "SK", case_sensitive=False) == (1, span)
    output = io.BytesIO()
    assert replace_all_utf8(reader, "sk", "-", output, case_sensitive=False) == 1
    assert output.getvalue() == b"x" * (CHUNK - 1) + b"-\r\n"

    # A 4096-byte pattern matches 12288 bytes of KELVIN SIGN across the seam.
    pattern = "k" * MAX_PATTERN
    match = KELVIN.encode() * MAX_PATTERN
    prefix = b"y" * (CHUNK - 5000)
    data = prefix + match + b"\r\n"
    reader = Reader(data)
    span = (len(prefix), len(prefix) + len(match))
    assert find_utf8(reader, pattern) is None
    assert find_utf8(reader, pattern, case_sensitive=False) == span
    assert count_utf8(reader, pattern, case_sensitive=False) == (1, span)
    output = io.BytesIO()
    assert replace_all_utf8(reader, pattern, "K", output, case_sensitive=False) == 1
    assert output.getvalue() == prefix + b"K\r\n"
    assert max(reader.requests) <= CHUNK
    with pytest.raises(ValueError):
        find_utf8(reader, "k" * (MAX_PATTERN + 1), case_sensitive=False)
    with pytest.raises(ValueError):
        replace_all_utf8(reader, "k", "x" * (MAX_PATTERN + 1), io.BytesIO(), case_sensitive=False)


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_cancellation_is_polled_between_matches_of_one_chunk(case_sensitive):
    polls = 0

    def cancelled():
        nonlocal polls
        polls += 1
        return polls > 10

    reader = Reader(b"a" * 1024)
    with pytest.raises(InterruptedError, match="취소"):
        count_utf8(reader, "a", cancelled=cancelled, case_sensitive=case_sensitive)
    assert len(reader.calls) == 1
    polls = 0
    with pytest.raises(InterruptedError, match="conversion cancelled"):
        replace_all_utf8(Reader(b"a" * 1024), "a", "b", io.BytesIO(), cancelled=cancelled,
                         case_sensitive=case_sensitive)


@pytest.mark.parametrize("case_sensitive", [True, False])
@pytest.mark.parametrize("operation", ["find", "count", "replace", "iterate"])
def test_external_change_after_a_read_is_reported(case_sensitive, operation):
    if operation == "iterate" and case_sensitive:
        pytest.skip("iter_insensitive_matches is case-insensitive only")
    reader = Reader(b"z" * 64 + b"a")
    original = reader.read
    changed = []

    def read(offset, length):
        data = original(offset, length)
        changed.append(True)
        return data

    reader.read = read
    reader.check_unchanged = lambda: not changed
    run = {
        "find": lambda: find_utf8(reader, "a", case_sensitive=case_sensitive),
        "count": lambda: count_utf8(reader, "a", case_sensitive=case_sensitive),
        "replace": lambda: replace_all_utf8(reader, "a", "b", io.BytesIO(), case_sensitive=case_sensitive),
        # No span from a read is handed out before that read is validated.
        "iterate": lambda: next(iter_insensitive_matches(reader, "a", 0, lambda: False)),
    }[operation]
    with pytest.raises(OSError, match="변경"):
        run()


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_replace_rejects_unexpected_revision_before_reading(case_sensitive):
    reader = Reader(b"a")
    with pytest.raises(OSError, match="변경"):
        replace_all_utf8(reader, "a", "b", io.BytesIO(), expected_revision=5, case_sensitive=case_sensitive)
    assert reader.calls == []
    with pytest.raises(ValueError):
        count_utf8(reader, "a", 2, case_sensitive=case_sensitive)


@pytest.mark.parametrize("change", ["revision", "file", "size"])
@pytest.mark.parametrize("data", [b"aAaA", b"a"])
def test_public_iterator_revalidates_the_document_between_spans(change, data):
    # The caller runs between spans; a change made there must stop the very next
    # next() even when the span is already decoded from the same chunk, or when
    # no span is left.
    reader = Reader(data)
    reader.revision = 1
    unchanged = [True]
    reader.check_unchanged = lambda: unchanged[0]
    matches = iter_insensitive_matches(reader, "a", 0, lambda: False, expected_revision=1)
    assert next(matches) == (0, 1)
    if change == "revision":
        reader.revision = 2
    elif change == "file":
        unchanged[0] = False
    else:
        reader.size += 1
    with pytest.raises(OSError, match="변경"):
        next(matches)
    assert reader.calls == [(0, len(data))]


def test_public_iterator_still_reads_dense_input_once():
    reader = Reader(b"a" * 1024)
    spans = list(iter_insensitive_matches(reader, "A", 0, lambda: False))
    assert spans == [(index, index + 1) for index in range(1024)]
    assert reader.calls == [(0, 1024)]


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_find_previous_utf8_crosses_chunks_handles_overlap_and_checks_changes(case_sensitive):
    data = "한글".encode() + b" " + b"x" * (CHUNK - 1) + "한글".encode() + b"\r\naaa"
    reader = Reader(data)
    second = (CHUNK + 6, CHUNK + 12)
    assert find_previous_utf8(reader, "한글", len(data), case_sensitive=case_sensitive) == second
    assert max(reader.requests) <= CHUNK
    # Searching near the end avoids scanning the whole prefix before the chunk.
    assert find_previous_utf8(Reader(data), "aaa", len(data), case_sensitive=case_sensitive) == (len(data) - 3, len(data))
    reader_tail = Reader(data)
    assert find_previous_utf8(reader_tail, "aaa", len(data), case_sensitive=case_sensitive) == (len(data) - 3, len(data))
    assert sum(reader_tail.requests) <= CHUNK

    assert find_previous_utf8(reader, "한글", second[0], case_sensitive=case_sensitive) == (0, 6)
    assert find_previous_utf8(reader, "한글", 0, case_sensitive=case_sensitive) is None
    assert find_previous_utf8(Reader(b"aaa"), "AA" if not case_sensitive else "aa", 3,
                              case_sensitive=case_sensitive) == (1, 3)

    # CRLF split check and start bound.
    crlf = Reader(b"a\r\nb\n")
    assert find_previous_utf8(crlf, "\n", 4, case_sensitive=case_sensitive) is None
    assert find_previous_utf8(crlf, "\n", 5, case_sensitive=case_sensitive) == (4, 5)
    assert find_previous_utf8(crlf, "a", 5, start=1, case_sensitive=case_sensitive) is None

    with pytest.raises(InterruptedError):
        find_previous_utf8(reader, "한글", len(data), cancelled=lambda: True, case_sensitive=case_sensitive)

    mutating = Reader(data)
    original_read = mutating.read

    def mutate(offset, length):
        block = original_read(offset, length)
        mutating.revision += 1
        return block

    mutating.read = mutate
    with pytest.raises(OSError, match="변경"):
        find_previous_utf8(mutating, "missing", len(data), case_sensitive=case_sensitive)
