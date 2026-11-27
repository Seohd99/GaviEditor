"""Elect one gaviEditor process per user session and forward later launches to it.

The first process to take the instance lock in the runtime directory becomes
the primary instance. It listens on a local server (a named pipe on Windows)
whose random name it publishes in a file next to the lock, so other users
cannot predict or pre-create the name. Later launches read that name, send
their file paths and exit.

A request is confirmed in two steps: the primary answers ``ready`` and acts
only after the launcher sends ``commit``. A launcher that times out before
committing opens its own window, and the primary drops the uncommitted request
even if it wakes up later, so the same launch never opens twice.
"""

import json
import os
import re
import secrets
import struct
import sys
import time
from dataclasses import dataclass

from PySide6.QtCore import QLockFile, QObject, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 1 << 20
MAX_PATHS = 1000
MAX_PATH_CHARS = 32767
BATCH_DELAY_MS = 150
SERVER_IDLE_TIMEOUT_MS = 10_000
CONNECT_TIMEOUT_MS = 1000
READY_TIMEOUT_MS = 3000
DONE_TIMEOUT_MS = 3000
ELECTION_TIMEOUT_S = 5.0
RETRY_DELAY_S = 0.1
_HEADER = struct.Struct(">I")
_NAME_PATTERN = re.compile(r"gaviEditor-[0-9a-f]{32}")


@dataclass(frozen=True)
class OpenRequest:
    """Files to open; with ``new_window`` they go to a new window instead of a tab."""

    paths: tuple = ()
    new_window: bool = False

    def to_message(self):
        return {"v": PROTOCOL_VERSION, "cmd": "open", "paths": list(self.paths), "new_window": self.new_window}

    @classmethod
    def from_message(cls, message):
        """Validate a decoded request, raising ValueError when it is malformed."""
        if not isinstance(message, dict) or message.get("v") != PROTOCOL_VERSION or message.get("cmd") != "open":
            raise ValueError("unsupported instance request")
        paths = message.get("paths", [])
        new_window = message.get("new_window", False)
        if not isinstance(paths, list) or len(paths) > MAX_PATHS or not isinstance(new_window, bool):
            raise ValueError("invalid instance request")
        if not all(isinstance(path, str) and 0 < len(path) <= MAX_PATH_CHARS and "\0" not in path for path in paths):
            raise ValueError("invalid instance request path")
        return cls(tuple(paths), new_window)


