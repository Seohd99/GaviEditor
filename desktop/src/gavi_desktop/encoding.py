"""Bounded encoding detection and strict streaming conversion primitives.

Conversion writes to a caller-owned staging stream, never directly to a source
or destination file. The caller must discard partial output on any error.
"""

import codecs
import os
import re
import stat
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from .i18n import error_text, tr

SAMPLE_LIMIT = 64 * 1024
CHUNK_LIMIT = 64 * 1024

_CODECS = {
    "utf-8": "utf-8",
    "utf-16-le": "utf-16-le",
    "utf-16-be": "utf-16-be",
    "cp949": "cp949",
    "euc-kr": "euc-kr",
    "ascii": "ascii",
}
_BOMS = {
    "utf-8": codecs.BOM_UTF8,
    "utf-16-le": codecs.BOM_UTF16_LE,
    "utf-16-be": codecs.BOM_UTF16_BE,
}
_NEWLINES = {"lf": "\n", "crlf": "\r\n", "cr": "\r"}


@dataclass(frozen=True)
class EncodingGuess:
    encoding: str | None
    confidence: str
    candidates: tuple[str, ...]
    bom: bool
    sampled_bytes: int
    complete_sample: bool


class ExportProgress:
    def __init__(self):
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._done = self._total = 0

    def cancel(self):
        self._cancelled.set()

    def is_cancelled(self):
        return self._cancelled.is_set()

    def update(self, done, total):
        with self._lock:
            self._done, self._total = done, total

    @property
    def done(self):
        with self._lock:
            return self._done

    @property
    def total(self):
        with self._lock:
            return self._total


def _valid_prefix(data, encoding, complete):
    try:
        codecs.getincrementaldecoder(_CODECS[encoding])(errors="strict").decode(data, final=complete)
        return True
    except UnicodeDecodeError:
        return False


def detect_encoding(reader, limit=SAMPLE_LIMIT):
    """Examine at most 64 KiB; candidates are hypotheses, not guarantees."""
    if not 1 <= limit <= SAMPLE_LIMIT:
        raise ValueError("invalid sample limit")
    size = reader.size
    if not reader.check_unchanged():
        raise OSError("document changed")
    sample = reader.read(0, min(size, limit))
    if len(sample) != min(size, limit) or not reader.check_unchanged():
        raise OSError("document changed or sample truncated")
    complete = len(sample) == size
    # UTF-32 signatures begin with a UTF-16 signature and must be checked first.
    if sample.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return EncodingGuess(None, "unsupported-bom", (), True, len(sample), complete)
    for name, bom in _BOMS.items():
        if sample.startswith(bom):
            return EncodingGuess(name, "bom", (name,), True, len(sample), complete)
    if len(sample) >= 8:
        even = sample[0::2].count(0) / len(sample[0::2])
        odd = sample[1::2].count(0) / len(sample[1::2])
        if odd >= 0.4 and even <= 0.05 and _valid_prefix(sample, "utf-16-le", complete):
            return EncodingGuess("utf-16-le", "heuristic", ("utf-16-le",), False, len(sample), complete)
        if even >= 0.4 and odd <= 0.05 and _valid_prefix(sample, "utf-16-be", complete):
            return EncodingGuess("utf-16-be", "heuristic", ("utf-16-be",), False, len(sample), complete)
    names = ("ascii", "utf-8", "euc-kr", "cp949")
    candidates = tuple(name for name in names if _valid_prefix(sample, name, complete))
    if not candidates:
        return EncodingGuess(None, "undetermined", (), False, len(sample), complete)
    selected = next(name for name in ("ascii", "utf-8", "euc-kr", "cp949") if name in candidates)
    confidence = "ambiguous" if len(candidates) > 1 else "heuristic"
    return EncodingGuess(selected, confidence, candidates, False, len(sample), complete)


class _NewlineConverter:
    def __init__(self, target):
        self.target = target
        self.pending_cr = False

    def convert(self, text, final=False):
        if self.target is None:
            return text
        if self.pending_cr:
            text = "\r" + text
            self.pending_cr = False
        if not final and text.endswith("\r"):
            text = text[:-1]
            self.pending_cr = True
        return re.sub(r"\r\n|\r|\n", lambda _: self.target, text)


def _write_all(writer, data):
    view = memoryview(data)
    while view:
        count = writer.write(view)
        if count is None or not 0 < count <= len(view):
            raise OSError("staging write did not complete")
        view = view[count:]


