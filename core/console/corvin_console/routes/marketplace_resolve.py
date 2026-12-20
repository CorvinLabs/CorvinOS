"""Resolve a marketplace index-id to a local builtin plugin directory + manifest.

The console marketplace index (``corvin_operator/marketplace/index/plugins.json``,
ADR-0511) identifies a plugin as ``plugin:<tier>-<category>-<name>`` — e.g.
``plugin:buildin-memory-semantic_context_retriever``. The plugin's SOURCE lives
in the Corvin-Marketplace repo, not in CorvinOS (operator rule), one nested tree
per category: ``plugins/buildin/<category>/<name>/{plugin.yaml,provider.py}``.

The manifest's own ``plugin_id`` is a DIFFERENT string from the index-id — the
index directory-name convention uses underscores (``semantic_context_retriever``)
while the manifest id is hyphenated (``semantic-context-retriever``). This module
is the single place that bridges the two, so the install route can turn an index
id into a real ``PluginRecord`` and the mutation routes can turn it back into the
registry key.

**Security — origin is LOCATION-derived, never manifest-believed.** A record built
here is stamped ``origin=builtin`` only when the directory resolved under the
in-wheel ``core/plugins/buildin`` root, and ``origin=vetted`` when it resolved
under the Corvin-Marketplace checkout (``bootstrap.origin_for_plugin_dir``),
NOT because a manifest said so. A community plugin cannot mint itself ``builtin`` by
writing ``origin: builtin`` in its manifest: it never resolves under a buildin root,
and the index tier is checked independently. A resolved candidate that escapes its
root (path traversal) is refused.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Tuple

# corvin_plugins lives outside the console package; import it the same guarded,
# path-appended way routes/plugins.py does (append, never insert(0)).
try:
    _core_plugins = Path(__file__).resolve().parents[3] / "plugins"
    if (_core_plugins / "corvin_plugins").is_dir() and str(_core_plugins) not in sys.path:
        sys.path.append(str(_core_plugins))
    from corvin_plugins import bootstrap as _bootstrap  # type: ignore[import-not-found]
    from corvin_plugins.manifest import (  # type: ignore[import-not-found]
        BootLayer,
        Locality,
        NetworkEgress,
        PIIRisk,
        PluginOrigin,
        PluginRecord,
    )
    from corvin_plugins.validation import (  # type: ignore[import-not-found]
        validate_manifest_file,
    )
    _AVAILABLE = True
except ImportError:  # pragma: no cover - stripped install without core/plugins
    _AVAILABLE = False


class MarketplaceResolveError(Exception):
    """The index-id could not be resolved to a local builtin plugin directory."""


_log = logging.getLogger(__name__)


def available() -> bool:
    return _AVAILABLE


def parse_index_id(index_id: str) -> Tuple[str, str, str] | None:
    """``plugin:<tier>-<category>-<name>`` → ``(tier, category, name)``.

    The only ``-`` separators are the two after the ``plugin:`` prefix — tier,
    category and name each use underscores internally (``security_compliance``,
    ``semantic_context_retriever``), so two left-splits recover the parts. Returns
    ``None`` for anything not shaped like a plugin index-id.
    """
    if not isinstance(index_id, str) or not index_id.startswith("plugin:"):
        return None
    body = index_id[len("plugin:"):]
    parts = body.split("-", 2)
    if len(parts) != 3 or not all(parts):
        return None
    tier, category, name = parts
    return tier, category, name


def _plugins_roots() -> list[Path]:
    """Trusted ``.../plugins`` roots under which a ``<tier>/<category>/<name>``
    builtin directory may live: the marketplace checkout first (operator rule),
    then the in-wheel ``core/plugins/buildin`` parent as a fallback."""
    roots: list[Path] = []
    # bootstrap._marketplace_root() -> ``.../plugins/buildin``; its parent is the
    # ``.../plugins`` root the index-id's tier segment expands under.
    try:
        roots.append(_bootstrap._marketplace_root().parent)
    except Exception:  # noqa: BLE001
        pass
    try:
        roots.append(_bootstrap._BUILTIN_ROOT.parent)  # core/plugins
    except Exception:  # noqa: BLE001
        pass
    return roots


class PrivateIdCollision(MarketplaceResolveError):
    """A private plugin declares the plugin_id of a marketplace/builtin plugin (ADR-2331) - never installable."""


def _private_roots() -> list[Path]:
    """The operator's private plugin sources (ADR-2331), searched AFTER every trusted root."""
    try:
        return list(_bootstrap.private_plugin_roots())
    except Exception:  # noqa: BLE001 - no private source is the safe answer
        return []


