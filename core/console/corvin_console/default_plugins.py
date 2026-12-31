"""Standard plugins: the list of plugins a fresh CorvinOS installation gets.

The list is ``default_plugins.yaml`` next to this module. :func:`provision` installs each
entry through the SAME gates as ``POST /api/v1/marketplace/plugins/{id}/install``
(``routes/marketplace_install._run_install``): marketplace index allowlist, local source
resolved under a trusted root, ADR-0247 manifest gate, location-derived origin, the
``PluginLifecycle`` registry write. Nothing is bypassed; the only difference is that the
caller is the host at boot rather than a browser session.

Rules that make this safe to run on every boot:

* **Once per tenant per entry.** ``<tenant>/plugins/default_plugins.json`` records every
  entry that was offered. A plugin the operator uninstalled is not re-installed, one the
  operator disabled is not enabled again, and a second boot is a no-op. An entry counts as
  offered only when it reached its intended state: an enable that failed stays ``pending`` and
  is tried again. A damaged ledger is copied aside and rebuilt from the registry; nothing is
  enabled or brought back on its account.
* **Required entries are always there.** ``required: true`` marks a part of CorvinOS itself (the office suite, Child
  Safety): it is installed again whenever it has no registry record, whatever the ledger says. A plugin in
  ``state.MANDATORY_PLUGINS`` is also enabled again, and cannot be disabled or uninstalled. Consent is still never
  implied: a required plugin that needs it (Mail) is installed and waits for the operator.
* **Installed ones are kept working.** Every boot checks the ``requirements.txt`` of each enabled
  entry against this interpreter (a CorvinOS update replaces the environment and drops them) and
  installs what is missing or too old; nothing missing means no subprocess and no network. A
  record older than the entry's ``min_version`` is updated through ``PluginLifecycle.upgrade``,
  which keeps settings and the enabled state. A version that widens what the plugin may do is NOT
  approved here: it stays for the operator in the marketplace panel.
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

import importlib.metadata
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

from . import plugin_compat as _compat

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
            "required": bool(e.get("required", False)),
            "reason": " ".join(str(e.get("reason") or "").split()),
        })
    return out


def _ledger_path(tenant_id: str) -> Path:
    from corvin_plugins.state import registry_path  # type: ignore[import-not-found]

    return registry_path(tenant_id=tenant_id).parent / "default_plugins.json"


def _load_ledger(tenant_id: str) -> "tuple[Dict[str, Any], str]":
    """``(ledger, state)``; state is ``ok`` | ``missing`` | ``corrupt`` | ``unreadable`` (the file is there, but
    could not be read just now)."""
    empty: Dict[str, Any] = {"offered": {}}
    try:
        raw = _ledger_path(tenant_id).read_bytes()
    except FileNotFoundError:
        return empty, "missing"
    except OSError:
        return empty, "unreadable"
    try:
        d = json.loads(raw.decode("utf-8"))
    except ValueError:
        return empty, "corrupt"
    if not isinstance(d, dict) or not all(
            isinstance(d.get(k, {}), dict) and all(isinstance(v, dict) for v in d.get(k, {}).values())
            for k in ("offered", "pending")) or "offered" not in d:
        return empty, "corrupt"
    return d, "ok"


def _read_ledger(tenant_id: str) -> Dict[str, Any]:
    return _load_ledger(tenant_id)[0]


def _recover_ledger(tenant_id: str, entries: List[Dict[str, Any]], records: Dict[str, Any]) -> Dict[str, Any]:
    """Rebuild a damaged ledger without overriding the operator. The damaged file is kept beside it.

    A plugin with a registry record is offered, in the state the record shows. One without a record is taken for
    uninstalled when the damaged text still names it, or when the registry holds other plugins (this is no fresh
    installation, and an uninstall cannot be told from a plugin that is new to the list): installing it is then one
    click in the marketplace, bringing back what the operator removed would not be undone by anything."""
    path = _ledger_path(tenant_id)
    keep = path.with_name(f"{path.name}.corrupt-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}")
    shutil.copy2(path, keep)
    text = path.read_bytes().decode("utf-8", errors="replace")
    named = set(re.findall(r"plugin:[a-z]+-[A-Za-z0-9_-]+-[A-Za-z0-9_-]+", text))
    ledger: Dict[str, Any] = {"offered": {}}
    for e in entries:
        rec = records.get(e["registry_id"])
        if rec is not None:
            ledger["offered"][e["index_id"]] = {"registry_id": e["registry_id"], "version": str(rec.version),
                                                "recovered": True}
        elif records or e["index_id"] in named:
            ledger["offered"][e["index_id"]] = {"registry_id": e["registry_id"], "version": "", "skipped": True,
                                                "recovered": True}
    for iid in named - set(ledger["offered"]):        # e.g. a predecessor listing the operator uninstalled
        ledger["offered"][iid] = {"registry_id": "", "version": "", "recovered": True}
    _write_ledger(tenant_id, ledger)
    log.warning("default plugins: the ledger was damaged; it was rebuilt from the plugin registry, copy kept at %s", keep)
    _audit(tenant_id, "marketplace.default_plugins_ledger_recovered", keep.name)
    return ledger


def _write_ledger(tenant_id: str, ledger: Dict[str, Any]) -> None:
    path = _ledger_path(tenant_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".default_plugins.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ledger, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())         # a power cut must not leave an empty ledger behind the rename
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


def _missing_requirements(req: Path) -> List[str]:
    """The lines of a ``requirements.txt`` this interpreter does not satisfy (absent, or a version outside the
    specifier). Reads installed metadata only - no subprocess, no network. Option lines (``-r``, ``--hash``) are not
    requirements and are left to the installer; the extras of a requirement are not checked."""
    try:
        from packaging.requirements import InvalidRequirement, Requirement
    except ImportError:  # optional dependency: then only "is it there at all" can be answered
        Requirement = None  # type: ignore[assignment,misc]
    importlib.invalidate_caches()         # another process (pip, uv) may have installed something since
    missing: List[str] = []
    for raw in req.read_text(encoding="utf-8").splitlines():
        line = re.split(r"(?:^|\s)#", raw, maxsplit=1)[0].strip().rstrip("\\").strip()
        if not line or line.startswith("-"):
            continue
        spec = None
        if Requirement is not None:
            try:
                r = Requirement(line)
            except InvalidRequirement:
                log.debug("requirement %r in %s cannot be checked", line, req)
                continue
            if r.marker is not None and not r.marker.evaluate():
                continue
            name, spec = r.name, r.specifier
        else:
            m = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", line)
            if m is None:
                continue
            name = m.group(0)
        try:
            version = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            missing.append(line)
            continue
        if not version or (spec and not spec.contains(version, prereleases=True)):
            missing.append(line)
    return missing


def _ensure_plugin_requirements(iid: str, plugin_dir: Path) -> bool:
    """``pip install -r requirements.txt`` for a default (builtin/vetted) plugin's own declared
    dependencies when this process's interpreter does not satisfy them. True when they are satisfied
    or were installed, False when the installation failed (the caller keeps it outstanding).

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
    is untouched: this runs in the provisioning thread, at boot and on its retries, never inside a
    running job. Never raises and never blocks provisioning - after a failure (offline, broken pip,
    etc.) the plugin is still installed and its own later checks name the gap until a retry succeeds."""
    req = plugin_dir / "requirements.txt"
    if not req.is_file():
        return True
    import subprocess
    import sys

    try:
        missing = _missing_requirements(req)
        if not missing:
            return True
        log.info("default plugin %s: installing requirements: %s", iid, ", ".join(missing))
        cmd = [sys.executable, "-m", "pip", "install", "-r", str(req)]
        # The installed tool environment (`uv tool install`) has no pip: uv installs into it instead.
        uv = shutil.which("uv") or shutil.which("uv", path=str(Path.home() / ".local" / "bin"))
        if importlib.util.find_spec("pip") is None and uv:
            cmd = [uv, "pip", "install", "--python", sys.executable, "-r", str(req)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_REQUIREMENTS_TIMEOUT_S, check=False)
        if proc.returncode != 0:
            log.warning("default plugin %s: pip install -r requirements.txt exited %s: %s", iid,
                        proc.returncode, (proc.stderr or proc.stdout or "").strip()[-500:])
            return False
        return True
    except Exception:  # noqa: BLE001 — never blocks provisioning; the plugin's own checks name the gap
        log.warning("default plugin %s: could not install %s", iid, req, exc_info=True)
        return False


#: (tenant, index id) whose requirements could not be installed: one audit record per failure, not one per retry.
_req_failed: set[tuple] = set()


def _requirements_step(tenant_id: str, iid: str, plugin_dir: Path, res: Dict[str, Any]) -> None:
    """Bring the plugin's requirements in; a failure is named in *res* and keeps the entry outstanding."""
    from .routes import marketplace_resolve as _resolve

    if any(r in plugin_dir.parents for r in _resolve._private_roots()):
        return     # an operator's private source (ADR-2331) is nobody's vetted list: nothing is pip-installed for it
    key = (tenant_id, iid)
    req = plugin_dir / "requirements.txt"
    try:
        needed = req.is_file() and bool(_missing_requirements(req))
    except (OSError, ValueError):
        needed = True
    if _ensure_plugin_requirements(iid, plugin_dir):
        if needed:
            _audit(tenant_id, "marketplace.requirements_installed", iid)
        _req_failed.discard(key)
        return
    res["requirements"] = "failed"
    res["retry"] = True
    if key not in _req_failed:
        _req_failed.add(key)
        _audit(tenant_id, "marketplace.requirements_failed", iid)


