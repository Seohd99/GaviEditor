"""Crash backups of unsaved edits.

Each process owns a ``proc-<pid>-<start>`` directory under the workspace
directory, locked by ``owner.lock`` while the process runs. Edit documents
create their append-only added file there (and, for other encodings, their
UTF-8 snapshot). A modified document has a manifest next to its added file
(``<added>.json``) describing it as pieces of a base file and that added
file. Nothing is copied, and a manifest stays valid while editing continues
because the added file only grows.

A manifest is removed when its document closes normally or becomes
unmodified. When the editor quits with "reopen previous work", it is kept and
the session refers to it; the next primary instance adopts the directory and
rebuilds the document from it.
"""

import json
import os
import re
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QLockFile, QObject, QTimer

MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 64 << 20
# Original bytes no file on disk holds any more (for example a deletion
# undone after saving) are copied into the backup, at most this much per run.
BACKUP_COPY_LIMIT = 256 << 20
KINDS = ("utf8", "encoded", "new")
ENCODINGS = ("utf-8", "utf-16-le", "utf-16-be", "cp949", "euc-kr", "ascii")
_DIRECTORY = re.compile(r"proc-\d+-\d+")
_REFERENCE = re.compile(r"(proc-\d+-\d+)/([^/\\:*?\"<>|]+\.json)")


def write_json(path, data):
    """Replace path with data through a flushed temporary file; False on failure."""
    path = Path(path)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with open(temporary, "wb") as stream:
            stream.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        return False
    return True


def manifest_path(added_path):
    return Path(added_path).with_suffix(".json")


def _identity(value):
    return [value[0], value[1]] if value is not None else None


def manifest_from_state(state, meta):
    """Combine a native backup_state() with document metadata into a manifest."""
    base = state["base"]
    return {
        "version": MANIFEST_VERSION,
        **meta,
        "base": None if base is None else [str(base[0]), base[1], base[2], _identity(base[3])],
        "added": Path(state["added_path"]).name,
        "added_len": state["added_len"],
        "pieces": [[bool(added), start, length] for added, start, length in state["pieces"]],
        "revision": state["revision"],
        "size": state["size"],
        "saved_at": time.time(),
    }


def _int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _fingerprint(value):
    """(identity tuple or None, size, mtime_ns) from JSON, or None."""
    if not isinstance(value, list) or len(value) != 3:
        return None
    identity, size, mtime = value
    if identity is not None and not (isinstance(identity, list) and len(identity) == 2 and all(map(_int, identity))):
        return None
    if not (_int(size) and _int(mtime)):
        return None
    return (tuple(identity) if identity is not None else None, size, mtime)


def _name(value):
    return isinstance(value, str) and value and Path(value).name == value and not value.startswith(".")


