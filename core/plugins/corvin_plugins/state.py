"""Per-tenant plugin registry on disk + runtime lifecycle (ADR-0233 Phase 3).

Layout, per ADR-0007's five-scope model:

    <corvin_home>/tenants/<tid>/plugins/
    ├── registry.yaml                  # the records (PluginRecord.to_dict())
    └── instances/<plugin_id>/         # per-plugin state a plugin may write to

Properties that are load-bearing:

* **Tenant comes from the resolver, never from an env var at the call site.**
  Every public function takes a keyword-only ``tenant_id`` which is passed through
  ``current_tenant()`` → ``validate_tenant_id()``.  A console route must pass
  ``rec.tenant_id`` from the authenticated session (CLAUDE.md § Multi-tenant).
* **Atomic writes, mode 0600.**  A crash mid-save must leave the previous registry
  intact, and a registry is operator configuration — not world-readable.
* **Corruption fails closed.**  A registry that does not parse raises; it is never
  silently treated as "no plugins" and then overwritten with an empty file, which
  would turn one bad write into permanent data loss.
* **Every transition emits a REAL hash-chained audit event** through the core
  writer (``bridges/shared/audit.py``), not a dataclass — the retired prototype's
  ``AuditEvent.to_dict()`` never reached the chain.
* **Consent is checked before enable, not after.**  ``enable()`` refuses a record
  whose ``consent_required()`` is true unless the caller passes an explicit
  ``consent_granted_by``, and the grant is recorded in the audit event.
"""
from __future__ import annotations

import contextlib
import logging
import os
import tempfile
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

import yaml

from .manifest import (
    BootLayer,
    DependencyResolver,
    Locality,
    NetworkEgress,
    PIIRisk,
    PluginAlreadyInstalled,
    PluginError,
    PluginManifest,
    PluginNotFound,
    PluginOrigin,
    PluginRecord,
    SettingsValidator,
    validate_plugin_id,
)
from .protocol import PluginDisableRefused

log = logging.getLogger("corvin.plugins.state")

#: In-process guard. Two threads in ONE process (two Console requests) would
#: otherwise interleave load → modify → save and lose one of the two writes.
_MUTATION_LOCK = threading.RLock()

# ── Bounded registry locking (never hang an operator request) ───────────
# Both locks below used to be unbounded: ``with _MUTATION_LOCK`` and a plain
# ``fcntl.flock(LOCK_EX)``. Every plugin lifecycle transition goes through
# them, and those are console request paths (POST /plugins/{id}/enable,
# /disable, /settings, /uninstall, the admin plane, marketplace install), so a
# wedged holder — a crashed CLI whose fd the kernel had not reaped, an NFS
# mount, a debugger-stopped gateway — hung the operator's request FOREVER. No
# ``try/except`` can catch a hang.
#
# Both now REFUSE at the deadline with :class:`RegistryLockBusy`; the routes
# map it to 503. Refusing is the only safe direction: proceeding without the
# lock is precisely the lost update the lock exists to prevent (measured
# before it existed: 12 concurrent installs left 2 records on disk), and a
# registry write that answered 200 without landing would tell the operator a
# plugin is enabled when it is not.
# Deadline + refusal semantics follow core.infinite_session.event_store.
LOCK_TIMEOUT_SECONDS = 2.0
LOCK_RETRY_INTERVAL_SECONDS = 0.01


class RegistryLockBusy(TimeoutError):
    """The registry lock stayed held past ``LOCK_TIMEOUT_SECONDS``.

    A ``TimeoutError`` (hence an ``OSError``), matching
    :class:`core.infinite_session.event_store.SnapshotLockBusy`.
    """


def _fcntl_shim():
    """The repo's portable flock shim: real on POSIX, no-op on Windows.

    Windows has no POSIX advisory locks and a bare ``import fcntl`` crashed
    mandatory layers at import time once (security audit 2026-06-25); the shared
    shim is the established answer, so this reuses it rather than inventing a
    second story.
    """
    import sys

    try:
        from _compat_fcntl import fcntl  # type: ignore[import-not-found]

        return fcntl
    except ImportError:
        pass
    shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
    if shared.is_dir() and str(shared) not in sys.path:
        sys.path.append(str(shared))
    try:
        from _compat_fcntl import fcntl  # type: ignore[import-not-found]

        return fcntl
    except ImportError:
        return None


@contextlib.contextmanager
def registry_mutation(
    *, tenant_id: Optional[str] = None, corvin_home_path: Optional[Path] = None
) -> Iterator["TenantRegistry"]:
    """Hold the registry lock across a load → modify → save cycle.

    Without this, concurrent mutations silently LOSE writes: each caller read the
    file, changed its own copy and wrote the whole thing back, so the last writer
    won. Measured before the fix: 12 concurrent installs left 2 records on disk.

    Locking is two-layer because both kinds of concurrency are real here — several
    threads inside the gateway process, and separate processes (gateway, adapter,
    CLI) against the same tenant directory.
    """
    path = registry_path(tenant_id=tenant_id, corvin_home_path=corvin_home_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(".registry.lock")
    fcntl = _fcntl_shim()
    if not _MUTATION_LOCK.acquire(timeout=LOCK_TIMEOUT_SECONDS):
        raise RegistryLockBusy(
            f"plugin registry mutation lock busy: still held after "
            f"{LOCK_TIMEOUT_SECONDS:g}s — refusing to block the caller"
        )
    try:
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        locked = False
        try:
            if fcntl is not None:
                _acquire_registry_flock(fcntl, lock_fd)
                locked = True
            registry = TenantRegistry.load(
                tenant_id=tenant_id, corvin_home_path=corvin_home_path
            )
            yield registry
            registry.save()
        finally:
            try:
                if locked:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)
    finally:
        _MUTATION_LOCK.release()


def _acquire_registry_flock(fcntl: Any, lock_fd: int) -> None:
    """``LOCK_EX | LOCK_NB`` with a hard deadline — never blocks forever.

    Raises :class:`RegistryLockBusy` at ``LOCK_TIMEOUT_SECONDS``.
    """
    deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
    while True:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise RegistryLockBusy(
                    f"plugin registry file lock busy: still held after "
                    f"{LOCK_TIMEOUT_SECONDS:g}s — refusing to block the caller"
                ) from None
            time.sleep(LOCK_RETRY_INTERVAL_SECONDS)

#: Schema version of registry.yaml itself.  Bumped only for a breaking layout
#: change; from_dict() already fails closed on unknown record fields.
REGISTRY_SCHEMA_VERSION = "1.0"


class RegistryCorrupt(PluginError):
    """registry.yaml exists but cannot be parsed — refuse rather than reset."""


class ConsentRequired(PluginError):
    """The record needs explicit consent before it may be enabled."""


class LifecycleDisabled(PluginError):
    """Runtime mutation is off (feature flag plugin_runtime_lifecycle)."""


class EgressNotDeclared(PluginError):
    """The record wants unrestricted internet without declaring hosts (L35)."""


# ── Paths ─────────────────────────────────────────────────────────────────────


def _tenants_module():
    """Import ``forge.tenants`` — the ONE canonical tenant resolver (ADR-0007).

    There is deliberately no local fallback implementation: a second resolver
    would be a second answer to "which tenant am I", and the whole point of
    ``current_tenant`` → ``validate_tenant_id`` → ``tenant_home`` is that there is
    exactly one.  When forge is genuinely absent the import error surfaces.
    """
    import sys

    try:
        from forge import tenants  # type: ignore[import-not-found]

        return tenants
    except ImportError:
        pass

    forge_root = Path(__file__).resolve().parents[3] / "corvin_operator" / "forge"
    if forge_root.is_dir() and str(forge_root) not in sys.path:
        # append, NOT insert(0): this directory also contains generic top-level
        # names (tests/, templates/) with no __init__.py, so putting it FIRST on
        # sys.path lets them shadow another package's `tests` — the same class as
        # the legacy operator/ stdlib-shadow trap. Appending means existing paths win.
        sys.path.append(str(forge_root))
    from forge import tenants  # type: ignore[import-not-found]

    return tenants


