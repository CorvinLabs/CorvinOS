"""Folders, stars and the trash of the storage (``office/index.json``). Files themselves stay where their app keeps them."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from typing import Iterator

from .paths import office_root

_lock = threading.RLock()


def _empty() -> dict:
    return {"folders": {}, "items": {}}


def load(tenant_id: str) -> dict:
    try:
        data = json.loads((office_root(tenant_id) / "index.json").read_text(encoding="utf-8"))
        if isinstance(data.get("folders"), dict) and isinstance(data.get("items"), dict):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return _empty()


@contextlib.contextmanager
def changing(tenant_id: str) -> Iterator[dict]:
    """Read, change and write the index under one lock (threads and, on POSIX, processes)."""
    root = office_root(tenant_id)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _lock, open(root / ".index.lock", "a+") as handle:
        if os.name != "nt":
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        data = load(tenant_id)
        yield data
        fd, tmp = tempfile.mkstemp(dir=root, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False, indent=1)
        os.replace(tmp, root / "index.json")


def trashed(tenant_id: str) -> set[str]:
    """Item ids in the trash: every app leaves them out of its lists."""
    return {key for key, value in load(tenant_id)["items"].items() if value.get("trashed_at")}
