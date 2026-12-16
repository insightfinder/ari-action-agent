"""A small file the API re-reads while it runs (the mounted API-key Secret), and the error a setting that
cannot be used stops the process with."""

import os
import threading


class KeyConfigError(Exception):
    """A configured credential that cannot be used. The message never includes the credential."""


class WatchedFile:
    """A small file that may be replaced while the process runs (a mounted Secret or ConfigMap
    key, which the kubelet swaps by symlink). `read()` returns its text, re-reading only when the
    file's identity changes, and `None` when it cannot be read."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._signature: tuple | None = None
        self._text: str | None = None

    def read(self) -> str | None:
        try:
            stat = os.stat(self.path)
            signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except OSError:
            signature = None
        with self._lock:
            if signature is None:
                self._signature, self._text = None, None
            elif signature != self._signature:
                try:
                    with open(self.path, encoding="utf-8") as handle:
                        self._text = handle.read()
                    self._signature = signature
                except (OSError, UnicodeDecodeError):
                    self._signature, self._text = None, None
            return self._text
