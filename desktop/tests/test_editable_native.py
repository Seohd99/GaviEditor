import random
import tempfile

import pytest
from gavi_desktop.editing import EditingSession, Selection

gavi_core = pytest.importorskip("gavi_core")
if not hasattr(gavi_core, "EditableDocument"):
    pytest.skip("editable native extension not built", allow_module_level=True)


def test_native_edit_undo_redo_and_external_change(tmp_path):
    path = tmp_path / "source.txt"
    path.write_bytes("가\r\n나".encode())
    original = path.read_bytes()
    document = gavi_core.EditableDocument(path)
    assert document.read(0, 100) == original
    document.replace(3, 2, b"\n")
    assert document.read(0, 100) == "가\n나".encode()
    assert document.modified
    assert document.undo()
    assert document.read(0, 100) == original
    assert not document.modified
    assert document.redo()
    assert path.read_bytes() == original
    path.write_bytes(b"external modification")
    assert not document.check_unchanged()
    with pytest.raises(OSError):
        document.replace(0, 0, b"x")


def test_native_new_document_and_limits():
    document = gavi_core.EditableDocument()
    document.replace(0, 0, b"test")
    assert document.size == 4
    with pytest.raises(OSError):
        document.read(0, 1024 * 1024 + 1)
    with pytest.raises(OSError):
        document.replace(9, 0, b"x")
    assert document.read(0, 10) == b"test"


def test_native_save_cancel_and_undo(tmp_path):
    path = tmp_path / "source.txt"
    path.write_bytes(b"original")
    document = gavi_core.EditableDocument(path)
    document.replace(0, 8, b"changed")
    cancelled = gavi_core.SaveControl()
    cancelled.cancel()
    with pytest.raises(OSError):
        document.save(path, cancelled)
    assert path.read_bytes() == b"original"
    assert document.modified
    progress = gavi_core.SaveControl()
    document.save(path, progress)
    assert path.read_bytes() == b"changed"
    assert (progress.done, progress.total) == (7, 7)
    assert not document.modified
    assert document.undo()
    assert document.read(0, 8) == b"original"
    assert document.modified


def test_native_editing_session_keeps_invalid_bytes(tmp_path):
    path = tmp_path / "mixed.txt"
    path.write_bytes("가\r\n나".encode() + b"\xff")
    document = gavi_core.EditableDocument(path)
    session = EditingSession(document)
    session.move(3)
    session.delete()
    session.replace("😀")
    assert document.read(0, 100) == "가😀나".encode() + b"\xff"
    assert session.undo()
    assert session.selection == Selection(3, 3)
    assert session.undo()
    assert document.read(0, 100) == path.read_bytes()


def test_native_rejects_stale_page_revision():
    document = gavi_core.EditableDocument()
    revision, data = document.read_versioned(0, 10)
    assert (revision, data) == (0, b"")
    new_revision = document.replace_if_revision(revision, 0, 0, b"first")
    assert new_revision == document.revision
    with pytest.raises(ValueError, match="revision changed"):
        document.replace_if_revision(revision, 0, 0, b"stale")
    assert document.read_versioned(0, 10) == (new_revision, b"first")


def test_native_staged_replace_is_undoable_and_cancelable(tmp_path):
    path = tmp_path / "staged.txt"
    path.write_bytes("가\n나".encode())
    document = gavi_core.EditableDocument()
    document.replace(0, 0, b"original")
    revision = document.revision
    control = gavi_core.SaveControl()
    control.cancel()
    with pytest.raises(OSError):
        document.replace_all_from_file(path, revision, control)
    assert document.revision == revision
    assert document.read(0, 20) == b"original"
    control = gavi_core.SaveControl()
    document.replace_all_from_file(path, revision, control)
    assert document.read(0, 20) == path.read_bytes()
    assert control.done == control.total == path.stat().st_size
    assert document.undo()
    assert document.read(0, 20) == b"original"
    assert document.redo()
    assert document.read(0, 20) == path.read_bytes()


def test_large_clipboard_edit_roundtrips_with_one_undo():
    document = gavi_core.EditableDocument()
    document.replace(0, 0, b"before-after")
    session = EditingSession(document)
    session.select(7, 12)
    text = "가😀\r\n" * 140_000
    encoded = text.encode("utf-8")
    session.replace(text)
    assert document.size == 7 + len(encoded)
    assert document.read(7, 16) == encoded[:16]
    assert document.read(document.size - 16, 16) == encoded[-16:]
    session.select(7, document.size)
    assert session.copy() == text
    assert session.undo()
    assert document.read(0, 100) == b"before-after"
    assert session.selection == Selection(7, 12)
    assert session.redo()
    assert document.size == 7 + len(encoded)


