"""Record the windows and tabs of the primary instance and restore them at the next start.

File bytes are never stored here: a restored tab reopens its file. A recorded
position is reused only when the file still has the size, modification time
and file ID recorded with it. A modified document instead refers to its crash
backup (see backup.py), which holds the unsaved content; new documents appear
only that way.
"""

import json
import os
from pathlib import Path

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMessageBox

from .backup import resolve_reference
from .i18n import tr

SESSION_VERSION = 1
WRITE_INTERVAL_MS = 5000
MAX_SESSION_BYTES = 4 << 20
MAX_WINDOWS = 64
MAX_TABS = 1000
MODES = ("read", "edit")
VIEWS = ("text", "csv", "markdown")
# Encodings a user can pick in "reopen with encoding"; others are not restored.
MANUAL_ENCODINGS = ("utf-8", "utf-16-le", "utf-16-be", "cp949", "euc-kr", "ascii")
SEPARATORS = (",", "\t")


def session_path(directory):
    return Path(directory) / "workspace" / "session.json"


def _int(value, minimum=0):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= minimum else None


def _fingerprint(value):
    """Return (identity, size, mtime_ns) like encoded_save._fingerprint, or None."""
    if not isinstance(value, list) or len(value) != 3:
        return None
    identity, size, mtime = value
    if identity is not None:
        if not (isinstance(identity, list) and len(identity) == 2 and all(_int(part) is not None for part in identity)):
            return None
        identity = tuple(identity)
    if _int(size) is None or _int(mtime) is None:
        return None
    return identity, size, mtime


def fingerprint_value(fingerprint):
    if fingerprint is None:
        return None
    identity, size, mtime = fingerprint
    return [list(identity) if identity else None, size, mtime]


def _tab(value):
    if not isinstance(value, dict):
        return None
    path = value.get("path")
    backup = value.get("backup")
    if resolve_reference(".", backup) is None:
        backup = None
    if path is None and backup is None:
        return None
    if path is not None and (not isinstance(path, str) or not path or "\0" in path or len(path) > 32767):
        return None
    tab = {"path": path, "mode": value.get("mode") if value.get("mode") in MODES else "read",
           "current": value.get("current") is True}
    if backup is not None:
        # Unsaved content: positions refer to the backup, not to the file.
        tab.update(mode="edit", backup=backup)
        if isinstance(value.get("title"), str):
            tab["title"] = value["title"][:260]
        for key in ("top", "caret"):
            if _int(value.get(key)) is not None:
                tab[key] = value[key]
        return tab
    if value.get("encoding") in MANUAL_ENCODINGS:
        tab["encoding"] = value["encoding"]
    view = value.get("view")
    if view == "csv" and value.get("separator") in SEPARATORS:
        tab["view"], tab["separator"] = "csv", value["separator"]
    elif view == "markdown":
        tab["view"] = "markdown"
    fingerprint = _fingerprint(value.get("fingerprint"))
    if fingerprint is not None:
        tab["fingerprint"] = fingerprint_value(fingerprint)
        for key in ("top", "caret"):
            if _int(value.get(key)) is not None:
                tab[key] = value[key]
    return tab


def _window(value):
    if not isinstance(value, dict):
        return None
    panes = value.get("panes")
    if not isinstance(panes, list) or len(panes) != 2 or not all(isinstance(pane, list) for pane in panes):
        return None
    panes = [[tab for tab in map(_tab, pane[:MAX_TABS]) if tab is not None] for pane in panes]
    if not panes[0] and not panes[1]:
        return None
    window = {"panes": panes, "split": value.get("split") is True and bool(panes[1]),
              "maximized": value.get("maximized") is True, "active_pane": 1 if value.get("active_pane") == 1 else 0}
    geometry = value.get("geometry")
    if isinstance(geometry, list) and len(geometry) == 4 and all(isinstance(part, int) for part in geometry) \
            and geometry[2] > 0 and geometry[3] > 0:
        window["geometry"] = geometry
    sizes = value.get("splitter")
    if isinstance(sizes, list) and len(sizes) == 2 and all(_int(size) is not None for size in sizes):
        window["splitter"] = sizes
    return window