def _tenant_root(tenant_id: Optional[str], corvin_home_path: Optional[Path]) -> Path:
    """Resolve ``<corvin_home>/tenants/<tid>/plugins`` via the shared resolver."""
    return (
        _tenants_module().tenant_home(tenant_id, corvin_home_path=corvin_home_path)
        / "plugins"
    )


def registry_path(
    *, tenant_id: Optional[str] = None, corvin_home_path: Optional[Path] = None
) -> Path:
    return _tenant_root(tenant_id, corvin_home_path) / "registry.yaml"


def instance_dir(
    plugin_id: str,
    *,
    tenant_id: Optional[str] = None,
    corvin_home_path: Optional[Path] = None,
) -> Path:
    """Where a plugin may keep its own state.  Created on install.

    Two independent guards, because this path is handed to ``shutil.rmtree`` on
    uninstall and one guard is one bug away from a delete outside the tenant:

    1. ``validate_plugin_id`` — an allowlist charset. The previous denylist only
       rejected ``/``, so ``..\\..\\etc`` passed and is a real traversal on
       Windows (a supported platform, ADR-0159).
    2. a resolved-containment check — even a future id that slips the charset
       cannot resolve outside ``<tenant>/plugins/instances``.
    """
    validate_plugin_id(plugin_id)
    root = _tenant_root(tenant_id, corvin_home_path) / "instances"
    candidate = root / plugin_id
    resolved_root = root.resolve(strict=False)
    resolved = candidate.resolve(strict=False)
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise PluginError(
            f"plugin_id {plugin_id!r} resolves outside the tenant instance dir"
        )
    return candidate


# ── Persistence ───────────────────────────────────────────────────────────────


#: Boot layers a per-tenant ``registry.yaml`` may express.  Mirrors
#: ``bootstrap._TENANT_DECLARABLE_BOOT_LAYERS`` — same trust boundary, other file.
_TENANT_RECORD_BOOT_LAYERS = frozenset({BootLayer.BUNDLED, BootLayer.INSTALLED})


def _downgrade_claimed_origin(
    record: PluginRecord, *, path: Path, tenant_id: str
) -> PluginRecord:
    """Force a tenant-written record's ``origin`` down to ``community``.

    Exactly parallel to :func:`_downgrade_privileged_boot_layer`, for exactly
    the same reason: ``registry.yaml`` is per-tenant, operator-writable state,
    so what it says about provenance is a claim, not a fact. ``origin: builtin``
    is the most valuable claim in the file — the ADR-0249 trust gate treats it
    as "ships with CorvinOS, no signature required" and ADR-0250 exempts it from
    the multi-tenant provider-slot refusal — and it was believed verbatim.

    The load path independently DERIVES the origin from where the class file
    lives (``bootstrap._origin_for_class_path``); this keeps the stored record
    from carrying the claim around afterwards, where
    ``PluginRecord.consent_required()`` and every console listing read it.

    Downgrading rather than raising, again for the same reason: an over-reaching
    line costs that entry its privilege, not the whole registry its readability.

    NARROW ON PURPOSE — only a CONTRADICTED claim is downgraded (``builtin``
    whenever the class is not in the wheel; ``vetted`` only when the class lies in a
    community-by-location tree, see the R3-NEW-19 note in the body):

    * ``builtin`` is the claim worth making. It means "ships in the wheel", and
      it is the value the ADR-0249 trust gate short-circuits on and the value
      ADR-0250 exempts from the provider-slot refusal. It is checkable: the
      class either lives under the in-wheel root or it does not.
    * ``vetted`` is NOT blanket-downgraded here. The install path derives it from
      location too (ADR-0643 ``record_from_manifest``), so the stored value is
      normally a fact, not a claim — and a false ``vetted`` is already caught
      where it matters, by the trust gate, which demands a valid signature from
      a pinned anchor and returns ``FORGED`` without one. Blanket-downgrading
      it instead turns every legitimately installed plugin into one that needs
      fresh operator consent, which breaks enable/disable for the whole install.
    * A class that cannot be LOCATED leaves the record alone: absence of proof
      that it is in the wheel is not proof that the operator's own installer
      lied, and the runtime load path derives the origin independently anyway.
    """
    if record.origin not in (PluginOrigin.BUILTIN, PluginOrigin.VETTED):
        return record
    if not record.class_path:
        return record
    try:
        from .bootstrap import _origin_for_class_path  # noqa: PLC0415 — cycle
    except Exception:  # noqa: BLE001
        return record
    derived, _source = _origin_for_class_path(record.class_path)
    if derived is None or derived == PluginOrigin.BUILTIN.value:
        return record
    if record.origin is PluginOrigin.VETTED:
        # Review R3-NEW-19. The paragraph above relied on the trust gate to catch
        # a false ``vetted`` - but that gate ships OFF, and with it off a record
        # that says ``origin: vetted`` skipped ``consent_required()`` and was
        # enabled without the operator ever being asked. Still narrow: only a
        # ``vetted`` claim the location CONTRADICTS is downgraded - the class file
        # was found and it lies in a tree that is community by location (the
        # contributor tree, a private plugin root). A class under the marketplace
        # root, and one whose tree says nothing either way, keep their record, so
        # a legitimately installed plugin never needs fresh consent.
        if derived != PluginOrigin.COMMUNITY.value:
            return record
    log.error(
        "registry record %r in %s claims origin=%s but its class file "
        "resolves to %s — downgrading to community (provenance is derived from "
        "where the code lives, not from tenant state)",
        record.plugin_id, path.name, record.origin.value, derived,
    )
    _audit(
        "plugin.origin_downgraded",
        {
            "plugin_id": record.plugin_id,
            "claimed_origin": record.origin.value,
            "origin": PluginOrigin.COMMUNITY.value,
            "reason": "origin_claim_from_tenant_registry",
            "tenant_id": tenant_id,
        },
        tenant_id=tenant_id,
    )
    return replace(record, origin=PluginOrigin.COMMUNITY)


def _downgrade_privileged_boot_layer(
    record: PluginRecord, *, path: Path, tenant_id: str
) -> PluginRecord:
    """Force a tenant-written record down to ``installed`` if it claims more.

    ``registry.yaml`` is per-tenant, operator-writable state, so it sits on the
    same side of the trust boundary as ``tenant.corvin.yaml``. ``bootstrap``
    already downgrades a privileged claim from there — but it does so when
    REGISTERING, which only fixes the runtime boot layer. The record itself kept
    ``boot_layer: compliance``, and ``PluginRecord.can_disable()`` reads it:
    the admin API then answered 403 forever for a plugin that was running as
    ``installed``. A tenant could mint an un-disableable entry with one line of
    YAML, which is the exact escalation the boot guard exists to prevent.

    Downgrading rather than raising is deliberate: a corrupt or over-reaching
    line should cost that entry its privilege, not make the whole registry
    unreadable (which would take every other plugin down with it).

    Applied on READ (``TenantRegistry.load``) and on INSTALL
    (``PluginLifecycle._install_locked``), so ``registry.yaml`` never stores a
    privileged claim in the first place. The audit event carries the REAL
    tenant — it used to say ``_default`` for every tenant (finding F-P4).
    """
    if record.boot_layer in _TENANT_RECORD_BOOT_LAYERS:
        return record
    log.error(
        "registry record %r in %s claims privileged boot_layer %s — "
        "downgrading to installed (privileged boot layers come from the wheel)",
        record.plugin_id, path.name, record.boot_layer.value,
    )
    _audit(
        "plugin.boot_layer_rejected",
        {
            "plugin_id": record.plugin_id,
            "declared_boot_layer": record.boot_layer.value,
            "reason": "privileged_boot_layer_from_tenant_registry",
        },
        tenant_id=tenant_id,
    )
    return replace(record, boot_layer=BootLayer.INSTALLED)


