"""A project that carries ``plugin/plugin.yaml`` is listed as the operator's plugin.

It is registered as a data-only record: installed, **disabled**, no ``class_path``, no code loaded
from the project folder, origin always ``community``. Each project is registered once, so an
uninstall by the operator stays in effect. The record goes when its project leaves the list or moves.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from core.projects import registry
from core.projects.fsutil import atomic_write, passes_link

log = logging.getLogger(__name__)

_MAX_MANIFEST_BYTES = 64 * 1024

# manifest path -> mtime of the version already reported as broken (the sidebar polls every few seconds)
_reported: dict[str, float] = {}


def _marker(tenant_id: str) -> Path:
    return registry.registry_path(tenant_id).with_name("plugins_registered.json")


def _read_marker(tenant_id: str) -> set[str]:
    """Raises on an unreadable marker: read as empty, it would bring back every plugin the operator uninstalled."""
    try:
        return set(json.loads(_marker(tenant_id).read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()


def _register(tenant_id: str, project_id: str, root: Path) -> bool:
    """Register one project's plugin. True when the registry now holds its id."""
    from .routes.plugins import _PLUGINS_AVAILABLE, _lifecycle

    if not _PLUGINS_AVAILABLE:
        return False
    from corvin_plugins.bootstrap import load_from_manifest_safe
    from corvin_plugins.manifest import BootLayer, Locality, NetworkEgress, PIIRisk, PluginOrigin, PluginRecord
    from corvin_plugins.state import PluginAlreadyInstalled

    path = root / "plugin" / "plugin.yaml"
    if passes_link(root, path) or path.stat().st_size > _MAX_MANIFEST_BYTES:
        return False
    data = load_from_manifest_safe(path)
    plugin_id = str(data["plugin_id"])
    props = {
        "project_folder": {"type": "string", "default": str(root)},
        "project_page": {"type": "string", "default": f"/app/projects/{project_id}"},
    }
    record = PluginRecord(
        plugin_id=plugin_id,
        version=str(data.get("version", "0.1.0")),
        display_name=str(data.get("display_name") or plugin_id),
        plugin_type=str(data.get("plugin_type") or ""),
        origin=PluginOrigin.COMMUNITY,
        boot_layer=BootLayer.INSTALLED,
        pii_risk=PIIRisk(str(data.get("pii_risk", "low"))),
        requires_consent=True,
        locality=Locality(str(data.get("locality", "unknown"))),
        network_egress=NetworkEgress(str(data.get("network_egress", "external"))),
        egress_hosts=list(data.get("egress_hosts") or []),
        settings_schema={"type": "object", "properties": props},
    )
    try:
        _lifecycle(tenant_id).install(record, installed_by="project")
    except PluginAlreadyInstalled:
        pass
    return True


def _forget(tenant_id: str, folder: str) -> None:
    """Drop the record listed for the project folder ``folder`` - only a data-only one, never an installed plugin."""
    from .routes.plugins import _PLUGINS_AVAILABLE, _lifecycle, _load

    if not _PLUGINS_AVAILABLE:
        return
    from corvin_plugins.state import is_project_placeholder

    for plugin_id, record in list(_load(tenant_id).records.items()):
        if is_project_placeholder(record) and record.settings.get("project_folder") == folder:
            lifecycle = _lifecycle(tenant_id)
            if record.enabled:
                lifecycle.disable(plugin_id)
            lifecycle.uninstall(plugin_id)


def sync_project_plugins(tenant_id: str, *, fresh: str | None = None) -> None:
    """Register every project plugin not registered before (``fresh``: a just-created project, registered again).

    Never raises: listing a plugin must not break project creation or the sidebar.
    """
    try:
        done = _read_marker(tenant_id)
        entries = registry.entries(tenant_id)          # raises when unreadable: nothing is removed then
        changed = False
        for key in done - {f"{e.get('id')}:{e.get('path')}" for e in entries}:
            _forget(tenant_id, key.split(":", 1)[1])
            done.discard(key)
            changed = True
        for entry in entries:
            project_id, location = str(entry.get("id")), str(entry.get("path"))
            key = f"{project_id}:{location}"
            if entry.get("pending") or (key in done and project_id != fresh):
                continue
            root = Path(location)
            manifest = root / "plugin" / "plugin.yaml"
            if not manifest.is_file():
                continue
            stamp = manifest.stat().st_mtime
            if _reported.get(str(manifest)) == stamp and project_id != fresh:
                continue
            try:
                if _register(tenant_id, project_id, root):
                    done.add(key)
                    changed = True
            except Exception as exc:  # noqa: BLE001 - one broken project must not hide the others
                _reported[str(manifest)] = stamp
                log.warning("project %s: plugin not registered (%s)", project_id, type(exc).__name__)
        if changed:
            atomic_write(_marker(tenant_id), json.dumps(sorted(done)).encode("utf-8"), mode=0o600)
    except Exception as exc:  # noqa: BLE001
        log.warning("project plugin sync failed (%s)", type(exc).__name__)
