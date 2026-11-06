import codecs
import io

import pytest
from gavi_desktop.encoded_snapshot import prepare_encoded_snapshot
from gavi_desktop.encoding import transcode_to_staging
from test_encoding import Reader


@pytest.mark.parametrize("encoding,bom,text", [
    ("utf-16-le", codecs.BOM_UTF16_LE, "가😀\r\n나\r끝"),
    ("utf-16-be", codecs.BOM_UTF16_BE, "가😀\r\n나\r끝"),
    ("cp949", b"", "뷁한글\r\n끝"),
    ("euc-kr", b"", "한글\r\n끝"),
])
@pytest.mark.parametrize("chunk", [1, 2, 3, 7])
def test_snapshot_converts_strictly_and_removes_temporary_file(tmp_path, encoding, bom, text, chunk):
    data = bom + text.encode(encoding)
    reader = Reader(data)
    with prepare_encoded_snapshot(reader, encoding, source_bom=bool(bom),
                                  directory=tmp_path, chunk_size=chunk) as snapshot:
        assert snapshot.path.read_bytes() == text.encode()
        assert snapshot.source_encoding == encoding
        assert snapshot.source_bom == bool(bom)
        assert reader.data == data
        restored = io.BytesIO()
        transcode_to_staging(Reader(snapshot.path.read_bytes()), restored, "utf-8", encoding,
                             target_bom=bool(bom), chunk_size=chunk)
        assert restored.getvalue() == data
    assert not list(tmp_path.iterdir())
    assert max(reader.requests) <= max(4, chunk)


def test_snapshot_rejects_invalid_input_bom_cancel_and_revision_change(tmp_path):
    with pytest.raises(UnicodeError):
        prepare_encoded_snapshot(Reader(b"a\xff"), "utf-8", directory=tmp_path, chunk_size=1)
    with pytest.raises(ValueError, match="BOM"):
        prepare_encoded_snapshot(Reader(codecs.BOM_UTF16_LE + b"a\x00"), "utf-8", directory=tmp_path)
    with pytest.raises(InterruptedError):
        prepare_encoded_snapshot(Reader(b"data"), "utf-8", directory=tmp_path, cancelled=lambda: True)
    reader = Reader(b"abcdef")

    def changed(done, _total):
        if done:
            reader.revision += 1

    with pytest.raises(OSError, match="revision"):
        prepare_encoded_snapshot(reader, "utf-8", directory=tmp_path, chunk_size=2, progress=changed)
    cancel = False

    def cancel_after_chunk(done, _total):
        nonlocal cancel
        cancel = done > 0

    with pytest.raises(InterruptedError):
        prepare_encoded_snapshot(Reader(b"abcdef"), "utf-8", directory=tmp_path, chunk_size=2,
                                 progress=cancel_after_chunk, cancelled=lambda: cancel)
    assert not list(tmp_path.iterdir())


def test_native_saved_revision_preserves_history():
    core = pytest.importorskip("gavi_core")
    document = core.EditableDocument()
    document.replace(0, 0, b"first")
    saved = document.revision
    document.replace(5, 0, b" second")
    with pytest.raises(OSError, match="revision"):
        document.mark_saved_revision(saved)
    document.mark_saved_revision(document.revision)
    assert not document.modified
    assert document.undo()
    assert document.modified
    assert document.redo()
    assert not document.modified
