"""Standard plugins: the list of plugins a fresh CorvinOS installation gets.

The list is ``default_plugins.yaml`` next to this module. :func:`provision` installs each
entry through the SAME gates as ``POST /api/v1/marketplace/plugins/{id}/install``
(``routes/marketplace_install._run_install``): marketplace index allowlist, local source
resolved under a trusted root, ADR-0247 manifest gate, location-derived origin, the
``PluginLifecycle`` registry write. Nothing is bypassed; the only difference is that the
caller is the host at boot rather than a browser session.

Rules that make this safe to run on every boot:

* **Once per tenant per entry.** ``<tenant>/plugins/default_plugins.json`` records every
  entry that was offered. A plugin the operator uninstalled is not re-installed, and a
  second boot is a no-op.
* **Never implies consent.** ``enable: true`` only enables a plugin whose record needs no
  consent (``PluginRecord.consent_required()``); otherwise it stays installed, disabled.
  A first-party plugin that must work on day one (the Knowledge Graph) therefore ships in the
  marketplace's ``buildin`` tier (origin ``vetted``, ``requires_consent: false``) — the rule is
  not narrowed, the plugin is of a class that does not need the prompt (ADR-2265).
* **A reclassified plugin follows its record.** An entry may name the index id it ``replaces``.
  An existing community-origin record of the same plugin is upgraded to the vetted listing
  (``PluginLifecycle.upgrade`` with the first-party listing's escalations approved) and then
  enabled; a predecessor the operator uninstalled stays uninstalled. The "already installed"
  case is recognised by the installer's typed ``PluginAlreadyInstalled`` error, never by
  matching its message text.
* **Never blocks boot.** :func:`start` runs in a daemon thread (the source may have to be
  downloaded from GitHub); every failure is logged and recorded as a per-entry outcome.
* **Retried until it sticks.** A failed entry (e.g. offline first boot) is NOT written to
  the ledger; the running host tries it again (60 s, doubling to 10 min) and so does the next boot.
* **No restart for a new entry.** The running host watches the list file and installs what
  was added within seconds (the marketplace index is re-read then). A plugin that needs new
  CorvinOS code (routes, a page) still needs the restart that loads that code.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("corvin.default_plugins")

LIST_PATH = Path(__file__).with_name("default_plugins.yaml")
_INDEX_ID_RE = re.compile(r"^plugin:[a-z]+-[A-Za-z0-9_-]+-[A-Za-z0-9_-]+$")
_SID = "boot:default_plugins"
_started: set[str] = set()
_lock = threading.Lock()


class DefaultPluginsError(Exception):
    """The list file is malformed."""


def _vtuple(v: str) -> tuple:
    return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.\-+]", str(v))[:4])


def load_list(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Parse and validate the list. Raises :class:`DefaultPluginsError` on any defect —
    a malformed bundle list must fail loudly, not silently install a subset."""
    import yaml

    p = path or LIST_PATH
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise DefaultPluginsError(f"cannot read {p}: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("schema") != 1 or not isinstance(doc.get("plugins"), list):
        raise DefaultPluginsError(f"{p}: expected `schema: 1` and a `plugins:` list")
    seen: set[str] = set()
    out: List[Dict[str, Any]] = []
    for i, e in enumerate(doc["plugins"]):
        if not isinstance(e, dict):
            raise DefaultPluginsError(f"plugins[{i}] is not a mapping")
        iid = str(e.get("index_id") or "")
        if not _INDEX_ID_RE.match(iid):
            raise DefaultPluginsError(f"plugins[{i}].index_id {iid!r} is not a marketplace index id")
        if iid in seen:
            raise DefaultPluginsError(f"duplicate entry {iid}")
        seen.add(iid)
        replaces = str(e.get("replaces") or "")
        if replaces and (not _INDEX_ID_RE.match(replaces) or replaces == iid):
            raise DefaultPluginsError(f"plugins[{i}].replaces {replaces!r} is not another marketplace index id")
        out.append({
            "replaces": replaces,
            "index_id": iid,
            "registry_id": str(e.get("registry_id") or ""),
            "name": str(e.get("name") or iid),
            "min_version": str(e.get("min_version") or "0.0.0"),
            "enable": bool(e.get("enable", False)),
            "reason": " ".join(str(e.get("reason") or "").split()),
        })
    return out


def _ledger_path(tenant_id: str) -> Path:
    from corvin_plugins.state import registry_path  # type: ignore[import-not-found]

    return registry_path(tenant_id=tenant_id).parent / "default_plugins.json"


def _read_ledger(tenant_id: str) -> Dict[str, Any]:
    try:
        d = json.loads(_ledger_path(tenant_id).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and isinstance(d.get("offered"), dict) else {"offered": {}}
    except (OSError, ValueError):
        return {"offered": {}}


def _write_ledger(tenant_id: str, ledger: Dict[str, Any]) -> None:
    path = _ledger_path(tenant_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".default_plugins.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ledger, fh, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _audit(tenant_id: str, action: str, plugin_id: str) -> None:
    try:
        from . import audit as console_audit

        console_audit.action_performed(
            tenant_id=tenant_id, sid_fingerprint=_SID, action=action,
            target_kind="marketplace_plugin", target_id=plugin_id,
        )
    except Exception:  # noqa: BLE001 — the lifecycle already wrote its own chain record
        log.warning("default plugin audit failed for %s", plugin_id, exc_info=True)


_REQUIREMENTS_TIMEOUT_S = 600.0


def _ensure_plugin_requirements(iid: str, plugin_dir: Path) -> None:
    """Best-effort ``pip install -r requirements.txt`` for a default (builtin/vetted) plugin's own
    declared dependencies, the moment it is provisioned - not only when they happen to already be
    present in this process's interpreter.

    Why this exists (reported from a real Windows run, 2026-12-18): CorvinTV ships ``playwright``
    in its own ``requirements.txt``, and CorvinOS's packaged install (``uv tool install --editable
    ".[browser]"``, install.sh/install.ps1) happens to carry the same package via its own
    ``[browser]`` extra - but a developer checkout's plain ``uv sync`` venv (documented as a normal,
    supported way to run CorvinOS) does not pull optional extras, so a FIRST install from such a
    checkout enabled CorvinTV with no working Chromium renderer and no install step ever named
    the gap. Plugins "live fully in the marketplace" (this repo's own rule) - CorvinOS must not
    assume a plugin's dependency happens to be satisfied by its OWN pyproject.toml extras; the
    plugin's own requirements.txt is the single source of truth for what it needs, so install
    exactly that, generically, for any default plugin.

    Scoped to DEFAULT plugins only (the maintainer-curated list this module provisions), never to
    an arbitrary community/marketplace plugin a user installs later - that remains the operator's
    own choice, not something CorvinOS silently pip-installs on their behalf.

    Runtime behaviour (environment.py's own job-time repair, e.g. for CorvinTV's browser binary)
    is untouched: this only ever runs once, at first provisioning, and never inside a running job.
    Never raises and never blocks provisioning - a failure here (offline, broken pip, etc.) leaves
    the plugin's own later checks to name the gap, exactly as before this existed."""
    req = plugin_dir / "requirements.txt"
    if not req.is_file():
        return
    import subprocess
    import sys

    try:
        cmd = [sys.executable, "-m", "pip", "install", "-r", str(req)]
        # The installed tool environment (`uv tool install`) has no pip: uv installs into it instead.
        uv = shutil.which("uv") or shutil.which("uv", path=str(Path.home() / ".local" / "bin"))
        if importlib.util.find_spec("pip") is None and uv:
            cmd = [uv, "pip", "install", "--python", sys.executable, "-r", str(req)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_REQUIREMENTS_TIMEOUT_S, check=False)
        if proc.returncode != 0:
            log.warning("default plugin %s: pip install -r requirements.txt exited %s: %s", iid,
                        proc.returncode, (proc.stderr or proc.stdout or "").strip()[-500:])
    except Exception:  # noqa: BLE001 — never blocks provisioning; the plugin's own checks name the gap
        log.warning("default plugin %s: could not install %s", iid, req, exc_info=True)


def _refresh_outdated_source(pending: List[Dict[str, Any]]) -> None:
    """Load the plugin source again when the downloaded copy cannot serve a standard plugin.

    An installation over an earlier one keeps that one's copy, which counts as current for six hours:
    a plugin added to the list since (Paint) was then missing from the sidebar. Only the copy this
    process downloaded itself is replaced, never an operator's checkout."""
    from .routes import marketplace_resolve as _resolve

    boot = _resolve._bootstrap
    if not boot.marketplace_source_is_managed():
        return
    for e in pending:
        try:
            _, manifest = _resolve.load_manifest(e["index_id"])
            if _vtuple(str(manifest.get("version", "0.0.0"))) >= _vtuple(e["min_version"]):
                continue
        except Exception:  # noqa: BLE001 — missing or unreadable: a newer copy may have it
            pass
        boot.ensure_marketplace_source(force=True)
        return


def provision(tenant_id: str, *, entries: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Install every not-yet-offered entry for *tenant_id*. Returns one outcome dict per entry:
    ``status`` is ``installed`` | ``already_offered`` | ``failed`` | ``skipped``."""
    from .routes import marketplace_install as _mi
    from .routes import marketplace_resolve as _resolve

    entries = load_list() if entries is None else entries
    results: List[Dict[str, Any]] = []
    if not entries:
        return results
    if not _mi._LIFECYCLE_AVAILABLE or not _resolve.available():
        return [{"index_id": e["index_id"], "status": "failed",
                 "error": "plugin subsystem unavailable in this installation"} for e in entries]
    from corvin_plugins.manifest import PluginAlreadyInstalled, PluginOrigin  # type: ignore[import-not-found]
    from corvin_plugins.state import TenantRegistry  # type: ignore[import-not-found]

    with _lock:
        ledger = _read_ledger(tenant_id)
        # Installed ones too: a raised min_version is how an update (a fix) reaches the downloaded copy.
        wanted = [e for e in entries if not ledger["offered"].get(e["index_id"], {}).get("skipped")]
        if wanted:
            try:
                if any(e["index_id"] not in ledger["offered"] for e in wanted):
                    _resolve._bootstrap.ensure_marketplace_source()
                _refresh_outdated_source(wanted)
            except Exception:  # noqa: BLE001 — best-effort; resolve reports the real reason
                log.warning("marketplace source sync failed", exc_info=True)
        for e in entries:
            iid = e["index_id"]
            res: Dict[str, Any] = {"index_id": iid, "name": e["name"]}
            results.append(res)
            if iid in ledger["offered"]:
                res["status"] = "already_offered"
                continue
            try:
                if e["replaces"] and e["replaces"] in ledger["offered"] and \
                        TenantRegistry.load(tenant_id=tenant_id).records.get(e["registry_id"]) is None:
                    # the operator installed the predecessor and later uninstalled it: that stays
                    res.update(status="skipped", error="the operator uninstalled the predecessor listing")
                    ledger["offered"][iid] = {"registry_id": e["registry_id"], "version": "", "skipped": True}
                    _write_ledger(tenant_id, ledger)
                    continue
                if not _mi._index_has(iid):
                    raise DefaultPluginsError(f"{iid} is not in the marketplace index")
                plugin_dir, manifest = _resolve.load_manifest(iid)
                if _vtuple(str(manifest.get("version", "0.0.0"))) < _vtuple(e["min_version"]):
                    res.update(status="skipped", error=(
                        f"marketplace lists {manifest.get('version')}, below min_version {e['min_version']}"))
                    continue
                report = _resolve.validate_builtin_manifest(plugin_dir)
                if not report.ok:
                    raise DefaultPluginsError("manifest gate: " + "; ".join(f.message for f in report.errors[:3]))
                record = _resolve.record_from_manifest(manifest, plugin_dir=plugin_dir)
                _ensure_plugin_requirements(iid, plugin_dir)
                life = _mi._lifecycle(tenant_id)
                try:
                    life.install(record, installed_by="default_plugins")
                    _audit(tenant_id, "marketplace.install", iid)
                except PluginAlreadyInstalled:
                    # Chosen by TYPE (``code == "already_installed"``), never by the words of the
                    # message (review PLG-13): a rewording must not turn the upgrade into a failure.
                    stored = TenantRegistry.load(tenant_id=tenant_id).records.get(record.plugin_id)
                    if stored is not None and stored.origin is PluginOrigin.COMMUNITY \
                            and record.origin is not PluginOrigin.COMMUNITY \
                            and _vtuple(str(record.version)) > _vtuple(str(stored.version)):
                        # Reclassified listing (community -> first-party). The first-party listing
                        # may declare MORE than the community one did (CorvinTV 1.7.0 widened
                        # pii_risk and egress over Video Producer 1.6.0): a standard plugin's
                        # declarations are the maintainer's grant, so the escalation is approved
                        # here and named in the result and the log. Without approval the upgrade
                        # was refused on every boot and the plugin stayed community/disabled
                        # (review 2026-10-21).
                        _rec, _report = life.upgrade(record.plugin_id, record, updated_by="default_plugins",
                                                     approve_escalations=True)
                        res["upgraded_from"] = str(stored.version)
                        _esc = list((_report or {}).get("escalations") or [])
                        if _esc:
                            res["approved_escalations"] = _esc
                            log.info("default plugins: %s %s -> %s approved escalations: %s", iid,
                                     stored.version, record.version, "; ".join(map(str, _esc)))
                        _audit(tenant_id, "marketplace.upgrade", iid)
                now = TenantRegistry.load(tenant_id=tenant_id).records.get(record.plugin_id) or record
                res.update(status="installed", registry_id=record.plugin_id, version=str(now.version),
                           requires_consent=bool(now.consent_required()), enabled=bool(now.enabled))
                if e["enable"] and not now.consent_required():
                    if not now.enabled:
                        try:
                            res["enabled"] = bool(life.enable(record.plugin_id).enabled)
                            _audit(tenant_id, "marketplace.enable", iid)
                        except Exception as exc:  # noqa: BLE001 — installed stays; operator can enable
                            res["enable_error"] = f"{type(exc).__name__}: {exc}"[:300]
                elif e["enable"]:
                    res["enable_error"] = "needs the operator's consent — left disabled"
                ledger["offered"][iid] = {"registry_id": record.plugin_id, "version": str(record.version)}
                _write_ledger(tenant_id, ledger)
            except Exception as exc:  # noqa: BLE001 — one bad entry must not stop the rest
                res.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:300])
                log.warning("default plugin %s not provisioned: %s", iid, res["error"])
                _audit(tenant_id, "marketplace.install_failed", iid)
    return results


#: How often a running host looks for a changed list, and the retry wait for entries that did not install.
WATCH_S = 5.0
RETRY_FIRST_S, RETRY_CAP_S = 60.0, 600.0
_stop = threading.Event()


def _list_stamp() -> tuple:
    try:
        st = LIST_PATH.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return ()


def _provision_and_log(tenant_id: str) -> bool:
    """One pass. True when an entry is still outstanding (failed, or the published listing is too old)."""
    try:
        results = provision(tenant_id)
    except Exception:  # noqa: BLE001 — never blocks or kills the host
        log.warning("default plugin provisioning crashed", exc_info=True)
        return True
    for r in results:
        if r["status"] != "already_offered":
            log.info("default plugin %s: %s %s", r["index_id"], r["status"], r.get("error", ""))
    ledger = _read_ledger(tenant_id)["offered"]
    return any(r["index_id"] not in ledger for r in results)


def _watch(tenant_id: str) -> None:
    """Install at boot, then keep the running host in step with the list: a plugin added to it (an update of
    this installation) is installed and in the sidebar without a restart. Each entry is still offered once, so
    an uninstalled plugin stays uninstalled."""
    from .routes import marketplace as _marketplace

    stamp = _list_stamp()
    outstanding = _provision_and_log(tenant_id)
    wait = RETRY_FIRST_S
    due = time.monotonic() + wait
    while not _stop.wait(WATCH_S):
        changed = _list_stamp() != stamp
        if not changed and not (outstanding and time.monotonic() >= due):
            continue
        stamp = _list_stamp()
        _marketplace.refresh_index()  # the index read at boot does not know a plugin published since
        outstanding = _provision_and_log(tenant_id)
        wait = RETRY_FIRST_S if changed else min(wait * 2, RETRY_CAP_S)
        due = time.monotonic() + wait


def start(tenant_id: Optional[str] = None) -> bool:
    """Provision the standard plugins in a daemon thread, once per process and tenant, and keep watching."""
    if os.environ.get("PYTEST_CURRENT_TEST") and not os.environ.get("CORVIN_DEFAULT_PLUGINS_IN_TESTS"):
        return False
    if tenant_id is None:
        from forge.tenants import current_tenant  # type: ignore[import-not-found]

        tenant_id = current_tenant()
    if tenant_id in _started:
        return False
    _started.add(tenant_id)

    threading.Thread(target=_watch, args=(tenant_id,), name="default-plugins", daemon=True).start()
    return True
