"""Bounded read-only fallback when the native extension is unavailable."""

import os
import threading


class FileReader:
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.file = open(self.path, "rb")  # noqa: SIM115 - reader owns the file beyond this call
        self.lock = threading.Lock()
        stat = os.fstat(self.file.fileno())
        self.size = stat.st_size
        self.fingerprint = (stat.st_size, stat.st_mtime_ns)

    def check_unchanged(self):
        try:
            stat = os.stat(self.path)
            opened = os.fstat(self.file.fileno())
        except FileNotFoundError:
            return False
        return (stat.st_size, stat.st_mtime_ns) == self.fingerprint == (
            opened.st_size, opened.st_mtime_ns
        )

    def read(self, offset, length):
        if offset < 0 or not 0 <= length <= 1024 * 1024:
            raise ValueError("invalid offset or read length")
        with self.lock:
            self.file.seek(offset)
            return self.file.read(length)