def test_staged_range_cancel_and_invalid_utf8_leave_document_unchanged(tmp_path):
    document = gavi_core.EditableDocument()
    document.replace(0, 0, b"before-after")
    revision = document.revision
    path = tmp_path / "stage"
    path.write_bytes(b"valid")
    control = gavi_core.SaveControl()
    control.cancel()
    with pytest.raises(OSError):
        document.replace_range_from_file(7, 5, path, revision, control)
    path.write_bytes(b"\xff")
    with pytest.raises(OSError):
        document.replace_range_from_file(7, 5, path, revision)
    assert document.revision == revision
    assert document.read(0, 100) == b"before-after"


def test_large_paste_cleanup_failure_keeps_undo_and_reports_warning(monkeypatch):
    from gavi_desktop import editing

    original = tempfile.TemporaryDirectory

    class CleanupFailure(original):
        def cleanup(self):
            super().cleanup()
            raise OSError("simulated cleanup failure")

    monkeypatch.setattr(editing.tempfile, "TemporaryDirectory", CleanupFailure)
    document = gavi_core.EditableDocument()
    document.replace(0, 0, b"old")
    session = EditingSession(document)
    session.select_all()
    message = session.replace("x" * (1024 * 1024 + 1))
    assert "simulated cleanup failure" in message
    assert session.selection == Selection(document.size, document.size)
    assert session.undo()
    assert document.read(0, 10) == b"old"


def test_ime_replacement_handles_utf16_offsets_selection_and_undo():
    document = gavi_core.EditableDocument()
    original = "가😀나다".encode()
    document.replace(0, 0, original)
    session = EditingSession(document)
    session.move(len("가😀".encode()))
    revision = document.revision
    session.ime_replace("X", -2, 2, revision, session.selection.anchor, session.selection.caret)
    assert document.read(0, 100) == "가X나다".encode()
    assert session.undo()
    assert document.read(0, 100) == original
    revision = document.revision
    with pytest.raises(ValueError, match="경계"):
        session.ime_replace("X", -1, 1, revision, session.selection.anchor, session.selection.caret)
    assert document.read(0, 100) == original

    document = gavi_core.EditableDocument()
    document.replace(0, 0, b"abcdef")
    session = EditingSession(document)
    session.select(1, 3)
    session.ime_replace("X", 1, 1, document.revision, 1, 3)
    assert document.read(0, 100) == b"adXf"
    assert session.selection == Selection(3, 3)
    assert session.undo()
    assert document.read(0, 100) == b"abcdef"
    assert session.selection == Selection(1, 3)


def test_ime_replacement_rejects_stale_state_and_split_crlf():
    document = gavi_core.EditableDocument()
    document.replace(0, 0, b"a\r\nb")
    session = EditingSession(document)
    session.move(3)
    with pytest.raises(ValueError, match="경계"):
        session.ime_replace("X", -1, 1, document.revision, 3, 3)
    with pytest.raises(ValueError, match="변경"):
        session.ime_replace("X", 0, 1, document.revision + 1, 3, 3)
    assert document.read(0, 10) == b"a\r\nb"


def test_ime_replacement_matches_reference_with_selections():
    rng = random.Random(173)
    original = "abcdef"
    for _ in range(100):
        anchor = rng.randrange(len(original) + 1)
        caret = rng.randrange(len(original) + 1)
        first, last = sorted((anchor, caret))
        virtual = original[:first] + original[last:]
        start = rng.randrange(len(virtual) + 1)
        end = rng.randrange(start, len(virtual) + 1)
        document = gavi_core.EditableDocument()
        document.replace(0, 0, original.encode())
        session = EditingSession(document)
        session.select(anchor, caret)
        session.ime_replace("X", start - first, end - start, document.revision, anchor, caret)
        assert document.read(0, 100).decode() == virtual[:start] + "X" + virtual[end:]
        assert session.selection == Selection(start + 1, start + 1)
        assert session.undo()
        assert document.read(0, 100).decode() == original
        assert session.selection == Selection(anchor, caret)