#: After a complete download that still did not carry what the list asks for, do not download the whole
#: marketplace again for the same need this long (the retry loop runs every 1 to 10 minutes).
FORCED_SYNC_MIN_S = 3600.0
_unmet_after_sync: Dict[tuple, float] = {}


def _source_stamp() -> tuple:
    """Changes with every completed download of the managed marketplace copy (its ``.synced_at`` marker)."""
    from .routes import marketplace_resolve as _resolve

    try:
        st = (_resolve._bootstrap._marketplace_cache_dir().parent / ".synced_at").stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return ()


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
        need = (e["index_id"], e["min_version"], str(boot._marketplace_cache_dir()))
        if time.monotonic() - _unmet_after_sync.get(need, float("-inf")) < FORCED_SYNC_MIN_S:
            continue
        before = _source_stamp()
        boot.ensure_marketplace_source(force=True)
        if _source_stamp() != before:     # downloaded (a failed attempt may be repeated at the next retry)
            now = time.monotonic()
            _unmet_after_sync.update({(x["index_id"], x["min_version"], need[2]): now for x in pending})
        return


def _operator_disabled(tenant_id: str, plugin_id: str) -> bool:
    """Was this plugin enabled once and then switched off? The registry record does not say (a disable clears
    ``enabled_at``), the panel registry does: only a disable leaves the plugin's panel there and off."""
    try:
        from core.plugins.plugin_panel_registry import get_panel_registry

        panel = get_panel_registry(tenant_id).get_panel(f"plugin-{plugin_id}")
        return panel is not None and panel.get("enabled") is False
    except Exception:  # noqa: BLE001 — no panel registry: unknown, the ledger rules alone decide
        return False


