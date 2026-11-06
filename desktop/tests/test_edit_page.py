import pytest
from gavi_desktop.edit_page import MAX_COLUMNS, PAGE_BYTES, read_edit_page
from test_editing import MemoryDocument


def test_mixed_endings_unicode_and_invalid_bytes_keep_exact_offsets():
    document = MemoryDocument("가😀\r\n나".encode() + b"\xff\n")
    page = read_edit_page(document, 0, 5)
    assert [line.text for line in page.lines] == ["가😀", "나�", ""]
    assert page.lines[0].offsets == (0, 3, 7)
    assert page.lines[1].offsets == (9, 12, 13)
    assert page.lines[2].offsets == (14,)
    assert page.next_offset == document.size
    assert page.at_end


def test_long_line_splits_without_phantom_line_or_character_loss():
    data = b"x" * MAX_COLUMNS + b"\r\n" + b"y" * (MAX_COLUMNS + 1)
    page = read_edit_page(MemoryDocument(data), 0, 4)
    assert [len(line.text) for line in page.lines] == [MAX_COLUMNS, MAX_COLUMNS, 1]
    assert [line.continued for line in page.lines] == [False, True, False]
    assert page.at_end


def test_page_stops_at_byte_bound_and_resumes_on_character_boundary():
    raw = b"a" * (PAGE_BYTES - 1) + "😀".encode() + b"z\n"
    document = MemoryDocument(raw)
    first = read_edit_page(document, 0, 1000)
    assert first.next_offset == PAGE_BYTES + 3
    second = read_edit_page(document, first.next_offset, 10)
    assert second.lines[0].text == "z"
    assert second.at_end
    assert max(document.read_lengths) <= PAGE_BYTES + 4


def test_invalid_start_is_rejected():
    document = MemoryDocument("가".encode())
    with pytest.raises(ValueError):
        read_edit_page(document, 1, 1)


@pytest.mark.parametrize("content", [b"", b"x", b"\n"])
def test_bom_is_hidden_without_losing_byte_offsets(content):
    page = read_edit_page(MemoryDocument(b"\xef\xbb\xbf" + content), 0, 3, skip_bom=True)
    assert page.lines[0].offsets[0] == 3
    assert "\ufeff" not in "".join(line.text for line in page.lines)
    assert page.at_end
