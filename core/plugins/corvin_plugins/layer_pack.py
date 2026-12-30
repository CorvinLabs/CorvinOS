"""Layer plugins: a Marketplace plugin whose payload is an extension layer (T-0003).

A ``plugin_type: layer`` plugin is DATA for the existing Layer Extension API (``layer.yaml`` + hook scripts under the
tenant's ``extensions/<vendor.name>/``). Nothing about the enforcement changes: the layer is loaded, ordered and
deny-wins-merged by ``ExtensionRegistry`` exactly like a hand-installed one, and a core ``corvin.*`` layer can never
be shipped this way (``parse_manifest`` refuses the namespace).

What this module adds is only the install path the Marketplace was missing:

* ``check``      - validate the layer directory named by the plugin's ``layer_dir`` BEFORE anything is written;
* ``install``    - copy it into the tenant's ``extensions/`` and set/clear the ``.enabled`` marker;
* ``uninstall``  - remove it, after the plugin's declared guard allows it.

A layer that protects somebody (the Guardian layer) must not be removable by the person it protects, so a plugin may
declare ``layer_uninstall_guard: parent_confirmation``; the guard is looked up by name in ``GUARDS`` and fails CLOSED:
an unknown guard name, or a guard that raises, refuses the uninstall.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any, Callable

import yaml

_SHARED = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"


class LayerPackError(ValueError):
    """The layer directory is missing, malformed or outside the plugin directory - the install is refused."""


class LayerUninstallRefused(PermissionError):
    """A declared guard did not allow the uninstall (``code`` is the machine-readable reason)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _extension_registry():
    if str(_SHARED) not in sys.path:
        sys.path.insert(0, str(_SHARED))
    import extension_registry  # type: ignore[import-not-found]  # noqa: PLC0415
    return extension_registry


def check(plugin_dir: Path, manifest: dict) -> tuple[Path, str]:
    """``(layer source directory, layer name)`` for a layer plugin, or :class:`LayerPackError`.

    The layer directory must sit INSIDE the plugin directory (no ``..``, no symlink out) and its ``layer.yaml`` must
    pass the Layer Extension API's own manifest validation, so the namespace gate and the ``requires`` syntax are
    the same as for a hand-installed layer."""
    rel = str(manifest.get("layer_dir") or "")
    if not rel:
        raise LayerPackError("a layer plugin names its layer directory in layer_dir")
    root = plugin_dir.resolve()
    src = (root / rel).resolve()
    if src == root or root not in src.parents or not src.is_dir():
        raise LayerPackError("layer_dir must be a directory inside the plugin directory")
    manifest_file = src / "layer.yaml"
    if not manifest_file.is_file():
        raise LayerPackError("layer_dir has no layer.yaml")
    try:
        data = yaml.safe_load(manifest_file.read_text(encoding="utf-8")) or {}
        parsed = _extension_registry().parse_manifest(data, root=src)
    except Exception as exc:  # noqa: BLE001 - every parse/validation error is a refused install
        raise LayerPackError(f"layer.yaml was refused: {type(exc).__name__}: {exc}"[:300]) from exc
    for hook in getattr(parsed, "hooks", []) or []:
        script = (src / str(getattr(hook, "script", ""))).resolve()
        if src not in script.parents or not script.is_file():
            raise LayerPackError(f"hook script {getattr(hook, 'script', '')!r} is missing or outside the layer")
    return src, str(parsed.name)


def _dest(tenant_id: str, name: str) -> Path:
    from core.paths import tenant_home  # noqa: PLC0415
    return tenant_home(tenant_id) / "extensions" / name


def install(tenant_id: str, plugin_dir: Path, manifest: dict, *, enable: bool) -> str:
    """Install the layer for the tenant and return its name. Idempotent: an existing layer directory is kept (an
    update replaces it through ``replace=True`` semantics of a later change, never silently here)."""
    src, name = check(plugin_dir, manifest)
    dest = _dest(tenant_id, name)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns("__pycache__", "tests", ".enabled"))
    marker = dest / ".enabled"
    if enable:
        marker.write_text("1", encoding="utf-8")
    elif marker.exists():
        marker.unlink()
    return name


def set_enabled(tenant_id: str, plugin_dir: Path, manifest: dict, enabled: bool) -> str:
    """Flip the ``.enabled`` marker of an installed layer (the lifecycle's enable/disable for a layer plugin)."""
    _src, name = check(plugin_dir, manifest)
    dest = _dest(tenant_id, name)
    if not dest.is_dir():
        raise LayerPackError("the layer is not installed")
    marker = dest / ".enabled"
    if enabled:
        marker.write_text("1", encoding="utf-8")
    elif marker.exists():
        marker.unlink()
    return name


# ---- uninstall guards ---------------------------------------------------------------------------------
def _parent_confirmation(tenant_id: str, request: dict[str, Any]) -> None:
    """Child Safety: while protection is ON the layer leaves only with a valid parent session token."""
    from core.child_safety import service  # noqa: PLC0415

    status = service.status(tenant_id)
    if not (status.get("configured") and status.get("enabled")):
        return
    if not service.verify_token(tenant_id, request.get("parent_token")):
        raise LayerUninstallRefused("parent_confirmation_required",
                                    "removing this protection layer needs the parent to log in first")


GUARDS: dict[str, Callable[[str, dict[str, Any]], None]] = {"parent_confirmation": _parent_confirmation}


def check_uninstall(tenant_id: str, manifest: dict, request: dict[str, Any] | None = None) -> None:
    """Raise :class:`LayerUninstallRefused` unless the plugin's declared guard allows the uninstall."""
    guard = str(manifest.get("layer_uninstall_guard") or "")
    if not guard:
        return
    fn = GUARDS.get(guard)
    if fn is None:
        raise LayerUninstallRefused("unknown_guard", f"unknown uninstall guard {guard!r} - refused (fail closed)")
    try:
        fn(tenant_id, request or {})
    except LayerUninstallRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - a guard that cannot decide refuses
        raise LayerUninstallRefused("guard_error", f"the uninstall guard failed: {type(exc).__name__}") from exc


def uninstall(tenant_id: str, plugin_dir: Path, manifest: dict) -> str | None:
    """Remove the installed layer directory; returns the layer name (None when nothing was installed)."""
    _src, name = check(plugin_dir, manifest)
    dest = _dest(tenant_id, name)
    if dest.is_dir():
        shutil.rmtree(dest)
        return name
    return None