def parse_session(data):
    """Validate decoded session data; return (windows, active index) or None."""
    if not isinstance(data, dict) or data.get("version") != SESSION_VERSION:
        return None
    windows = data.get("windows")
    if not isinstance(windows, list):
        return None
    windows = [window for window in map(_window, windows[:MAX_WINDOWS]) if window is not None]
    if not windows:
        return None
    active = _int(data.get("active"))
    return windows, active if active is not None and active < len(windows) else 0


def read_session(path):
    try:
        with open(path, "rb") as stream:
            raw = stream.read(MAX_SESSION_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_SESSION_BYTES:
        return None
    try:
        return parse_session(json.loads(raw.decode("utf-8")))
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return None


def write_session(path, text):
    """Replace the session file through a flushed temporary file; False on failure."""
    path = Path(path)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(temporary, "wb") as stream:
            stream.write(text.encode("utf-8"))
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


class WorkspaceSession(QObject):
    """Keep the session file of the primary instance current and restore it at start.

    The file is rewritten every few seconds when the layout changed, so a crash
    loses little of it, and once more when the editor quits. Quitting records
    the windows as they were before their tabs closed.
    """

    def __init__(self, workspace, path, parent=None):
        super().__init__(parent)
        self._workspace = workspace
        self._path = Path(path)
        self._last = None
        self._final = None
        self._finished = False
        workspace.session = self
        self._timer = QTimer(self)
        self._timer.setInterval(WRITE_INTERVAL_MS)
        self._timer.timeout.connect(self.write_current)
        self._timer.start()

    @staticmethod
    def enabled():
        from .font_settings import font_settings

        return font_settings().startup_mode() == "restore"

    @property
    def path(self):
        return self._path

    def snapshot(self, windows=None, fresh=False):
        """Describe windows (default: every open one); ``fresh`` re-reads file fingerprints."""
        ordered = self._workspace.ordered_windows() if windows is None else windows
        states, active = [], 0
        for window in ordered:
            state = window.session_state(fresh)
            if state is None:
                continue
            if window is self._workspace.last_active:
                active = len(states)
            states.append(state)
        return {"version": SESSION_VERSION, "windows": states, "active": active}

    def _write(self, data):
        if not self.enabled():
            # "Start new" keeps nothing to restore later.
            if self._last is not None or self._path.exists():
                try:
                    self._path.unlink()
                except OSError:
                    return
            self._last = None
            return
        text = json.dumps(data, ensure_ascii=False, sort_keys=True)
        if text != self._last and write_session(self._path, text):
            self._last = text

    def write_current(self):
        if self._final is not None or self._finished:
            return
        # Half-restored windows would record only the tabs registered so far.
        if any(window._restore_pending for window in self._workspace.ordered_windows()):
            return
        self._write(self.snapshot())

    @property
    def quitting(self):
        return self._final is not None

    def begin_quit(self, windows):
        """Record windows before quitting closes their tabs; False if a quit is already recording."""
        if self._final is not None:
            return False
        self._final = self.snapshot(windows, fresh=True)
        return True

    def cancel_quit(self):
        self._final = None

    def finish_quit(self):
        if self._final is not None:
            self._write(self._final)
        self._final = None
        self._finished = True
        self._timer.stop()

    def commit_data(self, manager):
        """Windows is logging off or shutting down: record the session, then guard unsaved work.

        Qt 6 no longer closes windows here, so without this the process would
        just be ended. Until unsaved changes are backed up, the user may
        cancel the shutdown to save them.
        """
        self._write(self.snapshot(fresh=True))
        dirty = self._workspace.dirty_documents()
        if not dirty or not manager.allowsInteraction():
            return
        try:
            answer = QMessageBox.warning(
                self._workspace.request_target(), tr("저장하지 않은 문서"),
                tr("저장하지 않은 문서가 {count}개 있습니다. Windows 종료를 취소하고 저장할까요?", count=len(dirty)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes)
            if answer == QMessageBox.StandardButton.Yes:
                manager.cancel()
        finally:
            manager.release()

    def restore(self, first_window, create_window):
        """Recreate the recorded windows; False when there is nothing to restore."""
        parsed = read_session(self._path) if self.enabled() else None
        if parsed is None:
            return False
        states, active = parsed
        windows = []
        for index, state in enumerate(states):
            window = first_window if index == 0 else create_window()
            window.restore_session_state(state, keep_open=index == 0)
            windows.append(window)
        target = windows[active]
        self._workspace.last_active = target
        target.raise_()
        target.activateWindow()
        return True
