"""``<tenant_home>/office/{documents,slides,sheets,files}``. Older installs kept documents and slides directly in
the tenant home; those are moved here the first time they are looked for."""
from __future__ import annotations

import logging
import shutil
import threading
from pathlib import Path

from core.paths.tenant import tenant_home

logger = logging.getLogger(__name__)
KINDS = ("documents", "slides", "sheets", "files", "mail")
_LEGACY = ("documents", "slides")
_lock = threading.Lock()


def office_root(tenant_id: str) -> Path:
    return tenant_home(tenant_id) / "office"


def store(tenant_id: str, kind: str) -> Path:
    if kind not in KINDS:
        raise ValueError(f"unknown store {kind}")
    target = office_root(tenant_id) / kind
    if kind in _LEGACY:
        legacy = tenant_home(tenant_id) / kind
        if legacy.is_dir():
            _migrate(legacy, target)
    return target


def _migrate(legacy: Path, target: Path) -> None:
    """Move each entry over; one that already exists on the other side stays where it is and is reported."""
    with _lock:
        if not legacy.is_dir():
            return
        target.mkdir(parents=True, exist_ok=True, mode=0o700)
        for entry in list(legacy.iterdir()):
            goal = target / entry.name
            if goal.exists():
                logger.warning("office migration: %s exists in both places, left in the old one", entry.name)
                continue
            try:
                shutil.move(entry, goal)  # also across file systems
            except OSError:
                logger.warning("office migration: could not move %s", entry.name, exc_info=True)
        try:
            legacy.rmdir()
        except OSError:
            pass  # something stayed behind; the next call tries again
