"""explain-visual MCP server: the assistant explains with a picture (Corvin-Knowledge CONCEPT-0151, T-0650).

One tool, ``explain_visual``: a canvas spec (the CorvinTV canvas vocabulary - boxes, arrows, labels on a 12x6 grid,
ADR-2249) in, a PNG of the finished drawing out, written into ``./outputs/`` of the turn's working directory. Every
surface already delivers that folder: the console reports it as an artifact, the IDE chat shows it, the messenger
bridges attach it. PNG only in this stage (no animation).

The renderer is the CorvinTV plugin's (``explain_visual.py`` in its ``src/``; plugins live in Corvin-Marketplace).
This server only finds that source, calls it and reports. Nothing leaves the machine: the renderer runs JavaScript-
off with every network request aborted; the spec is data in a closed vocabulary.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, List, Optional

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:  # mcp 2.x renamed FastMCP to MCPServer (measured: the installed runtime carries mcp 2.4)
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore

mcp = FastMCP("explain-visual")

_REPO_ROOT = Path(__file__).resolve().parents[4]
# Where the CorvinTV source can be. The SAME places the console's video route looks
# (core/console/corvin_console/routes/video_producer_api.py::_plugin_locations); the test
# core/console/tests/test_explain_visual_artifact_e2e.py::test_the_server_looks_where_the_console_looks keeps the two lists in step.
_SRC_REL = (Path("plugins") / "buildin" / "media" / "corvintv" / "src",
            Path("plugins") / "contributor" / "media" / "video_producer" / "src")


def candidate_dirs() -> List[Path]:
    home = Path(os.environ.get("CORVIN_HOME") or Path.home() / ".corvin")
    out: List[Path] = []
    explicit = os.environ.get("CORVIN_CORVINTV_SRC")
    if explicit:
        out.append(Path(explicit))
    out += [home / "tenants" / "_default" / "plugins" / "instances" / "video_producer" / "src",
            home / "plugins" / "media" / "video_producer" / "src",
            home / "plugins" / "video_producer" / "src"]
    roots = [_REPO_ROOT.parent / "Corvin-Marketplace"]
    env_root = os.environ.get("CORVIN_MARKETPLACE_ROOT")
    if env_root:
        roots.append(Path(env_root))
        out.append(Path(env_root) / "media" / "corvintv" / "src")
    roots.append(home / "marketplace-cache" / "Corvin-Marketplace")
    for root in roots:
        out += [root / rel for rel in _SRC_REL]
    return out


def _renderer():
    for src in candidate_dirs():
        if (src / "explain_visual.py").is_file() and (src / "canvas.py").is_file():
            if str(src) not in sys.path:
                sys.path.insert(0, str(src))
            import explain_visual  # type: ignore  # noqa: PLC0415
            return explain_visual
    return None


@mcp.tool()
async def explain_visual(spec: dict, theme: str = "light", name: Optional[str] = None) -> str:
    """Draw an explanatory picture (boxes, arrows, labels) and attach it to your answer as a PNG.

    Use it when a structure, a flow, a sequence or a comparison is clearer as a drawing than as text. The file lands
    in ./outputs/ and is delivered to the user on every surface (console, IDE, Discord and other messengers).
    Say in your answer that the picture is AI-generated.

    spec (CorvinTV canvas scene): {"title": str (required, <= 80 chars), "eyebrow"?: str, "sketch"?: bool,
      "elements": [ ... at most 40, at most 400 characters of text in total ... ]}. Element types:
      shapes box|round|circle|diamond|cylinder|cloud|person with "id", "text" and a place: "at": {"col": 0-11,
      "row": 0-5, "w", "h"} on a 12x6 grid, or "right_of"|"left_of"|"below"|"above"|"inside": "<id>" (+ "gap": s|m|l);
      connectors arrow|line with "from"/"to" ids (+ "text", "route": straight|elbow|curved);
      marks brace|bracket|underline|circle-highlight with "target"; "label" with "text" and a place; "group" with "members".
      Optional on every element: "step" (reveal order), "tone": accent|accent_hi|text|muted|success.
    theme: light (default) or dark. name: optional file name stem.
    On an invalid spec nothing is drawn and EVERY error is listed: fix them all and call once more."""
    ev = _renderer()
    if ev is None:
        return json.dumps({"ok": False, "unavailable": "the CorvinTV plugin (its renderer) is not installed on this host"})
    result: Any = await ev.render(spec, Path.cwd() / "outputs", theme=theme, name=name)
    if result.get("ok"):
        result["path"] = os.path.relpath(result["path"], Path.cwd())
        result["note"] = "The PNG is attached to your answer automatically; refer to it, do not paste its path as a link."
    return json.dumps(result, ensure_ascii=False)


if __name__ == "__main__":
    mcp.run()
