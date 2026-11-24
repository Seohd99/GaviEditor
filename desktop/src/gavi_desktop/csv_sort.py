"""Worker-owned external sort over the current CSV document revision."""

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .csv_filter import (
    CHUNKS_PER_STEP,
    check_index_source,
    read_index_chunk,
    read_offsets,
)
from .i18n import tr


@dataclass(frozen=True)
class CsvSortQuery:
    column: int
    descending: bool
    integers: bool


class CsvSortIndex:
    def __init__(self, document, separator, sort, query=None):
        try:
            from gavi_core import CsvColumnSorter
        except ImportError as exc:
            raise RuntimeError(tr("열 정렬을 사용하려면 최신 Rust 확장이 필요합니다.")) from exc
        self.document = document
        self.revision = document.revision
        self.size = document.size
        self.scanned = 0
        self._directory = TemporaryDirectory(prefix="gavi-csv-sort-")
        self._path = Path(self._directory.name) / "offsets.bin"
        self._file = None
        condition = (query.column, query.text, query.contains) if query is not None else None
        try:
            self._sorter = CsvColumnSorter(self._path.parent, separator[0], sort.column,
                                           sort.descending, sort.integers, condition)
        except BaseException:
            self._directory.cleanup()
            raise

    @property
    def count(self):
        return self._sorter.available

    @property
    def complete(self):
        return self._sorter.complete

    def advance(self, cancelled):
        if self.complete:
            return
        for _ in range(CHUNKS_PER_STEP):
            if cancelled():
                raise InterruptedError()
            if self._sorter.needs_merge:
                self._sorter.merge_next()
                break
            length = min(self._sorter.CHUNK_BYTES, self.size - self.scanned)
            data = read_index_chunk(self.document, self.revision, self.scanned, length)
            self.scanned += length
            self._sorter.feed(data, self.scanned == self.size)
            if self.scanned == self.size:
                break
        check_index_source(self.document, self.revision)
        if self.count and self._file is None:
            self._file = self._path.open("rb")

    def offsets(self, start, count):
        return read_offsets(self._file, self.count, start, count)

    def close(self):
        self._sorter = None  # Close native run/output handles before removing the scratch directory.
        if self._file is not None:
            self._file.close()
        self._directory.cleanup()
