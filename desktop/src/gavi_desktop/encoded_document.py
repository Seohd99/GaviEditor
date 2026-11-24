"""Editable UTF-8 snapshot tied to its original encoded file."""

from dataclasses import dataclass

from .encoded_save import save_encoded_document
from .i18n import tr


@dataclass
class ExternalFormat:
    source_encoding: str
    source_bom: bool

    def close(self):
        pass


def promote_utf8_document(native, path, *, model_has_bom=None):
    """Move source-change tracking to the wrapper while retaining native history."""
    from .encoded_save import TrackedSource

    source = TrackedSource(path)
    try:
        bom = (source.read(0, min(3, source.size)) == b"\xef\xbb\xbf"
               if model_has_bom is None else model_has_bom)
        revision = native.revision
        if not source.check_unchanged():
            raise OSError("source changed while preparing conversion")
        source.close_read()
        native.detach_for_external_tracking(path, revision)
        return EncodedDocument(native, source, ExternalFormat("utf-8", bom), model_may_have_bom=bom)
    except BaseException:
        source.close_read()
        raise


class EncodedDocument:
    def __init__(self, native, source, snapshot, *, model_may_have_bom=False):
        self._native = native
        self.source = source
        self.snapshot = snapshot
        self.model_may_have_bom = model_may_have_bom

    def __getattr__(self, name):
        return getattr(self._native, name)

    def check_unchanged(self):
        return self.source.check_unchanged() and self._native.check_unchanged()

    def _check_source(self):
        if not self.source.check_unchanged():
            raise OSError(tr("원본 파일이 외부에서 변경되었습니다."))

    def read(self, offset, length):
        self._check_source()
        result = self._native.read(offset, length)
        self._check_source()
        return result

    def read_versioned(self, offset, length):
        self._check_source()
        result = self._native.read_versioned(offset, length)
        self._check_source()
        return result

    def replace(self, offset, length, data):
        self._check_source()
        return self._native.replace(offset, length, data)

    def replace_if_revision(self, revision, offset, length, data):
        self._check_source()
        return self._native.replace_if_revision(revision, offset, length, data)

    def replace_all_from_file(self, path, revision, control=None):
        self._check_source()
        return self._native.replace_all_from_file(path, revision, control)

    def replace_range_from_file(self, offset, length, path, revision, control=None):
        self._check_source()
        return self._native.replace_range_from_file(offset, length, path, revision, control)

    def undo(self):
        self._check_source()
        return self._native.undo()

    def redo(self):
        self._check_source()
        return self._native.redo()

    def save(self, path, control, _require_utf8=True, overwrite=None):
        return self.save_as_encoding(path, control, self.snapshot.source_encoding, self.snapshot.source_bom, overwrite)

    def save_as_encoding(self, path, control, encoding, bom, overwrite=None):
        source_bom = self.model_may_have_bom and self._native.read(0, min(3, self._native.size)) == b"\xef\xbb\xbf"
        warning = save_encoded_document(self._native, self.source, path, encoding, bom=bom, source_bom=source_bom,
                                        overwrite=overwrite, cancelled=control.is_cancelled, progress=control.update)
        self.snapshot.source_encoding = encoding
        self.snapshot.source_bom = bom
        return warning

    def close(self):
        self.source.close_read()
        self._native = None
        self.snapshot.close()
