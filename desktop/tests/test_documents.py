import os

import pytest
from gavi_desktop.documents import DocumentRegistry, RegistrationDeferred


def test_new_documents_have_independent_state():
    registry = DocumentRegistry()
    first, second = registry.new(), registry.new()
    first.modified = True
    assert first.id != second.id
    assert not second.modified
    assert list(registry) == [first, second]


def test_open_deduplicates_path_and_hard_link(tmp_path):
    path = tmp_path / "file.txt"
    path.write_bytes(b"hello")
    alias = tmp_path / "alias.txt"
    try:
        os.link(path, alias)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    registry = DocumentRegistry()
    first, created = registry.open(path)
    assert created
    assert registry.open(tmp_path / "." / "file.txt") == (first, False)
    assert registry.open(alias) == (first, False)
    registry.remove(first)
    assert registry.open(path)[1]


def test_missing_file_and_directory_do_not_register(tmp_path):
    registry = DocumentRegistry()
    with pytest.raises(FileNotFoundError):
        registry.open(tmp_path / "missing")
    with pytest.raises(ValueError):
        registry.open(tmp_path)
    assert list(registry) == []


def test_registry_does_not_remove_unowned_document():
    first, second = DocumentRegistry(), DocumentRegistry()
    document = first.new()
    with pytest.raises(KeyError):
        second.remove(document)
    assert list(first) == [document]


def test_save_reservation_keeps_new_path_owned_until_released(tmp_path):
    registry = DocumentRegistry()
    document = registry.new()
    path = tmp_path / "new.txt"
    key = registry.reserve_save(document, path)
    with pytest.raises(RuntimeError):
        registry.remove(document)
    with pytest.raises(FileExistsError):
        registry.reserve_save(registry.new(), path)
    path.write_bytes(b"saved")
    with pytest.raises(RegistrationDeferred):
        registry.open(path)
    registry.finish_save(document, key, path)
    registry.release_save(document, key)
    assert registry.open(path) == (document, False)
    assert document.path == path.resolve()


def test_save_reservation_rejects_open_document(tmp_path):
    path = tmp_path / "existing.txt"
    path.write_bytes(b"data")
    registry = DocumentRegistry()
    registry.open(path)
    with pytest.raises(FileExistsError):
        registry.reserve_save(registry.new(), path)


def test_existing_target_identity_reserved_across_hard_link(tmp_path):
    path, alias = tmp_path / "target.txt", tmp_path / "alias.txt"
    path.write_bytes(b"data")
    try:
        os.link(path, alias)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    registry = DocumentRegistry()
    other = registry.new()
    target, _ = registry.open(path)
    key = registry.prepare_save(alias)
    file_key = registry.prepare_open(alias)[2]
    with pytest.raises(FileExistsError):
        registry.reserve_prepared(other, key, file_key)
    registry.remove(target)
    registry.reserve_prepared(other, key, file_key)
    with pytest.raises(RegistrationDeferred):
        registry.open(path)
    registry.release_save(other, key)
    assert registry.open(path)[1]


def test_new_save_reservation_covers_alias_created_before_finish(tmp_path):
    registry = DocumentRegistry()
    owner = registry.new()
    target, alias = tmp_path / "new.txt", tmp_path / "alias.txt"
    key = registry.reserve_save(owner, target)
    target.write_bytes(b"saved")
    try:
        os.link(target, alias)
    except OSError as exc:
        pytest.skip(f"hard links unavailable: {exc}")
    with pytest.raises(RegistrationDeferred):
        registry.open(alias)
    registry.finish_save(owner, key, target)
    registry.release_save(owner, key)
    assert registry.open(alias) == (owner, False)


@pytest.mark.parametrize("commit", [False, True])
def test_open_original_during_save_as_resolves_after_outcome(tmp_path, commit):
    source, target = tmp_path / "source.txt", tmp_path / "target.txt"
    source.write_bytes(b"original")
    registry = DocumentRegistry()
    owner, _ = registry.open(source)
    key = registry.reserve_save(owner, target)
    with pytest.raises(RegistrationDeferred):
        registry.open(source)
    if commit:
        target.write_bytes(b"saved")
        registry.finish_save(owner, key, target)
    registry.release_save(owner, key)
    result, created = registry.open(source)
    assert created == commit
    assert (result is owner) != commit
