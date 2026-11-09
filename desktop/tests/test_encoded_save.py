import codecs
import errno
import os
import sys
from pathlib import Path

import pytest
from gavi_desktop.encoded_save import TrackedSource, save_encoded_document
from gavi_desktop.encoded_snapshot import prepare_encoded_snapshot
from gavi_desktop.encoding import ExportProgress, export_encoded_copy

core = pytest.importorskip("gavi_core")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
@pytest.mark.parametrize("kind", ["save", "export"])
def test_committed_output_reports_real_windows_delete_sharing_failure(tmp_path, monkeypatch, kind):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    handle = None
    staged = None
    original_link = os.link

    def link_then_deny_delete(old, new, *args, **kwargs):
        nonlocal handle, staged
        original_link(old, new, *args, **kwargs)
        staged = Path(old)
        handle = create_file(str(staged), 0x80000000, 0x00000001 | 0x00000002, None, 3, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            handle = None
            raise ctypes.WinError(ctypes.get_last_error())

    path, target = tmp_path / "source.txt", tmp_path / "output.txt"
    path.write_bytes(codecs.BOM_UTF16_LE + "원본".encode("utf-16-le"))
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "utf-16-le", source_bom=True, directory=tmp_path)
    source.close_read()
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(0, 0, b"X")
        with monkeypatch.context() as patch:
            patch.setattr(os, "link", link_then_deny_delete)
            if kind == "save":
                warning = save_encoded_document(document, source, target, "utf-16-le", bom=True)
                assert source.path == target.resolve() and not document.modified
            else:
                warning = export_encoded_copy(document, target, "utf-16-le", target_bom=True)
                assert source.path == path.resolve() and document.modified
        assert warning and str(staged) in warning
        assert "WinError 32" in warning
        assert target.read_bytes() == codecs.BOM_UTF16_LE + "X원본".encode("utf-16-le")
        assert path.read_bytes() == codecs.BOM_UTF16_LE + "원본".encode("utf-16-le")
        assert staged.exists() and os.path.samefile(staged, target)
        assert close_handle(handle)
        handle = None
        staged.unlink()
        if kind == "save":
            assert document.undo()
            assert save_encoded_document(document, source, target, "utf-16-le", bom=True) is None
            assert target.read_bytes() == codecs.BOM_UTF16_LE + "원본".encode("utf-16-le")
    finally:
        if handle is not None:
            close_handle(handle)
        if staged is not None:
            staged.unlink(missing_ok=True)
        source.close_read()
        snapshot.close()


def test_new_encoded_save_cleanup_failure_reports_warning_after_commit(tmp_path, monkeypatch):
    path = tmp_path / "source.txt"
    target = tmp_path / "new.txt"
    path.write_bytes(codecs.BOM_UTF16_LE + "원본".encode("utf-16-le"))
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "utf-16-le", source_bom=True, directory=tmp_path)
    source.close_read()
    unlink = Path.unlink

    def fail_staging_cleanup(item, *args, **kwargs):
        if item.name.startswith(".gavi-encoded-save-"):
            raise PermissionError("simulated cleanup failure")
        return unlink(item, *args, **kwargs)

    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(0, 0, b"X")
        with monkeypatch.context() as patch:
            patch.setattr(Path, "unlink", fail_staging_cleanup)
            warning = save_encoded_document(document, source, target, "utf-16-le", bom=True)
        assert "simulated cleanup failure" in warning
        assert target.read_bytes() == codecs.BOM_UTF16_LE + "X원본".encode("utf-16-le")
        assert source.path == target.resolve() and not document.modified
        assert document.undo()
        save_encoded_document(document, source, target, "utf-16-le", bom=True)
        assert target.read_bytes() == codecs.BOM_UTF16_LE + "원본".encode("utf-16-le")
    finally:
        source.close_read()
        snapshot.close()