#: (tenant, index id, version) whose update was refused or did not load: not tried again by this process. Each
#: attempt unloads and reloads the working plugin, and only the operator or a new version changes the answer.
_upgrade_refused: set[tuple] = set()


def _upgrade(tenant_id: str, e: Dict[str, Any], stored: Any, record: Any, res: Dict[str, Any]) -> bool:
    """Update an installed record that is older than the entry's ``min_version``; True when it was updated. Settings and
    the enabled state are kept by the lifecycle, which also restores the old version when the new one does not load."""
    from corvin_plugins.manifest import PluginError  # type: ignore[import-not-found]
    from corvin_plugins.state import version_is_newer  # type: ignore[import-not-found]

    from .routes import marketplace_install as _mi

    iid = e["index_id"]
    key = (tenant_id, iid, str(record.version))
    if _vtuple(str(stored.version)) >= _vtuple(e["min_version"]) or key in _upgrade_refused \
            or not version_is_newer(str(record.version), str(stored.version)):
        return False
    try:
        _mi._lifecycle(tenant_id).upgrade(record.plugin_id, record, updated_by="default_plugins")
    except PluginError as exc:
        _upgrade_refused.add(key)
        res["upgrade_error"] = f"{type(exc).__name__}: {exc}"[:300]
    except Exception as exc:  # noqa: BLE001 — a busy registry, a full disk: try again
        res["upgrade_error"] = f"{type(exc).__name__}: {exc}"[:300]
        res["retry"] = True
    else:
        res["upgraded_from"] = str(stored.version)
        _audit(tenant_id, "marketplace.upgrade", iid)
        return True
    log.warning("default plugin %s: update %s -> %s not done: %s", iid, stored.version, record.version,
                res["upgrade_error"])
    _audit(tenant_id, "marketplace.upgrade_failed", iid)
    return False


