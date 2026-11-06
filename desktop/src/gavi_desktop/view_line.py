"""Resolve a read-only source offset from a sparse line checkpoint."""

from .encoded_view import _breaks
from .model import checked_read

CHUNK = 64 * 1024


def line_at(reader, offset, encoding, checkpoint, cancelled=lambda: False):
    line, start = checkpoint
    if not 0 <= start <= offset <= reader.size:
        raise ValueError("invalid line checkpoint")
    unit = 2 if encoding in ("utf-16-le", "utf-16-be") else 1
    if unit == 2 and start % 2:
        raise ValueError("unaligned UTF-16 checkpoint")
    limit = min(reader.size, offset + unit)
    position = start
    pending = b""
    cr = "\r".encode(encoding)
    while position < limit:
        if cancelled():
            raise InterruptedError("line lookup cancelled")
        count = min(CHUNK, limit - position)
        block = checked_read(reader, position, count)
        if len(block) != count:
            raise OSError("line lookup read truncated")
        base = position - len(pending)
        raw = pending + block
        pending = b""
        position += count
        if position < reader.size and raw.endswith(cr):
            pending, raw = cr, raw[:-unit]
        line += sum(1 for end in _breaks(raw, encoding) if base + end <= offset)
    if cancelled():
        raise InterruptedError("line lookup cancelled")
    if not reader.check_unchanged():
        raise OSError("file changed during line lookup")
    return line + 1
