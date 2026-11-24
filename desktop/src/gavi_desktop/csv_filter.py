"""Disk-backed row offsets from the native single-column CSV scanner."""

from dataclasses import dataclass
from struct import Struct
from tempfile import TemporaryFile

from .i18n import tr

_OFFSET = Struct("<Q")
CHUNKS_PER_STEP = 16


def read_index_chunk(document, revision, offset, length):
    actual, data = document.read_versioned(offset, length)
    if actual != revision:
        raise OSError("document changed during CSV read")
    if len(data) != length:
        raise OSError("document read truncated")
    return data


def check_index_source(document, revision):
    if document.revision != revision or not document.check_unchanged():
        raise OSError("document changed during CSV read")


def read_offsets(file, available, start, count):
    count = min(count, max(0, available - start))
    if not count:
        return ()
    file.seek(start * _OFFSET.size)
    data = file.read(count * _OFFSET.size)
    if len(data) != count * _OFFSET.size:
        raise OSError(tr("표 결과를 읽지 못했습니다."))
    return tuple(offset for offset, in _OFFSET.iter_unpack(data))


@dataclass(frozen=True)
class CsvFilterQuery:
    column: int
    text: str
    contains: bool


class CsvFilterIndex:
    def __init__(self, document, separator, query):
        try:
            from gavi_core import CsvColumnScanner
        except ImportError as exc:
            raise RuntimeError(tr("열 필터를 사용하려면 최신 Rust 확장이 필요합니다.")) from exc
        self.document = document
        self.revision = document.revision
        self.size = document.size
        self.scanned = 0
        self.count = 0
        self.complete = False
        self._scanner = CsvColumnScanner(separator[0], query.column, query.text, query.contains)
        self._file = TemporaryFile()  # noqa: SIM115 - retained until the worker closes this index

    def advance(self, cancelled):
        if self.complete:
            return
        self._file.seek(self.count * _OFFSET.size)
        for _ in range(1 if self.scanned == 0 else CHUNKS_PER_STEP):
            if cancelled():
                raise InterruptedError()
            length = min(self._scanner.CHUNK_BYTES, self.size - self.scanned)
            data = read_index_chunk(self.document, self.revision, self.scanned, length)
            self.scanned += length
            self.complete = self.scanned == self.size
            offsets = self._scanner.feed(data, self.complete)
            self._file.write(offsets)
            self.count += len(offsets) // _OFFSET.size
            if self.complete:
                break
        check_index_source(self.document, self.revision)
        self._file.flush()

    def offsets(self, start, count):
        return read_offsets(self._file, self.count, start, count)

    def close(self):
        self._file.close()
