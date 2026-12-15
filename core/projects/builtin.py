"""The built-in "Corvin" project (CONCEPT-0129): Corvin itself is a project on every install.

It stands for the tenant's OWN knowledge base (the operator's bound repository or the tenant's ``<tenant_home>/knowledge``), so the
structure, the change view, the explorer, the board and the graph - everything a project has - work for Corvin's own work too. It has no
``project.yaml`` and no registry entry: it is synthesised on every read, can never be removed, renamed, moved, repaired or have its
protection changed, and its id is reserved so no user project can take it.

Its protection is fixed: class ``internal`` and assistant access ``write`` (ADR-2348 - every user must be able to keep working on Corvin
itself). ``CLASSIFICATION`` / ``ACCESS`` below are the one source every reader takes it from (the list, the detail page, attach, the chat's
spawn parts). Write access lifts the file-tool deny for the knowledge base's CONTENT only: ``KB_CONTROL`` (the engine, the governance and
audit files kb.py alone writes) stays denied, identity and status still go through kb.py, and the L10 path gate still applies.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

ID = "corvin"
TITLE = "Corvin"
FEATURES = {"core": True, "kb": True, "tasks": True, "graph": True}
CLASSIFICATION = "internal"
ACCESS = "write"
#: Paths of the knowledge base (relative to its root; ``kb_control_rules`` adds what sources.yaml maps) that the assistant's file tools never write, even with write access: the engine the
#: console executes (scripts/), the governance and baseline files (kb/_meta: autonomy, members, sources, baseline), the KB's own audit
#: trail, the derived graph, and EVERY typed entity directory except notes - work items (review round 1), decisions and reviews (round 2),
#: concepts, ideas and plans (round 3): a hand-written entity there with `status: accepted`/`done`, `risk: []` or a dismissed verdict,
#: committed with git, is given its id/uid by `kb heal` (the projector, actor kb-heal) - an A3 promotion the engine refuses the agent,
#: with the attribution laundered and the A1 WIP/duplicate checks skipped. Typed entities are created and changed by kb.py only; the chat
#: writes free text in notes/ (measured: a note's status and links feed no gate, readiness, supersession or human queue) and in untyped
#: folders.
KB_CONTROL = ("scripts/**", "kb/_meta/**", "kb/audit.jsonl", "kb/graph/**", "kb/initiatives/**", "kb/epics/**", "kb/tasks/**",
              "decisions/**", "adversarial-reviews/**", "reviews/**", "concepts/**", "ideas/**", "implementation-plans/**",
              "implementation/**")
#: The one entity type whose directories stay writable to the chat's file tools.
KB_WRITABLE_TYPES = frozenset({"note"})
#: The actor a chat's kb.py commands run as (``KB_ACTOR`` in the spawn env, ``--actor`` in the commands the prompt names). kb.py treats
#: its default actor ``kb`` as a HUMAN; ``agent:*`` makes autonomy.yaml (A1/A2/A3) and the circuit breakers apply to the chat.
#: Attribution, not authentication: a command that names another actor is not stopped by this (kb.py's own boundary).
CHAT_KB_ACTOR = "agent:console-chat"
#: how long attaching waits for a knowledge base the projector is creating right now (the plugin is enabled, no failure recorded)
ATTACH_WAIT_S = 10.0


class KbControlUnavailable(Exception):
    """The deny rules for Corvin's knowledge base cannot be written exactly (unreadable or unexpected sources.yaml, a directory the
    permission-rule syntax cannot express). The chat then gets READ access to it - fail closed - and the message says why."""


def kb_control_rules(root: Path) -> list[str]:
    """The absolute rule paths (``//<path>/**``, the form ``attachment.deny_base`` writes) that the file tools never write in Corvin's
    knowledge base: ``KB_CONTROL`` below ``root`` plus every directory the KB's ``kb/_meta/sources.yaml`` maps to any type but ``note``.

    The directories are resolved the way the pinned engine resolves them (kb_model.load_sources + discover, mirrored - the console never
    imports code from the KB): a source's root is ``(root / s["root"]).resolve()``; a ``ref:`` source lives in the KB's own
    ``.kb-cache/<name>/`` worktree; ``dirs`` is anything ``dict()`` accepts (a mapping or a list of pairs); a directory is
    ``source_root / d`` - the entities are its ``*.md``, so the whole tree is denied. A root outside the KB gets its own absolute rule.
    Raises ``KbControlUnavailable`` on anything it cannot express exactly (fail closed): a parse error, a source or ``dirs`` the engine
    would not accept, a path ``deny_base`` refuses (``[ ] * ?``, a network folder), a backslash in a POSIX path."""
    import os  # noqa: PLC0415
    from .attachment import deny_base  # noqa: PLC0415

    def rule(p: Path, tail: str) -> str:
        if os.name != "nt" and "\\" in str(p):
            raise KbControlUnavailable(f"the knowledge-base folder {p.name!r} has a backslash in its name")
        b = deny_base(os.path.abspath(p))
        if b is None:
            raise KbControlUnavailable(f"the knowledge-base folder {p.name!r} cannot be written as a permission rule "
                                       "(a name containing [ ] * ?, or a network folder)")
        return f"/{b}/{tail}"

    out: list[str] = []

    def add(r: str) -> None:
        if r not in out:
            out.append(r)

    for rel in KB_CONTROL:
        head, _, tail = rel.rpartition("/") if rel.endswith("/**") else ("", "", rel)
        add(rule(root / head, tail) if head else rule(root, rel))
    try:
        import yaml  # noqa: PLC0415
        cfg = yaml.safe_load((root / "kb" / "_meta" / "sources.yaml").read_text(encoding="utf-8"))
        srcs = cfg["sources"]
        if not isinstance(srcs, list):
            raise TypeError("sources is not a list")
        for s in srcs:
            src_root = (root / s["root"]).resolve()                           # the engine reads `root` for every source, ref or not
            if s.get("ref"):
                src_root = root / ".kb-cache" / str(s.get("name", "src"))     # the engine's private worktree (kb_model._pinned_root)
            dirs = dict(s["dirs"])
            for d, typ in dirs.items():
                if str(typ) in KB_WRITABLE_TYPES:
                    continue
                base = src_root / str(d)
                for b in dict.fromkeys((Path(os.path.abspath(base)), base.resolve())):    # as written, and with links resolved
                    add(rule(b, "**"))
    except KbControlUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - parse errors and shapes the engine would not accept: fail closed
        raise KbControlUnavailable(f"the knowledge base's kb/_meta/sources.yaml cannot be read exactly ({type(exc).__name__})") from None
    return out


def kb_control(root: Path) -> list[str]:
    """``kb_control_rules`` as rule paths (kept for readers that only need the list); raises ``KbControlUnavailable`` like it."""
    return kb_control_rules(root)


def effective_protection(root: Optional[Path]) -> tuple[dict[str, str], Optional[str]]:
    """The protection a chat actually gets and, when write is withheld, why: write only while every engine-owned path can be denied
    exactly (``kb_control_rules``); otherwise read (the whole folder denied) - fail closed."""
    if root is None:
        return protection(), None
    try:
        kb_control_rules(root)
    except KbControlUnavailable as exc:
        return {"classification": CLASSIFICATION, "assistant_access": "read"}, f"write access is withheld: {exc}"
    return protection(), None


#: what the shell or the path gate's script pattern (``[^\s|;&]+\.py``) breaks on when a path is written unquoted. Non-ASCII letters and a
#: ``~`` inside the path (Windows 8.3 short names ``PROGRA~1``, a folder ``~kb``) are fine; only a ``~`` that STARTS the word is expanded.
_SHELL_UNSAFE = frozenset(" \t\n\r\v\f'\"`$|;&<>()*?[]{}!#^")


def _unquoted_ok(path: str, posix: bool) -> bool:
    if not path or any(c in _SHELL_UNSAFE or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    if posix and "\\" in path:
        return False
    return not path.startswith("~")             # bash expands a tilde only at the start of a word; inside an absolute path it is a letter


def kb_commands(root: str, windows: Optional[bool] = None) -> Optional[tuple[str, str]]:
    """``(kb.py path, repo path)`` as the chat must write them so the L10 path gate's pin matches: unquoted (the gate compares the named
    script to the pinned path as a plain string; a quote is part of the string), forward slashes on Windows (``C:/...``, which the
    gate's ``_pin_key`` maps to the pinned ``C:\\...``). None when the path cannot be written unquoted (whitespace or a shell special
    character): the gate then cannot be satisfied, and the caller says so instead of naming a command that is always refused."""
    import os  # noqa: PLC0415
    win = (os.name == "nt") if windows is None else windows
    rp = str(root).replace("\\", "/") if win else str(root)
    rp = rp.rstrip("/") or rp
    kb = f"{rp}/scripts/kb.py"
    if not _unquoted_ok(kb, posix=not win):
        return None
    return kb, rp


def chat_guidance(root: str, windows: Optional[bool] = None) -> str:
    """What the chat's prompt says about working in Corvin's own knowledge base (``chat_runtime._attached_project_block``)."""
    act = CHAT_KB_ACTOR
    rules = ("Every typed entry - decisions (ADRs), concepts, ideas, plans, reviews, initiatives, epics and tasks - is the knowledge "
             "base's engine's alone: it is created and changed only by the engine (kb.py), never by writing or editing its file. Put "
             "proposals, drafts and longer text into notes/, which you may write and edit (never set an `id:` or `uid:` there - the "
             "engine assigns them); the body of a "
             "decision, concept or plan is written by a human (or outside this chat). Never edit scripts/, kb/_meta/, kb/graph/ or "
             "kb/audit.jsonl, and never push.")
    cmds = kb_commands(root, windows)
    if cmds is None:
        return ("This is Corvin's own knowledge base and you may write notes in it (notes/). Its engine (kb.py) cannot be "
                "run from this chat: the folder's path contains a space, a quote or a shell special character, and the safety gate runs kb.py "
                "only when its path is written exactly and unquoted. So do not create entries or change task status here - tell the user "
                "to do that in the Corvin console. " + rules)
    kb, rp = cmds
    py = python_cmd(windows)
    return (f"This is Corvin's own knowledge base and you may work in it. Create a new entry only with "
            f"`{py} {kb} --repo {rp} new <type> --title \"...\" --actor {act}` and change a task's status only with "
            f"`{py} {kb} --repo {rp} task <T-id> <state> --actor {act}` - both commit by themselves; the knowledge base's autonomy rules "
            f"decide what you may do on your own. A decision you create is a proposed draft and MUST name its concept: add "
            f"`--link inspired_by=CONCEPT-NNNN` (create the concept first with `new concept`), otherwise the engine refuses it. "
            f"Write each path exactly as shown, never quoted. After writing a note, commit exactly the files you changed "
            f"(`git -C {rp} add -- <files>`, then `commit -m \"...\" -- <files>`) and run `{py} {kb} --repo {rp} check`. " + rules)


def python_cmd(windows: Optional[bool] = None) -> str:
    """How a Bash command names the interpreter - the rule of ``kb_locator.python_cmd``: ``python`` on Windows (there is no python3
    there), else ``python3``. Both match the path gate's pinned-tool pattern."""
    import os  # noqa: PLC0415
    return "python" if ((os.name == "nt") if windows is None else windows) else "python3"


