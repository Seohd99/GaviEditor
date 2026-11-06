"""Document ownership registry; it does not open or modify files."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4


class RegistrationDeferred(RuntimeError):
    """A save may have published an identity that has not been registered yet."""


@dataclass(eq=False)
class Document:
    """Identity and independent state for one document."""

    path: Path | None = None
    id: UUID = field(default_factory=uuid4, init=False)
    encoding: str = "utf-8"
    modified: bool = False
    _path_key: str | None = field(default=None, init=False, repr=False)
    _file_key: tuple[int, int] | None = field(default=None, init=False, repr=False)


class DocumentRegistry:
    """Own document identities; callers manage readers, workers and prompts."""

    def __init__(self):
        self._documents: dict[UUID, Document] = {}
        self._reservations: dict[str, Document] = {}
        self._reserved_files: dict[tuple[int, int], tuple[Document, str]] = {}

    def new(self) -> Document:
        document = Document()
        self._documents[document.id] = document
        return document

    def open(self, path: os.PathLike | str) -> tuple[Document, bool]:
        """Register an existing file or return the existing document and False.

        This operation does not open a reader. The caller must remove a newly
        registered document if opening its reader fails.
        """
        return self.open_prepared(self.prepare_open(path))

    @staticmethod
    def prepare_open(path):
        resolved = Path(path).resolve(strict=True)
        stat = resolved.stat()
        if not resolved.is_file():
            raise ValueError("path is not a regular file")
        file_key = (stat.st_dev, stat.st_ino) if stat.st_ino else None
        return resolved, os.path.normcase(str(resolved)), file_key

    def open_prepared(self, prepared):
        resolved, path_key, file_key = prepared
        if path_key in self._reservations:
            raise RegistrationDeferred("the requested path is being saved")
        if file_key is not None and file_key in self._reserved_files:
            raise RegistrationDeferred("the requested file is being saved")
        for document in self._documents.values():
            if document._path_key == path_key or (
                file_key is not None and document._file_key == file_key
            ):
                if document in self._reservations.values():
                    raise RegistrationDeferred("the document is being saved")
                return document, False
        if self._reservations:
            raise RegistrationDeferred("a save may be publishing this file identity")
        document = Document(path=resolved)
        document._path_key = path_key
        document._file_key = file_key
        self._documents[document.id] = document
        return document, True

    def reserve_save(self, document: Document, path: os.PathLike | str) -> str:
        """Reserve a normalized target while a background save is active.

        Callers serialize registry operations and run filesystem access off the
        UI thread. The returned key must be released even on failure.
        """
        return self.reserve_prepared(document, self.prepare_save(path))

    @staticmethod
    def prepare_save(path):
        return os.path.normcase(str(Path(path).resolve(strict=False)))

    def reserve_prepared(self, document, key, file_key=None):
        if self._documents.get(document.id) is not document:
            raise KeyError(document.id)
        owner = self._reservations.get(key)
        if owner is not None:
            raise FileExistsError("target is being saved")
        if file_key is not None and file_key in self._reserved_files:
            raise FileExistsError("target is being saved")
        for other in self._documents.values():
            if other is not document and (other._path_key == key or
                                           (file_key is not None and other._file_key == file_key)):
                raise FileExistsError("target is open in another document")
        self._reservations[key] = document
        if file_key is not None:
            self._reserved_files[file_key] = (document, key)
        return key

    def finish_save(self, document: Document, key: str, path: os.PathLike | str) -> None:
        self.finish_prepared(document, key, self.prepare_open(path))

    def finish_prepared(self, document, key, prepared):
        if self._reservations.get(key) is not document:
            raise ValueError("save reservation is not owned by document")
        resolved, path_key, file_key = prepared
        if path_key != key:
            raise OSError("saved path changed during save")
        for other in self._documents.values():
            if other is not document and (other._path_key == key or
                                         (file_key is not None and other._file_key == file_key)):
                raise FileExistsError("saved target is open in another document")
        document.path = resolved
        document._path_key = key
        document._file_key = file_key

    def release_save(self, document: Document, key: str) -> None:
        if self._reservations.get(key) is document:
            del self._reservations[key]
            self._reserved_files = {file_key: reservation for file_key, reservation in self._reserved_files.items()
                                    if reservation != (document, key)}

    def remove(self, document: Document) -> None:
        """Remove exactly the owned object; no resources are closed here."""
        if self._documents.get(document.id) is not document:
            raise KeyError(document.id)
        if document in self._reservations.values():
            raise RuntimeError("document has an active save")
        del self._documents[document.id]

    def __iter__(self):
        return iter(tuple(self._documents.values()))
