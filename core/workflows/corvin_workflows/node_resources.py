"""What a workflow step may touch. Deny by default: a node gets only what it declares.

``resources: [data, knowledge, ...]`` on an ``agent`` / ``fan_out`` node attaches the matching tools of
the OS servers (forge, skill-forge). Licence, data-classification, tenant and audit gates live in those
servers and apply unchanged. No resource gives a shell or host file access.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

_REPO = Path(__file__).resolve().parents[3]

# name -> (server, tools, private data?, what the designer and the operator are told)
RESOURCES: dict[str, tuple[str, tuple[str, ...], bool, str]] = {
    "web": ("builtin", ("WebSearch", "WebFetch"), False,
            "search the web and read public web pages or JSON APIs"),
    "data": ("forge", ("datasource_query",), True,
             "one read-only SELECT per call on a registered data source (Data Sources page)"),
    "knowledge": ("forge", ("rag_query",), True, "search the operator's knowledge base (RAG)"),
    "artifacts": ("forge", ("artifact_list", "artifact_search", "artifact_get"), True,
                  "read files earlier sessions produced"),
    "storage": ("forge", ("assistant.files", "assistant.sheet"), True,
                "the office storage: list files, build spreadsheets and charts"),
    "forge": ("forge", ("forge_tool", "forge_exec"), False,
              "write and run sandboxed Python tools (no network, no host files) for calculations"),
    "skills": ("skill-forge", ("skill_list", "skill_get", "skill_create"), True,
               "look up skills and create new ones (scope session; they earn wider scopes through grades)"),
}
RESOURCE_NODE_TYPES = ("agent", "fan_out")
RESOURCE_TIMEOUT_S = 300


def _names(node: dict[str, Any], key: str) -> list[str]:
    value = node.get(key)
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def spec_of(node: dict[str, Any]) -> dict[str, list[str]]:
    """The node's grant as plain lists; empty dict when it asks for nothing."""
    spec = {k: _names(node, k) for k in ("resources", "forge_tools", "skills", "tools")}
    return {k: v for k, v in spec.items() if v}


def check_graph(graph: list[dict[str, Any]]) -> str | None:
    """Reason the graph's grants are invalid, or None.

    A step that can reach the open web must not see private data, neither its own nor what an
    upstream step read: anything in its prompt could leave the machine in a URL. Workflow inputs and a human's
    reply are what the operator typed into this run; they are not covered.
    """
    by_id = {n.get("id"): n for n in graph}
    for n in graph:
        raw = n.get("resources")
        if raw is None:
            continue
        if not isinstance(raw, list) or not all(isinstance(r, str) for r in raw):
            return f"node {n.get('id')!r}: 'resources' must be a list of names"
        unknown = sorted(set(raw) - set(RESOURCES))
        if unknown:
            return f"node {n.get('id')!r}: unknown resource {unknown[0]!r} (known: {sorted(RESOURCES)})"
        if n.get("type", "agent") not in RESOURCE_NODE_TYPES:
            return f"node {n.get('id')!r}: only agent and fan_out steps take 'resources'"

    def private(node: dict[str, Any]) -> bool:
        return node.get("type") == "peer_agent" or any(_names(node, k) for k in ("tools", "forge_tools", "skills")) or any(
            RESOURCES.get(r, ("", (), False, ""))[2] for r in _names(node, "resources"))

    for n in graph:
        if "web" not in _names(n, "resources") and n.get("type") != "fetch":
            continue
        seen: set[str] = set()
        stack = [n.get("id")]
        while stack:
            nid = stack.pop()
            if nid in seen or nid not in by_id:
                continue
            seen.add(nid)
            if private(by_id[nid]):
                return (f"node {n.get('id')!r}: 'web' may not see private data, but node {nid!r} reads it "
                        "(data, knowledge, storage, artifacts, skills or a connector)")
            stack.extend(by_id[nid].get("depends_on") or [])
    return None


