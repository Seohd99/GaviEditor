"""Strict, bounded UTF-8 staging for future non-UTF-8 editing sessions."""

import codecs
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .encoding import _BOMS, _CODECS, CHUNK_LIMIT, _write_all


@dataclass
class EncodedSnapshot:
    path: Path
    source_encoding: str
    source_bom: bool

    def close(self):
        self.path.unlink(missing_ok=True)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def prepare_encoded_snapshot(reader, source, *, source_bom=False, directory=None,
                             cancelled=lambda: False, progress=lambda _done, _total: None,
                             chunk_size=CHUNK_LIMIT):
    """Create a temporary UTF-8 copy only when the source round-trips exactly.

    Caller owns the returned file and must remove it after the edit document
    has released its handle. Failure or cancellation removes partial output.
    """
    if source not in _CODECS or not 1 <= chunk_size <= CHUNK_LIMIT:
        raise ValueError("invalid snapshot encoding or chunk size")
    if source_bom and source not in _BOMS:
        raise ValueError("encoding does not support a BOM")
    total = reader.size
    revision = getattr(reader, "revision", None)

    def check():
        if cancelled():
            raise InterruptedError("conversion cancelled")
        if reader.size != total or not reader.check_unchanged():
            raise OSError("source changed during conversion")
        if revision is not None and reader.revision != revision:
            raise OSError("source revision changed during conversion")

    check()
    prefix = reader.read(0, min(4, total))
    signatures = ((codecs.BOM_UTF32_LE, None), (codecs.BOM_UTF32_BE, None),
                  (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
                  (codecs.BOM_UTF16_BE, "utf-16-be"))
    signature = next(((marker, name) for marker, name in signatures if prefix.startswith(marker)), None)
    if signature is not None and (signature[1] != source or not source_bom):
        raise ValueError("source BOM does not match encoding or BOM setting")
    check()
    offset = 0
    if source_bom:
        bom = _BOMS[source]
        if total < len(bom) or reader.read(0, len(bom)) != bom:
            raise ValueError("source BOM does not match encoding")
        offset = len(bom)
        check()
    fd, filename = tempfile.mkstemp(prefix="gavi-snapshot-", suffix=".tmp", dir=directory)
    path = Path(filename)
    try:
        decoder = codecs.getincrementaldecoder(_CODECS[source])(errors="strict")
        encoder = codecs.getincrementalencoder(_CODECS[source])(errors="strict")
        pending = b""
        with os.fdopen(fd, "wb") as output:
            progress(offset, total)
            while offset < total:
                check()
                length = min(chunk_size, total - offset)
                data = reader.read(offset, length)
                if len(data) != length:
                    raise OSError("source read truncated")
                check()
                pending += data
                text = decoder.decode(data, final=False)
                encoded = encoder.encode(text, final=False)
                if not pending.startswith(encoded):
                    raise UnicodeError("source encoding does not round-trip exactly")
                pending = pending[len(encoded):]
                if len(pending) > 16:
                    raise UnicodeError("source codec retained too much pending input")
                _write_all(output, text.encode("utf-8"))
                offset += length
                progress(offset, total)
            check()
            tail = decoder.decode(b"", final=True)
            encoded = encoder.encode(tail, final=True)
            if pending != encoded:
                raise UnicodeError("source encoding does not round-trip exactly")
            _write_all(output, tail.encode("utf-8"))
            output.flush()
        check()
        return EncodedSnapshot(path, source, source_bom)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