class TenantRegistry:
    """The set of plugin records for one tenant, backed by registry.yaml."""

    def __init__(self, path: Path, records: Dict[str, PluginRecord] | None = None):
        self.path = path
        self.records: Dict[str, PluginRecord] = records or {}

    # ── load / save ──────────────────────────────────────────────────────────

    @classmethod
    def load(
        cls,
        *,
        tenant_id: Optional[str] = None,
        corvin_home_path: Optional[Path] = None,
    ) -> TenantRegistry:
        path = registry_path(tenant_id=tenant_id, corvin_home_path=corvin_home_path)
        # The audit tenant is the one this registry belongs to, resolved the same
        # way the path was (explicit arg → CORVIN_TENANT_ID → _default).
        audit_tenant = _tenants_module().current_tenant(tenant_id)
        if not path.exists():
            return cls(path)

        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (yaml.YAMLError, OSError) as exc:
            # Fail closed: do NOT return an empty registry. Returning empty would
            # let the next save() overwrite a merely unreadable file with {}.
            raise RegistryCorrupt(
                f"{path} is unreadable ({type(exc).__name__}); refusing to continue"
            ) from exc

        if not isinstance(raw, dict):
            raise RegistryCorrupt(f"{path} is not a mapping")

        # The CLI registry (tenant_plugins.py) writes `plugins:` as a LIST at the
        # SAME path; this reader expects a dict. The bare `.items()` below then
        # raised AttributeError, which the console route only catches as an
        # unhandled 500. Surface it as RegistryCorrupt so the route degrades
        # cleanly ("written by a different tool") and — critically — does NOT
        # fall through to a save() that overwrites the file (2026-07-30 finding
        # P1; the fix stays fail-closed per the refutation's warning).
        plugins_raw = raw.get("plugins") or {}
        # A registry.yaml on the maintainer install (2026-09-19) carried its
        # records as ``spec: {schema_version, plugins: {...}}`` — the mapping
        # this writer produces, nested one level down by another YAML
        # round-trip. ``raw["plugins"]`` was then absent, the loader returned an
        # EMPTY registry and the console reported an installed plugin as
        # "not installed" while its instance dir and record existed. Read the
        # nested mapping when the top-level key is missing; save() writes the
        # canonical shape back.
        if not plugins_raw:
            spec = raw.get("spec")
            if isinstance(spec, dict) and isinstance(spec.get("plugins"), dict):
                plugins_raw = spec["plugins"]
        if not isinstance(plugins_raw, dict):
            raise RegistryCorrupt(
                f"{path}: 'plugins' is a {type(plugins_raw).__name__}, not a mapping "
                "— this file was written by the `corvin plugin` CLI "
                "(a different registry format); not overwriting it"
            )

        records: Dict[str, PluginRecord] = {}
        for pid, data in plugins_raw.items():
            if not isinstance(data, dict):
                raise RegistryCorrupt(f"{path}: record {pid!r} is not a mapping")
            records[pid] = _downgrade_claimed_origin(
                _downgrade_privileged_boot_layer(
                    PluginRecord.from_dict(data), path=path, tenant_id=audit_tenant
                ),
                path=path, tenant_id=audit_tenant,
            )
        return cls(path, records)

    def save(self) -> None:
        """Persist atomically with mode 0600."""
        payload = {
            "spec": {"schema_version": REGISTRY_SCHEMA_VERSION},
            "plugins": {pid: rec.to_dict() for pid, rec in sorted(self.records.items())},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".registry-", suffix=".tmp"
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                yaml.safe_dump(payload, fh, sort_keys=False, default_flow_style=False)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    # ── accessors ────────────────────────────────────────────────────────────

    def get(self, plugin_id: str) -> PluginRecord:
        try:
            return self.records[plugin_id]
        except KeyError as exc:
            raise PluginNotFound(plugin_id) from exc

    def has(self, plugin_id: str) -> bool:
        return plugin_id in self.records

    def enabled_records(self) -> list[PluginRecord]:
        return [r for r in self.records.values() if r.enabled]

    def load_order(self) -> list[str]:
        """Dependency-ordered plugin_ids of the ENABLED records."""
        enabled = {r.plugin_id: r for r in self.enabled_records()}
        return DependencyResolver(enabled).load_order()


# ── Lifecycle ─────────────────────────────────────────────────────────────────


def _default_corvin_home() -> Path:
    """The corvin_home the tenant resolver would use when none was injected."""
    from corvin_operator.forge.forge.paths import corvin_home  # type: ignore[import-not-found]

    return corvin_home()



def _default_plugin_panel_route(plugin_id: str) -> str:
    """A URL-safe nav route for a plugin that declares no ``console_panel`` of
    its own. The id is already limited to ``[a-z0-9._-]`` (``manifest._PLUGIN_ID_RE``)
    and kept as it is, so ``a_b`` and ``a-b`` get two routes; only ``.`` is
    replaced, because a path with a dot reads as a file name."""
    return f"plugin-{plugin_id.replace('.', '~')}"


def default_console_panel(record: PluginRecord) -> dict:
    """The sidebar entry of a plugin that declares no ``console_panel``."""
    return {
        "label": record.display_name or record.plugin_id,
        "route": _default_plugin_panel_route(record.plugin_id),
        "icon": "Package",
        "group": "marketplace",
    }


def is_project_placeholder(record: PluginRecord) -> bool:
    """A data-only record listed for a project folder (``corvin_console/project_plugins.py``): it runs no code."""
    return record.installed_by == "project" and record.class_path is None


def _audit(event_type: str, details: dict, *, tenant_id: str) -> None:
    """Emit a real hash-chained audit event; never raise into the caller."""
    try:
        from audit import audit_event  # type: ignore[import-not-found]
    except ImportError:
        log.warning("audit module unavailable — %s not recorded", event_type)
        return
    try:
        audit_event(event_type, details=details, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001
        log.error("audit emit failed for %s (%s)", event_type, type(exc).__name__)


def forget_plugin_modules(record: PluginRecord) -> bool:
    """Drop the cached Python modules of a marketplace plugin so a re-activation
    imports the UPDATED source instead of the copy already in ``sys.modules``.

    Scoped hard: only modules whose file lives under the Corvin-Marketplace
    plugins root (and the top-level package of ``class_path``) are removed —
    never ``corvin_plugins``, the console or anything from site-packages.
    Returns False when nothing could be proven to be marketplace code; the
    caller then reports that a restart is needed to run the new code."""
    import sys

    cp = record.class_path or ""
    if not cp:
        return False
    module_path = cp.rsplit(":", 1)[0] if ":" in cp else cp.rsplit(".", 1)[0]
    top = module_path.split(".")[0]
    try:
        from .bootstrap import _marketplace_root

        root = _marketplace_root().parent.resolve()
    except Exception:  # noqa: BLE001
        return False
    doomed = []
    for name, mod in list(sys.modules.items()):
        if name != top and not name.startswith(top + "."):
            continue
        f = getattr(mod, "__file__", None)
        try:
            if f and root in Path(f).resolve().parents:
                doomed.append(name)
        except OSError:
            continue
    for name in doomed:
        sys.modules.pop(name, None)
    return bool(doomed)


class UpdateRefused(PluginError):
    """An update was refused: not newer, or it widens what the plugin may do and
    the operator has not approved that. Carries ``escalations`` for the UI."""

    def __init__(self, message: str, *, escalations: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.escalations = escalations


def version_is_newer(candidate: str, installed: str) -> bool:
    """True only when ``candidate`` is strictly newer than ``installed``.

    A version this process cannot parse is never "newer": an update has to be
    provably forward, so a malformed manifest cannot trigger one (and cannot be
    used to downgrade)."""
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError:  # optional dependency: plain dotted-integer fallback
        try:
            parse = lambda v: tuple(int(x) for x in str(v).split("."))  # noqa: E731
            return parse(candidate) > parse(installed)
        except ValueError:
            return False
    try:
        return Version(candidate) > Version(installed)
    except (InvalidVersion, TypeError):
        return False


_PII_RANK = {PIIRisk.NONE: 0, PIIRisk.LOW: 1, PIIRisk.MEDIUM: 2, PIIRisk.HIGH: 3}
_EGRESS_RANK = {NetworkEgress.NONE: 0, NetworkEgress.LOCAL: 1, NetworkEgress.EXTERNAL: 2}
_ORIGIN_RANK = {PluginOrigin.BUILTIN: 0, PluginOrigin.VETTED: 1, PluginOrigin.COMMUNITY: 2}
#: How many superseded versions a record remembers (rollback reference, audit).
_MAX_VERSION_HISTORY = 20


def update_escalations(old: PluginRecord, new: PluginRecord) -> list[str]:
    """What the new version may do that the installed one could not.

    The operator consented to — and the L34/L35 gates were passed for — the OLD
    declarations. An update that widens them is a new grant, so it is listed here
    and needs explicit approval; narrowing or keeping them never does."""
    out: list[str] = []
    if _PII_RANK[new.pii_risk] > _PII_RANK[old.pii_risk]:
        out.append(f"pii_risk {old.pii_risk.value} -> {new.pii_risk.value}")
    if _EGRESS_RANK[new.network_egress] > _EGRESS_RANK[old.network_egress]:
        out.append(f"network_egress {old.network_egress.value} -> {new.network_egress.value}")
    added_hosts = sorted(set(new.egress_hosts) - set(old.egress_hosts))
    if added_hosts:
        out.append("new egress hosts: " + ", ".join(added_hosts))
    if new.consent_required() and not old.consent_required():
        out.append("now requires consent")
    if _ORIGIN_RANK[new.origin] > _ORIGIN_RANK[old.origin]:
        out.append(f"origin {old.origin.value} -> {new.origin.value}")
    return out


class PluginLifecycle:
    """install / enable / configure / disable / uninstall against one tenant.

    Every method is gated on ``lifecycle_enabled``: with the feature flag off the
    registry is read-only at runtime and plugins load exactly as they do today
    (from ``spec.plugins.installed`` at boot).
    """

    def __init__(
        self,
        *,
        tenant_id: Optional[str] = None,
        corvin_home_path: Optional[Path] = None,
        lifecycle_enabled: Callable[[], bool] | bool = False,
    ):
        # Resolved once, through the canonical resolver, and never re-read from an
        # env var afterwards: a console route passes rec.tenant_id from the
        # authenticated session (CLAUDE.md § Multi-tenant axis).
        self.tenant_id = _tenants_module().current_tenant(tenant_id)
        self.corvin_home_path = corvin_home_path
        self._enabled_check = lifecycle_enabled

    # ── gate ─────────────────────────────────────────────────────────────────

    def _require_enabled(self, action: str) -> None:
        allowed = (
            self._enabled_check() if callable(self._enabled_check) else bool(self._enabled_check)
        )
        if not allowed:
            raise LifecycleDisabled(
                f"runtime plugin {action} is off "
                f"(enable the plugin_runtime_lifecycle feature flag)"
            )

    def _registry(self) -> TenantRegistry:
        """Read-only snapshot.  Mutations MUST go through :meth:`_mutation`."""
        return TenantRegistry.load(
            tenant_id=self.tenant_id, corvin_home_path=self.corvin_home_path
        )

    def _mutation(self):
        """Locked load → modify → save cycle (see :func:`registry_mutation`)."""
        return registry_mutation(
            tenant_id=self.tenant_id, corvin_home_path=self.corvin_home_path
        )

    # ── transitions ──────────────────────────────────────────────────────────

    def install(self, record: PluginRecord, *, installed_by: str) -> PluginRecord:
        """Add a record to the registry, disabled.

        Install never enables: a freshly installed plugin is inert until an
        operator turns it on (and passes the consent gate if it applies).
        """
        self._require_enabled("install")
        with self._mutation() as reg:
            stored = self._install_locked(reg, record, installed_by=installed_by)
        # Listed under "Plugins" from the moment it exists, not only once enabled.
        self._sync_console_panel(stored, "enable")
        return stored

    def _install_locked(
        self, reg: TenantRegistry, record: PluginRecord, *, installed_by: str
    ) -> PluginRecord:
        if reg.has(record.plugin_id):
            existing = reg.get(record.plugin_id)
            if installed_by == "project" or not is_project_placeholder(existing):
                raise PluginAlreadyInstalled(f"{record.plugin_id} is already installed")
            # The finished plugin takes the id of its own project's entry; "already installed" would report a
            # success while none of its code runs. It starts disabled, with its own consent.
            reg.records[record.plugin_id] = PluginRecord.from_dict({**existing.to_dict(), "enabled": False})
            self._uninstall_locked(reg, record.plugin_id, purge_state=False)

        # A tenant-scope install may not persist a privileged boot layer: the
        # read-side downgrade would catch it on the next load, but the file on
        # disk would still carry the claim in between (F-P3/F-P4 hardening).
        record = _downgrade_privileged_boot_layer(
            record, path=reg.path, tenant_id=self.tenant_id
        )

        # Validate declared defaults against the plugin's own schema now, so a
        # broken schema surfaces at install time rather than at first enable.
        validator = SettingsValidator(record.settings_schema)
        settings = record.settings or validator.defaults()
        validator.validate(settings)

        # The plugin's own IDE window (ADR-2365): validated against its origin and its own learning loops. An
        # invalid declaration costs the window, never the install, and the reason is recorded (no content).
        record = self._checked_ide_surface(record)

        stored = PluginRecord.from_dict(
            {
                **record.to_dict(),
                "installed_at": datetime.now(timezone.utc).isoformat(),
                "installed_by": installed_by,
                "enabled": False,
                "enabled_at": None,
                "settings": settings,
            }
        )
        reg.records[stored.plugin_id] = stored
        instance_dir(
            stored.plugin_id,
            tenant_id=self.tenant_id,
            corvin_home_path=self.corvin_home_path,
        ).mkdir(parents=True, exist_ok=True)

        _audit(
            "plugin.installed",
            {
                "plugin_id": stored.full_id,
                "plugin_type": stored.plugin_type,
                "origin": stored.origin.value,
                "pii_risk": stored.pii_risk.value,
                "requires_consent": stored.consent_required(),
                # installed_by is an operator identifier: a role, not a name.
                "installed_by": installed_by,
            },
            tenant_id=self.tenant_id,
        )
        return stored

    def enable(
        self, plugin_id: str, *, consent_granted_by: str | None = None
    ) -> PluginRecord:
        """Enable a record, enforcing the consent gate and dependency health."""
        self._require_enabled("enable")
        with self._mutation() as reg:
            enabled = self._enable_locked(
                reg, plugin_id, consent_granted_by=consent_granted_by
            )
        # After the registry write committed (outside its 2 s lock): the
        # plugin's describe command is a subprocess.
        self._sync_bridge_channel(enabled, "enable")
        return enabled

    def _enable_locked(
        self, reg: TenantRegistry, plugin_id: str, *, consent_granted_by: str | None
    ) -> PluginRecord:
        record = reg.get(plugin_id)

        if record.consent_required() and not consent_granted_by:
            _audit(
                "plugin.enable_denied",
                {
                    "plugin_id": record.full_id,
                    "reason": "consent_required",
                    "pii_risk": record.pii_risk.value,
                    "origin": record.origin.value,
                },
                tenant_id=self.tenant_id,
            )
            raise ConsentRequired(
                f"{plugin_id} needs explicit consent "
                f"(origin={record.origin.value}, pii_risk={record.pii_risk.value})"
            )

        self._assert_flow_declarations(record)

        enabled = record.with_enabled(True)
        reg.records[plugin_id] = enabled
        # Dependency check AFTER staging the change: enabling must not produce a
        # registry whose enabled set cannot be ordered.
        try:
            reg.load_order()
        except PluginError:
            reg.records[plugin_id] = record  # roll back the staged change
            raise

        # ── Hot-reload (ADR-0124 Inv. 6) ─────────────────────────────────────
        # Load the plugin NOW, before persisting. Without this, enable() only
        # wrote a flag: the Console showed the toggle on while the plugin stayed
        # inert until the next process boot — a silent lie in the UI.
        #
        # Order matters. A failed on_load() must leave BOTH the runtime and the
        # file in the pre-enable state, so the registry never claims an active
        # plugin that isn't running.
        loaded = self._activate(enabled)
        if loaded is False:
            reg.records[plugin_id] = record
            _audit(
                "plugin.enable_failed",
                {"plugin_id": enabled.full_id, "reason": "load_failed"},
                tenant_id=self.tenant_id,
            )
            raise PluginError(
                f"{plugin_id} could not be loaded; it stays disabled "
                f"(see the log for the failing class_path)"
            )

        _audit(
            "plugin.enabled",
            {
                "plugin_id": enabled.full_id,
                "consent_granted_by": consent_granted_by or "",
                # None means "no class_path, nothing to load" — a record-only
                # entry, which is legitimate for a plugin registered by other
                # means (entry point already loaded at boot).
                "activated": loaded is not None,
            },
            tenant_id=self.tenant_id,
        )
        self._sync_console_panel(enabled, "enable")
        self._sync_ide_surface(enabled, "enable")
        return enabled

    def _assert_flow_declarations(self, record: PluginRecord) -> None:
        """L34/L35 gate on enable (ADR-0124 Inv. 3).

        Two refusals, both aimed at the case the operator cannot see:

        * a COMMUNITY plugin that wants the open internet without naming a single
          host — "external egress, hosts unknown" is exactly the shape an
          exfiltration path takes, and ADR-0124 requires the declaration;
        * an unclassified locality combined with a high PII risk — the plugin would
          be handling personal data with no answer to "in which jurisdiction".

        A vetted/builtin plugin may leave egress_hosts empty: the maintainer
        reviewed it. That asymmetry is the point of the origin field.
        """
        if (
            record.network_egress is NetworkEgress.EXTERNAL
            and not record.egress_hosts
            and record.origin is PluginOrigin.COMMUNITY
        ):
            _audit(
                "plugin.enable_denied",
                {
                    "plugin_id": record.full_id,
                    "reason": "egress_not_declared",
                    "network_egress": record.network_egress.value,
                    "origin": record.origin.value,
                },
                tenant_id=self.tenant_id,
            )
            raise EgressNotDeclared(
                f"{record.plugin_id} declares external egress with no egress_hosts; "
                f"a community plugin must name the hosts it needs (L35)"
            )

        if record.locality is Locality.UNKNOWN and record.pii_risk is PIIRisk.HIGH:
            _audit(
                "plugin.enable_denied",
                {
                    "plugin_id": record.full_id,
                    "reason": "locality_unknown_with_high_pii",
                    "pii_risk": record.pii_risk.value,
                },
                tenant_id=self.tenant_id,
            )
            raise PluginError(
                f"{record.plugin_id} handles high-PII data but declares "
                f"locality=unknown; classify it before enabling (L34)"
            )

    def _activate(self, record: PluginRecord) -> bool | None:
        """Instantiate + register the plugin for this record, right now.

        Returns True on success, False on failure, and None when there is nothing
        to load (no ``class_path``).  Never raises — the caller decides what a
        failure means.
        """
        if not record.class_path:
            return None
        try:
            from .bootstrap import _load_one
            from .registry import get_registry

            # The process registry holds ONE instance per plugin_id. If another
            # tenant already loaded this plugin, `_load_one` treats
            # "already registered" as loaded and reports success — so this
            # tenant would be told `activated: true`, and would write that into
            # its own hash-chained audit trail, for an object running with the
            # OTHER tenant's context, corvin_home and settings. Reporting "not
            # loaded" is the honest answer: the record is enabled, the instance
            # is not ours.
            owner = get_registry().tenant_of(record.plugin_id)
            if owner is not None and owner != self.tenant_id:
                log.info(
                    "not hot-loading %r: an instance is already loaded for "
                    "another tenant; this tenant's record is enabled only",
                    record.plugin_id,
                )
                return False

            ok = _load_one(
                record,
                tenant_id=self.tenant_id,
                corvin_home=self.corvin_home_path or _default_corvin_home(),
            )
            return bool(ok)
        except Exception as exc:  # noqa: BLE001 - report, never propagate
            log.error(
                "hot-load of %r failed (%s)", record.plugin_id, type(exc).__name__
            )
            return False

    def _checked_ide_surface(self, record: PluginRecord) -> PluginRecord:
        """``record`` with its ``ide_surface`` normalised, or without it when it does not validate (ADR-2365)."""
        decl = record.ide_surface
        if decl is None:
            return record
        from . import ide_surface as _ide_surface  # noqa: PLC0415

        loop_ids = [str(loop.get("id")) for loop in (record.learning_loops or []) if isinstance(loop, dict)]
        reason = ""
        if record.boot_layer not in (BootLayer.BUNDLED, BootLayer.INSTALLED):
            reason = "boot_layer"
            norm = None
        else:
            norm, errors = _ide_surface.validate(decl, origin=record.origin.value, loop_ids=loop_ids)
            if norm is None:
                reason = "invalid_declaration"
                log.warning("plugin %s: ide_surface dropped: %s", record.plugin_id, "; ".join(errors)[:500])
        if norm is None:
            _audit("plugin.ide_surface.rejected",
                   {"plugin_id": record.full_id, "reason": reason, "origin": record.origin.value},
                   tenant_id=self.tenant_id)
            return replace(record, ide_surface=None)
        _audit("plugin.ide_surface.registered",
               {"plugin_id": record.full_id, "places": ",".join(norm["places"]),
                "content_kind": norm["content"]["kind"], "protocol": norm["protocol"]},
               tenant_id=self.tenant_id)
        return replace(record, ide_surface=norm)

    def _sync_ide_surface(self, record: PluginRecord, action: str) -> None:
        """Record that a plugin's IDE window became visible / hidden / gone with the plugin (ADR-2365). The list the
        IDE host reads is derived from the registry itself (``routes/ide_surfaces.py``), so there is nothing else
        to keep in step - no second registry. Best-effort like ``_sync_console_panel``."""
        if not record.ide_surface:
            return
        event = {"enable": "enabled", "disable": "disabled", "uninstall": "unregistered"}.get(action)
        if event:
            _audit(f"plugin.ide_surface.{event}", {"plugin_id": record.full_id}, tenant_id=self.tenant_id)

    def _sync_console_panel(self, record: PluginRecord, action: str) -> None:
        """Reflect an enable/disable/uninstall transition onto the plugin's
        Console panel (ADR-0561/ADR-0455), so the sidebar entry
        appears/disappears with the plugin — no frontend redeploy.

        Operator directive 2026-12-23: every integrated plugin lands under the
        "Plugins" nav group immediately, not only the few that bother to
        declare a ``console_panel`` in their manifest (measured: 47 of 50
        bundled plugins don't, and previously got no sidebar entry at all). A
        plugin with no declared panel still gets the generic, zero-frontend-
        code "plugin-inspector" entry (capabilities.py's documented fallback —
        config + audit + enable/disable) on enable, so the operator sees at a
        glance that it is integrated. A plugin that DOES declare a richer
        panel (react-component/iframe) keeps using it unchanged.

        Best-effort: a panel-registry failure must never block the plugin
        transition itself, so every error is logged and swallowed. No early
        return on a missing declared panel: disable/uninstall must still
        reach the registry by `panel_id` alone, to clean up an entry this
        method itself synthesized on enable.
        """
        panel_id = f"plugin-{record.plugin_id}"
        try:
            from core.plugins.plugin_panel_registry import get_panel_registry

            registry = get_panel_registry(self.tenant_id)
            if action == "enable":
                panel = record.console_panel or default_console_panel(record)
                registry.ensure_panel(record.plugin_id, {"id": panel_id, **panel})
            elif action == "disable":
                if registry.get_panel(panel_id):
                    registry.disable_panel(panel_id)
            elif action == "uninstall":
                if registry.get_panel(panel_id):
                    registry.unregister_panel(panel_id)
        except Exception as exc:  # noqa: BLE001 — never blocks the plugin transition
            log.error(
                "console panel sync (%s) failed for %r (%s)",
                action, record.plugin_id, type(exc).__name__,
            )

    def _sync_bridge_channel(self, record: PluginRecord, action: str) -> None:
        """Keep the app-bound channel registry (ADR-2333, ``core.channel_bindings``)
        in step with a plugin transition — the ``_sync_console_panel`` twin.

        Called by the public ``enable``/``upgrade``/``disable``/``uninstall``
        AFTER the registry write committed, never inside the registry lock: the
        enable path runs the plugin's ``describe`` subprocess (up to 10 s), and
        that lock refuses other callers after 2 s.

        Best-effort: a binding failure (``BindingError`` or anything else) is
        logged by type name and never blocks or undoes the plugin transition.

        Called from inside a running event loop (the console's async routes call
        the lifecycle directly), the sync runs on ONE long-lived worker thread
        instead, in order, so the loop never waits for a plugin subprocess
        (CLAUDE.md "Console Event Loop Stays Free"). Outside a loop it runs inline.
        """
        tenant_id = self.tenant_id

        def _run() -> None:
            try:
                sync_bridge_channel(record, action, tenant_id=tenant_id)
            except Exception as exc:  # noqa: BLE001 — never blocks the plugin transition
                log.error(
                    "bridge channel sync (%s) failed for %r (%s)",
                    action, record.plugin_id, type(exc).__name__,
                )
        try:
            import asyncio  # noqa: PLC0415
            asyncio.get_running_loop()
        except RuntimeError:
            _run()
            return
        _bridge_sync_pool().submit(_run)

    def _deactivate(self, record: PluginRecord) -> None:
        """Unregister the plugin for this record, right now.

        Raises :class:`PluginDisableRefused` when the id currently occupies the
        compliance boot layer in the process registry; every other failure is logged
        and swallowed as before.

        The refusal has to live here rather than only in the caller. This is
        reached from ``PluginLifecycle.disable()``, which the older Console
        route ``POST /plugins/{id}/disable`` calls directly — that route checks
        no boot layer at all. Without this guard a tenant record sharing an id with a
        global compliance plugin would unregister it from the process, taking
        its provider slot with it, while the ADR-0239 admin API correctly
        answers 403 for the same request. One mechanism, two doors, and the
        older door was unlocked.
        """
        try:
            from .registry import get_registry, unregister

            registry = get_registry()
            if record.plugin_id not in registry.discover():
                return
            # The process registry is keyed by plugin_id alone, so the loaded
            # object may belong to a DIFFERENT tenant that installed the same
            # plugin. Disabling our own record must not stop their instance:
            # that was a cross-tenant control path reachable with an ordinary
            # 200, and it wrote nothing into the victim's audit chain. Our
            # record still flips to disabled — we simply do not touch an object
            # that is not ours.
            owner = registry.tenant_of(record.plugin_id)
            if owner is not None and owner != self.tenant_id:
                log.info(
                    "not unloading %r: the loaded instance belongs to another "
                    "tenant; this tenant's record is disabled only",
                    record.plugin_id,
                )
                return
            unregister(record.plugin_id, operator_initiated=True)
        except PluginDisableRefused:
            raise
        except Exception as exc:  # noqa: BLE001
            log.error(
                "hot-unload of %r failed (%s)", record.plugin_id, type(exc).__name__
            )

    def upgrade(
        self,
        plugin_id: str,
        new_record: PluginRecord,
        *,
        updated_by: str,
        approve_escalations: bool = False,
    ) -> tuple[PluginRecord, dict]:
        """Replace an installed record with a newer version of the SAME plugin.

        Keeps what is the operator's — install time, enabled state, update policy
        and the settings values the new schema still knows (new keys get their
        defaults, dropped keys are counted, never silently kept). Refuses a
        non-newer version and, unless ``approve_escalations``, one that widens
        pii/egress/consent declarations. An enabled plugin is hot-reloaded; if the
        new version fails to load, the old record AND instance are restored.

        Returns ``(record, report)``; ``report`` carries ``from_version``,
        ``to_version``, ``escalations``, ``settings_dropped`` and ``reloaded``.
        """
        self._require_enabled("update")
        with self._mutation() as reg:
            upgraded, report = self._upgrade_locked(
                reg, plugin_id, new_record,
                updated_by=updated_by, approve_escalations=approve_escalations,
            )
        if upgraded.enabled:
            self._sync_bridge_channel(upgraded, "update")
        return upgraded, report

    def _upgrade_locked(
        self,
        reg: TenantRegistry,
        plugin_id: str,
        new_record: PluginRecord,
        *,
        updated_by: str,
        approve_escalations: bool,
    ) -> tuple[PluginRecord, dict]:
        old = reg.get(plugin_id)
        if new_record.plugin_id != plugin_id:
            raise UpdateRefused(
                f"update source is {new_record.plugin_id!r}, installed is {plugin_id!r}"
            )
        if not version_is_newer(new_record.version, old.version):
            raise UpdateRefused(
                f"{plugin_id} {new_record.version} is not newer than installed {old.version}"
            )

        new_record = _downgrade_privileged_boot_layer(
            new_record, path=reg.path, tenant_id=self.tenant_id
        )
        escalations = update_escalations(old, new_record)
        if escalations and not approve_escalations:
            _audit(
                "plugin.update_denied",
                {
                    "plugin_id": old.full_id,
                    "to_version": new_record.version,
                    "reason": "escalation_not_approved",
                    "escalations": escalations,
                },
                tenant_id=self.tenant_id,
            )
            raise UpdateRefused(
                f"{plugin_id} {new_record.version} widens what the plugin may do: "
                + "; ".join(escalations),
                escalations=tuple(escalations),
            )

        # Settings: carry values the new schema still declares, default the rest.
        validator = SettingsValidator(new_record.settings_schema)
        defaults = validator.defaults()
        known = set((new_record.settings_schema or {}).get("properties") or {})
        kept = {k: v for k, v in old.settings.items() if not known or k in known}
        dropped = sorted(set(old.settings) - set(kept))
        merged = {**defaults, **kept}
        validator.validate(merged)

        history = [*old.version_history, PluginManifest(
            plugin_id=old.plugin_id,
            version=old.version,
            settings_schema_version=old.settings_schema_version,
        )][-_MAX_VERSION_HISTORY:]
        base = new_record.to_dict()
        old_d = old.to_dict()
        upgraded = PluginRecord.from_dict({
            **base,
            "installed_at": old_d.get("installed_at"),
            "installed_by": old_d.get("installed_by"),
            "enabled": old.enabled,
            "enabled_at": old_d.get("enabled_at"),
            "update_policy": old_d.get("update_policy", "none"),
            "settings": merged,
            "version_history": [m.to_dict() for m in history],
        })

        reloaded: bool | None = None
        code_reloaded = False
        if old.enabled:
            self._assert_flow_declarations(upgraded)
            # A changed dependency set must still order, like enable() checks.
            reg.records[plugin_id] = upgraded
            try:
                reg.load_order()
            except PluginError:
                reg.records[plugin_id] = old
                raise
            self._deactivate(old)
            code_reloaded = forget_plugin_modules(upgraded)
            reloaded = self._activate(upgraded)
            if reloaded is False:
                reg.records[plugin_id] = old
                forget_plugin_modules(old)
                self._activate(old)  # best effort: put the working version back
                _audit(
                    "plugin.update_failed",
                    {
                        "plugin_id": old.full_id,
                        "to_version": new_record.version,
                        "reason": "load_failed",
                    },
                    tenant_id=self.tenant_id,
                )
                raise PluginError(
                    f"{plugin_id} {new_record.version} could not be loaded; "
                    f"{old.version} stays installed"
                )
        else:
            reg.records[plugin_id] = upgraded

        _audit(
            "plugin.updated",
            {
                "plugin_id": upgraded.full_id,
                "from_version": old.version,
                "to_version": upgraded.version,
                "was_enabled": old.enabled,
                "escalations": escalations,
                "settings_dropped": len(dropped),
                "updated_by": updated_by,
            },
            tenant_id=self.tenant_id,
        )
        if old.enabled:
            self._sync_console_panel(upgraded, "enable")
            self._sync_ide_surface(upgraded, "enable")
        return upgraded, {
            "from_version": old.version,
            "to_version": upgraded.version,
            "escalations": escalations,
            "settings_dropped": dropped,
            "reloaded": reloaded,
            # Enabled and activated but the new code could not be proven loaded
            # (no marketplace module to purge): a restart picks it up.
            "restart_recommended": bool(old.enabled and reloaded and not code_reloaded),
        }

    def set_settings(self, plugin_id: str, settings: dict) -> PluginRecord:
        """Validate and persist new settings.

        A rejected write leaves the previous settings intact — validation happens
        before any mutation reaches disk.
        """
        self._require_enabled("configuration")
        with self._mutation() as reg:
            return self._set_settings_locked(reg, plugin_id, settings)

    def _set_settings_locked(
        self, reg: TenantRegistry, plugin_id: str, settings: dict
    ) -> PluginRecord:
        record = reg.get(plugin_id)

        SettingsValidator(record.settings_schema).validate(settings)

        old_keys = sorted(record.settings)
        updated = PluginRecord.from_dict({**record.to_dict(), "settings": settings})
        reg.records[plugin_id] = updated

        # NO VALUES AND NO KEY NAMES. Setting values are operator config (a webhook URL, a project path, an
        # account id), and the key names of a user's own card ARE content - "Anna's birthday" is a field name
        # of a corvin-plugin-from-idea card. The append-only chain keeps only how many keys there were and
        # whether the set of names changed (review A9). Review R2-9: the first fix stored an unsalted sha256 of
        # the sorted names - short field names are recovered from that with a word list, so no digest at all.
        # The plugin id itself (a slug of the card's title) stays in the event: it is the record's identity
        # across install/enable/disable/erase, and renaming it in the chain would break that link (ADR-2341).
        _audit(
            "plugin.config_changed",
            {
                "plugin_id": updated.full_id,
                "keys_count_before": len(old_keys),
                "keys_count_after": len(settings),
                "keys_changed": sorted(str(k) for k in old_keys) != sorted(str(k) for k in settings),
            },
            tenant_id=self.tenant_id,
        )
        return updated

    def disable(self, plugin_id: str) -> PluginRecord:
        """Disable a record.  Dependents that are still enabled block the change."""
        self._require_enabled("disable")
        with self._mutation() as reg:
            disabled = self._disable_locked(reg, plugin_id)
        self._sync_bridge_channel(disabled, "disable")
        return disabled

    def _disable_locked(self, reg: TenantRegistry, plugin_id: str) -> PluginRecord:
        record = reg.get(plugin_id)
        _refuse_mandatory(record, "disable", self.tenant_id)

        dependents = [
            r.plugin_id
            for r in reg.enabled_records()
            if r.plugin_id != plugin_id
            and any(d.plugin_id == plugin_id for d in r.parsed_dependencies())
        ]
        if dependents:
            _audit(
                "plugin.disable_denied",
                {
                    "plugin_id": record.full_id,
                    "reason": "enabled_dependents",
                    "dependents": sorted(dependents),
                },
                tenant_id=self.tenant_id,
            )
            raise PluginError(
                f"{plugin_id} is required by enabled plugin(s): {sorted(dependents)}"
            )

        disabled = record.with_enabled(False)
        reg.records[plugin_id] = disabled

        # Hot-unload (ADR-0124 Inv. 6): stop the plugin NOW rather than at the
        # next boot. `_deactivate` -> `registry.unregister()` already releases
        # the provider slot INSTANCE-CHECKED.
        #
        # This used to be followed by an unconditional `_detach_providers(
        # record.plugin_type)`, and that second call was a compliance hole with
        # a 200 on it: disabling any ordinary `audit_backend` plugin cleared the
        # slot held by a DIFFERENT, compliance-boot-layer plugin — the one whose
        # own disable correctly answers 403. Same effect, neighbouring request,
        # no audit record naming it. Clearing by TYPE cannot distinguish "the
        # plugin I am disabling" from "whoever happens to hold this slot", so
        # the type-wide call is gone and the instance-checked one in
        # `unregister()` is the only path.
        self._deactivate(record)

        _audit(
            "plugin.disabled", {"plugin_id": disabled.full_id}, tenant_id=self.tenant_id
        )
        self._sync_console_panel(disabled, "disable")
        self._sync_ide_surface(disabled, "disable")
        return disabled

    def uninstall(self, plugin_id: str, *, purge_state: bool = True) -> None:
        """Remove a record (and optionally its state dir).

        The audit trail is NEVER removed — it is immutable per GDPR Art. 30 and
        outlives the plugin (Marketplace-ADR open question #4, answered: no).
        """
        self._require_enabled("uninstall")
        with self._mutation() as reg:
            record = reg.get(plugin_id)
            self._uninstall_locked(reg, plugin_id, purge_state=purge_state)
        self._sync_bridge_channel(record, "uninstall")

    def _uninstall_locked(
        self, reg: TenantRegistry, plugin_id: str, *, purge_state: bool
    ) -> None:
        record = reg.get(plugin_id)
        _refuse_mandatory(record, "uninstall", self.tenant_id)
        if record.enabled:
            raise PluginError(f"{plugin_id} is enabled; disable it before uninstalling")

        # A record can only be uninstalled while disabled, but a stale runtime
        # registration (enabled at boot, disabled in a previous process) would
        # otherwise outlive the record.
        self._deactivate(record)
        del reg.records[plugin_id]

        purged = False
        if purge_state:
            state = instance_dir(
                plugin_id,
                tenant_id=self.tenant_id,
                corvin_home_path=self.corvin_home_path,
            )
            if state.is_dir():
                import shutil

                shutil.rmtree(state, ignore_errors=True)
                purged = not state.exists()

        _audit(
            "plugin.uninstalled",
            {
                "plugin_id": record.full_id,
                "state_purged": purged,
                "audit_retained": True,
            },
            tenant_id=self.tenant_id,
        )
        self._sync_console_panel(record, "uninstall")
        self._sync_ide_surface(record, "uninstall")


#: First-party plugins that are part of CorvinOS: installed on every boot, never disabled or uninstalled.
#: Child Safety protects nobody until a parent sets it up; removing it must not be a way around that setup.
MANDATORY_PLUGINS = frozenset({"child_safety"})


def _refuse_mandatory(record: PluginRecord, action: str, tenant_id: str) -> None:
    if record.plugin_id not in MANDATORY_PLUGINS or record.origin is PluginOrigin.COMMUNITY:
        return
    _audit(f"plugin.{action}_denied", {"plugin_id": record.full_id, "reason": "mandatory"}, tenant_id=tenant_id)
    raise PluginDisableRefused(f"{record.plugin_id} is part of CorvinOS and cannot be switched off or removed")


# ── App-bound channels (ADR-2333) ───────────────────────────────────────────

#: Suspension reasons a re-enable (or the boot reconcile) undoes. A binding the
#: bridge suspended for handler failures stays suspended until the operator acts.
_RESUMABLE_REASONS = frozenset({"plugin_disabled", "orphaned"})


def _channel_bindings():
    import core.channel_bindings as cb  # noqa: PLC0415 — lazy: core/ is optional for this package

    return cb


_BRIDGE_SYNC_POOL = None
_BRIDGE_SYNC_POOL_LOCK = threading.Lock()


def _bridge_sync_pool():
    """One long-lived worker for bridge-channel syncs started from an event loop (order kept, no thread per request)."""
    global _BRIDGE_SYNC_POOL
    with _BRIDGE_SYNC_POOL_LOCK:
        if _BRIDGE_SYNC_POOL is None:
            from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
            _BRIDGE_SYNC_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bridge-channel-sync")
        return _BRIDGE_SYNC_POOL


def sync_bridge_channel(record: PluginRecord, action: str, *, tenant_id: str) -> None:
    """Apply one lifecycle transition of ``record`` to the binding registry.

    ``enable``/``update``: ask the plugin which chat it serves (``describe``),
    ``claim`` it (idempotent per owner; a fresh chat is ``active``, any other
    ``pending``), resume a binding suspended by an earlier disable, and release
    this plugin's bindings for any OTHER chat (the declaration moved).
    ``disable``: remember each status (``mark_was``), then suspend.
    ``uninstall``: release. Raises whatever the registry raises; callers decide.
    Audit: ``audit=None`` — the registry writes through its own audit-first
    writer; this module's ``_audit`` swallows failures, which would let a
    binding change land unrecorded.
    """
    cb = _channel_bindings()
    pid = record.plugin_id
    if action in ("enable", "update"):
        decl = record.bridge_channel
        if not decl:
            # the (new) version declares no channel: release whatever this plugin still holds - also on enable, for a
            # version that was updated while disabled (its old binding would otherwise stay suspended forever)
            if any(b["plugin_id"] == pid for b in cb.list_bindings(tenant_id)):
                cb.release(tenant_id, plugin_id=pid, reason="declaration_removed")
            return
        desc = cb.describe(decl, tenant_id)
        binding = cb.claim(
            tenant_id, plugin_id=pid, decl=decl, chat_id=desc["chat_id"],
            notices=desc.get("notices"), claimed_by="plugin_manifest",
        )
        for other in cb.list_bindings(tenant_id):
            if other["plugin_id"] == pid and other["binding_id"] != binding["binding_id"]:
                cb.release(tenant_id, binding_id=other["binding_id"], reason="superseded")
        if binding.get("status") == "suspended" and binding.get("reason") in _RESUMABLE_REASONS:
            cb.resume(tenant_id, plugin_id=pid)
    elif action == "disable":
        if not any(b["plugin_id"] == pid for b in cb.list_bindings(tenant_id)):
            return
        cb.mark_was(tenant_id, pid)
        cb.suspend(tenant_id, plugin_id=pid, reason="plugin_disabled")
    elif action == "uninstall":
        if any(b["plugin_id"] == pid for b in cb.list_bindings(tenant_id)):
            cb.release(tenant_id, plugin_id=pid, reason="plugin_uninstalled")
    else:
        raise ValueError(f"unknown bridge channel action {action!r}")


def reconcile_bridge_channels(records: Any, *, tenant_id: str) -> None:
    """Boot reconcile (ADR-2333 Decision 2): declared vs registered.

    Every ENABLED record with a ``bridge_channel`` gets the enable sync (claim is
    idempotent per owner, so a restart never duplicates a binding); every
    binding whose plugin has no enabled record with a declaration is suspended
    (``reason="orphaned"``). Best-effort per step; never raises.
    """
    declared: set[str] = set()
    for record in records:
        if not (getattr(record, "enabled", False) and getattr(record, "bridge_channel", None)):
            continue
        declared.add(record.plugin_id)
        try:
            sync_bridge_channel(record, "enable", tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001 — one plugin's binding never blocks boot
            log.error(
                "bridge channel reconcile failed for %r (%s)",
                record.plugin_id, type(exc).__name__,
            )
    try:
        cb = _channel_bindings()
        orphaned = {b["plugin_id"] for b in cb.list_bindings(tenant_id)
                    if b["plugin_id"] not in declared and b["status"] != "suspended"}
        for pid in sorted(orphaned):
            cb.mark_was(tenant_id, pid)   # a later re-enable restores THIS status, never a stale one
            cb.suspend(tenant_id, plugin_id=pid, reason="orphaned")
    except Exception as exc:  # noqa: BLE001
        log.error("bridge channel orphan sweep failed (%s)", type(exc).__name__)


#: Every plugin_type that owns a provider slot, mapped to its module name.
#: An earlier version listed four, so unloading a recall/router/summary/
#: notification plugin left the registry pointing at the torn-down object and the
#: next call went into a closed handle. Keep this in step with ``providers/`` —
#: a new provider module (ADR-0599 added ``context_retriever``) must be mapped
#: here too, or its plugins leak their slot on unload.
_PROVIDER_MODULES: Dict[str, str] = {
    "audit_backend": "audit_backend",
    "user_backend": "user_backend",
    "stt_provider": "stt_provider",
    "data_connector": "data_connector",
    "recall_backend": "recall_backend",
    "summary_provider": "summary_provider",
    "notification_backend": "notification_backend",
    "context_retriever": "context_retriever",  # ADR-0599
}


def _detach_providers(plugin_type: str, instance: object = None) -> None:
    """Release the provider slot a plugin of this type may hold.

    With ``instance`` given the detach is **instance-checked**: the slot is only
    released when it still points at that very object. Clearing by type alone
    evicts whatever is installed, which is wrong as soon as a second plugin of
    the same type took the slot over — the survivor would keep believing it is
    active while calls went to the bundled default.

    Without ``instance`` (the operator-disable path, which knows the type but not
    the object) the slot is cleared unconditionally, as before.
    """
    module_name = _PROVIDER_MODULES.get(plugin_type)
    if module_name is None:
        return
    try:
        from importlib import import_module

        module = import_module(f".providers.{module_name}", package=__package__)
        if instance is not None:
            module.clear_if_active(instance)
        else:
            module.clear()
    except Exception as exc:  # noqa: BLE001
        log.error("failed to detach %s provider (%s)", plugin_type, type(exc).__name__)


__all__ = [
    "ConsentRequired",
    "LifecycleDisabled",
    "PluginLifecycle",
    "REGISTRY_SCHEMA_VERSION",
    "RegistryCorrupt",
    "TenantRegistry",
    "UpdateRefused",
    "forget_plugin_modules",
    "instance_dir",
    "update_escalations",
    "version_is_newer",
    "registry_path",
]
