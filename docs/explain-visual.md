# explain-visual — the assistant explains with a picture

Corvin-Knowledge CONCEPT-0151 (Amendment 1: PNG-only MVP), task T-0650. Sibling of
[image-generation-zero-config.md](image-generation-zero-config.md): same registration, different purpose
(a precise explanatory drawing, not an illustration; nothing leaves the machine).

**What it is.** A built-in MCP server, `corvin_operator/mcp_manager/servers/explain-visual/main.py`, with one tool,
`explain_visual(spec, theme="light", name=None)`. The spec is a CorvinTV canvas scene (ADR-2249): a `title` and up to
40 `elements` - shapes (`box`, `round`, `circle`, `diamond`, `cylinder`, `cloud`, `person`) on a 12x6 grid or placed
relative to each other, `arrow`/`line` connectors, marks and labels, at most 400 characters of text. The tool writes
`./outputs/<name>.png` (1920x1080) into the turn's working directory. An invalid spec writes nothing and returns every
validator error at once, so the model fixes the spec in one more call.

**Delivery: none new.** `outputs/` of the turn is delivered by every surface already: the console's artifact scan
(`chat_runtime._scan_turn_artifacts`, shown in the chat and the IDE), and the messenger bridges, which attach new files
of the chat's `outputs/` (and send only the PNG of an SVG/PNG pair, T-0653).

**Registration.** `mcp_manager.seed_builtin.ensure_explain_visual()` - called at boot by both hosts
(`corvin_gateway/app.py` and `corvin_console/standalone.py`, the same loop that seeds `corvin-browser`, `corvin-ide`
and `imagegen-zero-config`) - installs and tenant-activates the catalog entry (`locality: local`,
`network_egress: none`, `sys.executable`, absolute `main.py`). It respects an operator's deactivation or uninstall like
the other seeded tools. Every console and bridge turn then gets it through the merged `--mcp-config`.

**Where the renderer is.** In the CorvinTV plugin (Corvin-Marketplace `plugins/buildin/media/corvintv/src/explain_visual.py`):
it validates with `canvas.validate_canvas` and photographs the settled end state with the slide renderer
(`web_renderer.WebSlideRenderer.render_still`: headless Chromium, JavaScript off, every request aborted, bundled fonts).
The server finds that source in the places the console's video route looks (`routes/video_producer_api.py::_plugin_locations`,
plus `CORVIN_CORVINTV_SRC`); a drift test keeps both lists in step. No CorvinTV or no browser: the tool answers
`unavailable` with the reason, never a broken file.

**Compatibility.** The server imports `FastMCP` and falls back to mcp 2.x's `MCPServer` (the installed runtime carried
mcp 2.4 on 2026-12-20, where `mcp.server.fastmcp` no longer exists).

**Not yet.** Animation (CONCEPT-0151 stage 2), clips for messengers (stage 3), generative illustration (stage 4). The
picture itself carries no "AI-generated" line; the tool tells the model to say so in its answer.

**Test.** `core/console/tests/test_explain_visual_artifact_e2e.py`: seeding, the console turn's real `--mcp-config`
naming the server, the server started from that config as an MCP stdio subprocess with the chat's workdir as cwd, the
PNG in `outputs/` reported by the artifact scan, an invalid spec refused with every error, and the location drift test.