def test_encoded_current_save_does_not_delete_reused_staging_path(tmp_path, monkeypatch):
    from gavi_desktop import encoded_save

    path = tmp_path / "source.txt"
    path.write_bytes(codecs.BOM_UTF16_LE + "원본".encode("utf-16-le"))
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "utf-16-le", source_bom=True, directory=tmp_path)
    source.close_read()
    replace = encoded_save._replace_current
    reused = []

    def reuse_staging_path(destination, temporary):
        replace(destination, temporary)
        Path(temporary).write_bytes(b"other process")
        reused.append(Path(temporary))

    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(0, 0, b"X")
        monkeypatch.setattr(encoded_save, "_replace_current", reuse_staging_path)
        assert save_encoded_document(document, source, path, "utf-16-le", bom=True) is None
        assert path.read_bytes() == codecs.BOM_UTF16_LE + "X원본".encode("utf-16-le")
        assert reused[0].read_bytes() == b"other process"
        assert not document.modified
    finally:
        source.close_read()
        snapshot.close()


@pytest.mark.parametrize("destination_kind", ["current", "new", "overwrite"])
@pytest.mark.parametrize("failure", ["write", "sync"])
def test_disk_full_preserves_encoded_save_and_dirty_revision(tmp_path, monkeypatch, destination_kind, failure):
    import gavi_desktop.encoded_save as saving

    path = tmp_path / "source.txt"
    original = codecs.BOM_UTF16_LE + "가나다".encode("utf-16-le")
    path.write_bytes(original)
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "utf-16-le", source_bom=True, directory=tmp_path)
    source.close_read()
    target = path if destination_kind == "current" else tmp_path / "destination.txt"
    token = None
    if destination_kind == "overwrite":
        target.write_bytes(b"existing destination")
        token = core.OverwriteTarget(target)
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(0, 0, b"X")

        def fail_write(_reader, output, *_args, **_kwargs):
            output.write(b"partial output")
            raise OSError(errno.ENOSPC, "simulated disk full")

        def fail_sync(_fd):
            raise OSError(errno.ENOSPC, "simulated disk full")

        with monkeypatch.context() as patch:
            if failure == "write":
                patch.setattr(saving, "transcode_to_staging", fail_write)
            else:
                patch.setattr(saving.os, "fsync", fail_sync)
            with pytest.raises(OSError) as error:
                save_encoded_document(document, source, target, "utf-16-le", bom=True, overwrite=token)
        assert error.value.errno == errno.ENOSPC
        assert path.read_bytes() == original
        if destination_kind == "new":
            assert not target.exists()
        elif destination_kind == "overwrite":
            assert target.read_bytes() == b"existing destination"
        assert source.path == path.resolve()
        assert document.modified
        assert document.read(0, 4) == b"X" + "가".encode()
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
        save_encoded_document(document, source, target, "utf-16-le", bom=True, overwrite=token)
        assert target.read_bytes() == codecs.BOM_UTF16_LE + "X가나다".encode("utf-16-le")
        assert not document.modified
    finally:
        source.close_read()
        snapshot.close()


@pytest.mark.parametrize("bom", [False, True])
def test_promoted_utf8_encoding_save_preserves_history_and_bom_semantics(tmp_path, bom):
    from gavi_desktop.encoded_document import promote_utf8_document

    path = tmp_path / "original.txt"
    path.write_bytes((codecs.BOM_UTF8 if bom else b"") + "가나다".encode())
    native = core.EditableDocument(path)
    offset = len(codecs.BOM_UTF8) if bom else 0
    native.replace(offset, 0, b"X")
    document = promote_utf8_document(native, path)
    try:
        document.save_as_encoding(path, ExportProgress(), "utf-16-le", True)
        assert path.read_bytes() == codecs.BOM_UTF16_LE + "X가나다".encode("utf-16-le")
        assert document.undo()
        document.save(path, ExportProgress())
        assert path.read_bytes() == codecs.BOM_UTF16_LE + "가나다".encode("utf-16-le")
        assert document.redo()
        document.save_as_encoding(path, ExportProgress(), "utf-8", False)
        assert path.read_bytes() == "X가나다".encode()
    finally:
        document.close()


