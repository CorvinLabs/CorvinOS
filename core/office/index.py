"""Folders, stars and the trash of the storage (``office/index.json``). Files themselves stay where their app keeps them."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Iterator

from .paths import office_root

logger = logging.getLogger(__name__)
_lock = threading.RLock()


def _empty() -> dict:
    return {"folders": {}, "items": {}}


def _read(path: Path) -> dict | None:
    """None: the file is there but damaged. An unreadable file (no access, I/O error) raises."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _empty()
    except ValueError:
        return None
    good = isinstance(data, dict) and isinstance(data.get("folders"), dict) and isinstance(data.get("items"), dict)
    return data if good else None


def load(tenant_id: str) -> dict:
    return _read(office_root(tenant_id) / "index.json") or _empty()


def _lock_file(handle) -> None:
    if os.name == "nt":  # pragma: no cover - released when the handle closes
        import msvcrt

        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError:  # LK_LOCK gives up after ten seconds
                time.sleep(0.1)
    import fcntl

    fcntl.flock(handle, fcntl.LOCK_EX)


def _replace(tmp: str, target: Path) -> None:
    """``os.replace``; on Windows a reader can hold the target for a moment."""
    for attempt in range(20):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 19:
                raise
            time.sleep(0.05)


@contextlib.contextmanager
def changing(tenant_id: str) -> Iterator[dict]:
    """Read, change and write the index under one lock (threads and processes). A damaged index is kept beside the
    new one as ``index.damaged-<time>.json``, never thrown away."""
    root = office_root(tenant_id)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with _lock, open(root / ".index.lock", "a+") as handle:
        _lock_file(handle)
        path = root / "index.json"
        data = _read(path)
        if data is None:
            data = _empty()
            shutil.copyfile(path, root / f"index.damaged-{int(time.time())}.json")
            logger.error("office index was damaged; a copy is kept next to it")
        yield data
        fd, tmp = tempfile.mkstemp(dir=root, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(data, out, ensure_ascii=False, indent=1)
            _replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def trashed(tenant_id: str) -> set[str]:
    """Item ids in the trash: every app leaves them out of its lists."""
    return {key for key, value in load(tenant_id)["items"].items() if value.get("trashed_at")}
