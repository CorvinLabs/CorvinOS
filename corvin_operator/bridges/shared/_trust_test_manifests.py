"""Test-only: the bundled engine-trust manifests as operator overrides that have not expired.

The gate's mechanics (tier comparison, refusal text, audit events, drift ordering) do not depend on the
date. Read against the bundled files, four suites turned red together the day those expired and said nothing
about what they test. ``test_engine_trust.py`` § "Bundled manifests" alone checks the real dates, and stays
red until the engines are re-evaluated. Never imported by production code.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

_BUNDLE = Path(__file__).resolve().parent / "agents" / "trust"


def install_current(corvin_home: "Path | str") -> None:
    now = datetime.now(timezone.utc)
    target = Path(corvin_home) / "global" / "engine_trust"
    target.mkdir(parents=True, exist_ok=True)
    for f in sorted(_BUNDLE.glob("*.yaml")):
        body = yaml.safe_load(f.read_text(encoding="utf-8"))
        body["metadata"]["evaluated_at"] = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        body["metadata"]["valid_until"] = (now + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
        (target / f.name).write_text(yaml.safe_dump(body, sort_keys=False), encoding="utf-8")