def _trusted_plugin_ids() -> set[str]:
    """Every plugin_id declared under the trusted roots - a private plugin may not reuse one (ADR-2331)."""
    ids: set[str] = set()
    for root in _plugins_roots():
        for d in _bootstrap._builtin_plugin_dirs(root):
            # The recursive walk also reaches files that are not load manifests - e.g. the project_templates
            # plugin ships `src/fragments/.../plugin.yaml` with `{{project.id}}` placeholders, which is not valid
            # YAML. Such a file declares no plugin id, so it is skipped; raising here turned every private install
            # on a fresh install into a 500.
            try:
                m = _bootstrap.load_from_manifest_safe(d / "plugin.yaml")
            except Exception as exc:  # noqa: BLE001 - an unreadable file declares no id
                _log.warning("ignoring unreadable manifest %s while collecting trusted plugin ids: %s",
                             d / "plugin.yaml", type(exc).__name__)
                continue
            if isinstance(m, dict) and m.get("plugin_id"):
                ids.add(str(m["plugin_id"]))
    return ids


#: Tiers whose source lives in the Corvin-Marketplace checkout and may be
#: installed from it. ``buildin`` resolves to origin ``vetted``, ``contributor``
#: to ``community`` (bootstrap.origin_for_plugin_dir — location-derived, the
#: manifest's own ``origin:`` line is never believed). Until 2026-09-20 only
#: ``buildin`` resolved and the index's contributor entries could never be
#: installed (ADR-0892 amendment; ADR-0643 scoped local install to builtin).
_LOCAL_TIERS = frozenset({"buildin", "contributor"})


def resolve_builtin_dir(index_id: str) -> Path:
    """Return the local directory for a ``buildin``-tier index-id.

    Raises :class:`MarketplaceResolveError` when the id is not a builtin, cannot
    be found under any trusted root, or would resolve outside its root.
    """
    if not _AVAILABLE:
        raise MarketplaceResolveError("plugin subsystem unavailable in this installation")
    parsed = parse_index_id(index_id)
    if parsed is None:
        raise MarketplaceResolveError(f"{index_id!r} is not a marketplace plugin id")
    tier, category, name = parsed
    if tier not in _LOCAL_TIERS:
        raise MarketplaceResolveError(
            f"{index_id!r} is tier {tier!r}; only {sorted(_LOCAL_TIERS)} install from "
            f"the marketplace checkout (remote download is out of scope)"
        )

    def _find() -> Path | None:
        for root in _plugins_roots():
            resolved_root = root.resolve(strict=False)
            candidate = (root / tier / category / name)
            resolved = candidate.resolve(strict=False)
            # Containment guard: even a crafted category/name may not escape the root.
            if resolved_root not in resolved.parents:
                continue
            if (resolved / "plugin.yaml").is_file():
                return resolved
        return None

    found = _find()
    if found is not None:
        return found
    private = _find_private(tier, category, name)
    if private is not None:
        return private
    # A fresh install has no sibling Corvin-Marketplace checkout yet (operator
    # rule: plugin source lives there, not in CorvinOS) — try a one-shot GitHub
    # sync (bootstrap.ensure_marketplace_source) before giving up, the same way
    # routes/marketplace.py's index loader already falls back to GitHub for the
    # metadata JSON. A no-op if a checkout/override already exists or a sync
    # already ran recently.
    _bootstrap.ensure_marketplace_source()
    found = _find()
    if found is not None:
        return found
    raise MarketplaceResolveError(
        # Name the tier the id actually carries. This message said "buildin"
        # unconditionally, so a contributor plugin missing its plugin.yaml sent
        # the reader to a path that never existed for it.
        f"no local source for {index_id!r} "
        f"(expected {tier}/{category}/{name}/plugin.yaml under the marketplace checkout)"
    )


