"""Source identity and staged save for encoded edit snapshots."""

import os
import stat
import sys
import tempfile
from pathlib import Path

from .encoding import transcode_to_staging
from .i18n import error_text, tr


def _fingerprint(info):
    identity = (info.st_dev, info.st_ino) if info.st_ino else None
    return identity, info.st_size, info.st_mtime_ns


class TrackedSource:
    """Read an original file and retain its identity after closing the handle."""

    def __init__(self, path):
        self.path = Path(path).resolve(strict=True)
        self._stream = open(self.path, "rb")  # noqa: SIM115 - owned until close_read
        try:
            info = os.fstat(self._stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("source is not a regular file")
            self._fingerprint = _fingerprint(info)
            self.size = info.st_size
            if not self.check_unchanged():
                raise OSError("source changed while opening")
        except BaseException:
            self.close_read()
            raise

    def read(self, offset, length):
        if self._stream is None or offset < 0 or not 0 <= length <= 1024 * 1024:
            raise ValueError("invalid source read")
        self._stream.seek(offset)
        return self._stream.read(length)

    def check_unchanged(self):
        try:
            if _fingerprint(self.path.stat()) != self._fingerprint:
                return False
            return self._stream is None or _fingerprint(os.fstat(self._stream.fileno())) == self._fingerprint
        except FileNotFoundError:
            return False

    def close_read(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None

    def _adopt(self, path, expected):
        actual = _fingerprint(path.stat())
        if actual != expected:
            raise OSError("saved destination changed after commit")
        self.path = path
        self._fingerprint = actual
        self.size = actual[1]


def _replace_current(destination, temporary):
    if sys.platform != "win32":
        os.replace(temporary, destination)
        return
    import ctypes

    replace = ctypes.WinDLL("kernel32", use_last_error=True).ReplaceFileW
    replace.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                        ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
    replace.restype = ctypes.c_int
    if not replace(str(destination), str(temporary), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def _readonly(info):
    return (not info.st_mode & stat.S_IWRITE or
            bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_READONLY", 0)))


def save_encoded_document(document, source, path, encoding, *, bom=False, source_bom=False,
                          overwrite=None,
                          cancelled=lambda: False, progress=lambda _done, _total: None):
    """Strictly encode a stable revision and commit without exposing partial data."""
    if source._stream is not None:
        raise ValueError("source read handle must be closed before saving")
    path = Path(path)
    if not path.name:
        raise ValueError("missing destination name")
    destination = path.parent.resolve(strict=True) / path.name
    current = os.path.normcase(str(destination)) == os.path.normcase(str(source.path))
    if not source.check_unchanged() or not document.check_unchanged():
        raise OSError("source changed before saving")
    if current:
        info = source.path.stat()
        if _readonly(info):
            raise PermissionError("destination is read only")
        permissions = stat.S_IMODE(info.st_mode)
    elif overwrite is not None:
        overwrite.check(destination)
        info = destination.stat()
        if _readonly(info):
            raise PermissionError("destination is read only")
        permissions = stat.S_IMODE(info.st_mode)
    else:
        permissions = None
        if destination.exists():
            raise FileExistsError("destination already exists")
    revision = document.revision
    fd, filename = tempfile.mkstemp(prefix=".gavi-encoded-save-", suffix=".tmp", dir=destination.parent)
    temporary = Path(filename)
    committed = False
    moved = False
    warning = None
    try:
        with os.fdopen(fd, "wb") as output:
            transcode_to_staging(document, output, "utf-8", encoding, source_bom=source_bom, target_bom=bom,
                                 cancelled=cancelled, progress=progress, expected_revision=revision)
            output.flush()
            if permissions is not None:
                os.chmod(temporary, permissions)
            os.fsync(output.fileno())
        saved_fingerprint = _fingerprint(temporary.stat())
        if cancelled():
            raise InterruptedError("save cancelled")
        if (not source.check_unchanged() or not document.check_unchanged() or
                document.revision != revision):
            raise OSError("source or document changed during saving")
        if current or overwrite is not None:
            if not current:
                overwrite.check(destination)
            if _readonly(destination.stat()):
                raise PermissionError("destination is read only")
            _replace_current(destination, temporary)
            moved = True
        else:
            os.link(temporary, destination)
        source._adopt(destination, saved_fingerprint)
        document.mark_saved_revision(revision)
        committed = True
    finally:
        if not moved:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                if not committed:
                    raise
                warning = tr("저장은 완료했지만 임시 파일을 정리하지 못했습니다: {path}: {error}", path=temporary, error=error_text(exc))
    return warning
