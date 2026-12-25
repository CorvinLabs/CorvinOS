#!/usr/bin/env python3
"""Reports the line count and last line's hash of the REAL production audit
chain for tenant _default, using the canonical resolver (not a hand-typed
path). Run before/after a benchmark probe to detect any leak into live state.
"""
import hashlib
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO / "corvin_operator" / "bridges" / "shared"))
from paths import tenant_audit_chain  # noqa: E402

p = tenant_audit_chain("_default")
print("chain path:", p)
if not p.is_file():
    print("line count: 0 (file does not exist)")
    sys.exit(0)
lines = p.read_text(encoding="utf-8").splitlines()
print("line count:", len(lines))
if lines:
    print("last line sha256:", hashlib.sha256(lines[-1].encode()).hexdigest())