def attach_note() -> str:
    """The sentence "Use in a chat" shows for Corvin itself: what the assistant may really do there (not the generic project note)."""
    return ("Applies from the chat's next message. The assistant can create and change notes and files outside the knowledge base's "
            "typed folders; decisions, concepts, ideas, plans, reviews and tasks - and every status - change only through the knowledge "
            "base's own engine (kb.py), as an agent under its autonomy rules.")


def is_builtin(project_id: Optional[str]) -> bool:
    return project_id == ID


def repo(tenant_id: str) -> Optional[Path]:
    """The tenant's own knowledge base, or None while none exists yet (no plugin / not created). Never another tenant's."""
    try:
        from corvin_console import kb_projection  # noqa: PLC0415
        r = kb_projection.kb_repo(tenant_id)
        return Path(r) if r is not None and kb_projection._is_kb(r) else None
    except Exception:  # noqa: BLE001
        return None


def entry(tenant_id: str) -> dict[str, Any]:
    """A registry-shaped entry, so every reader that resolves a project by id works unchanged."""
    r = repo(tenant_id)
    return {"id": ID, "path": str(r) if r else "", "template": "builtin@1", "added_at": None, "builtin": True}


def manifest(tenant_id: str) -> dict[str, Any]:
    return {"schema": 1, "id": ID, "title": TITLE, "tenant": tenant_id, "template": "builtin@1", "docs_mode": "plain",
            "classification": CLASSIFICATION, "assistant_access": ACCESS, "features": dict(FEATURES)}


