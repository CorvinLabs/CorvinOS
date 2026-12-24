#!/usr/bin/env python3
"""Counts the integration categories claimed on the website's integrations page
against real source-of-truth lists in the CorvinOS code. Run from the repo root.

Verified against a real registry/list:
  - engines           -> corvin_operator/bridges/shared/engine_registry.py _ENGINE_BUILDERS keys
  - model providers    -> corvin_operator/bundle/config-templates/engine_model_registry.yaml "providers" keys
  - chat apps          -> corvin_operator/bridges/bridge_manager.py _CHANNELS

NOT independently verified against a single source-of-truth list in this pass
(see gaps.md): data sources, MCP servers, editors (editors are just the 2
marketplace listings, trivially correct by inspection, not scripted).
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


def main() -> int:
    engines = count_engines()
    providers = count_providers()
    chat_apps = count_chat_apps()
    print(f"engines ({len(engines)}): {engines}")
    print(f"model providers ({len(providers)}): {providers}")
    print(f"chat apps ({len(chat_apps)}): {chat_apps}")
    print()
    print("editors: 2 (VS Code Marketplace, JetBrains Marketplace) -- not scripted, 2 real listing URLs")
    print("data sources: NOT independently verified -- no single source-of-truth list found")
    print("              in core/console/corvin_console/routes/datahub_api.py or custom_provider.py")
    print("              in the time available for this pass. See gaps.md.")
    print("MCP servers: NOT independently verified -- corvin_operator/mcp_servers/ has no per-server")
    print("             catalog; console/corvin_console/routes/connectors.py exists but is a DIFFERENT,")
    print("             broader 'Connectors' registry (OAuth/API-key integrations incl. Gmail, Google")
    print("             Drive, Spotify, Notion, Slack -- not just MCP) that does NOT contain 'Fetch',")
    print("             'SQLite' or 'Corvin Batch' at all. See gaps.md.")
    print()
    verified_total = len(engines) + len(providers) + 2 + len(chat_apps)
    print(f"Verified subtotal (engines+providers+editors+chat apps): {verified_total}")
    print("Claimed site total was 38 (4+7+2+7+12+6). Data sources (12) and MCP servers (6) unverified"
          " -> claimed total NOT independently confirmable by this script.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