def read_manifest(path):
    """Validate a manifest; return a spec with absolute file paths, or None."""
    path = Path(path)
    try:
        with open(path, "rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        data = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_MANIFEST_BYTES else None
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION or data.get("kind") not in KINDS:
        return None
    kind = data["kind"]
    document_path = data.get("path")
    if kind == "new":
        if document_path is not None:
            return None
    elif not (isinstance(document_path, str) and document_path and "\0" not in document_path):
        return None
    pieces = data.get("pieces")
    if not _name(data.get("added")) or not _int(data.get("added_len")) or not isinstance(pieces, list):
        return None
    if not all(isinstance(piece, list) and len(piece) == 3 and isinstance(piece[0], bool)
               and _int(piece[1]) and _int(piece[2]) for piece in pieces):
        return None
    base = data.get("base")
    if base is not None:
        if not (isinstance(base, list) and len(base) == 4 and isinstance(base[0], str) and _int(base[1])
                and (base[2] is None or _int(base[2]))
                and (base[3] is None or (isinstance(base[3], list) and len(base[3]) == 2
                                         and all(map(_int, base[3]))))):
            return None
        base = (base[0], base[1], base[2], tuple(base[3]) if base[3] is not None else None)
    if kind == "new" and base is not None:
        return None
    spec = SimpleNamespace(
        manifest=path, kind=kind, path=document_path, title=data.get("title") if isinstance(data.get("title"), str)
        else "", base=base, added_path=path.parent / data["added"], added_len=data["added_len"],
        pieces=[tuple(piece) for piece in pieces], skip_bom=data.get("skip_bom") is True,
        encoding="utf-8", bom=data.get("skip_bom") is True)
    if kind == "encoded":
        fingerprint = _fingerprint(data.get("source_fingerprint"))
        if (data.get("source_encoding") not in ENCODINGS or not _name(data.get("snapshot"))
                or not isinstance(data.get("source_bom"), bool) or fingerprint is None):
            return None
        spec.snapshot_path = path.parent / data["snapshot"]
        spec.source_encoding = data["source_encoding"]
        spec.source_bom = data["source_bom"]
        spec.source_fingerprint = fingerprint
        spec.model_may_have_bom = data.get("model_may_have_bom") is True
        spec.encoding, spec.bom = spec.source_encoding, spec.source_bom
    return spec


def resolve_reference(workspace_dir, reference):
    """Manifest path for a session reference ``proc-…/<file>.json``, or None."""
    if not isinstance(reference, str):
        return None
    match = _REFERENCE.fullmatch(reference)
    return Path(workspace_dir) / match.group(1) / match.group(2) if match else None


def reference_for(workspace_dir, manifest):
    manifest = Path(manifest)
    try:
        relative = manifest.relative_to(workspace_dir)
    except ValueError:
        return None
    reference = relative.as_posix()
    return reference if _REFERENCE.fullmatch(reference) else None


class BackupDirectory:
    """One locked proc-… directory: this process's own, or one adopted from an ended process."""

    def __init__(self, path, lock):
        self.path = Path(path)
        self._lock = lock

    @classmethod
    def create(cls, workspace_dir):
        path = Path(workspace_dir) / f"proc-{os.getpid()}-{time.time_ns()}"
        try:
            path.mkdir(parents=True, exist_ok=False)
        except OSError:
            return None
        lock = QLockFile(str(path / "owner.lock"))
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            return None
        return cls(path, lock)

    @classmethod
    def adopt(cls, path):
        """Take over the directory of a process that has ended; None while it still runs."""
        lock = QLockFile(str(Path(path) / "owner.lock"))
        lock.setStaleLockTime(0)
        return cls(path, lock) if lock.tryLock(0) else None

    def manifests(self):
        try:
            return sorted(self.path.glob("*.json"))
        except OSError:
            return []

    def release(self):
        """Unlock; remove the directory unless a manifest still needs it."""
        self._lock.unlock()
        if not self.manifests():
            shutil.rmtree(self.path, ignore_errors=True)


def ended_directories(workspace_dir):
    """proc-… directories whose owner process is gone (locked for the caller)."""
    adopted = []
    try:
        candidates = sorted(Path(workspace_dir).glob("proc-*"))
    except OSError:
        return adopted
    for path in candidates:
        if path.is_dir() and _DIRECTORY.fullmatch(path.name):
            directory = BackupDirectory.adopt(path)
            if directory is not None:
                adopted.append(directory)
    return adopted


class BackupKeeper(QObject):
    """Back up modified documents every few seconds and keep them when quitting.

    A document is backed up again only when its revision changed since its
    last backup; an unmodified document loses its manifest. Every process
    has one (also a standalone one); only the primary instance adopts the
    directories of ended processes, through the session.
    """

    INTERVAL_MS = 3000
    QUIT_TIMEOUT_S = 30

    def __init__(self, workspace, workspace_dir, parent=None):
        super().__init__(parent)
        self._workspace = workspace
        self.workspace_dir = Path(workspace_dir)
        self.own = BackupDirectory.create(self.workspace_dir)
        self._adopted = {}
        workspace.backups = self
        self._timer = QTimer(self)
        self._timer.setInterval(self.INTERVAL_MS)
        self._timer.timeout.connect(self.tick)
        self._timer.start()

    @property
    def scratch_dir(self):
        return self.own.path if self.own is not None else None

    def reference(self, manifest):
        return reference_for(self.workspace_dir, manifest) if manifest is not None else None

    def manifest_for(self, reference):
        """Resolve a session reference, adopting its directory; None when unusable."""
        path = resolve_reference(self.workspace_dir, reference)
        if path is None:
            return None
        name = path.parent.name
        own = self.own is not None and name == self.own.path.name
        if not own and name not in self._adopted:
            directory = BackupDirectory.adopt(path.parent)
            if directory is None:
                return None  # its process still runs
            self._adopted[name] = directory
        return path

    def remove_ended_without_backups(self):
        """Delete directories of ended processes that hold no backup; others only stay unlocked."""
        for directory in ended_directories(self.workspace_dir):
            directory.release()

    def _sessions(self, windows=None):
        for window in self._workspace.ordered_windows() if windows is None else windows:
            for tabs in (window.tabs, window.split_tabs):
                for index in range(tabs.count()):
                    yield window, tabs.widget(index)

    def tick(self):
        for window, session in self._sessions():
            controller = session.edit_controller
            if controller is None or not session._edit_loaded or session._backup_kept or session._backup_running:
                continue
            page = session.edit_canvas.page if session.edit_canvas is not None else None
            if session.edit_dirty and page is not None and page.revision != session._backup_revision:
                if controller.backup(window.backup_meta(session)) is not None:
                    session._backup_running = True
            elif not session.edit_dirty and session._backup_manifest is not None:
                controller.discard_backup()
                session._backup_manifest = session._backup_revision = None

    def keep_for_quit(self, windows):
        """Back up every modified document of windows now and keep the backups when they close.

        Returns the sessions whose backup failed; closing still asks about them.
        """
        failed = []
        for window, session in self._sessions(windows):
            controller = session.edit_controller
            if not session.edit_dirty or controller is None or session._backup_kept:
                continue
            try:
                future = controller.backup(window.backup_meta(session))
                revision, manifest = future.result(self.QUIT_TIMEOUT_S)
                controller.keep_backup(True).result(self.QUIT_TIMEOUT_S)
            except Exception:  # noqa: BLE001 - any failure falls back to asking the user
                failed.append(session)
                continue
            session._backup_revision, session._backup_manifest = revision, manifest
            session._backup_kept = True
        return failed

    def cancel_keep(self, windows=None):
        """Quitting was cancelled: documents still open delete their backups again when closed."""
        for _window, session in self._sessions(windows):
            if session._backup_kept and session.edit_controller is not None:
                session.edit_controller.keep_backup(False)
                session._backup_kept = False

    def release(self):
        """At exit: unlock every directory, removing those without manifests."""
        self._timer.stop()
        directories = [*([self.own] if self.own is not None else []), *self._adopted.values()]
        self._adopted.clear()
        for directory in directories:
            directory.release()
