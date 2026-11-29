"""Test-only: an ALLOWING compute-quota stub for A2A worker mechanics tests.

The A2A worker refuses a spawn when the licence quota module is missing
(fail-closed, review 2026-11-27 B9). Tests about worker mechanics therefore
install this stub instead of poisoning the modules to None: it charges nothing
and never refuses. The stubs carry the real modules' ``__file__`` so the
worker's ADR-0144 shadow check (module origin) still runs unmodified.
Never imported by production code (excluded from the wheel by name pattern:
it is only imported from test_* files).
"""
from __future__ import annotations

import sys
import types
from pathlib import Path

_LIC = Path(__file__).resolve().parents[2] / "license"


def install() -> dict[str, object | None]:
    saved = {n: sys.modules.get(n) for n in ("license.compute_quota", "license.limits")}
    cq = types.ModuleType("license.compute_quota")
    cq.__file__ = str(_LIC / "compute_quota.py")
    cq.increment_and_check = lambda *a, **k: None  # type: ignore[attr-defined]
    cq.peek_exhausted = lambda *a, **k: False  # type: ignore[attr-defined]
    cq.refund_one = lambda *a, **k: None  # type: ignore[attr-defined]
    lim = types.ModuleType("license.limits")
    lim.__file__ = str(_LIC / "limits.py")

    class LicenseLimitError(Exception):
        pass

    lim.LicenseLimitError = LicenseLimitError  # type: ignore[attr-defined]
    sys.modules["license.compute_quota"] = cq
    sys.modules["license.limits"] = lim
    return saved


def restore(saved: dict[str, object | None]) -> None:
    for name, mod in saved.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod
