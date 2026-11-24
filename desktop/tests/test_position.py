import pytest
from gavi_desktop.editing import next_offset
from gavi_desktop.position import CHUNK, PositionIndex, sample_newlines
from test_editing import MemoryDocument


class Document(MemoryDocument):
    def __init__(self, data):
        super().__init__(data)
        self.revision = 0

    def check_unchanged(self):
        return True


def test_positions_match_mixed_newlines_unicode_and_invalid_bytes():
    data = "가😀\r\n나\r끝\n".encode() + b"\xff\xe1\x80x"
    document = Document(data)
    index = PositionIndex(stride=3, max_points=4)
    offset = 0
    line = column = 1
    while True:
        assert index.locate(document, 0, offset) == (line, column)
        if offset == len(data):
            break
        end = next_offset(document, offset)
        unit = data[offset:end]
        if unit in (b"\r", b"\n", b"\r\n"):
            line, column = line + 1, 1
        else:
            column += 1
        offset = end
    assert len(index.points) <= 4


def test_positions_cross_chunks_reuse_checkpoints_and_reset_on_revision():
    data = b"x" * (CHUNK - 1) + "가\r\n나".encode() + b"z" * CHUNK
    document = Document(data)
    index = PositionIndex(stride=CHUNK, max_points=4)
    assert index.locate(document, 0, len(data)) == (2, CHUNK + 2)
    first_reads = len(document.read_lengths)
    assert index.locate(document, 0, len(data)) == (2, CHUNK + 2)
    assert len(document.read_lengths) - first_reads < first_reads
    document.data = b"new\ntext"
    document.revision = 1
    assert index.locate(document, 1, document.size) == (2, 5)
    assert index.points[0] == (0, 1, 1)


def test_position_rejects_cancel_stale_revision_and_invalid_boundary():
    document = Document("가\r\n".encode())
    index = PositionIndex()
    with pytest.raises(InterruptedError):
        index.locate(document, 0, document.size, cancelled=lambda: True)
    with pytest.raises(ValueError):
        index.locate(document, 0, 1)
    document.revision = 1
    with pytest.raises(OSError, match="changed"):
        index.locate(document, 0, 0)


def test_utf8_signature_does_not_add_a_visible_column():
    document = Document(b"\xef\xbb\xbfa")
    index = PositionIndex(skip_bom=True)
    assert index.locate(document, 0, 3) == (1, 1)
    assert index.locate(document, 0, 4) == (1, 2)
    assert PositionIndex(skip_bom=False).locate(document, 0, 3) == (1, 2)


@pytest.mark.parametrize("data,limit,expected", [
    (b"a\r\nb\r\n", 20, ("CRLF", True)),
    (b"a\rb\n", 20, ("혼합", True)),
    (b"abc", 20, ("없음", True)),
    (b"abcd\r\nnext\n", 5, ("CRLF", False)),
    (b"abcdefgh\n", 4, ("미확인", False)),
])
def test_newline_sample_reports_scope_and_crlf_boundary(data, limit, expected):
    assert sample_newlines(Document(data), 0, limit=limit) == expected


def _boundaries(document):
    offsets = [0]
    while offsets[-1] < document.size:
        offsets.append(next_offset(document, offsets[-1]))
    return offsets


@pytest.mark.parametrize("data,first", [
    ("가😀\r\n나\r끝\n".encode() + b"\xff\xe1\x80x\r\r\n\nlast", 0),
    (b"\xef\xbb\xbf" + "a\r\n가나다\rb\n\n".encode() + b"\xed\xa0\x80z", 3),
])
def test_measure_shift_matches_full_scan_between_any_two_offsets(data, first):
    from gavi_desktop.position import measure_shift

    document = Document(data)
    index = PositionIndex(stride=1, max_points=4096, skip_bom=bool(first))
    offsets = [offset for offset in _boundaries(document) if offset >= first]
    truth = {offset: index.locate(document, 0, offset) for offset in offsets}
    for old in offsets:
        for new in offsets:
            lines, column, relative = measure_shift(document, old, new, first=first)
            line, old_column = truth[old]
            assert line + lines == truth[new][0], (old, new)
            if column is not None:
                assert (old_column + column if relative else column) == truth[new][1], (old, new)
            else:
                # Only moving up into the middle of an earlier logical line hides the column.
                assert new < old and data[new - 1:new] not in (b"\r", b"\n")


