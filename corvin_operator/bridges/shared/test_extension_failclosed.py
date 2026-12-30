"""Guardian ADR Part A — fail_mode, own audit namespace, new hook events.

Standalone: python test_extension_failclosed.py   (exit != 0 on failure)
"""
from __future__ import annotations

import sys
import tempfile
import textwrap
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "corvin_operator" / "bridges" / "shared"))
sys.path.insert(0, str(REPO / "corvin_operator" / "forge"))

import extension_api as api  # noqa: E402
import extension_registry as reg  # noqa: E402

FAILS = 0


def t(label, ok):
    global FAILS
    print(("PASS " if ok else "FAIL ") + label)
    FAILS += 0 if ok else 1


HOOK_DENY = "from extension_api import ExtensionHook, HookResult\nclass H(ExtensionHook):\n    def handle(self, n, i, c):\n        return HookResult.deny('nope')\n"
HOOK_CRASH = "from extension_api import ExtensionHook\nclass H(ExtensionHook):\n    def handle(self, n, i, c):\n        raise RuntimeError('boom')\n"
HOOK_AUDIT = textwrap.dedent("""\
    from extension_api import ExtensionHook, HookResult
    class H(ExtensionHook):
        def handle(self, n, i, c):
            c.audit_write('tst.flagged', {'category': 'x', 'prompt': 'SECRET TEXT', 'tenant_id': c.tenant_id})
            return HookResult.allow()
    """)


def make(root: Path, name, code, fail_mode="open", event="PreToolUse", **extra):
    d = root / name
    d.mkdir(parents=True)
    (d / "hook.py").write_text(code, encoding="utf-8")
    data = {"name": f"acme.{name}", "version": "1.0", "fail_mode": fail_mode,
            "hooks": [{"event": event, "script": "hook.py"}], **extra}
    m = reg.parse_manifest(data, root=d)
    m.enabled = True
    return m


def registry(manifests, sink):
    r = reg.ExtensionRegistry(tenant_id="_default")
    for m in manifests:
        r._extensions[m.name] = m
    r._audit = lambda *a, **k: sink.append((a, k))  # type: ignore[assignment]
    return r


def ctx(sink):
    return api.HookContext(audit_writer=lambda path, ev, **k: sink.append((ev, k["details"], k.get("severity"))),
                           audit_path_fn=lambda: Path(tempfile.gettempdir()) / "tst_audit.jsonl")


with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    log: list = []

    # fail_mode ------------------------------------------------------------
    r = registry([make(root, "open1", HOOK_CRASH, "open")], log)
    t("open + crashing hook -> allow", r.run_pre_tool_use("Bash", {}, ctx([])).is_allow)
    r = registry([make(root, "closed1", HOOK_CRASH, "closed")], log)
    t("closed + crashing hook -> deny", r.run_pre_tool_use("Bash", {}, ctx([])).is_deny)
    m = make(root, "closed2", HOOK_DENY, "closed")
    (m.root / "hook.py").write_text("syntax error (", encoding="utf-8")
    r = registry([m], log)
    t("closed + unloadable hook -> deny", r.run_pre_tool_use("Bash", {}, ctx([])).is_deny)
    m = make(root, "open2", HOOK_DENY, "open")
    (m.root / "hook.py").write_text("syntax error (", encoding="utf-8")
    t("open + unloadable hook -> allow", registry([m], log).run_pre_tool_use("Bash", {}, ctx([])).is_allow)

    # new events ------------------------------------------------------------
    r = registry([make(root, "prompt1", HOOK_DENY, "closed", event="UserPromptSubmit")], log)
    t("UserPromptSubmit deny works", r.run_user_prompt_submit("hi", ctx([])).is_deny)
    t("PreToolUse not triggered by prompt-only ext", r.run_pre_tool_use("Bash", {}, ctx([])).is_allow)
    r = registry([make(root, "resp1", HOOK_DENY, "closed", event="PreResponse")], log)
    t("PreResponse deny works", r.run_pre_response("text", ctx([])).is_deny)

    # manifest validation ---------------------------------------------------
    def bad(**kw):
        try:
            reg.parse_manifest({"name": "acme.x", "version": "1", **kw})
            return False
        except reg.ExtensionManifestError:
            return True
    t("bad fail_mode rejected", bad(fail_mode="maybe"))
    t("unknown hook event rejected", bad(hooks=[{"event": "Nope", "script": "a.py"}]))
    t("reserved audit namespace rejected", bad(audit_namespace="forge", audit_events={"forge.x": ["a"]}))
    t("event outside namespace rejected", bad(audit_namespace="tst", audit_events={"other.x": ["a"]}))
    t("events without namespace rejected", bad(audit_events={"tst.x": ["a"]}))

    # own audit namespace ---------------------------------------------------
    ev = {"audit_namespace": "tst", "audit_events": {"tst.flagged": {"fields": ["category", "tenant_id"], "severity": "WARNING"}}}
    m = make(root, "aud1", HOOK_AUDIT, "closed", **ev)
    written: list = []
    base = api.HookContext(audit_writer=lambda path, e, **k: written.append((e, k["details"], k.get("severity"))),
                           audit_path_fn=lambda: Path(td) / "audit.jsonl")
    r = registry([m], log)
    t("audit-declaring ext allowed", r.run_pre_tool_use("Bash", {}, base).is_allow)
    got = [w for w in written if w[0] == "tst.flagged"]
    t("declared event reaches chain", len(got) == 1)
    t("undeclared field 'prompt' dropped", got and "prompt" not in got[0][1] and got[0][1].get("category") == "x")
    t("severity from manifest", got and got[0][2] == "WARNING")

    # engine gate -----------------------------------------------------------
    m = make(root, "eng1", HOOK_DENY, requires_engine_hooks=True)
    r = registry([m], log)
    t("requires_engine_hooks refused w/o hooks", not r.engine_allows(m, False) and r.engine_allows(m, True))

print("FAILURES:", FAILS)
sys.exit(1 if FAILS else 0)
