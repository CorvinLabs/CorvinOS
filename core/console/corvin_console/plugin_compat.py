"""Which CorvinOS a marketplace plugin needs.

A plugin whose page, routes and hooks ship with the console (Child Safety is one) is only usable on a CorvinOS
that contains them. Its manifest names the first such release in ``requires_corvinos`` (``">=2.1.0"``); an
installation older than that refuses the plugin with a plain message instead of showing a sidebar entry with
nothing behind it. Only ``>=`` is understood; anything else in the field is refused (fail closed).
"""
from __future__ import annotations

import re
from typing import Any, Mapping

_SPEC = re.compile(r"^\s*>=\s*(\d+(?:\.\d+){0,2})\s*$")
_NUM = re.compile(r"^(\d+(?:\.\d+){0,2})")


def _tuple(v: str) -> tuple[int, int, int] | None:
    m = _NUM.match(str(v).strip())
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    return tuple((parts + [0, 0, 0])[:3])  # type: ignore[return-value]


def running_version() -> str:
    from . import __version__
    return __version__


def unmet(manifest: Mapping[str, Any], running: str | None = None) -> str | None:
    """The reason this CorvinOS cannot take the plugin, or None when it can (or the manifest asks nothing).

    A running version that cannot be read (a bare checkout reports ``0.0.0+unknown``) is not a reason to refuse:
    the check only blocks when it can positively tell the installation is too old.
    """
    spec = manifest.get("requires_corvinos")
    if spec in (None, ""):
        return None
    m = _SPEC.match(str(spec))
    need = _tuple(m.group(1)) if m else None
    if need is None:
        return f"the plugin's requires_corvinos {str(spec)[:40]!r} is not understood (use \">=2.1.0\")"
    have_s = running_version() if running is None else running
    if have_s.startswith("0.0.0"):
        return None
    have = _tuple(have_s)
    if have is not None and have < need:
        return (f"this plugin needs CorvinOS {m.group(1)} or newer; this installation is {have_s}. "
                "Update CorvinOS first.")
    return None