def transcode_to_staging(reader, writer, source, target, *, source_bom=False,
                         target_bom=False, newline=None, chunk_size=CHUNK_LIMIT,
                         cancelled=lambda: False, progress=lambda _done, _total: None,
                         expected_revision=None):
    """Strict incremental conversion to disposable staging, with bounded reads."""
    if source not in _CODECS or target not in _CODECS:
        raise ValueError("unsupported encoding")
    if target_bom and target not in _BOMS:
        raise ValueError("encoding does not support a BOM")
    if source_bom and source not in _BOMS:
        raise ValueError("source encoding does not support a BOM")
    if newline not in (None, *_NEWLINES) or not 1 <= chunk_size <= CHUNK_LIMIT:
        raise ValueError("invalid conversion options")
    total = reader.size
    revision = getattr(reader, "revision", None)
    if expected_revision is not None and revision != expected_revision:
        raise OSError("document revision changed during conversion")

    def check():
        if cancelled():
            raise InterruptedError("conversion cancelled")
        if not reader.check_unchanged() or reader.size != total:
            raise OSError("document changed during conversion")
        if revision is not None and reader.revision != revision:
            raise OSError("document revision changed during conversion")

    check()
    offset = 0
    if source_bom:
        bom = _BOMS[source]
        if total < len(bom) or reader.read(0, len(bom)) != bom:
            raise ValueError("source BOM does not match encoding")
        offset = len(bom)
        check()
    decoder = codecs.getincrementaldecoder(_CODECS[source])(errors="strict")
    encoder = codecs.getincrementalencoder(_CODECS[target])(errors="strict")
    converter = _NewlineConverter(_NEWLINES.get(newline))
    if target_bom:
        _write_all(writer, _BOMS[target])
    progress(offset, total)
    while offset < total:
        check()
        length = min(chunk_size, total - offset)
        data = reader.read(offset, length)
        if len(data) != length:
            raise OSError("document read truncated")
        check()
        text = converter.convert(decoder.decode(data, final=False))
        _write_all(writer, encoder.encode(text, final=False))
        offset += length
        progress(offset, total)
    check()
    text = converter.convert(decoder.decode(b"", final=True), final=True)
    _write_all(writer, encoder.encode(text, final=True))
    check()


def export_encoded_copy(reader, path, target, *, source="utf-8", source_bom=False,
                        target_bom=False, newline=None, cancelled=lambda: False,
                        progress=lambda _done, _total: None, expected_revision=None):
    """Create a new encoded copy without replacing an existing path."""
    path = Path(path)
    if not path.name:
        raise ValueError("missing destination name")
    parent = path.parent.resolve(strict=True)
    destination = parent / path.name
    revision = getattr(reader, "revision", None)
    if expected_revision is not None and revision != expected_revision:
        raise OSError("document revision changed during conversion")
    size = reader.size
    fd, temporary = tempfile.mkstemp(prefix=".gavi-export-", suffix=".tmp", dir=parent)
    committed = False
    warning = None
    try:
        with os.fdopen(fd, "wb") as output:
            transcode_to_staging(reader, output, source, target, source_bom=source_bom,
                                 target_bom=target_bom, newline=newline,
                                 cancelled=cancelled, progress=progress, expected_revision=revision)
            output.flush()
            os.fsync(output.fileno())
        if cancelled():
            raise InterruptedError("conversion cancelled")
        if (not reader.check_unchanged() or reader.size != size or
                (revision is not None and reader.revision != revision)):
            raise OSError("document changed during conversion")
        os.link(temporary, destination)
        committed = True
    finally:
        try:
            os.unlink(temporary)
        except OSError as exc:
            if not committed:
                raise
            warning = tr("변환 사본은 저장했지만 임시 파일을 정리하지 못했습니다: {path}: {error}", path=temporary, error=error_text(exc))
    return warning


def convert_replace(reader, path, target, overwrite, *, source="utf-8", source_bom=False,
                    target_bom=False, newline=None, cancelled=lambda: False,
                    progress=lambda _done, _total: None, expected_revision=None):
    """Convert into a staged file, then replace only the confirmed unchanged target.

    The caller must stop using readers tied to the replaced path and reopen it.
    This operation deliberately does not mark an edit revision as saved.
    """
    from .encoded_save import _readonly, _replace_current

    path = Path(path)
    if not path.name:
        raise ValueError("missing destination name")
    destination = path.parent.resolve(strict=True) / path.name
    overwrite.check(destination)
    info = destination.stat()
    if _readonly(info):
        raise PermissionError("destination is read only")
    revision = getattr(reader, "revision", None)
    if expected_revision is not None and revision != expected_revision:
        raise OSError("document revision changed during conversion")
    size = reader.size
    fd, temporary = tempfile.mkstemp(prefix=".gavi-convert-", suffix=".tmp", dir=destination.parent)
    committed = False
    try:
        with os.fdopen(fd, "wb") as output:
            transcode_to_staging(reader, output, source, target, source_bom=source_bom,
                                 target_bom=target_bom, newline=newline,
                                 cancelled=cancelled, progress=progress, expected_revision=revision)
            output.flush()
            os.chmod(temporary, stat.S_IMODE(info.st_mode))
            os.fsync(output.fileno())
        if cancelled():
            raise InterruptedError("conversion cancelled")
        if (not reader.check_unchanged() or reader.size != size or
                (revision is not None and reader.revision != revision)):
            raise OSError("document changed during conversion")
        overwrite.check(destination)
        if _readonly(destination.stat()):
            raise PermissionError("destination is read only")
        _replace_current(destination, temporary)
        committed = True
    finally:
        if not committed:
            Path(temporary).unlink(missing_ok=True)
