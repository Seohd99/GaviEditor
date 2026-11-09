"""Sparse decoder boundaries for incremental access to legacy encodings."""

import codecs
import threading
import weakref
from bisect import bisect_right

from .model import CHUNK, checked_read

MAX_CHECKPOINTS = 65536


class BoundaryIndex:
    """Build bounded, thread-safe decoder restart points in a background worker."""

    def __init__(self, reader, encoding, *, chunk_size=CHUNK, max_checkpoints=MAX_CHECKPOINTS):
        if encoding not in ("cp949", "euc-kr") or not 1 <= chunk_size <= CHUNK or max_checkpoints < 2:
            raise ValueError("invalid boundary index configuration")
        self._reader = weakref.ref(reader)
        self.encoding = encoding
        self.chunk_size = chunk_size
        self.max_checkpoints = max_checkpoints
        self._lock = threading.Lock()
        self._points = [0]
        self._stride = 1

    def nearest(self, offset):
        with self._lock:
            return self._points[bisect_right(self._points, offset) - 1] if offset >= 0 else None

    def build(self, cancelled=lambda: False, progress=lambda _offset: None):
        reader = self._reader()
        if reader is None:
            raise OSError("boundary index reader is no longer available")
        decoder = codecs.getincrementaldecoder(self.encoding)(errors="replace")
        offset = chunks = 0
        while offset < reader.size:
            if cancelled():
                raise InterruptedError("boundary indexing cancelled")
            size = min(self.chunk_size, reader.size - offset)
            data = checked_read(reader, offset, size)
            if len(data) != size:
                raise OSError("boundary index read truncated")
            decoder.decode(data, final=False)
            offset += size
            chunks += 1
            pending, _ = decoder.getstate()
            point = offset - len(pending)
            with self._lock:
                if chunks % self._stride == 0 and point > self._points[-1]:
                    self._points.append(point)
                if len(self._points) > self.max_checkpoints:
                    self._points = self._points[::2]
                    self._stride *= 2
            progress(offset)
        if cancelled():
            raise InterruptedError("boundary indexing cancelled")