def _find_private(tier: str, category: str, name: str) -> Path | None:
    """ADR-2331: the same ``<tier>/<category>/<name>`` layout under a private root, contained, and never a plugin_id a
    trusted root already declares (a private copy cannot replace a marketplace or builtin plugin)."""
    for root in _private_roots():
        candidate = (root / tier / category / name).resolve(strict=False)
        if root not in candidate.parents or not (candidate / "plugin.yaml").is_file():
            continue
        manifest = _bootstrap.load_from_manifest_safe(candidate / "plugin.yaml")
        pid = str(manifest.get("plugin_id") or "") if isinstance(manifest, dict) else ""
        if pid and pid in _trusted_plugin_ids():
            raise PrivateIdCollision(
                f"private plugin {pid!r} reuses the id of a marketplace or builtin plugin; rename it")
        return candidate
    return None


def is_private_source(index_id: str) -> bool:
    """True when ``index_id`` resolves to a directory under an operator-configured private root (ADR-2331).

    The marketplace index is the install allowlist for marketplace plugins; for a private plugin the private root the
    operator configured is that allowlist. Anything that does not resolve there stays bound to the index."""
    try:
        d = resolve_builtin_dir(index_id)
    except PrivateIdCollision:
        raise
    except MarketplaceResolveError:
        return False
    return any(r in d.parents for r in _private_roots())


def load_manifest(index_id: str) -> Tuple[Path, dict]:
    """Resolve the directory and read its ``plugin.yaml`` into a dict."""
    plugin_dir = resolve_builtin_dir(index_id)
    manifest = _bootstrap.load_from_manifest_safe(plugin_dir / "plugin.yaml")
    if not isinstance(manifest, dict) or not manifest.get("plugin_id"):
        raise MarketplaceResolveError(
            f"{index_id!r}: plugin.yaml has no plugin_id"
        )
    return plugin_dir, manifest


def manifest_plugin_id(index_id: str) -> str:
    """The registry key for a builtin index-id (the manifest's own plugin_id).

    Bridges the index/manifest id divergence for the mutation routes: an index-id
    is resolved to the hyphenated manifest id the registry stores under; a value
    that is already a plain plugin_id (no ``plugin:`` prefix) is returned as-is.
    """
    if not (isinstance(index_id, str) and index_id.startswith("plugin:")):
        return index_id
    _dir, manifest = load_manifest(index_id)
    return str(manifest["plugin_id"])


def validate_builtin_manifest(plugin_dir: Path):
    """Run the ADR-0247 manifest gate on a resolved builtin dir (not bypassed)."""
    return validate_manifest_file(plugin_dir / "plugin.yaml")


def record_from_manifest(manifest: dict, *, plugin_dir: Path) -> "PluginRecord":
    """Project a builtin plugin.yaml manifest onto a ``PluginRecord``.

    ``origin`` is LOCATION-derived through ``bootstrap.origin_for_plugin_dir``:
    ``builtin`` only when ``plugin_dir`` resolved under the in-wheel
    ``core/plugins/buildin`` root, ``vetted`` for the Corvin-Marketplace checkout
    (maintainer-reviewed source that does not ship with CorvinOS). The manifest's
    own ``origin:`` line is never believed. ``boot_layer`` is forced to
    ``installed``: an operator-installed plugin lands there regardless of what
    the manifest declares (a tenant registry may only express bundled/installed).
    """
    plugin_id = str(manifest["plugin_id"])
    origin, _source = _bootstrap.origin_for_plugin_dir(plugin_dir)
    ide_surface, surface_loops = _declared_ide_surface(manifest, plugin_dir)
    return PluginRecord(
        plugin_id=plugin_id,
        version=str(manifest.get("version", "0.0.0")),
        display_name=str(manifest.get("display_name") or plugin_id),
        # No silent "generic": a manifest without plugin_type fails the ADR-0247
        # gate before this point, and PluginRecord rejects an unknown type.
        plugin_type=str(manifest.get("plugin_type") or ""),
        origin=PluginOrigin(origin),
        boot_layer=BootLayer.INSTALLED,
        pii_risk=PIIRisk(str(manifest.get("pii_risk", "low"))),
        requires_consent=bool(manifest.get("requires_consent", False)),
        audit_required=bool(manifest.get("audit_required", True)),
        locality=Locality(str(manifest.get("locality", "unknown"))),
        network_egress=NetworkEgress(str(manifest.get("network_egress", "external"))),
        egress_hosts=list(manifest.get("egress_hosts") or []),
        dependencies=list(manifest.get("dependencies") or []),
        settings=_settings_defaults(manifest.get("settings_schema") or {}),
        settings_schema=dict(manifest.get("settings_schema") or {}),
        class_path=manifest.get("class_path"),
        # The plugin's console panel (label/route/icon/group/element) — the
        # lifecycle registers it on enable, hides it on disable and removes it
        # on uninstall (state.PluginLifecycle._sync_console_panel). Was dropped
        # by this projection until 2026-09-20, so no marketplace-installed
        # plugin could ever put a panel in the sidebar.
        console_panel=dict(manifest["console_panel"]) if isinstance(manifest.get("console_panel"), dict) else None,
        # Learning loops the plugin declares (ADR-0906): only entries that pass the schema reach the
        # registry, so a malformed declaration costs the plugin its loop, never the install.
        learning_loops=_declared_learning_loops(manifest) or surface_loops,
        # The chat the plugin owns (ADR-2333 app-bound channel), validated against
        # the plugin directory; an invalid declaration costs the channel, never the install.
        bridge_channel=_declared_bridge_channel(manifest, plugin_dir),
        # The plugin's own IDE window (ADR-2365): the manifest's `ide_surface`, or - for a `surface` plugin - the
        # window of its corvin.surface file (ADR-2366). PluginLifecycle.install validates it against the origin.
        ide_surface=ide_surface,
    )