def encode(message):
    data = json.dumps(message, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("instance message too large")
    return _HEADER.pack(len(data)) + data


class MessageBuffer:
    """Split a byte stream into length-prefixed JSON messages."""

    def __init__(self):
        self._data = bytearray()

    def feed(self, data):
        """Add bytes and return the complete messages; raise ValueError on bad input."""
        self._data += data
        messages = []
        while len(self._data) >= _HEADER.size:
            (size,) = _HEADER.unpack_from(self._data)
            if size > MAX_MESSAGE_BYTES:
                raise ValueError("instance message too large")
            end = _HEADER.size + size
            if len(self._data) < end:
                break
            payload = bytes(self._data[_HEADER.size:end])
            del self._data[:end]
            # JSONDecodeError and UnicodeDecodeError are both ValueError.
            messages.append(json.loads(payload.decode("utf-8")))
        return messages


def _session_id():
    """Windows logon session of this process, so remote sessions stay separate."""
    if sys.platform == "win32":
        import ctypes

        session = ctypes.c_ulong()
        if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
            return str(session.value)
        return "unknown"
    return os.environ.get("XDG_SESSION_ID", "")


def _file_stem():
    session = _session_id()
    return f"instance-{session}" if session else "instance"


def _read_name(path):
    try:
        name = path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return name if _NAME_PATTERN.fullmatch(name) else None


def _publish_name(path, name):
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        temporary.write_text(name, encoding="ascii")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass
        return False
    return True


def allow_foreground(pid):
    """Let the primary bring its window forward; Windows blocks that otherwise."""
    if sys.platform == "win32" and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(pid)


class InstanceServer(QObject):
    """Accept forwarded launches on the primary instance and batch them."""

    requested = Signal(list)  # list of OpenRequest received close together

    def __init__(self, name, parent=None):
        super().__init__(parent)
        self.name = name
        self.accepting = True
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self._server.newConnection.connect(self._accept)
        self._clients = {}
        self._pending = []
        self._batch_timer = QTimer(self)
        self._batch_timer.setSingleShot(True)
        self._batch_timer.setInterval(BATCH_DELAY_MS)
        self._batch_timer.timeout.connect(self.flush)

    def listen(self):
        QLocalServer.removeServer(self.name)
        return self._server.listen(self.name)

    def close(self):
        """Stop taking requests; launchers then elect a new primary."""
        self.accepting = False
        self._server.close()

    def has_pending(self):
        return bool(self._pending)

    def flush(self):
        """Emit committed requests now instead of waiting for the batch delay."""
        self._batch_timer.stop()
        batch, self._pending = self._pending, []
        if batch:
            self.requested.emit(batch)

    def _accept(self):
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            self._clients[socket] = [MessageBuffer(), None, False]  # buffer, request, finished
            idle = QTimer(socket)
            idle.setSingleShot(True)
            idle.timeout.connect(socket.abort)
            idle.start(SERVER_IDLE_TIMEOUT_MS)
            socket.readyRead.connect(lambda socket=socket: self._read(socket))
            socket.disconnected.connect(lambda socket=socket: self._drop(socket))
            if socket.bytesAvailable():
                self._read(socket)

    def _drop(self, socket):
        if self._clients.pop(socket, None) is not None:
            socket.deleteLater()

    def _finish(self, socket, reply):
        # Deleting the socket here could discard the reply before it is
        # written; it is released from ``disconnected`` once the data is out.
        client = self._clients.get(socket)
        if client is None or client[2]:
            return
        client[2] = True
        socket.write(encode(reply))
        socket.flush()
        socket.disconnectFromServer()

    def _read(self, socket):
        client = self._clients.get(socket)
        if client is None or client[2]:
            return
        try:
            messages = client[0].feed(bytes(socket.readAll()))
        except ValueError:
            self._finish(socket, {"status": "error"})
            return
        for message in messages:
            if not self.accepting:
                self._finish(socket, {"status": "busy"})
                return
            if client[1] is None:
                try:
                    client[1] = OpenRequest.from_message(message)
                except ValueError:
                    self._finish(socket, {"status": "error"})
                    return
                socket.write(encode({"status": "ready", "pid": os.getpid()}))
                socket.flush()
            elif isinstance(message, dict) and message.get("cmd") == "commit":
                self._pending.append(client[1])
                self._batch_timer.start()
                self._finish(socket, {"status": "done"})
                return
            else:
                self._finish(socket, {"status": "error"})
                return


class PrimaryInstance:
    """The lock and server held by the primary process until it closes."""

    def __init__(self, lock, server, name_file):
        self._lock = lock
        self.server = server
        self._name_file = name_file
        self._closed = False

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.server.close()
        if _read_name(self._name_file) == self.server.name:
            try:
                self._name_file.unlink()
            except OSError:
                pass
        self._lock.unlock()


@dataclass(frozen=True)
class Election:
    """``primary`` when this process won, ``forwarded`` when another one took the launch."""

    primary: PrimaryInstance | None = None
    forwarded: bool = False


def _write(socket, data, timeout_ms):
    socket.write(data)
    while socket.bytesToWrite() > 0:
        if not socket.waitForBytesWritten(timeout_ms):
            return False
    return True


def _read_reply(socket, buffer, timeout_ms):
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        try:
            messages = buffer.feed(bytes(socket.readAll()))
        except ValueError:
            return None
        if messages:
            return messages[0] if isinstance(messages[0], dict) else None
        remaining = int((deadline - time.monotonic()) * 1000)
        if remaining <= 0 or socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
            return None
        socket.waitForReadyRead(remaining)


def forward(name, request, *, connect_timeout_ms=CONNECT_TIMEOUT_MS, ready_timeout_ms=READY_TIMEOUT_MS,
            done_timeout_ms=DONE_TIMEOUT_MS):
    """Send request to the primary.

    Returns ``done`` (accepted), ``queued`` (committed without a confirmation;
    the primary may still act, so do not open locally), ``busy`` (the primary
    is shutting down and did not take it), ``unavailable`` (could not connect)
    or ``failed`` (no usable answer before commit; safe to open locally).
    After a commit only an explicit ``busy`` means the request was not taken:
    a lost confirmation must not lead to opening the same files twice.
    """
    socket = QLocalSocket()
    socket.connectToServer(name)
    try:
        if not socket.waitForConnected(connect_timeout_ms):
            return "unavailable"
        buffer = MessageBuffer()
        if not _write(socket, encode(request.to_message()), connect_timeout_ms):
            return "failed"
        reply = _read_reply(socket, buffer, ready_timeout_ms)
        status = reply.get("status") if reply else None
        if status == "busy":
            return "busy"
        if status != "ready":
            return "failed"
        allow_foreground(reply.get("pid"))
        if not _write(socket, encode({"v": PROTOCOL_VERSION, "cmd": "commit"}), done_timeout_ms):
            return "failed"
        reply = _read_reply(socket, buffer, done_timeout_ms)
        status = reply.get("status") if reply else None
        if status == "busy":
            return "busy"
        return "done" if status == "done" else "queued"
    finally:
        socket.abort()


def claim_or_forward(directory, request, *, timeout_s=ELECTION_TIMEOUT_S, **forward_options):
    """Become the primary instance or hand request to the existing one.

    Returns an Election. When neither happens before the timeout, or the
    runtime directory is unusable, both fields are empty and the caller runs
    on its own without sharing windows.
    """
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return Election()
    stem = _file_stem()
    name_file = directory / f"{stem}.name"
    lock = QLockFile(str(directory / f"{stem}.lock"))
    # A live primary may hold the lock for days; only a dead holder makes it stale.
    lock.setStaleLockTime(0)
    deadline = time.monotonic() + timeout_s
    while True:
        if lock.tryLock(0):
            server = InstanceServer(f"gaviEditor-{secrets.token_hex(16)}")
            if server.listen() and _publish_name(name_file, server.name):
                return Election(primary=PrimaryInstance(lock, server, name_file))
            server.close()
            lock.unlock()
            return Election()
        name = _read_name(name_file)
        if name is not None:
            outcome = forward(name, request, **forward_options)
            if outcome in ("done", "queued"):
                return Election(forwarded=True)
            if outcome == "failed":
                # The primary answered too late or wrongly; it will drop the
                # uncommitted request, so opening here cannot duplicate it.
                return Election()
        if time.monotonic() >= deadline:
            return Election()
        time.sleep(RETRY_DELAY_S)