def _keep_up(tenant_id: str, e: Dict[str, Any], stored: Any, ledger: Dict[str, Any], res: Dict[str, Any]) -> None:
    """An entry that was offered before and is still installed: update it when it is older than the list asks for,
    and make sure the requirements of an enabled one are there. Never changes enabled or disabled."""
    from .routes import marketplace_resolve as _resolve

    iid = e["index_id"]
    res.update(registry_id=stored.plugin_id, version=str(stored.version), enabled=bool(stored.enabled))
    old = _vtuple(str(stored.version)) < _vtuple(e["min_version"])
    if not old and not stored.enabled:
        return
    plugin_dir, manifest = _resolve.load_manifest(iid)
    too_old = _compat.unmet(manifest)
    if too_old:                    # keep the copy that is installed; the newer one needs a newer CorvinOS
        res["error"] = too_old
        return
    report = _resolve.validate_builtin_manifest(plugin_dir)
    if not report.ok:
        raise DefaultPluginsError("manifest gate: " + "; ".join(f.message for f in report.errors[:3]))
    if stored.enabled:
        _requirements_step(tenant_id, iid, plugin_dir, res)
    if old and _vtuple(str(manifest.get("version", "0.0.0"))) >= _vtuple(e["min_version"]):
        record = _resolve.record_from_manifest(manifest, plugin_dir=plugin_dir)
        if _upgrade(tenant_id, e, stored, record, res):
            res.update(status="upgraded", version=str(record.version))
            ledger["offered"][iid]["version"] = str(record.version)
            _write_ledger(tenant_id, ledger)