def _declared_ide_surface(manifest: dict, plugin_dir: Path) -> tuple:
    """``(ide_surface, learning_loops_for_it)``. A ``surface`` plugin's file goes through the same checker as a
    file import; a refused file refuses the install (raised: the caller reports "invalid manifest")."""
    if str(manifest.get("plugin_type") or "") != "surface":
        decl = manifest.get("ide_surface")
        return (dict(decl) if isinstance(decl, dict) else None), []
    from corvin_plugins import surface_pack  # noqa: PLC0415

    name = str(manifest.get("surface_file") or "")
    path = (plugin_dir / name).resolve()
    if not name.endswith(surface_pack.FILE_SUFFIX) or path.parent != plugin_dir.resolve() or not path.is_file():
        raise ValueError(f"a surface plugin names its *{surface_pack.FILE_SUFFIX} file in surface_file")
    doc, errors, _sha = surface_pack.check(path.read_bytes())
    if doc is None:
        raise ValueError("the corvin.surface file was refused: " + "; ".join(errors[:5]))
    record = surface_pack.record_from_pack(doc, plugin_id=str(manifest["plugin_id"]))
    return record.ide_surface, record.learning_loops


def _declared_bridge_channel(manifest: dict, plugin_dir: Path) -> dict | None:
    """The manifest's ``bridge_channel``, normalised by ``core.channel_bindings.validate_declaration``,
    or None when absent or invalid (logged, dropped)."""
    decl = manifest.get("bridge_channel")
    if decl is None:
        return None
    try:
        from core.channel_bindings import BindingError, validate_declaration
    except ImportError:  # pragma: no cover - stripped install without core/channel_bindings
        _log.warning("plugin %s: bridge_channel declared but channel bindings are unavailable; dropped",
                     manifest.get("plugin_id"))
        return None
    try:
        return validate_declaration(decl, plugin_dir)
    except BindingError as exc:
        _log.warning("plugin %s: bridge_channel dropped (%s)", manifest.get("plugin_id"), exc)
        return None


def _declared_learning_loops(manifest: dict) -> list[dict]:
    """The manifest's ``learning_loops`` that validate, as plain dicts (``[]`` when none or all invalid)."""
    from core.plugins.validators.learning_loop_validator import extract_learning_loops_from_manifest

    valid, warnings = extract_learning_loops_from_manifest(manifest)
    for warning in warnings:
        _log.warning("plugin %s: %s", manifest.get("plugin_id"), warning)
    return [loop.model_dump(mode="json") for loop in valid]


def _settings_defaults(schema: dict) -> dict:
    """Initial ``settings`` from the schema's per-property ``default`` values,
    so a freshly installed plugin's settings form starts from what the author
    declared instead of an empty object."""
    props = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(props, dict):
        return {}
    return {k: v["default"] for k, v in props.items() if isinstance(v, dict) and "default" in v}
