#!/usr/bin/env python3
"""Counts the integration categories claimed on the website's integrations page
against real source-of-truth lists in the CorvinOS code. Run from the repo root.

Verified against a real registry/list:
  - engines        -> corvin_operator/bridges/shared/engine_registry.py _ENGINE_BUILDERS keys
  - model providers -> corvin_operator/bundle/config-templates/engine_model_registry.yaml "providers" keys
  - chat apps       -> corvin_operator/bridges/bridge_manager.py _CHANNELS
  - data sources    -> core/compute/corvin_compute/fabric/datasources/builtin/*.py,
                       excluding __init__.py and local_file.py (local_file is a bonus 13th file,
                       not one of the 12 named data sources)
  - MCP servers     -> corvin_operator/mcp_manager/mcp_manager/builtin_manifests/*.json
                       (NOT core/console/corvin_console/routes/connectors.py -- that is a
                       broader, different "Connectors" registry of OAuth/API-key integrations
                       incl. Gmail, Google Drive, Spotify, Notion, Slack; it is not the MCP
                       manifest catalog and does not contain Fetch/SQLite/Corvin Batch at all)

NOT independently verified against a single source-of-truth list in this pass
(see gaps.md): editors (just the 2 marketplace listings, trivially correct by
inspection, not scripted).
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "corvin_operator" / "bridges" / "shared"))


def count_engines() -> list[str]:
    src = (ROOT / "corvin_operator/bridges/shared/engine_registry.py").read_text()
    import ast
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                and node.target.id == "_ENGINE_BUILDERS":
            return [k.value for k in node.value.keys]
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "_ENGINE_BUILDERS" for t in node.targets
        ):
            return [k.value for k in node.value.keys]
    raise RuntimeError("_ENGINE_BUILDERS not found")


def count_providers() -> list[str]:
    import yaml
    d = yaml.safe_load((ROOT / "corvin_operator/bundle/config-templates/engine_model_registry.yaml").read_text())
    return list((d.get("providers") or {}).keys())


def count_chat_apps() -> list[str]:
    src = (ROOT / "corvin_operator/bridges/bridge_manager.py").read_text()
    import re
    m = re.search(r'_CHANNELS\s*=\s*\[([^\]]+)\]', src)
    assert m, "_CHANNELS list not found"
    return [c.strip().strip('"\'') for c in m.group(1).split(",")]


def count_data_sources() -> list[str]:
    d = ROOT / "core/compute/corvin_compute/fabric/datasources/builtin"
    names = sorted(p.stem for p in d.glob("*.py") if p.stem not in ("__init__", "local_file"))
    return names


def count_mcp_servers() -> list[str]:
    d = ROOT / "corvin_operator/mcp_manager/mcp_manager/builtin_manifests"
    return sorted(p.stem for p in d.glob("*.json"))


def main() -> int:
    engines = count_engines()
    providers = count_providers()
    chat_apps = count_chat_apps()
    data_sources = count_data_sources()
    mcp_servers = count_mcp_servers()

    print(f"engines ({len(engines)}): {engines}")
    print(f"model providers ({len(providers)}): {providers}")
    print(f"chat apps ({len(chat_apps)}): {chat_apps}")
    print(f"data sources ({len(data_sources)}): {data_sources}")
    print(f"MCP servers ({len(mcp_servers)}): {mcp_servers}")
    print()
    print("editors: 2 (VS Code Marketplace, JetBrains Marketplace) -- not scripted, 2 real listing URLs")
    print()

    total = len(engines) + len(providers) + 2 + len(chat_apps) + len(data_sources) + len(mcp_servers)
    print(f"Verified total (engines+providers+editors+chat apps+data sources+MCP servers): {total}")
    print("Claimed site total was 38 (4+7+2+7+12+6).",
          "MATCH" if total == 38 else "MISMATCH")
    return 0 if total == 38 else 1


if __name__ == "__main__":
    sys.exit(main())
