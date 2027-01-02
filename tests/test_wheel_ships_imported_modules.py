"""pyproject.toml keeps ``test_*.py`` and ``tests/`` out of the wheel. Production code that lives under such a name is
missing in every pip installation, and the console then does not start (found 2027-01-02)."""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
IMPORT = re.compile(r"^\s*from\s+([.\w]*?)\.?(test_\w+)\s+import\s", re.M)


def test_no_production_module_is_named_like_a_test():
    broken, seen = [], 0
    for path in (REPO / "core").rglob("*.py"):
        parts = path.relative_to(REPO).parts
        if {"tests", "node_modules"} & set(parts) or path.name.startswith("test_") or path.name == "conftest.py":
            continue
        seen += 1
        for package, module in IMPORT.findall(path.read_text(encoding="utf-8", errors="replace")):
            dots = len(package) - len(package.lstrip("."))
            base = path.parents[max(dots, 1) - 1] if dots or not package else REPO
            if (base.joinpath(*[p for p in package.strip(".").split(".") if p]) / f"{module}.py").is_file():
                broken.append(f"{path.relative_to(REPO)} -> {module}")
    assert seen > 500, "the scan did not reach core/"
    assert broken == []