def protection() -> dict[str, str]:
    """Fixed for Corvin itself; never read from the registry (the id is reserved, a stale record there must not decide)."""
    return {"classification": CLASSIFICATION, "assistant_access": ACCESS}


def pending(tenant_id: str) -> dict[str, Any]:
    """Why the knowledge base does not exist yet and what to do: ``{"reason", "hint"}``. ``hint`` is one of ``set_kb_repo``,
    ``install_plugin``, ``enable_plugin``, ``kb_init_failed``, ``kb_missing`` (created by this process before, gone now: kb_init does
    not run again until a restart), ``other_process``, ``kb_creating`` (the only one that resolves by itself within seconds, so the only
    one attach waits for). Never raises."""
    try:
        import os  # noqa: PLC0415
        import time  # noqa: PLC0415
        from corvin_console import kb_projection as kp  # noqa: PLC0415
        if tenant_id == kp.kb_tenant() and os.environ.get("CORVIN_KB_REPO"):
            return {"hint": "set_kb_repo",
                    "reason": "CORVIN_KB_REPO points at a folder that is not a Corvin knowledge base (no scripts/kb.py or "
                              "kb/_meta/sources.yaml); point it at one, or unset it to use this tenant's own knowledge base"}
        state = kp.kg_plugin_state(tenant_id)
        if state == "absent":
            return {"hint": "install_plugin",
                    "reason": "Corvin's knowledge base has not been created yet: the Knowledge Graph plugin is not installed for this "
                              "tenant. Install and enable it in Marketplace; the knowledge base is created a few seconds later"}
        if state == "installed":
            return {"hint": "enable_plugin",
                    "reason": "Corvin's knowledge base has not been created yet: the Knowledge Graph plugin is installed but not "
                              "enabled. Enable it in Marketplace; the knowledge base is created a few seconds later"}
        failed = kp._kg_failed.get(tenant_id)
        if failed is not None:
            res = failed[1] or {}
            why = str(res.get("error") or res.get("reason") or res.get("status") or "unknown error")[:200]
            wait = max(0, int(failed[0] - time.monotonic()))
            return {"hint": "kb_init_failed",
                    "reason": f"Creating Corvin's knowledge base failed: {why}. It is retried automatically in about {wait} s; "
                              "if it keeps failing, update the Knowledge Graph plugin in Marketplace"}
        if tenant_id in kp._kg_ensured:
            # this process created (or refreshed) it before and will not run kb_init again: it is not "being created", it is gone
            return {"hint": "kb_missing",
                    "reason": f"Corvin's knowledge base at {kp.tenant_kb_path(tenant_id)} was created earlier but is missing or "
                              "incomplete now (moved or deleted?). Restore the folder, or restart Corvin to create a new one"}
        if tenant_id != kp.process_tenant():
            return {"hint": "other_process",
                    "reason": "Corvin's knowledge base of this tenant is created by the tenant's own Corvin host process, which "
                              "has not created it yet; start that process (or wait for it), then try again"}
        return {"hint": "kb_creating",
                "reason": "Corvin's knowledge base is being created (the Knowledge Graph plugin is enabled); try again in a few seconds"}
    except Exception:  # noqa: BLE001 - the explanation must never break a list
        return {"hint": "kb_creating",
                "reason": "Corvin's knowledge base has not been created yet; it appears after the Knowledge Graph plugin is enabled"}


def await_repo(tenant_id: str, timeout_s: float = ATTACH_WAIT_S) -> Optional[Path]:
    """The knowledge base, waiting up to ``timeout_s`` while it is being created right now (``pending`` says ``kb_creating``); a state
    that does not resolve by itself (plugin missing or disabled, a recorded failure) answers at once. Starts the projector of the
    process tenant if no host did (idempotent). Blocking: call it from a worker thread, never from the event loop."""
    import time  # noqa: PLC0415
    r = repo(tenant_id)
    if r is not None:
        return r
    try:
        from corvin_console import kb_projection as kp  # noqa: PLC0415
        kp.ensure_started(tenant_id)
    except Exception:  # noqa: BLE001
        pass
    end = time.monotonic() + max(0.0, timeout_s)
    while pending(tenant_id)["hint"] == "kb_creating" and time.monotonic() < end:
        time.sleep(0.5)
        r = repo(tenant_id)
        if r is not None and r.is_dir():
            return r
    return repo(tenant_id)