def cli_name(server: str, tool: str) -> str:
    return f"mcp__{server}__" + re.sub(r"[^A-Za-z0-9_-]", "_", tool)


def new_trial_root(tenant_id: str) -> Path:
    """An empty tool registry for one trial run (inside the tenant, so its audit records reach the tenant's chain)."""
    import secrets  # noqa: PLC0415
    import shutil  # noqa: PLC0415

    forge_dir = _REPO / "corvin_operator" / "forge"
    if str(forge_dir) not in sys.path:
        sys.path.insert(0, str(forge_dir))
    from forge import paths as forge_paths  # noqa: PLC0415

    home = forge_paths.tenant_forge_dir(tenant_id)
    root = home / "trial" / secrets.token_hex(8)
    root.mkdir(parents=True)
    if (home / "policy.json").is_file():
        shutil.copy(home / "policy.json", root / "policy.json")
    return root


def _server_command(server: str, tenant_id: str, root: str = "") -> tuple[list[str], dict[str, str]]:
    forge_dir = _REPO / "corvin_operator" / "forge"
    skill_dir = _REPO / "corvin_operator" / "skill-forge"
    if str(forge_dir) not in sys.path:
        sys.path.insert(0, str(forge_dir))
    from forge import paths as forge_paths  # noqa: PLC0415

    env = {"CORVIN_TENANT_ID": tenant_id, "CORVIN_HOME": str(forge_paths.corvin_home()), "CORVIN_CALLER_PERSONA": "assistant",
           "PYTHONPATH": os.pathsep.join([str(forge_dir), str(skill_dir), str(_REPO), str(_REPO / "core" / "compute")])}
    if server == "forge":
        return [sys.executable, str(forge_dir / "forge.py"), "--root",
                root or str(forge_paths.tenant_forge_dir(tenant_id)), "mcp"], env
    return [sys.executable, "-m", "skill_forge.mcp_server"], env


def grant(spec: dict[str, list[str]], tenant_id: str, *, trial_root: str = "") -> tuple[dict[str, Any], list[str]]:
    """``(mcpServers, allowed CLI tool names)`` for one spawn."""
    wanted: dict[str, list[str]] = {}
    for name in spec.get("resources", []):
        server, tools, _private, _text = RESOURCES[name]
        wanted.setdefault(server, []).extend(tools)
    if spec.get("forge_tools"):
        wanted.setdefault("forge", []).extend(spec["forge_tools"])
    allowed = list(wanted.pop("builtin", []))
    servers: dict[str, Any] = {}
    for server, tools in wanted.items():
        tools = sorted(set(tools))
        command, env = _server_command(server, tenant_id, trial_root)
        servers[server] = {"command": sys.executable,
                           "args": [str(Path(__file__).with_name("mcp_filter.py")), ",".join(tools), "--", *command],
                           "env": env}
        allowed.extend(cli_name(server, t) for t in tools)
    return servers, allowed


def skill_text(names: list[str], tenant_id: str) -> str:
    """Bodies of the named skills of THIS tenant, for the prompt."""
    forge_dir = _REPO / "corvin_operator" / "forge"
    if str(forge_dir) not in sys.path:
        sys.path.insert(0, str(forge_dir))
    from forge import paths as forge_paths  # noqa: PLC0415

    blocks = []
    for name in names:
        slug = re.sub(r"[^a-z0-9_-]", "_", name.lower())
        for scope in ("user", "project"):
            path = forge_paths.tenant_skill_forge_dir(tenant_id) / scope / slug / "SKILL.md"
            if path.is_file():
                blocks.append(f"<skill:{name}>\n{path.read_text(encoding='utf-8')[:4096]}\n</skill:{name}>")
                break
    return "\n\n".join(blocks)


def catalogue() -> str:
    """The resource list for the workflow designer, generated from the table the runtime uses."""
    return "\n".join(f"  {name}: {text}" for name, (_s, _t, _p, text) in RESOURCES.items())
