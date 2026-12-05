"""File store for the pipeline datasets (releases, post_cache, history).

The weekly pipeline uploads them here instead of committing them to the public repo, so paid data is not
world-readable. Writes are atomic; reads are cached by mtime.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

NAMES = ("releases", "post_cache", "history")
MAX_BYTES = 25 * 1024 * 1024


class DatasetStore:
    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, tuple] = {}
        self._lock = threading.Lock()

    def path(self, name: str) -> Path:
        if name not in NAMES:
            raise KeyError(name)
        return self.dir / f"{name}.json"

    def write(self, name: str, raw: bytes) -> None:
        if len(raw) > MAX_BYTES:
            raise ValueError("dataset too large")
        json.loads(raw.decode("utf-8"))  # must be valid JSON
        target = self.path(name)
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def read_bytes(self, name: str) -> Optional[bytes]:
        p = self.path(name)
        return p.read_bytes() if p.exists() else None

    def read_json(self, name: str) -> Optional[Any]:
        p = self.path(name)
        try:
            st = p.stat()
        except FileNotFoundError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._cache.get(name)
            if hit and hit[0] == key:
                return hit[1]
            data = json.loads(p.read_text("utf-8"))
            self._cache[name] = (key, data)
            return data
