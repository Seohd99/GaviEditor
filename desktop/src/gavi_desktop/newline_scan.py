"""Bounded, resumable detection of actual line-ending formats."""

import re

from .i18n import N_

CHUNK = 64 * 1024
_UTF16_LE = re.compile(rb"(?=(\r\x00\n\x00|\r\x00|\n\x00))")
_UTF16_BE = re.compile(rb"(?=(\x00\r\x00\n|\x00\r|\x00\n))")


class NewlineScanner:
    """Scan a stable reader, retaining only a byte offset and three flags."""

    def __init__(self, reader, encoding="utf-8", revision=None, chunk_size=CHUNK):
        if encoding not in ("utf-8", "utf-16-le", "utf-16-be", "cp949", "euc-kr", "ascii"):
            raise ValueError("unsupported newline encoding")
        if not 2 <= chunk_size <= CHUNK or (encoding.startswith("utf-16") and chunk_size % 2):
            raise ValueError("invalid newline scan chunk size")
        self.reader = reader
        self.encoding = encoding
        self.revision = revision
        self.chunk_size = chunk_size
        self.size = reader.size
        self.offset = 0
        self.pending = b""
        self.kinds = set()
        self.complete = False

    def _check(self, cancelled):
        if cancelled():
            raise InterruptedError("newline scan cancelled")
        if (self.reader.size != self.size or not self.reader.check_unchanged() or
                (self.revision is not None and self.reader.revision != self.revision)):
            raise OSError("document changed during newline scan")

    def scan(self, cancelled=lambda: False, progress=lambda _done, _total, _kinds: None):
        self._check(cancelled)
        cr = "\r".encode(self.encoding)
        unit = len(cr)
        names = {"\n".encode(self.encoding): "LF", "\r".encode(self.encoding): "CR",
                 "\r\n".encode(self.encoding): "CRLF"}
        while not self.complete and self.offset < self.size:
            self._check(cancelled)
            length = min(self.chunk_size, self.size - self.offset)
            block = self.reader.read(self.offset, length)
            if len(block) != length:
                raise OSError("newline scan read truncated")
            self._check(cancelled)
            end = self.offset + length
            raw = self.pending + block
            pending = b""
            if end < self.size and raw.endswith(cr):
                pending, raw = cr, raw[:-unit]
            found = set()
            consumed = 0
            # UTF-16 patterns overlap at the LF in a CRLF, so skip its second unit.
            if unit == 2:
                pattern = _UTF16_LE if self.encoding == "utf-16-le" else _UTF16_BE
                for match in pattern.finditer(raw):
                    if match.start() % 2 or match.start() < consumed:
                        continue
                    value = match.group(1)
                    consumed = match.start() + len(value)
                    found.add(names[value])
            else:
                pairs = raw.count(b"\r\n")
                if pairs:
                    found.add("CRLF")
                if raw.count(b"\r") > pairs:
                    found.add("CR")
                if raw.count(b"\n") > pairs:
                    found.add("LF")
            self._check(cancelled)
            self.offset = end
            self.pending = pending
            self.kinds.update(found)
            self.complete = len(self.kinds) > 1 or self.offset == self.size
            progress(self.offset, self.size, frozenset(self.kinds))
        self._check(cancelled)
        self.complete = True
        return N_("혼합") if len(self.kinds) > 1 else next(iter(self.kinds), N_("없음"))