@pytest.mark.parametrize("bom", [False, True])
def test_promoted_utf8_preserves_inserted_leading_zw_no_break_space(tmp_path, bom):
    from gavi_desktop.encoded_document import promote_utf8_document

    path = tmp_path / "bom-content.txt"
    prefix = codecs.BOM_UTF8 if bom else b""
    path.write_bytes(prefix + b"hello")
    native = core.EditableDocument(path)
    native.replace(len(prefix), 0, "\ufeff".encode())
    document = promote_utf8_document(native, path)
    try:
        document.save_as_encoding(path, ExportProgress(), "utf-16-le", False)
        assert path.read_bytes().decode("utf-16-le") == "\ufeffhello"
        assert document.undo()
        document.save(path, ExportProgress())
        assert path.read_bytes().decode("utf-16-le") == "hello"
        assert document.redo()
        document.save(path, ExportProgress())
        assert path.read_bytes().decode("utf-16-le") == "\ufeffhello"
    finally:
        document.close()


@pytest.mark.parametrize("bom", [False, True])
@pytest.mark.parametrize("promoted", [False, True])
def test_export_preserves_inserted_leading_zw_no_break_space(tmp_path, bom, promoted):
    from gavi_desktop.edit_controller import EditController
    from gavi_desktop.editing import EditingSession
    from gavi_desktop.encoded_document import promote_utf8_document

    path = tmp_path / "source.txt"
    prefix = codecs.BOM_UTF8 if bom else b""
    path.write_bytes(prefix + b"hello")
    native = core.EditableDocument(path)
    native.replace(len(prefix), 0, "\ufeff".encode())
    document = promote_utf8_document(native, path) if promoted else native
    controller = EditController(core.EditableDocument)
    controller._session = EditingSession(document, start_offset=len(prefix))
    controller._position_index.skip_bom = bom
    try:
        target = tmp_path / "export.txt"
        controller._export(target, "utf-16-be", False, None, ExportProgress())
        assert target.read_bytes().decode("utf-16-be") == "\ufeffhello"
        assert document.undo()
        target = tmp_path / "export-undo.txt"
        controller._export(target, "utf-16-be", False, None, ExportProgress())
        assert target.read_bytes().decode("utf-16-be") == "hello"
    finally:
        controller.close()
        controller.wait()


def test_conversion_after_native_utf8_save_keeps_leading_content_character(tmp_path):
    from gavi_desktop.edit_controller import EditController
    from gavi_desktop.editing import EditingSession

    path = tmp_path / "source.txt"
    path.write_bytes(b"hello")
    native = core.EditableDocument(path)
    native.replace(0, 0, "\ufeff".encode())
    native.save(path, core.SaveControl())
    controller = EditController(core.EditableDocument)
    controller._session = EditingSession(native)
    controller._position_index.skip_bom = False
    try:
        controller._save_with_encoding(path, "utf-16-le", False, ExportProgress(),
                                       lambda document, path, encoding, bom, control:
                                       document.save_as_encoding(path, control, encoding, bom))
        assert path.read_bytes().decode("utf-16-le") == "\ufeffhello"
    finally:
        controller.close()
        controller.wait()


@pytest.mark.parametrize("encoding,bom", [("utf-16-le", True), ("utf-16-be", True), ("cp949", False)])
def test_encoded_save_preserves_source_encoding_and_undo(tmp_path, encoding, bom):
    path = tmp_path / "original.txt"
    prefix = {"utf-16-le": codecs.BOM_UTF16_LE, "utf-16-be": codecs.BOM_UTF16_BE}.get(encoding, b"")
    original = prefix + "한글\r\n".encode(encoding)
    path.write_bytes(original)
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, encoding, source_bom=bom, directory=tmp_path)
    source.close_read()
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(document.size, 0, "끝".encode())
        save_encoded_document(document, source, path, encoding, bom=bom)
        assert path.read_bytes() == prefix + "한글\r\n끝".encode(encoding)
        assert not document.modified
        assert document.undo()
        assert document.modified
        save_encoded_document(document, source, path, encoding, bom=bom)
        assert path.read_bytes() == original
        assert not document.modified
    finally:
        source.close_read()
        snapshot.close()