def provision(tenant_id: str, *, entries: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Install every not-yet-offered entry for *tenant_id* and keep the offered ones working. Returns one
    outcome dict per entry: ``status`` is ``installed`` | ``already_offered`` | ``upgraded`` | ``failed`` |
    ``skipped``; ``retry: true`` names an offered entry something is still outstanding for."""
    from .routes import marketplace as _marketplace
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
    from corvin_plugins.state import MANDATORY_PLUGINS, TenantRegistry  # type: ignore[import-not-found]

    with _lock:
        ledger, ledger_state = _load_ledger(tenant_id)
        try:
            records: Optional[Dict[str, Any]] = TenantRegistry.load(tenant_id=tenant_id).records
        except Exception:  # noqa: BLE001 — a corrupt registry is reported per entry below; nothing is written over it
            records = None
            log.warning("default plugins: the plugin registry of %s is not readable", tenant_id, exc_info=True)
        if ledger_state == "unreadable" or (ledger_state == "corrupt" and records is None):
            # What was offered is not known: installing or enabling now could undo the operator's choice.
            return [{"index_id": e["index_id"], "name": e["name"], "status": "failed",
                     "error": "the record of offered plugins could not be read"} for e in entries]
        if ledger_state == "corrupt":
            ledger = _recover_ledger(tenant_id, entries, records or {})

        def stored_of(e: Dict[str, Any]) -> Any:
            reg_id = ledger["offered"].get(e["index_id"], {}).get("registry_id") or e["registry_id"]
            return (records or {}).get(reg_id)

        def due(e: Dict[str, Any]) -> bool:
            """A required entry that is missing, or a mandatory one that is off: install/enable it (again)."""
            if not e.get("required") or records is None:
                return False
            stored = stored_of(e)
            return stored is None or (e["registry_id"] in MANDATORY_PLUGINS and not stored.enabled)

        # Installed ones too: a raised min_version is how an update (a fix) reaches the downloaded copy.
        wanted = [e for e in entries
                  if e["index_id"] not in ledger["offered"] or stored_of(e) is not None or due(e)]
        if wanted:
            before = _source_stamp()
            try:
                if any(e["index_id"] not in ledger["offered"] or due(e) for e in wanted):
                    _resolve._bootstrap.ensure_marketplace_source()
                _refresh_outdated_source(wanted)
            except Exception:  # noqa: BLE001 — best-effort; resolve reports the real reason
                log.warning("marketplace source sync failed", exc_info=True)
            if _source_stamp() != before:
                _marketplace.refresh_index()     # what "had no local source" a moment ago may have one now
        for e in entries:
            iid = e["index_id"]
            res: Dict[str, Any] = {"index_id": iid, "name": e["name"]}
            results.append(res)
            again = due(e)
            if iid in ledger["offered"] and not again:
                res["status"] = "already_offered"
                stored = stored_of(e)
                if stored is not None:       # no record: the operator uninstalled it, and it stays that way
                    try:
                        _keep_up(tenant_id, e, stored, ledger, res)
                    except Exception as exc:  # noqa: BLE001 — one bad entry must not stop the rest
                        res.update(upkeep_error=f"{type(exc).__name__}: {exc}"[:300], retry=True)
                        log.warning("default plugin %s could not be checked: %s", iid, res["upkeep_error"])
                continue
            try:
                stored = (records or {}).get(e["registry_id"])
                pending = ledger.get("pending", {}).get(iid)
                if not e.get("required") and stored is None and records is not None and pending and pending.get("installed"):
                    # installed by an earlier pass, never enabled, and gone now: the operator uninstalled it
                    res.update(status="skipped", error="the operator uninstalled it")
                    ledger["offered"][iid] = {"registry_id": e["registry_id"], "version": "", "skipped": True}
                    ledger["pending"].pop(iid, None)
                    _write_ledger(tenant_id, ledger)
                    continue
                if not e.get("required") and e["replaces"] and e["replaces"] in ledger["offered"] and not pending and \
                        TenantRegistry.load(tenant_id=tenant_id).records.get(e["registry_id"]) is None:
                    # the operator installed the predecessor and later uninstalled it: that stays
                    res.update(status="skipped", error="the operator uninstalled the predecessor listing")
                    ledger["offered"][iid] = {"registry_id": e["registry_id"], "version": "", "skipped": True}
                    _write_ledger(tenant_id, ledger)
                    continue
                if not _mi._index_has(iid):
                    raise DefaultPluginsError(f"{iid} is not in the marketplace index")
                plugin_dir, manifest = _resolve.load_manifest(iid)
                too_old = _compat.unmet(manifest)
                if too_old:
                    res.update(status="skipped", error=too_old)
                    continue
                if _vtuple(str(manifest.get("version", "0.0.0"))) < _vtuple(e["min_version"]):
                    res.update(status="skipped", error=(
                        f"marketplace lists {manifest.get('version')}, below min_version {e['min_version']}"))
                    continue
                report = _resolve.validate_builtin_manifest(plugin_dir)
                if not report.ok:
                    raise DefaultPluginsError("manifest gate: " + "; ".join(f.message for f in report.errors[:3]))
                record = _resolve.record_from_manifest(manifest, plugin_dir=plugin_dir)
                stored = (records or {}).get(record.plugin_id)
                reclassified = stored is not None and stored.origin is PluginOrigin.COMMUNITY \
                    and record.origin is not PluginOrigin.COMMUNITY \
                    and _vtuple(str(record.version)) > _vtuple(str(stored.version))
                # Does this host still owe the plugin its first enable? Yes for one it installs (now, or in an
                # earlier pass that did not finish) and for a reclassified predecessor that waited for consent. No
                # for one the operator installed, and none that was switched off.
                owed = bool(e["enable"]) and (
                    stored is None or reclassified or pending is not None or stored.installed_by == "default_plugins"
                ) and not (stored is not None and not stored.enabled and _operator_disabled(tenant_id, record.plugin_id))
                if e.get("required") and record.plugin_id in MANDATORY_PLUGINS:
                    owed = True
                if owed:
                    # before the install: a host killed in between must still know that the enable is its own to do
                    ledger.setdefault("pending", {})[iid] = {"registry_id": record.plugin_id,
                                                             "installed": stored is not None}
                    _write_ledger(tenant_id, ledger)
                if stored is None or stored.enabled or owed:
                    _requirements_step(tenant_id, iid, plugin_dir, res)
                life = _mi._lifecycle(tenant_id)
                try:
                    life.install(record, installed_by="default_plugins")
                    _audit(tenant_id, "marketplace.install", iid)
                except PluginAlreadyInstalled:
                    # Chosen by TYPE (``code == "already_installed"``), never by the words of the
                    # message (review PLG-13): a rewording must not turn the upgrade into a failure.
                    if reclassified:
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
                    elif stored is not None:
                        _upgrade(tenant_id, e, stored, record, res)
                now = TenantRegistry.load(tenant_id=tenant_id).records.get(record.plugin_id) or record
                res.update(status="installed", registry_id=record.plugin_id, version=str(now.version),
                           requires_consent=bool(now.consent_required()), enabled=bool(now.enabled))
                if owed and not now.enabled and not now.consent_required():
                    ledger["pending"][iid]["installed"] = True
                    try:
                        res["enabled"] = bool(life.enable(record.plugin_id).enabled)
                        _audit(tenant_id, "marketplace.enable", iid)
                    except Exception as exc:  # noqa: BLE001 — installed stays; tried again, the operator can enable too
                        res["enable_error"] = f"{type(exc).__name__}: {exc}"[:300]
                        log.warning("default plugin %s installed but not enabled: %s", iid, res["enable_error"])
                        _write_ledger(tenant_id, ledger)
                        continue                       # not offered yet: the next pass or boot enables it
                elif e["enable"] and now.consent_required() and not now.enabled:
                    res["enable_error"] = "needs the operator's consent — left disabled"
                elif e["enable"] and not now.enabled:
                    res["enable_error"] = "the operator's own state is kept — left disabled"
                ledger["offered"][iid] = {"registry_id": record.plugin_id, "version": str(now.version)}
                ledger.get("pending", {}).pop(iid, None)
                _write_ledger(tenant_id, ledger)
            except Exception as exc:  # noqa: BLE001 — one bad entry must not stop the rest
                res.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:300])
                if e.get("required"):
                    res["retry"] = True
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
    return any(r["index_id"] not in ledger or r.get("retry") for r in results)


def _watch(tenant_id: str) -> None:
    """Install at boot, then keep the running host in step with the list: a plugin added to it (an update of
    this installation) is installed and in the sidebar without a restart. Each entry is still offered once, so
    an uninstalled plugin stays uninstalled."""
    from .routes import marketplace as _marketplace
    from .routes import marketplace_resolve as _resolve

    stamp = _list_stamp()
    try:
        # The boot loads the downloaded marketplace copy it finds, whatever its age, so that start-up never waits for
        # GitHub; an expired copy is refreshed here (no-op within its 6 h, or for an operator's own checkout).
        if _resolve.available():
            before = _source_stamp()
            _resolve._bootstrap.ensure_marketplace_source()
            if _source_stamp() != before:
                _marketplace.refresh_index()
    except Exception:  # noqa: BLE001 — never blocks or kills the host
        log.warning("marketplace source refresh failed", exc_info=True)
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