def test_measure_shift_leaves_distant_rows_and_the_signature_to_the_index():
    from gavi_desktop.position import MAX_SHIFT_BYTES, measure_shift

    document = Document(b"\xef\xbb\xbf" + b"x\n" * (MAX_SHIFT_BYTES // 2 + 2))
    assert measure_shift(document, 3, 3 + MAX_SHIFT_BYTES + 2, first=3) is None
    assert measure_shift(document, 5, 0, first=3) is None
    assert measure_shift(document, 3, 5, first=3) == (1, 1, False)


def test_checkpoints_before_an_edit_survive_the_new_revision():
    data = b"line\n" * (CHUNK // 2)
    document = Document(data)
    index = PositionIndex(stride=CHUNK // 4, max_points=64)
    count = CHUNK // 2
    assert index.locate(document, 0, len(data)) == (count + 1, 1)
    edit = 2 * CHUNK + 3
    kept = [point for point in index.points if point[0] < edit]
    assert len(kept) == 3
    document.data = data[:edit] + b"\n\n" + data[edit:]
    document.revision = 1
    reads = len(document.read_lengths)
    unchanged = lambda old, new: edit if (old, new) == (0, 1) else None
    expected = (count + 3, 1)
    assert index.locate(document, 1, document.size, unchanged=unchanged) == expected
    assert index.points[:len(kept)] == kept
    assert sum(document.read_lengths[reads:]) <= document.size - kept[-1][0] + 256
    # Unknown history falls back to a full rescan from the start.
    document.revision = 2
    assert index.locate(document, 2, document.size, unchanged=lambda old, new: None) == expected
    assert index.points[0] == (0, 1, 1)


class RevisionDocument(Document):
    def __init__(self, data):
        super().__init__(data)
        self.revision = 1
        self._next = 2
        self._history = []

    def replace(self, offset, length, data):
        self._history.append((self.data, self.revision))
        super().replace(offset, length, data)
        self.revision, self._next = self._next, self._next + 1

    def undo(self):
        if not self._history:
            return False
        self.data, self.revision = self._history.pop()
        return True


def test_session_reports_the_prefix_shared_across_recorded_edits():
    from gavi_desktop.editing import EditingSession

    document = RevisionDocument(b"abcdef\nghij\n")
    session = EditingSession(document)
    session.select(8, 8)
    session.replace("X")
    session.select(3, 3)
    session.replace("Y")
    session.select(10, 10)
    session.replace("Z")
    assert session.unchanged_prefix(1, 2) == 8
    assert session.unchanged_prefix(1, 4) == 3
    assert session.unchanged_prefix(3, 4) == 10
    assert session.unchanged_prefix(4, 4) is None
    assert session.unchanged_prefix(4, 1) is None
    assert session.unchanged_prefix(99, 4) is None


def test_column_units_match_the_editor_unit_walk_for_malformed_bytes():
    import random

    from gavi_desktop.editing import _unit_length
    from gavi_desktop.position import _units

    def walk(data):
        count = offset = 0
        while offset < len(data):
            offset += _unit_length(data, offset)
            count += 1
        return count

    rng = random.Random(7)
    pieces = [b"a", b"\x80", b"\xbf", b"\xc0", b"\xc2", b"\xe0", b"\xe1", b"\xed", b"\xf0", b"\xf4",
              b"\xf5", b"\xff", b"\xa0", b"\x9f", "가".encode(), "😀".encode(), b"\xed\xa0\x80"]
    for _ in range(20000):
        data = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        assert _units(data) == walk(data), data
