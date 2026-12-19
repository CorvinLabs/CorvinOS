"""A plugin's own panel page reaches the console (generic mechanism, no per-plugin code).

A plugin that ships ``panel/surface.yaml`` (``entry:`` names one HTML file inside ``panel/``) gets that page published
into the console's generated-panel store under ``plugin-<slug>`` when it is installed or updated, and its
``console_panel`` is declared as an ``iframe`` pointing at it. The console already serves that store through
``GET /v1/console/panels/<id>/index.html`` with ``Content-Security-Policy: sandbox allow-scripts``, so the page runs
in an opaque origin without the operator's session. Uninstalling removes the page again.

The page is deliberately written WITHOUT a ``meta.json``: ``GET /panels`` (the list that feeds the chat-built
"Plugins" sidebar group) only lists directories that have one, so the plugin shows once, through its own
``console_panel`` entry, never twice. Nothing here writes the audit chain; install/uninstall are audited by their routes.
"""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any

import yaml

_log = logging.getLogger(__name__)

#: The size cap the plugin guide states for a panel page.
MAX_PAGE_BYTES = 256 * 1024
#: Must stay equal to the console's panel-id grammar (routes/panels.py ``_ID_RE``) and the SPA's safePanelSrc prefix.
_PANEL_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,48}")
PANEL_SRC_PREFIX = "/v1/console/panels/"


def panel_id_for(plugin_id: str) -> str | None:
    """``plugin-<slug>`` for a plugin id, or None when no valid panel id can be formed."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(plugin_id).lower()).strip("-")
    pid = f"plugin-{slug}"
    return pid if slug and _PANEL_ID_RE.fullmatch(pid) else None


def read_page(plugin_dir: Path) -> str | None:
    """The plugin's panel HTML, or None when it ships none or the declaration is unusable.

    Refuses (None, logged) an entry that is not a plain file name inside ``panel/``, a symlink, a non-file, a page over
    the size cap and a page that is not UTF-8 - a bad declaration costs the plugin its panel, never the install."""
    panel_dir = Path(plugin_dir) / "panel"
    surface = panel_dir / "surface.yaml"
    if not surface.is_file():
        return None
    try:
        data: Any = yaml.safe_load(surface.read_text(encoding="utf-8"))
        entry = data.get("entry") if isinstance(data, dict) else None
        if not isinstance(entry, str) or not entry or "/" in entry or "\\" in entry or entry.startswith("."):
            raise ValueError("entry must be a file name inside panel/")
        page = panel_dir / entry
        if page.is_symlink() or not page.is_file() or page.resolve().parent != panel_dir.resolve():
            raise ValueError("entry is not a plain file inside panel/")
        if page.stat().st_size > MAX_PAGE_BYTES:
            raise ValueError("page exceeds the size cap")
        return page.read_text(encoding="utf-8")
    except (OSError, ValueError, UnicodeDecodeError, yaml.YAMLError) as exc:
        _log.warning("plugin panel at %s not published: %s", plugin_dir, exc)
        return None


def declare(console_panel: dict | None, plugin_id: str, plugin_dir: Path) -> dict | None:
    """``console_panel`` with ``element_kind: iframe`` + ``src`` when the plugin ships a usable page.

    A manifest that already names an ``element_kind`` keeps it (the author chose); no panel -> unchanged."""
    if not isinstance(console_panel, dict) or console_panel.get("element_kind"):
        return console_panel
    pid = panel_id_for(plugin_id)
    if pid is None or read_page(plugin_dir) is None:
        return console_panel
    return {**console_panel, "element_kind": "iframe", "src": f"{PANEL_SRC_PREFIX}{pid}/index.html"}


def _store_dir(tenant_id: str, panel_id: str) -> Path | None:
    from .routes import panels as _panels

    base = _panels._panels_dir(tenant_id)
    return (base / panel_id) if base is not None else None


def publish(tenant_id: str, plugin_id: str, plugin_dir: Path) -> bool:
    """Write the page into the tenant's panel store; True when it is there afterwards. Never raises."""
    try:
        pid = panel_id_for(plugin_id)
        html = read_page(plugin_dir)
        target = _store_dir(tenant_id, pid) if pid else None
        if pid is None or html is None or target is None:
            return False
        target.mkdir(parents=True, exist_ok=True)
        (target / "index.html").write_text(html, encoding="utf-8")
        return True
    except Exception as exc:  # noqa: BLE001 - a panel failure must not undo the plugin transition
        _log.error("publishing the panel of %r failed (%s)", plugin_id, type(exc).__name__)
        return False


def retract(tenant_id: str, plugin_id: str) -> None:
    """Remove the published page. Never raises."""
    try:
        pid = panel_id_for(plugin_id)
        target = _store_dir(tenant_id, pid) if pid else None
        if target is not None and target.is_dir():
            shutil.rmtree(target, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001
        _log.error("retracting the panel of %r failed (%s)", plugin_id, type(exc).__name__)