def test_encoded_save_failure_cancel_and_existing_destination_preserve_files(tmp_path):
    path = tmp_path / "original.txt"
    original = "한글".encode("cp949")
    path.write_bytes(original)
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "cp949", directory=tmp_path)
    source.close_read()
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(document.size, 0, "😀".encode())
        with pytest.raises(UnicodeEncodeError):
            save_encoded_document(document, source, path, "cp949")
        assert path.read_bytes() == original and document.modified
        with pytest.raises(InterruptedError):
            save_encoded_document(document, source, path, "cp949", cancelled=lambda: True)
        existing = tmp_path / "existing.txt"
        existing.write_bytes(b"existing")
        with pytest.raises(FileExistsError):
            save_encoded_document(document, source, existing, "cp949")
        assert existing.read_bytes() == b"existing"
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
    finally:
        source.close_read()
        snapshot.close()


def test_encoded_save_rejects_external_changes_before_commit(tmp_path):
    path = tmp_path / "original.txt"
    path.write_bytes("한글".encode("cp949"))
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "cp949", directory=tmp_path)
    source.close_read()
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(document.size, 0, b"x")
        changed = False

        def replace_during_write(done, _total):
            nonlocal changed
            if done and not changed:
                old = path.stat()
                replacement = tmp_path / "replacement.txt"
                replacement.write_bytes(b"1234")
                os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
                os.replace(replacement, path)
                changed = True

        with pytest.raises(OSError, match="changed"):
            save_encoded_document(document, source, path, "cp949", progress=replace_during_write)
        assert path.read_bytes() == b"1234"
        assert document.modified
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
    finally:
        source.close_read()
        snapshot.close()


def test_save_as_tracks_new_destination_and_failed_replace_keeps_dirty(tmp_path, monkeypatch):
    path = tmp_path / "original.txt"
    original = "한글".encode("cp949")
    path.write_bytes(original)
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "cp949", directory=tmp_path)
    source.close_read()
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(document.size, 0, b"!")
        destination = tmp_path / "new.txt"
        save_encoded_document(document, source, destination, "cp949")
        assert path.read_bytes() == original
        assert destination.read_bytes() == original + b"!"
        assert source.path == destination.resolve()
        assert not document.modified
        document.replace(document.size, 0, b"?")

        def fail_replace(_destination, _temporary):
            raise OSError("simulated replacement failure")

        monkeypatch.setattr("gavi_desktop.encoded_save._replace_current", fail_replace)
        with pytest.raises(OSError, match="simulated"):
            save_encoded_document(document, source, destination, "cp949")
        assert destination.read_bytes() == original + b"!"
        assert document.modified
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
    finally:
        source.close_read()
        snapshot.close()


def test_cancel_during_encoded_save_discards_staging(tmp_path):
    path = tmp_path / "original.txt"
    original = b"a" * 70000
    path.write_bytes(original)
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "cp949", directory=tmp_path)
    source.close_read()
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(0, 0, b"x")
        cancelled = False

        def progress(done, _total):
            nonlocal cancelled
            cancelled = done > 0

        with pytest.raises(InterruptedError):
            save_encoded_document(document, source, path, "cp949",
                                  cancelled=lambda: cancelled, progress=progress)
        assert path.read_bytes() == original
        assert document.modified
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
    finally:
        source.close_read()
        snapshot.close()


def test_confirmed_overwrite_rejects_target_changed_during_staging(tmp_path):
    path, destination = tmp_path / "source.txt", tmp_path / "target.txt"
    path.write_bytes("한글".encode("cp949"))
    destination.write_bytes(b"old target")
    source = TrackedSource(path)
    snapshot = prepare_encoded_snapshot(source, "cp949", directory=tmp_path)
    source.close_read()
    try:
        document = core.EditableDocument(str(snapshot.path))
        document.replace(document.size, 0, b"!")
        target = core.OverwriteTarget(destination)
        changed = False

        def change_destination(done, _total):
            nonlocal changed
            if done and not changed:
                destination.write_bytes(b"external change")
                changed = True

        with pytest.raises(OSError, match="changed"):
            save_encoded_document(document, source, destination, "cp949", overwrite=target,
                                  progress=change_destination)
        assert destination.read_bytes() == b"external change"
        assert document.modified
        assert source.path == path.resolve()
        assert not list(tmp_path.glob(".gavi-encoded-save-*"))
    finally:
        source.close_read()
        snapshot.close()
