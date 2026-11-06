"""Bounded editable viewport with an exact mapping back to source bytes."""

from dataclasses import dataclass

from .editing import _unit_length, is_boundary

PAGE_BYTES = 256 * 1024
MAX_COLUMNS = 4096


@dataclass(frozen=True)
class EditLine:
    text: str
    offsets: tuple[int, ...]
    continued: bool


@dataclass(frozen=True)
class EditPage:
    revision: int
    lines: tuple[EditLine, ...]
    next_offset: int
    at_end: bool


def read_edit_page(document, offset, count, *, skip_bom=False):
    """Read a page in a worker, never decoding away the original bytes.

    Long logical lines are split into visual fragments. offsets maps Unicode
    scalar positions to byte positions, including isolated invalid bytes.
    """
    if count < 1 or not is_boundary(document, offset):
        raise ValueError("invalid page request")
    if hasattr(document, "read_versioned"):
        revision, raw = document.read_versioned(offset, min(PAGE_BYTES + 4, document.size - offset))
    else:
        revision = 0
        raw = document.read(offset, min(PAGE_BYTES + 4, document.size - offset))
    if not raw and offset != document.size:
        raise OSError("document read truncated")
    rows = []
    start = 3 if skip_bom and offset == 0 and raw.startswith(b"\xef\xbb\xbf") else 0
    index = start
    text = []
    offsets = [offset + start]
    while (index < len(raw) and len(rows) < count and
           (index < PAGE_BYTES or (text and raw[index] in (10, 13)))):
        byte = raw[index]
        if byte in (10, 13):
            unit = _unit_length(raw, index)
            index += unit
            rows.append(EditLine("".join(text), tuple(offsets), False))
            start = index
            text = []
            offsets = [offset + index]
            continue
        unit = _unit_length(raw, index)
        part = raw[index:index + unit]
        text.append(part.decode("utf-8", errors="replace"))
        index += unit
        offsets.append(offset + index)
        if (len(text) == MAX_COLUMNS and offset + index < document.size and
                index < len(raw) and raw[index] not in (10, 13)):
            rows.append(EditLine("".join(text), tuple(offsets), True))
            start = index
            text = []
            offsets = [offset + index]
    at_end = offset + index == document.size
    if len(rows) < count and (start != index or not rows or (at_end and raw.endswith((b"\r", b"\n")))):
        rows.append(EditLine("".join(text), tuple(offsets), not at_end))
    return EditPage(revision, tuple(rows), offset + index, at_end)
