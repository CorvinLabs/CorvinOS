#!/usr/bin/env python3
"""path_gate.py — PreToolUse hook that protects forge / skill-forge workspaces
from direct filesystem writes.

Runs as a Claude Code PreToolUse hook on the matcher
``Write|Edit|MultiEdit|NotebookEdit|Bash|WebFetch``. Reads the JSON payload
from stdin, checks the tool's write target(s) against the protected-path
set, and:

  - exit 0      → allow the tool call
  - exit 2 + stderr message → deny the tool call (Claude Code propagates
                    the stderr text back to the model as the deny reason)

Protected paths (match if the absolute path is under one of these roots):

  <corvin_home>/**/forge/**          forge workspaces (any scope)
  <corvin_home>/**/skill-forge/**    skill-forge workspaces (any scope)
  <corvin_home>/**/audit.jsonl       unified hash-chain audit log
  <corvin_home>/**/policy.json       per-scope policy override
  <corvin_home>/**/data_policy.{yaml,yml,json}   ADR-0012 PII policy
  <corvin_home>/**/compute/**        ADR-0013 compute-worker artefact tree
  <corvin_home>/**/compute/worker.sock  ADR-0013 compute-worker Unix socket
  <corvin_home>/**/memory/**         ADR-0016 conversation recall + user-model
  <corvin_home>/**/license/**        ADR-0017 license-gate token + state
  <corvin_home>/**/instance_key.pem      ADR-0145 Ed25519 instance signing key
  <corvin_home>/**/instance_cert.jwt     ADR-0145 IBC (Instance Binding Certificate)
  <corvin_home>/**/instance_pubkey.pem   ADR-0145 Ed25519 public key (companion)
  <corvin_home>/**/packages/**       ADR-0032 installed AWPKG packages
  <repo>/corvin_operator/skill-forge/skills/dyn/**   engine-facing slot mirror
  <repo>/operator/forge/forge/policy.json     bundled default policy

Both directory shapes resolve to the same protected set.

Bash detection is the fragile part. We extract write-target paths via a
small set of regex / shlex rules covering: ``>`` / ``>>`` redirects,
``tee``, ``mv`` / ``cp`` / ``install`` / ``rsync`` last-arg, ``sed -i``,
``dd of=``, and ``python -c "open(...,'w')"``. If the command contains
``eval`` / ``exec`` or unbalanced quotes AND any reference to a protected
path component, we fail closed — denying is cheaper than missing a vector.

No bypass token is needed for the forge / skill-forge MCP servers. They
write via plain Python file-IO (``_atomic_write_text``) inside their own
subprocess, which never traverses Claude's PreToolUse tool-call gate —
the hook only sees Claude's own Write/Edit/Bash/etc. tool calls. The
MCP path therefore stays open by construction; the only thing this hook
closes is direct Claude tool calls bypassing the MCP server.
"""
from __future__ import annotations

import time

_MODULE_T0 = time.monotonic()   # review R5-2: the hook's time budget counts from its start, not from check()

import json  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import shlex  # noqa: E402
import sys  # noqa: E402
import urllib.parse  # noqa: E402
from pathlib import Path  # noqa: E402

# ADR-0141 Tier 3 — capability version, parsed (without import) by
# security_capabilities.bootstrap_core_capabilities() to register this
# out-of-process hook by file presence.
CAPABILITY_VERSION = "2.1"

# ----- path resolution ----------------------------------------------------

def _resolve_aliased_env(canonical: str, legacy: str = "") -> str | None:
    """Read canonical env var. The legacy parameter is retained for call-site
    compatibility but is no longer consulted after Phase 7 hard-cut."""
    return os.environ.get(canonical) or None


def _installed_root() -> Path | None:
    """The runtime root the installer recorded: ``corvin-install`` (step 18)
    writes ``<voice config>/installer.json`` with ``corvin_home`` — the ONE
    pointer from an install to its live root that every process of the user
    can read, including a hook that runs from Claude Code's plugin cache
    outside any checkout and without CORVIN_HOME in its environment."""
    cfg_dir = os.environ.get("VOICE_CONFIG_DIR", "").strip()
    if not cfg_dir:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        base = Path(os.path.expanduser(xdg)) if xdg else (Path.home() / ".config")
        cfg_dir = str(base / "corvin-voice")
    try:
        import json as _json
        value = _json.loads((Path(cfg_dir) / "installer.json").read_text(encoding="utf-8")).get("corvin_home")
    except (OSError, ValueError, AttributeError):
        return None
    return Path(os.path.expanduser(value)) if isinstance(value, str) and value else None


def _corvin_home() -> Path:
    """Mirror of forge.paths.corvin_home(), inlined to keep the hook
    self-contained and import-free at runtime.

    Resolution: ``CORVIN_HOME`` → the checkout this file sits in (marker
    ``.corvin_repo``) → the root the installer recorded → ``~/.corvin``.
    The former ``(parent / "plugins").is_dir()`` heuristic is gone: when the
    hook runs from the plugin cache (``~/.claude/plugins/cache/…``) that test
    matched ``~/.claude`` and the hook resolved ``~/.claude/.corvin`` — a
    third runtime root nothing else reads (fresh-system review 2026-10-21)."""
    env = _resolve_aliased_env("CORVIN_HOME")
    if env:
        return Path(os.path.expanduser(os.path.expandvars(env)))
    repo = _repo_root()
    if repo is not None:
        return repo / ".corvin"
    installed = _installed_root()
    if installed is not None:
        return installed
    return Path.home() / ".corvin"


def _repo_root() -> Path | None:
    """Nearest ancestor carrying the checkout marker ``.corvin_repo``, else None."""
    here = Path(__file__).resolve()
    for parent in [here, *here.parents]:
        if (parent / ".corvin_repo").exists():
            return parent
    return None


def _vault_path() -> Path:
    """Canonical secret-vault path. Mirrors
    forge.secret_vault.default_vault_path() with the same env override
    so tests that point CORVIN_SECRET_VAULT at a tempdir get coverage."""
    env = os.environ.get("CORVIN_SECRET_VAULT")
    if env:
        return Path(os.path.expanduser(os.path.expandvars(env)))
    cfg_home = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(os.path.expanduser(cfg_home)) / "corvin-voice" / "secrets.json"


_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(/.*)?$")


def _normalize_msys_drive(s: str) -> str:
    """On Windows, translate a Git-Bash/MSYS2-style ``/c/Users/...`` path to
    ``C:/Users/...`` before handing it to ``pathlib``.

    Windows' Bash tool commonly runs through Git-Bash/MSYS2, whose runtime
    translates ``/c/...`` to the real ``C:\\...`` path at execution time —
    but this hook is a separate Python subprocess with no MSYS runtime, so
    without this translation ``Path("/c/Users/.../forge/policy.json")``
    resolves relative to "root of the current drive" (garbage, never equal
    to the real protected path), and the write sails through undetected.
    POSIX is unaffected (a real ``/c/...`` there is a normal absolute path
    starting at the filesystem root, left untouched)."""
    if not sys.platform.startswith("win"):
        return s
    m = _MSYS_DRIVE_RE.match(s)
    if not m:
        return s
    drive, rest = m.group(1), (m.group(2) or "/")
    return f"{drive.upper()}:{rest}"


# A backslash acting as a Windows PATH SEPARATOR, i.e. one that is NOT the
# start of a POSIX escape sequence we must preserve. `\ `, `\\`, `\'`, `\"`,
# `\$` and `` \` `` are genuine shell escapes even on Windows; a backslash
# before anything else (a letter, digit, `.`, `-`, `~`, …) is a path
# separator in `C:\Users\...`.
_WIN_PATH_SEP_RE = re.compile(r"\\(?=[^\s\\'\"$`])")
# Placeholder for those separators while shlex runs: a Unicode Private Use
# Area code point, which shlex treats as an ordinary word character and which
# carries no meaning in any real command. Deliberately NOT NUL — NUL-poisoned
# paths are their own (still-open) fail-closed problem in this module, and the
# two must not become entangled. Any pre-existing sentinel in the input is
# stripped before substitution so it can never be smuggled in to forge a
# separator; dropping the character can only ever shorten a token, never turn
# a protected path into an unprotected one.
_WIN_SEP_SENTINEL = "\ue000"


def _split_tokens(seg: str) -> list[str]:
    """``shlex.split(seg, posix=True)``, but backslash-safe on Windows.

    2026-08-06, found via the boot-time self-test on a live Windows install:
    nine curated must-deny vectors (`tee`, `sed -i`, `truncate`, `rm`,
    `chmod`, `ln`, `cp -t`, …) were being ALLOWED. Root cause: every path
    extractor here tokenises with POSIX shlex, which treats ``\\`` as an
    escape character and simply DROPS it — so

        tee -a C:\\Users\\me\\.corvin\\global\\forge\\audit.jsonl

    tokenises to ``C:Usersme.corvinglobalforgeaudit.jsonl``, which resolves
    to nothing protected, and the gate lets a write to the audit chain
    through. The redirect vectors (``>``, ``>|``, ``2>``) were unaffected
    because _REDIRECT_RE matches the raw string and never sees shlex.

    Substituting the separators for a sentinel that shlex passes through
    untouched keeps quoting, whitespace splitting and token POSITIONS
    byte-identical to before — call sites depend on those positions
    (``toks[0]`` is the command name, sed -i takes the last positional).
    POSIX hosts take the original path unchanged; there a backslash really
    is an escape and paths use ``/``.

    Companion to _normalize_msys_drive(), which covers the other shape a
    Windows Bash path arrives in (Git-Bash/MSYS2 ``/c/Users/...``)."""
    if not sys.platform.startswith("win"):
        return shlex.split(seg, posix=True)
    seg = seg.replace(_WIN_SEP_SENTINEL, "")  # no smuggled separators
    toks = shlex.split(_WIN_PATH_SEP_RE.sub(_WIN_SEP_SENTINEL, seg), posix=True)
    return [t.replace(_WIN_SEP_SENTINEL, "\\") for t in toks]


def _abs(p: str | Path) -> Path:
    """Best-effort absolute resolution. Non-existent paths are fine.

    Expands ~ and $VARS FIRST (R4): a Bash redirect like
    ``: > ~/.config/corvin-voice/secrets.json`` is non-absolute as a literal
    string, so it would otherwise resolve under cwd and dodge EVERY
    protected-path check — yet the shell expands ~ at run time and truncates the
    real file. expandvars covers ``$HOME``/``${XDG_CONFIG_HOME}`` forms; command
    substitution ($(...)/backticks) is already fail-closed in _bash_targets."""
    pp = Path(_normalize_msys_drive(os.path.expanduser(os.path.expandvars(str(p)))))
    if _IS_WIN:
        pp = Path(_win_canonical_str(str(pp)))
    if not pp.is_absolute():
        pp = Path.cwd() / pp
    try:
        pp = pp.resolve(strict=False)
    except (OSError, RuntimeError):
        pass
    if _IS_WIN:
        # Case-folded (NTFS is case-insensitive): a not-yet-existing leaf such
        # as ``forge\POLICY.JSON`` keeps the caller's case through resolve(),
        # and every protected-name test below compares lowercase literals.
        pp = Path(os.path.normcase(_win_strip_aliases(_win_canonical_str(str(pp)))))
    return pp


_IS_WIN = sys.platform.startswith("win")
_WIN_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1"})
_WIN_ADMIN_SHARE_RE = re.compile(r"^\\\\([^\\]+)\\([A-Za-z])\$(\\.*)?$")


def _win_canonical_str(s: str) -> str:
    """Windows only: rewrite the alternative spellings of a local drive path to
    the plain ``C:\\...`` form, so prefix checks against the protected roots
    see them. Without this ``\\\\?\\C:\\...\\forge\\policy.json`` (Win32
    extended-length form, kept verbatim by ``resolve()``) and
    ``\\\\localhost\\C$\\...`` (loopback admin share) both named a protected file
    yet matched no root, and the write went through. Handles ``\\\\?\\``,
    ``\\\\.\\``, ``\\\\?\\UNC\\<host>\\...`` and loopback ``<host>\\X$`` shares."""
    if s[:4] in ("\\\\?\\", "\\\\.\\"):
        rest = s[4:]
        s = "\\\\" + rest[4:] if rest[:4].upper() == "UNC\\" else rest
    m = _WIN_ADMIN_SHARE_RE.match(s)
    if m:
        host = m.group(1).lower()
        try:
            import socket  # noqa: PLC0415
            local = {socket.gethostname().lower()}
        except Exception:  # noqa: BLE001
            local = set()
        if host in _WIN_LOOPBACK_HOSTS or host.startswith("127.") or host in local:
            s = f"{m.group(2).upper()}:{m.group(3) or chr(92)}"
    return s


def _win_strip_aliases(s: str) -> str:
    """Windows only: drop what Win32 ignores when it opens a not-yet-existing
    path — trailing dots/spaces of a component (``audit.jsonl.`` creates
    ``audit.jsonl``) and an NTFS stream suffix (``policy.json::$DATA`` IS the
    file's content). ``resolve()`` canonicalises these only for existing paths."""
    drive, rest = os.path.splitdrive(s)
    out = []
    for c in rest.split("\\"):
        if c not in (".", ".."):
            c = c.split(":", 1)[0].rstrip(" .") or c
        out.append(c)
    return drive + "\\".join(out)


def _ref(p: str | Path) -> str:
    """A protected ROOT/file in the same comparison form ``_abs`` gives the
    target: unchanged ``str(p)`` on POSIX; on Windows resolved, de-prefixed and
    case-folded (``CORVIN_HOME=c:\\users\\...`` or an 8.3 short name used to
    make every ``startswith(home)`` test miss)."""
    return str(_abs(p)) if _IS_WIN else str(p)


def _is_personal_kb_runtime(parts: tuple[str, ...]) -> bool:
    """The runtime store of the personal knowledge base: ``<home>/tenants/<tid>/personal_kb/**`` or its
    device-key root ``<home>/secrets/personal_kb/**`` (ADR-2325 item 5). The SOURCE package
    ``core/personal_kb`` and ``tests/personal_kb`` are not runtime stores. Writes only: this gate does
    not see reads."""
    for i, c in enumerate(parts):
        if c != "personal_kb" or i < 1:
            continue
        if parts[i - 1] == "secrets":
            return True
        if i >= 2 and parts[i - 2] == "tenants":
            return True
    return False


def _is_child_safety_runtime(parts: tuple[str, ...]) -> bool:
    """The Child Safety policy and the layer that enforces it: ``<home>/tenants/<tid>/child_safety/**`` (parent
    password hash, schedule, lock, grants) and ``<home>/tenants/<tid>/extensions/**`` (extension hooks that run
    on every tool call). A worker that could write there could switch the protection off or plant a hook, so a
    protected person using the agent could undo their own restrictions. Writes only: this gate does not see
    reads. The console and the CLI write these stores themselves, outside the agent."""
    for i, c in enumerate(parts):
        if c in ("child_safety", "extensions") and i >= 2 and parts[i - 2] == "tenants":
            return True
    return False


def _is_ledger_store_path(path: str | Path) -> bool:
    """A path inside a ledger-class store: the session ledger (and its pre-R5
    in-workdir name), the CEL anchor store, the completion queue, the console's
    turn logs (directory or file). Never raises."""
    try:
        parts = _abs(path).parts
    except Exception:  # noqa: BLE001 — unresolvable → treat as protected
        return True
    return (any(c in parts for c in ("session_ledger", ".corvin-ledger", "cel_anchors",
                                     "pending_notifications"))
            or _is_personal_kb_runtime(parts)
            or _is_child_safety_runtime(parts)
            or ("web_chat" in parts and (str(path).endswith(".turns.jsonl") or "sessions" in parts)))


#: Learning state a tenant keeps directly under ``<tenant>/global/`` (not under
#: learning/ or skills/). A worker writing them forged operator CEL-stage grades
#: (a non-builtin stage became default-eligible, L07), reset the ADR-0760 epoch
#: that the ADR-2259 Free-tier savings meter counts from, or rewrote the L08
#: learner's statistics (review 2026-11-05 LRN-10). Their lock / temp siblings
#: (``<name>.lock``, ``<name>.<x>.tmp``) are covered too.
_TENANT_GLOBAL_LEARNING_FILES = (
    "ce_stage_grades.json",
    "usage_epoch.json",
    "model_confidence_stats.json",
)


def _is_tenant_global_learning_name(name: str) -> bool:
    return any(name == f or name.startswith(f + ".") or name.startswith("." + f + ".")
               for f in _TENANT_GLOBAL_LEARNING_FILES)


def _is_tenant_learning_rel(rel_parts: list[str]) -> bool:
    """``rel_parts`` (relative to the corvin home) names
    ``tenants/<tid>/{learning,skills}/…`` or one of the learning-state files in
    ``tenants/<tid>/global/`` — anchored, so a ``learning`` folder in a session
    workdir does not match."""
    if len(rel_parts) >= 3 and rel_parts[0] == "tenants" and rel_parts[2] in ("learning", "skills"):
        return True
    return (len(rel_parts) == 4 and rel_parts[0] == "tenants" and rel_parts[2] == "global"
            and _is_tenant_global_learning_name(rel_parts[3]))


def _is_tenant_learning_path(path: str | Path) -> bool:
    """A path inside a tenant's learning state / learned Skill configs. Never raises
    (unresolvable → protected). Used by the create-command branch of
    ``_bash_targets`` as well as ``is_protected_path``: that branch checks only
    the anchored stores, and without this ``patch``/``xxd -r``/``split``/``touch``
    rewrote ``rollback_state.json`` or the router config unchecked (refutation
    2026-11-05)."""
    try:
        abs_str = str(_abs(path))
        home_str = _ref(_corvin_home())
    except Exception:  # noqa: BLE001
        return True
    sep = os.sep
    if not abs_str.startswith(home_str + sep):
        return False
    return _is_tenant_learning_rel(abs_str[len(home_str):].lstrip(sep).split(sep))


#: Out-of-tree audit-chain records kept beside the anchor key
#: (``security_events``): the path-keyed chain identity, the tail anchors and
#: the per-chain MAC markers. Deleting one of them turns a replaced or truncated
#: chain back into one that verifies (review 2026-11-19 SEC-3).
_CHAIN_MARKER_DIRS = ("chain_ids", "chain_tails", "mac_active_chains",
                      # Round 2 (R2-SEC-4): the per-path chain witness (its retired
                      # generations included). Removing it re-opens the window the
                      # witness exists to close.
                      "chain_witness",
                      # ...and where `forge.chain_loss` moves a lost chain's identity
                      # record and witness: the only remaining proof of that chain.
                      "chain_ids_retired", "chain_witness_retired")
#: Files beside the anchor key that belong to the chain's integrity.
_CHAIN_KEY_FILE_PREFIXES = ("audit_anchor", "audit_mac_active")


def _anchor_key_path() -> Path:
    """Mirror of ``security_events._anchor_key_path`` (import-free hook)."""
    env = os.environ.get("CORVIN_AUDIT_ANCHOR_KEY", "").strip()
    return (Path(os.path.expanduser(env)) if env
            else Path(os.path.expanduser("~/.config/corvin-voice/audit_anchor.key")))


def _audit_key_dirs() -> list[str]:
    """Every directory that can hold the anchor key and its marker trees, in
    ``_abs`` comparison form: the configured key's parent, the default
    location, the XDG voice dir and the vault's parent."""
    out: list[str] = []
    cfg_base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    for cand in (lambda: _anchor_key_path().parent,
                 lambda: Path(os.path.expanduser("~/.config/corvin-voice")),
                 lambda: Path(os.path.expanduser(cfg_base)) / "corvin-voice",
                 lambda: _vault_path().parent):
        try:
            r = str(_abs(cand())).rstrip(os.sep)
        except Exception:  # noqa: BLE001
            continue
        if r and r not in out:
            out.append(r)
    return out


def _is_audit_integrity_path(path: str | Path) -> bool:
    """The hash-chained audit trail and the out-of-tree records that anchor it:
    any ``audit.jsonl`` (and its rotation / lock siblings) under the corvin
    home, the anchor key, the MAC sentinel, and ``chain_ids/`` /
    ``chain_tails/`` / ``mac_active_chains/`` beside the key. Same class as the
    session ledger: no command but a read may name one. Never raises
    (unresolvable -> protected)."""
    try:
        abs_p = _abs(path)
        abs_str = str(abs_p)
        home_str = _ref(_corvin_home())
    except Exception:  # noqa: BLE001
        return True
    sep = os.sep
    name = abs_p.name
    if abs_str.startswith(home_str + sep) and (name == "audit.jsonl" or name.startswith("audit.jsonl.")):
        return True
    try:
        if abs_str == str(_abs(_anchor_key_path())):
            return True
    except Exception:  # noqa: BLE001
        return True
    for d in _audit_key_dirs():
        if not abs_str.startswith(d + sep):
            continue
        rel = abs_str[len(d):].lstrip(sep).split(sep)
        if rel and rel[0] in _CHAIN_MARKER_DIRS:
            return True
        if len(rel) == 1 and rel[0].startswith(_CHAIN_KEY_FILE_PREFIXES):
            return True
    return False


def _is_strict_store_path(path: str | Path) -> bool:
    """Ledger-class OR audit-integrity path: the stores where any non-read
    command naming the path fails closed."""
    return _is_ledger_store_path(path) or _is_audit_integrity_path(path)


#: Repo-relative source files whose content IS a gate: the audit writer and its
#: allowlists, the three ``tenant_audit_chain`` mirrors (a redirected mirror
#: moves every record out of the verified chain) and the boot tripwire. A
#: worker rewriting one of them disables the mechanism without touching the
#: chain. Operator edits arrive through git (a worktree + merge), never through
#: a session's write tool (review 2026-11-19 SEC-3).
_PROTECTED_REPO_FILES = (
    ("corvin_operator", "forge", "forge", "security_events.py"),
    ("corvin_operator", "forge", "forge", "paths.py"),
    ("corvin_operator", "bridges", "shared", "paths.py"),
    ("core", "paths", "tenant.py"),
    ("core", "paths", "__init__.py"),
    ("core", "compliance", "corvin_compliance_reports", "tripwire.py"),
    # Round 3 (R3-SEC-10): the pre-spawn gate dispatcher (L34 / L35 / L44 call
    # sites) and the house-rules policy. A session that rewrites either one in
    # its own checkout switches a gate off without touching the gate itself.
    ("corvin_operator", "bridges", "shared", "spawn_gates.py"),
    ("corvin_operator", "policy", "house_rules.yaml"),
)
#: Repo-relative trees protected as a whole: the hook directory (this gate, the
#: launcher, hooks.json and the sibling gates).
_PROTECTED_REPO_TREES = (
    ("corvin_operator", "voice", "hooks"),
)


def _code_roots() -> list[Path]:
    """Checkouts whose gate sources this hook protects: the checkout the hook
    file sits in, and - when the hook runs from the plugin cache - the checkout
    that contains the live runtime root (``<repo>/.corvin``)."""
    roots: list[Path] = []
    repo = _repo_root()
    if repo is not None:
        roots.append(repo)
    try:
        parent = _corvin_home().parent
        if (parent / ".corvin_repo").exists() and parent not in roots:
            roots.append(parent)
    except Exception:  # noqa: BLE001
        pass
    return roots


def _is_gate_source_path(abs_p: Path, abs_str: str) -> bool:
    sep = os.sep
    # The directory this very file runs from (the plugin-cache copy included):
    # the gate, its launcher and hooks.json.
    try:
        self_dir = _ref(Path(__file__).resolve().parent)
        if abs_str == self_dir or abs_str.startswith(self_dir + sep):
            return True
    except Exception:  # noqa: BLE001
        return True
    for root in _code_roots():
        for rel in _PROTECTED_REPO_FILES:
            if abs_str == _ref(root.joinpath(*rel)):
                return True
        for rel in _PROTECTED_REPO_TREES:
            tree = _ref(root.joinpath(*rel))
            if abs_str == tree or abs_str.startswith(tree + sep):
                return True
    return False


def _claude_config_dirs() -> list[str]:
    """``~/.claude`` and ``CLAUDE_CONFIG_DIR`` in ``_abs`` comparison form."""
    out: list[str] = []
    cands = [Path(os.path.expanduser("~/.claude"))]
    env = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if env:
        cands.append(Path(os.path.expanduser(env)))
    for d in cands:
        try:
            r = str(_abs(d)).rstrip(os.sep)
        except Exception:  # noqa: BLE001
            continue
        if r and r not in out:
            out.append(r)
    return out


def _project_roots() -> list[str]:
    """Directories whose ``.claude/`` Claude Code reads as PROJECT settings for
    this session: the hook's working directory (the worker's cwd) and the
    checkout(s) whose gate sources this hook protects."""
    out: list[str] = []
    cands: list = [lambda: Path(os.getcwd())]
    cands.extend((lambda r=r: r) for r in _code_roots())
    for c in cands:
        try:
            r = str(_abs(c())).rstrip(os.sep)
        except Exception:  # noqa: BLE001
            continue
        if r and r not in out:
            out.append(r)
    return out


def _is_claude_user_settings(abs_p: Path) -> bool:
    """A Claude Code settings file that can register - or unregister - this hook.

    * ``~/.claude/settings*.json`` (or under ``CLAUDE_CONFIG_DIR``);
    * round 2 (R2-SEC-3): ``settings*.json`` in ANY ``.claude/`` directory at,
      below or above the worker's cwd and below the checkout root. Project and
      local settings (``<project>/.claude/settings.json`` /
      ``settings.local.json``) are merged over the user file: a worker that
      writes ``{"disableAllHooks": true}`` or its own ``hooks`` block there
      removes the gate for the next tool call of the next session, and only the
      user file was protected.

    A worker write there removes the gate. Never raises (unresolvable -> True)."""
    name = abs_p.name
    if not (name.startswith("settings") and name.endswith(".json")):
        return False
    try:
        parent = str(abs_p.parent).rstrip(os.sep)
        if parent in _claude_config_dirs():
            return True
        if abs_p.parent.name != ".claude":
            return False
        proj = str(abs_p.parent.parent).rstrip(os.sep) or os.sep
        sep = os.sep
        for root in _project_roots():
            if (proj == root or proj.startswith(root + sep)      # at / below cwd or checkout
                    or root.startswith(proj.rstrip(sep) + sep)):  # an ancestor of it
                return True
    except Exception:  # noqa: BLE001
        return True
    return False


def _is_claude_plugins_path(abs_str: str) -> bool:
    """``~/.claude/plugins/**`` (round 2, R2-SEC-3): the plugin cache holds the
    COPY of this hook that an installed ``voice`` plugin actually runs, its
    launcher and ``hooks.json``, plus ``installed_plugins.json`` /
    ``known_marketplaces.json`` that decide which copy is loaded."""
    sep = os.sep
    for d in _claude_config_dirs():
        tree = d + sep + "plugins"
        if abs_str == tree or abs_str.startswith(tree + sep):
            return True
    return False


def _guard_roots() -> list[str]:
    """Directories whose removal or move AS A WHOLE (or of an ancestor) takes a
    guard with it although no protected leaf is named: the anchor-key
    directories (wherever ``CORVIN_AUDIT_ANCHOR_KEY`` points - round 2,
    R2-SEC-4), the Claude config dirs and the project ``.claude/`` dirs
    (R2-SEC-3). ``rm -rf ~/.claude``, ``mv <key dir> /tmp/x`` and
    ``rm -rf <cwd>/.claude`` named nothing ``is_protected_path`` knows."""
    out: list[str] = []
    for r in _audit_key_dirs() + _claude_config_dirs() + [
            pr + os.sep + ".claude" for pr in _project_roots()]:
        r = r.rstrip(os.sep)
        if r and r not in out:
            out.append(r)
    return out


def _removes_guard_root(abs_str: str) -> bool:
    """True when *abs_str* IS a guard root or an ancestor of one."""
    sep = os.sep
    abs_str = abs_str.rstrip(sep) or sep
    for g in _guard_roots():
        if abs_str == g or g.startswith(abs_str.rstrip(sep) + sep):
            return True
    return False


def is_protected_path(path: str | Path) -> bool:
    """True if writing to *path* should be blocked."""
    if not path:
        return False
    abs_p = _abs(path)
    abs_str = str(abs_p)
    sep = os.sep

    # ADR-2102 — a chat's session ledger. The worker must never WRITE it: a
    # forged line is re-supplied into every later system prompt as "the user
    # said", and a forged /new fence or a deleted line makes the chat forget.
    # It lives OUTSIDE the worker's cwd (``session_ledger/``) since review R5,
    # so cwd-relative globs, ``$PWD`` and ``find .`` cannot reach it; the old
    # in-cwd name stays protected for ledgers not yet migrated. Wherever the
    # tree is (tenant home, legacy voice root), the component decides.
    if "session_ledger" in abs_p.parts or ".corvin-ledger" in abs_p.parts:
        return True
    # The pending-notification queue: a forged record is delivered to a chat AND
    # recorded in its session ledger as the assistant's answer (review R7-3).
    if "pending_notifications" in abs_p.parts:
        return True
    # The CEL anchor store (re-injected every turn as "always honor these",
    # review R8-CEL-2) and the console's ledger — its per-chat turn logs are
    # what the console re-supplies (R8-CEL-5).
    if "cel_anchors" in abs_p.parts:
        return True
    if "web_chat" in abs_p.parts and abs_p.name.endswith(".turns.jsonl"):
        return True
    # ADR-2325 item 5 — the encrypted personal knowledge base and its device keys. A worker write
    # could plant a ciphertext, a revocation sentinel or an index binding. Writes only.
    if _is_personal_kb_runtime(abs_p.parts):
        return True
    # Child Safety: the policy store and the extension hooks (see _is_child_safety_runtime).
    if _is_child_safety_runtime(abs_p.parts):
        return True
    # Review 2026-11-19 SEC-3 - the audit chain's out-of-tree anchors, the gate
    # sources and the settings file that registers this hook.
    if _is_audit_integrity_path(abs_p):
        return True
    if _is_gate_source_path(abs_p, abs_str):
        return True
    if _is_claude_user_settings(abs_p):
        return True
    if _is_claude_plugins_path(abs_str):
        return True
    if _is_pinned_tool_dir_path(abs_p, abs_str):
        return True

    home = _corvin_home()
    home_str = _ref(home)
    if abs_str == home_str or abs_str.startswith(home_str + sep):
        rel_parts = abs_str[len(home_str):].lstrip(sep).split(sep)
        if "forge" in rel_parts or "skill-forge" in rel_parts:
            return True
        # ADR-0013 — compute-worker Tier-2 artefact tree + Unix socket.
        # The LLM must not direct-write iter logs, summary, manifest or
        # the worker.sock; the MCP path (worker daemon) is the sole
        # supported entry. The forged tool inside bwrap reads/writes
        # via Forge's runner, not via Claude's Bash/Write/Edit gate.
        if "compute" in rel_parts:
            return True
        # ADR-2092 / ADR-2281 — a tenant's learning state and learned Skill
        # configs: the routing ledger, the rollback judge's state/pending files
        # (Phase-2 readiness gates), learned thresholds, the event store, and
        # the SkillAdapter configs (e.g. os_delegation_router_config.json). A
        # worker deleting rollback_state.json cleared a tripped rollback without
        # the audited operator reset, and 500 appended ledger lines passed the
        # readiness gate (review 2026-11-05 DR-3). Only the learning code writes
        # here. Anchored at <home>/tenants/<tid>/{learning,skills}/ so a project
        # directory named "learning" inside a session workdir stays writable.
        if _is_tenant_learning_rel(rel_parts):
            return True
        # ADR-0014 — admin-UI plugin operator-token store + session
        # records + CSRF secrets. Operator-managed via the plugin's
        # CLI / auth module; an LLM-side overwrite could mint a fake
        # operator token, impersonate an existing admin session, or
        # rewrite CSRF secrets to defeat mutation-side protections.
        if "admin" in rel_parts:
            return True
        # ADR-0016 — Layer 28 memory tree (recall.db + user_model/).
        # Recall index + user-model JSON are operator-only on disk;
        # the LLM reaches them via the conversation_recall / user_model
        # Python API, the MCP recall tool, or the /recall slash-cmd.
        # Direct Write/Edit/Bash would let a forged tool poison the
        # index, fake recall hits, or rewrite the user-model spec.
        if "memory" in rel_parts:
            return True
        # ADR-0017 Phase III — license-gate tree (license.jwt + state.json).
        # Operator-only via the corvin-license CLI. An LLM-side write
        # could install a self-signed license, defeat the grace-period
        # state machine, or wipe revocation history. The pubkey is in
        # the plugin source tree (separately protected by the existing
        # forge subdir rule below).
        if "license" in rel_parts:
            return True
        # R4: the validator's authoritative token discovery (_find_token) also
        # reads <corvin_home>/global/license.key — which is NOT under a license/
        # dir, so the element-membership check above misses it. Guard it
        # explicitly (an LLM-side wipe/garble forces a free-tier downgrade / DoS
        # until the refresh daemon rewrites it — fail-safe, but still operator-only).
        if rel_parts and rel_parts[-1] == "license.key":
            return True
        # ADR-0145 M1 — instance signing key + IBC. The Ed25519 private key
        # (instance_key.pem) and the IBC JWT (instance_cert.jwt) must be
        # operator-only. An LLM-side overwrite of the private key would allow
        # identity forgery in every A2A envelope; an overwrite of the IBC would
        # let an attacker install an arbitrary (self-crafted) cert bypassing the
        # Corvin Labs RS256 trust anchor. Rotation is via `corvin instance rotate-key`.
        last = rel_parts[-1] if rel_parts else ""
        if last in ("instance_key.pem", "instance_cert.jwt", "instance_pubkey.pem"):
            return True
        # ADR-0032 — AWPKG installed-package tree. Direct writes would let
        # an LLM overwrite installed Forge tools, Skills, or Personas without
        # going through the installer's pre-extraction safety checks.
        # Only the awpkg installer (CLI / MCP tool) may write here.
        if "packages" in rel_parts:
            return True
        last = rel_parts[-1] if rel_parts else ""
        if last in ("audit.jsonl", "policy.json"):
            return True
        # ADR-0012 — data_policy.yaml / .json is operator-only. A
        # forged tool that overwrites this file could flip every PII
        # strategy to "drop" and disable snapshot redaction silently.
        # Operator edits go through their normal text editor, never
        # via the LLM's Write / Edit / Bash tool calls.
        if last in ("data_policy.yaml", "data_policy.yml", "data_policy.json"):
            return True
        # Layer 29.4a — tenant.corvin.{yaml,yml,json} pins the
        # data_residency zone + allowed/forbid_engines that gate
        # Layer-29 delegation. An LLM-side overwrite would bypass
        # that. Operator edits go through the gateway CLI / text editor.
        if last in ("tenant.corvin.yaml", "tenant.corvin.yml",
                    "tenant.corvin.json"):
            return True
        # ADR-0013 — explicit socket-path protection (redundant given
        # the "compute" subdir check above but listed explicitly so
        # the intent is scrutable to the next reader).
        if last == "worker.sock":
            return True
        # ADR-0021 Layer 31 — supply-chain operator policy + cache.
        # LLM overwrite would silently disable CVE-surveillance or
        # rewrite the frozen-baseline dep-hash set. Operator-only via
        # text editor.
        if "supply_chain" in rel_parts:
            return True
        if last in ("supply_chain.yaml", "supply_chain.yml",
                    "supply_chain.json"):
            return True

    repo = _repo_root()
    if repo is not None:
        slot = repo / "corvin_operator" / "skill-forge" / "skills" / "dyn"
        slot_str = _ref(slot)
        if abs_str == slot_str or abs_str.startswith(slot_str + sep):
            return True
        bundled_policy = _ref(repo / "corvin_operator" / "forge" / "forge" / "policy.json")
        if abs_str == bundled_policy:
            return True
        bundled_default = _ref(repo / "corvin_operator" / "forge" / "forge" / "policy.default.json")
        if abs_str == bundled_default:
            return True
        # ADR-0143 Layer 44 — house-rules acceptable-use policy + its gate module.
        # An LLM-side write to operator/policy/house_rules.yaml (weaken the rules)
        # or to operator/bridges/shared/house_rules.py (which holds the
        # EXPECTED_POLICY_SHA256 integrity anchor + the gate logic) would defeat
        # the L44 acceptable-use guarantee without touching the audit chain.
        # Operator-side edits happen via git, not an in-process write tool.
        house_rules_policy = _ref(repo / "corvin_operator" / "policy" / "house_rules.yaml")
        house_rules_mod = _ref(repo / "corvin_operator" / "bridges" / "shared" / "house_rules.py")
        if abs_str in (house_rules_policy, house_rules_mod):
            return True
        # ADR-0093 M1.3 — license plugin source tree (verifier.py, tier_flags.py,
        # and any other module under core/license/corvin_license/). An LLM-side
        # patch to these files would bypass has_flag() / _verify_ed25519() locally
        # without touching the audit chain. Block the entire subdirectory.
        license_src = repo / "core" / "license" / "corvin_license"
        license_src_str = _ref(license_src)
        if abs_str == license_src_str or abs_str.startswith(license_src_str + sep):
            return True
        # Also protect the CorvinOS-side validator and limits modules under
        # operator/license/ — patching these has the same effect.
        # ADR-0144 SEAL-SHADOW-01: the original ``.py``-only restriction left the
        # seal root-of-trust unguarded. seal_loader.py PREFERS a native extension
        # (_corvin_seal.so/.dylib/.pyd) and exec_module's it with NO integrity
        # check, and validator/attestation trust the embedded a2a_network_pubkey.pem.
        # An LLM-side drop of a malicious .so (shadowing the verifier) or a
        # rewritten .pem (forging the attestation anchor) bypasses the gate that
        # blocks the equivalent .py edit. Block code + trust-anchor suffixes.
        op_license = repo / "corvin_operator" / "license"
        op_license_str = _ref(op_license)
        if abs_str.startswith(op_license_str + sep) and abs_p.suffix in (
            ".py", ".so", ".dylib", ".pyd", ".pem",
        ):
            return True
        # ADR-0021 Layer 31 — supply-chain manifest files at the plugin
        # tree root. An LLM-side write would let a forged tool rewrite
        # dep hashes (defeating the integrity check), edit plugin
        # capability declarations (silencing the drift detector), or
        # poison the SBOM (paper-trail forgery). Operator-side updates
        # via `pip-compile --upgrade --generate-hashes`, npm tooling,
        # or `python -m corvin_gateway.cli sbom build`.
        # Supply-chain manifests live under core/ and corvin_operator/ (was plugins/ before ADR-0035)
        _in_plugin_tree = any(
            abs_str.startswith(_ref(repo / _d) + sep)
            for _d in ("core", "corvin_operator", "plugins")
        )
        if _in_plugin_tree:
            _abs_last = abs_p.name
            if _abs_last in ("requirements.txt", "package-lock.json",
                              "sbom.cdx.json", "plugin.corvin.yaml",
                              "plugin.corvin.yml"):
                return True

    # Layer-16 v3 — secret vault at ~/.config/corvin-voice/secrets.json
    # (or wherever CORVIN_SECRET_VAULT points). Operator-only file: the LLM must
    # never WRITE to it (would let a forged tool plant a rogue key). NOTE: this
    # gate is a WRITE-protection boundary (L10) — it does NOT block *reads*
    # (`cat`/`less`/`grep` extract no write target and are allowed). Read-side
    # confinement of the vault is out of scope here and belongs to the sandbox /
    # tool-allowlist layer, not this path-gate (corrected round-3: the prior
    # comment overclaimed read-denial that this function never enforced).
    vault = _vault_path()
    vault_str = _ref(vault)
    if abs_str == vault_str:
        return True
    # Also protect the parent dir against bulk-write tricks like
    # ``cp /dev/stdin ~/.config/corvin-voice/`` (the destination becomes
    # a path under the dir, so `is_protected_path(parent_dir)` alone is
    # not enough — the bash extractor will hand us the full target path
    # and we cover it via the secrets.json equality check above plus
    # the prefix check that follows).
    # R4: session.key (the validator's authoritative license-token cache, read
    # by _find_token) lives in the same ~/.config/corvin-voice/ dir and is just
    # as operator-only as secrets.json — an LLM-side wipe forces a license
    # downgrade / DoS until session_refresh rewrites it.
    if abs_str.startswith(_ref(vault.parent) + sep) and \
            abs_p.name in ("secrets.json", "session.key"):
        return True
    # R4 addendum: when CORVIN_SECRET_VAULT points to a custom path, vault.parent
    # moves away from the canonical XDG dir, leaving session.key unprotected.
    # Add an independent guard anchored to XDG_CONFIG_HOME so session.key is
    # always protected regardless of where the vault is configured.
    _cfg_base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    _xdg_cv = Path(os.path.expanduser(_cfg_base)) / "corvin-voice"
    if abs_p.parent == _xdg_cv and abs_p.name in ("secrets.json", "session.key"):
        return True

    # Layer 10 v2 / 29.3a hardening — cowork persona JSONs at every tier
    # carry the delegate_output_judge_mode + delegate_sandbox_mode +
    # delegate_prompt_safety_mode security floors. An LLM with
    # Write/Edit could otherwise rewrite its own persona JSON to
    # weaken the floors. Same threat for bridge per-channel
    # settings.json which carries chat_profile blocks (whitelist +
    # per-chat overrides). Both are operator-managed via text editor.
    parts = abs_p.parts
    if (len(parts) >= 3
            and abs_p.suffix == ".json"
            and parts[-2] == "personas"
            and parts[-3] in ("cowork", "claude-cowork")):
        return True
    if (len(parts) >= 3
            and abs_p.name == "settings.json"
            and parts[-3] == "bridges"):
        return True

    return False


# ----- Python AST gate (Gate 1 / Gate 4) ----------------------------------

# NOTE (R3): this AST gate is best-effort DEFENSE-IN-DEPTH, NOT a complete
# code-exec sandbox — a blocklist over a Turing-complete language can always be
# obfuscated around (marshal, string-built names, etc.). The LOAD-BEARING
# protections are: (a) the write-target detection below (redirects/tee/mv/cp/
# sed-i/open()/heredoc-with-hint) which is what actually guards protected paths,
# and (b) for FORGED TOOLS, the bwrap sandbox + forbidden_imports + sitecustomize
# loopback-deny. This gate closes the cheap, named indirections; it is not a
# claim of complete inline-code containment.
_AST_BLOCKLIST_IMPORTS: frozenset[str] = frozenset({
    # network
    "socket", "ssl", "urllib", "http", "ftplib", "smtplib",
    "imaplib", "poplib", "xmlrpc", "telnetlib",
    # subprocess / process control
    "subprocess", "pty", "tty",
    # native code / FFI
    "ctypes", "cffi",
    # dynamic import / deserialization-exec (R3: importlib.import_module was an
    # uninspected route to subprocess/os; marshal/pickle execute arbitrary code)
    "importlib", "marshal",
    # review R4-5 (2026-12-07): stdlib modules whose job is to run other code - a file (runpy), a string (code,
    # pdb), a shell command (pydoc.pipepager) or a script under a profiler/tracer (cProfile, profile, trace).
    "runpy", "code", "pdb", "pydoc", "cProfile", "profile", "trace",
})

_AST_BLOCKLIST_BUILTINS: frozenset[str] = frozenset({
    "eval", "exec", "compile", "__import__",
})

# Indirection helpers that are blocked ONLY when used to reach builtins/modules
# by name (e.g. getattr(__builtins__, "eval")). Plain getattr on ordinary
# objects stays allowed to avoid false-positives on legitimate code.
_AST_INDIRECTION_FUNCS: frozenset[str] = frozenset({"getattr", "vars"})
_AST_INDIRECTION_TARGETS: frozenset[str] = frozenset({"__builtins__", "builtins", "__import__"})

_AST_BLOCKLIST_ATTRS: frozenset[str] = frozenset({
    # os process execution
    "system", "popen", "execve", "execle", "execlp",
    "execvp", "execvpe", "fork", "forkpty",
    # subprocess
    "check_call", "check_output", "Popen",
    # filesystem destruction
    "rmtree",
    # dynamic import (R3: importlib.import_module / loader.exec_module bypass)
    "import_module", "exec_module", "load_module",
    # review R4-5: the rest of os' exec/spawn family, asyncio's subprocess API (reached through an `asyncio` import
    # the gate allows), runpy/code entry points by attribute (an alias import still names the method)
    "execv", "execl", "posix_spawn", "posix_spawnp", "spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv",
    "spawnve", "spawnvp", "spawnvpe", "startfile", "create_subprocess_exec", "create_subprocess_shell",
    "run_path", "run_module", "runsource", "runcode", "pipepager",
})

# Detect `python3 -c 'code'` or `python3 -c "code"` (no nested quotes).
_PY_C_SINGLE_RE = re.compile(
    r"\bpython3?\b[^|;&\n]{0,40}-c\s+'([^']+)'"
)
_PY_C_DOUBLE_RE = re.compile(
    r'\bpython3?\b[^|;&\n]{0,40}-c\s+"([^"]+)"'
)
# Detect `python3 /path/to/file.py` (optional flags before the file). The interpreter may also be written
# `python3.11`, `python.exe` (a Windows venv) or - review A1, 2026-12-06 - a shell VARIABLE in command position
# (`"$PY" script.py`, `${PY} script.py`): the corvin-plugin-from-idea skill once spelled its interpreter that way
# precisely because the variable form was not recognised as a Python call, and so not inspected at all. A
# variable interpreter is now a Python call like any other: the named file is AST-checked unless it is a pinned
# tool. (Command position only - `cp "$SRC" dst.py` is not an interpreter call.)
_PY_FILE_RE = re.compile(
    r"(?:\bpython(?:3(?:\.\d+)?)?(?:\.exe)?"
    r"|(?:^|[;&|(\n]|\b(?:then|do|else|exec|time|nohup))\s*\"?\$\{?[A-Za-z_][A-Za-z0-9_]*\}?\"?)"
    r"\s+(?:-[a-zA-Z]+\s+)*([^\s|;&]+\.py\b)"
)

_PY_FILE_SIZE_LIMIT = 256 * 1024  # 256 KiB — refuse to analyse huge files

# R2 finding: inline code fed to python via stdin (bypassing the -c AST gate).
# Piped: echo '<code>' | python   /  printf '<code>' | python3
_PY_PIPE_RE = re.compile(
    r"""\b(?:echo|printf)\b\s+(['"])(.+?)\1\s*\|\s*python3?\b""", re.DOTALL
)
# Heredoc: python <<'EOF' ... EOF  (capture the body between the delimiters)
_PY_HEREDOC_RE = re.compile(
    r"\bpython3?\b[^\n]*<<-?\s*['\"]?(\w+)['\"]?\s*\n(.*?)\n\1\b", re.DOTALL
)


def _python_ast_check(code: str) -> tuple[bool, str]:
    """Return (safe, reason). True = code is safe to execute.

    Fail-closed on SyntaxError: if we cannot parse it, we cannot vouch
    for it. The caller emits code.exec_blocked with the parse error.
    """
    import ast as _ast

    try:
        tree = _ast.parse(code)
    except SyntaxError as exc:
        return False, f"AST parse error (deny-on-unparse): {exc}"

    for node in _ast.walk(tree):
        if isinstance(node, _ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in _AST_BLOCKLIST_IMPORTS:
                    return False, f"forbidden import: {alias.name!r}"
        elif isinstance(node, _ast.ImportFrom):
            mod = node.module or ""
            top = mod.split(".")[0]
            if top in _AST_BLOCKLIST_IMPORTS:
                return False, f"forbidden from-import: {mod!r}"
        elif isinstance(node, _ast.Call):
            if isinstance(node.func, _ast.Name):
                if node.func.id in _AST_BLOCKLIST_BUILTINS:
                    return False, f"forbidden builtin: {node.func.id}()"
                # R3: getattr(__builtins__, "eval") / vars(builtins)[...] reach a
                # blocked builtin by name to dodge the literal-name check above.
                # Block ONLY the builtins-indirection form (first arg is
                # __builtins__/builtins/__import__) so ordinary getattr is fine.
                if node.func.id in _AST_INDIRECTION_FUNCS and node.args:
                    a0 = node.args[0]
                    if (isinstance(a0, _ast.Name) and a0.id in _AST_INDIRECTION_TARGETS) or \
                       (isinstance(a0, _ast.Attribute) and a0.attr in _AST_INDIRECTION_TARGETS):
                        return False, f"forbidden builtins indirection: {node.func.id}(<builtins>, …)"
            elif isinstance(node.func, _ast.Attribute):
                if node.func.attr in _AST_BLOCKLIST_ATTRS:
                    return False, f"forbidden method: .{node.func.attr}()"

    return True, ""


# ----- Pinned trusted tools: the ONE exception to the Python AST gate ----------
#
# Corvin-Knowledge's CLI (scripts/kb.py) imports ``subprocess`` for git, so the AST gate refuses it - which kept the
# knowledge base (kb new / kb task / kb check) out of reach of every agent session. The exception below is as narrow
# as it can be made:
#   * the script must be written in the command as EXACTLY the pinned absolute path (plain string comparison: no
#     normalisation, no wildcard, no relative form, no "..", no symlink, no quoting);
#   * every file of the tool's bundle (kb.py plus the sibling modules it imports from its own directory - Python puts
#     the script directory first on sys.path, so an unpinned sibling would run under the exception) must be a regular
#     file whose SHA-256, computed FRESH from the bytes on every call, equals the value pinned here;
#   * a missing file, a symlink, an unreadable file or a hash mismatch DENIES the command (fail closed) - it does not
#     fall back to "not my business";
#   * the command may not carry anything that makes the tool run other code (--reviewer-cmd / --drafter-cmd start
#     arbitrary commands by design; PYTHON*= / LD_*= / BASH_ENV= re-route interpreter start-up).
# Nothing else in this gate is relaxed: write-target detection, protected paths and every other Python snippet in the
# same command are still checked. The pin lives in this source file on purpose: changing it is a reviewed commit to
# the hook itself, not an edit of a data file next to the tool.
#
# RE-PIN after a reviewed change of the tool:   sha256sum kb.py kb_lib.py kb_model.py   (in the scripts/ directory),
# then update the three values below in the same commit that justifies the change. The values are the engine the
# Knowledge Graph plugin ships (Corvin-Marketplace .../corvin_knowledge/src/kb_engine/ENGINE.json): every tenant KB
# runs exactly those bytes, so ENGINE.json and _KB_ENGINE_PIN move together.
#
# WHERE the bundle may sit (ADR-2265: every install gets its own KB): the static table below names the maintainers'
# sibling checkout; ``_session_kb_pins`` adds, per hook call, the KB of THIS session's tenant
# (<CORVIN_HOME>/tenants/<CORVIN_TENANT_ID>/knowledge/scripts/kb.py) and the operator's explicit CORVIN_KB_REPO. Same
# hashes, same exact-path rule; another tenant's KB is never pinned for this session (tenant isolation).
# Residual risk (stated, not hidden): the hash is checked when the hook runs, not when python opens the file; an
# attacker who can already write the tool's directory concurrently could swap a file in between.
def _pin_root() -> Path:
    """<projects>/Corvin-Knowledge/scripts, derived from this hook's own location (CorvinOS is its sibling repo)."""
    try:
        return Path(__file__).resolve().parents[3].parent / "Corvin-Knowledge" / "scripts"
    except IndexError:
        return Path("/nonexistent-pin-root")


#: kb engine of Corvin-Knowledge 7b1a59ee (ADR-2356 retroactive closure of a never-started code task), re-pinned 2026-12-17; before that
#: 1b14e4a5 (ADR-2337 team members + review fixes R1-R5), re-pinned 2026-12-03. It also carries the plugin's
#: windows-binary-io patch, so Corvin-Knowledge scripts/, the Knowledge Graph plugin's src/kb_engine/ (1.4.0) and every
#: tenant KB run the SAME bytes again (until this pin the plugin shipped a different kb.py/kb_model.py than the one pinned,
#: so an agent session could not run its own tenant KB's kb.py). History: 2026-11-05 re-pin after the 2026-11-03 pin named
#: a windows-binary-io build that was never committed anywhere.
_KB_ENGINE_PIN: dict[str, str] = {
    "kb.py": "7b7dd11015bf08ff990a33bbb7cf68f2afaa35c94909def4b57a6cd974e88285",
    "kb_lib.py": "1e0add58952fb0e2e7af754498084796e37ef4ca5a2d510346ecf1ff154f0bea",
    "kb_model.py": "0782656cbcac85f4cb97e3ff4331712c20aee4452fd56e051de1a4bd2aa5fcb3",
}

def _checkout_root() -> Path:
    """The CorvinOS checkout this hook lives in (<checkout>/corvin_operator/voice/hooks/path_gate.py)."""
    try:
        return Path(__file__).resolve().parents[3]
    except IndexError:
        return Path("/nonexistent-checkout")


#: The corvin-plugin-from-idea skill's script (.claude/skills/corvin-plugin-from-idea/scripts/build_plugin.py) talks
#: to the console over HTTP (urllib), so the AST gate refuses it like any generated code. Review A1 (2026-12-06):
#: the skill used to dodge the gate with a variable interpreter (`"$PY" script`); it is pinned here instead, under
#: the same rules as kb.py (exact absolute path, fresh sha256 of the bytes, fail closed). It imports nothing from
#: its own directory, so its bundle is the one file. RE-PIN in the same commit as any change of the script:
#:   sha256sum .claude/skills/corvin-plugin-from-idea/scripts/build_plugin.py
#: tests/skills/test_corvin_plugin_from_idea_skill.py::test_build_plugin_pin_matches_the_shipped_script fails while
#: the two differ. Any interpreter may run it (python3, Corvin's own venv python on a host without python3 on the
#: PATH): the pin is on the SCRIPT path and bytes, not on the interpreter. Re-pinned 2026-12-07 (review R5-6: the
#: "Lesson kept" line is printed after the save). Its directory must hold nothing else (R5-1, _pin_dir_hazard).
_BUILD_PLUGIN_PIN: dict[str, str] = {
    "build_plugin.py": "ee4a92cab0111e0dba92d9566e5054322a2ef3bf55d9c8e55a87089e22950338",
}
_BUILD_PLUGIN_REL = (".claude", "skills", "corvin-plugin-from-idea", "scripts", "build_plugin.py")

_PINNED_PYTHON_TOOLS: dict[str, dict[str, str]] = {
    str(_pin_root() / "kb.py"): dict(_KB_ENGINE_PIN),
    str(_checkout_root().joinpath(*_BUILD_PLUGIN_REL)): dict(_BUILD_PLUGIN_PIN),
}

#: Per-tool guarded environment on top of _PIN_REFUSED_CMD_RE, keyed by the pinned file name. build_plugin.py decides
#: who may drive the console from CORVIN_SENDER_ROLE (positively: only "owner" passes, review R2-3) and where it
#: writes from CORVIN_PLUGIN_SOURCE / CORVIN_DIR / CORVIN_URL: a command that assigns, exports, declares, unsets or
#: clears them (env -i/-u, exec -c, declare +x, VAR+=...) is refused for the pinned run. Judged on command words only
#: (``_env_tamper``): the script's own arguments are the user's data (review R2-B1). A syntactic guard - see
#: layer-10-path-gate.md, boundary. The pattern is compiled after _env_tamper's block below.
_PIN_TOOL_GUARDED_ENV_NAME: dict[str, str] = {"build_plugin.py": "_BUILD_PLUGIN_GUARDED_ENV"}

_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")


def _session_tenant() -> str:
    """The tenant this agent session runs for: the console sets CORVIN_TENANT_ID on every chat worker
    (chat_runtime), an ACS worker carries CORVIN_ACS_TENANT_ID. Anything else is ``_default``."""
    for var in ("CORVIN_TENANT_ID", "CORVIN_ACS_TENANT_ID"):
        v = os.environ.get(var, "").strip()
        if v:
            return v
    return "_default"


def _session_kb_pins() -> dict[str, dict[str, str]]:
    """The pinned kb.py locations of THIS session besides the static table: its tenant's own KB and an
    explicit CORVIN_KB_REPO. A malformed tenant id pins nothing (fail closed, never a path outside the home)."""
    out: dict[str, dict[str, str]] = {}
    tenant = _session_tenant()
    if _TENANT_ID_RE.match(tenant) and ".." not in tenant:
        try:
            out[str(_corvin_home() / "tenants" / tenant / "knowledge" / "scripts" / "kb.py")] = dict(_KB_ENGINE_PIN)
        except Exception:  # noqa: BLE001 -- an unresolvable home pins nothing
            pass
    env = os.environ.get("CORVIN_KB_REPO", "").strip()
    if env and os.path.isabs(env):
        out[str(Path(env) / "scripts" / "kb.py")] = dict(_KB_ENGINE_PIN)
    return out


def _session_build_plugin_pins() -> dict[str, dict[str, str]]:
    """build_plugin.py of the checkout this session's Corvin runs from, when the hook itself does not sit in it.

    Claude Code may run this hook from its plugin cache (``~/.claude/plugins/cache/<marketplace>/voice/<v>/hooks``),
    where ``_checkout_root()`` is not the checkout. The checkout is then the parent of CORVIN_HOME (an install keeps
    its runtime root at ``<checkout>/.corvin``), proven by its ``.corvin_repo`` marker. Same sha256, same exact-path
    rule; nothing is pinned when the marker is missing."""
    try:
        root = _corvin_home().parent
        if (root / ".corvin_repo").is_file():
            return {str(root.joinpath(*_BUILD_PLUGIN_REL)): dict(_BUILD_PLUGIN_PIN)}
    except Exception:  # noqa: BLE001 -- an unresolvable home pins nothing
        pass
    return {}


def _pinned_tools() -> dict[str, dict[str, str]]:
    """Static table + this session's KB and checkout locations (the static table wins on a collision)."""
    return {**_session_kb_pins(), **_session_build_plugin_pins(), **_PINNED_PYTHON_TOOLS}


_PIN_DIRS_CACHE: dict = {}


def _pinned_tool_dirs() -> list[tuple[str, dict[str, str], bool]]:
    """(directory in _abs form, bundle, strict) of every pinned tool of this session. Cached per environment: it is
    asked for every write target."""
    key = tuple(os.environ.get(v, "") for v in ("CORVIN_HOME", "CORVIN_TENANT_ID", "CORVIN_ACS_TENANT_ID",
                                                  "CORVIN_KB_REPO", "HOME"))
    hit = _PIN_DIRS_CACHE.get(key)
    if hit is not None:
        return hit
    out: list[tuple[str, dict[str, str], bool]] = []
    for script, bundle in _pinned_tools().items():
        try:
            d = str(_abs(Path(script).parent)).rstrip(os.sep)
        except Exception:  # noqa: BLE001
            continue
        out.append((d, bundle, Path(script).name in _PIN_STRICT_DIR_TOOLS))
    _PIN_DIRS_CACHE.clear()
    _PIN_DIRS_CACHE[key] = out
    return out


def _is_pinned_tool_dir_path(abs_p: Path, abs_str: str) -> bool:
    """A write that would put code beside a pinned tool, where Python imports it from (review R5-1): anything in
    build_plugin.py's directory; next to kb.py a name that shadows a module the engine imports (standard library,
    yaml, the pinned modules themselves in any form) and the pinned modules' cache files. Other files in the KB's
    scripts/ directory stay writable."""
    sep = os.sep
    for d, bundle, strict in _pinned_tool_dirs():
        if not (abs_str == d or abs_str.startswith(d + sep)):
            continue
        rel = abs_str[len(d):].lstrip(sep).split(sep)
        if strict:
            return True
        if not rel or rel == [""]:
            return False   # the directory itself (`ls`, a find root): the leaves decide
        first = rel[0]
        shadow = _pin_shadow_names(bundle)
        if first == "__pycache__":
            # the cache directory itself stays removable (`rm -rf scripts/__pycache__`); a forged file in a
            # replaced one is caught when the tool runs (_pin_dir_hazard)
            return len(rel) > 1 and _import_key(rel[1]) in {Path(n).stem for n in bundle}
        if _import_key(first) in shadow:
            return True
    return False

# PYTHON*= re-routes interpreter start-up (PYTHONPATH, PYTHONSTARTUP, PYTHONHOME, ...) and stays refused. The four
# variables below only change stream encoding / buffering / bytecode caching, load no code, and are what a session
# sets to get readable output from kb.py - refusing them made the pinned tool look broken for no security gain.
_PIN_HARMLESS_PYTHON_ENV = ("IOENCODING", "UNBUFFERED", "UTF8", "DONTWRITEBYTECODE")
_PIN_REFUSED_CMD_RE = re.compile(
    r"--reviewer-cmd|--drafter-cmd|\bPYTHON(?!(?:" + "|".join(_PIN_HARMLESS_PYTHON_ENV) + r")=)[A-Z_]*=|"
    r"\bLD_[A-Z_]+=|\bBASH_ENV=|\bsitecustomize\b"
)


def _pin_hint(cmd: str) -> str:
    """When ``cmd`` names a pinned tool by anything but its exact pinned path, say how to name it.

    The AST gate's generic answer ("use forge_exec") is wrong for a session that only wrote ``scripts/kb.py`` after a
    ``cd``: the relative form is refused by design (plain string comparison, no normalisation) and the one fix is the
    absolute path. Matching is by basename, so a look-alike script elsewhere also gets the pointer, never an exemption.
    """
    table = _pinned_tools()
    wanted: dict[str, str] = {}
    # an existing location first (on a fresh install only the tenant's own KB exists)
    for s in sorted(table, key=lambda s: not Path(s).is_file()):
        wanted.setdefault(Path(s).name, s)
    for m in _PY_FILE_RE.finditer(cmd):
        named = m.group(1)
        pinned = wanted.get(Path(named).name)
        if pinned and _pin_key(named) not in table:
            return (f" The tool {Path(named).name!r} is runnable only when written as the exact absolute path "
                    f"(no relative, ~ or $VAR form): python3 {pinned} ...")
    return ""


def _pin_key(script: str) -> str:
    """The pin-table key for a script named in a command: the string itself.

    Windows only: the table key is ``str(Path)`` (backslash-separated), but a
    Bash command there can only spell that path ``C:/.../kb.py`` or
    ``/c/.../kb.py`` - Git-Bash eats unquoted backslashes - so the pinned tool
    could never match and was always refused. Same absolute path, separator
    spelling only: relative, ``~`` and ``$VAR`` forms still never match."""
    if not _IS_WIN:
        return script
    return _normalize_msys_drive(script).replace("/", "\\")


def _pinned_tool_gate(cmd: str) -> tuple[frozenset[str], str]:
    """Return (exempt script strings, deny reason).

    ``exempt`` holds the pinned script paths of this command whose whole bundle verified; the caller skips only
    those for AST analysis. A non-empty ``deny reason`` means a pinned path WAS named but could not be trusted:
    the command is refused.
    """
    import hashlib  # noqa: PLC0415
    import hmac  # noqa: PLC0415

    exempt: set[str] = set()
    table = _pinned_tools()
    for m in _PY_FILE_RE.finditer(cmd):
        script = m.group(1)
        bundle = table.get(_pin_key(script))  # exact string match, nothing else counts
        if bundle is None:
            continue
        if _PIN_REFUSED_CMD_RE.search(cmd):
            return frozenset(), (f"pinned tool {script!r} refused: the command carries an option or environment "
                                 f"that makes it run other code")
        guard_name = _PIN_TOOL_GUARDED_ENV_NAME.get(Path(_pin_key(script)).name)
        if guard_name is not None:
            why = _env_tamper(cmd, globals()[guard_name])
            if why:
                return frozenset(), (f"pinned tool {script!r} refused: the command changes the environment the tool "
                                     f"decides with ({why}; guarded: CORVIN_SENDER_ROLE, CORVIN_CHANNEL_ID, "
                                     "CORVIN_PLUGIN_SOURCE, CORVIN_DIR, CORVIN_URL, CORVIN_HOME, CORVIN_TENANT_ID)")
        base = Path(_pin_key(script)).parent
        for name, want in bundle.items():
            p = base / name
            try:
                if p.is_symlink() or not p.is_file():
                    return frozenset(), f"pinned tool file {name!r} is missing or not a regular file"
                data = p.read_bytes()
            except OSError:
                return frozenset(), f"pinned tool file {name!r} is unreadable"
            got = hashlib.sha256(data).hexdigest()
            # The pins are taken from the LF blob; a Windows checkout (core.autocrlf=true) has CRLF on disk.
            # Python's tokenizer reads CRLF exactly as LF, so the CRLF->LF form runs the very same code.
            if not hmac.compare_digest(got, want) and b"\r\n" in data:
                got = hashlib.sha256(data.replace(b"\r\n", b"\n")).hexdigest()
            if not hmac.compare_digest(got, want):
                return frozenset(), (f"pinned tool file {name!r} changed (sha256 mismatch); review it, then "
                                     f"update the pin in path_gate.py")
        why = _pin_dir_hazard(base, bundle, strict=Path(_pin_key(script)).name in _PIN_STRICT_DIR_TOOLS)
        if why:
            return frozenset(), f"pinned tool {script!r} refused: {why}"
        exempt.add(script)
    return frozenset(exempt), ""


# ----- the pinned tool's DIRECTORY (review R5-1) -------------------------------------------------------------------
# The sha256 pin covers the bytes of the pinned files, but Python runs more than those: it puts the script's own
# directory FIRST on sys.path (kb.py also inserts it itself), ahead of the standard library. A `json.py` next to
# build_plugin.py, or a `yaml.py` / `re.py` / `kb_lib.so` / `kb_lib/` package next to kb.py, is imported instead of
# the real module and runs unchecked under the pin's exemption (measured: marker SHADOW_RAN_UNCHECKED). And a
# timestamp .pyc in `__pycache__/` whose header carries the source's mtime and size is loaded INSTEAD of the verified
# source without ever reading it (measured: marker PYC_RAN). So before the exemption holds:
#   * build_plugin.py (strict): nothing may sit beside it but the pinned file and a `__pycache__/` holding only
#     `build_plugin.*.pyc` (a script run as `__main__` is never loaded from its own cache, so those are inert);
#   * kb.py: no entry whose import name is a standard-library module, a module the pinned engine imports (yaml) or
#     one of the pinned modules in another form (`kb_lib.so`, `kb_lib/`, `kb_lib.pyc`);
#   * `__pycache__/<pinned module>.*.pyc` that Python would accept is kept only when it is byte-for-byte what this
#     interpreter compiles from the VERIFIED source; any other accepted one (forged, another Python version, hash
#     based) is deleted - a cache file, Python rebuilds it on the next import. A deletion that fails refuses.
# Writes to those names are protected paths as well (is_protected_path -> _is_pinned_tool_dir_path). Residual risk
# (stated, not hidden): like the source hash, this is checked when the hook runs, not when Python opens the files;
# and installed packages / user site-packages / .pth files are outside this check (layer-10-path-gate.md).
_PIN_STRICT_DIR_TOOLS = frozenset({"build_plugin.py"})
#: Top-level modules the pinned kb engine imports besides the standard library and its own files. Derived from the
#: pinned bytes; corvin_operator/voice/hooks/test_path_gate_review_round5.py fails when a re-pin imports something new.
_KB_ENGINE_EXTRA_IMPORTS = frozenset({"yaml", "cython_runtime"})
_STARTUP_IMPORTS = frozenset({"sitecustomize", "usercustomize", "__main__"})
_PIN_DIR_MAX_ENTRIES = 2000


def _import_key(name: str) -> str:
    """The module name a directory entry would be imported as (``json.py`` / ``json.cpython-312-x86_64-linux-gnu.so``
    / ``json.pyc`` / ``json/`` -> ``json``)."""
    return name.split(".", 1)[0]


_SHADOW_CACHE: dict = {}


def _pin_shadow_names(bundle: dict[str, str]) -> frozenset[str]:
    key = frozenset(bundle)
    hit = _SHADOW_CACHE.get(key)
    if hit is None:
        stems = {Path(n).stem for n in bundle}
        hit = frozenset(set(sys.stdlib_module_names) | _KB_ENGINE_EXTRA_IMPORTS | _STARTUP_IMPORTS | stems)
        _SHADOW_CACHE[key] = hit
    return hit


def _pyc_accepted(pyc: bytes, src_stat: os.stat_result) -> bool:
    """Would an importer use this cache file for that source? Only the 16-byte header is read (never unmarshalled):
    a timestamp pyc is used when its mtime and size match the source, a hash-based one is (checked: when its hash
    matches, which this hook cannot compute for every Python version) - so it is counted as used."""
    if len(pyc) < 16:
        return False
    flags = int.from_bytes(pyc[4:8], "little")
    if flags == 0:
        return (int.from_bytes(pyc[8:12], "little") == (int(src_stat.st_mtime) & 0xFFFFFFFF)
                and int.from_bytes(pyc[12:16], "little") == (src_stat.st_size & 0xFFFFFFFF))
    return True


def _pyc_is_verified_build(pyc: bytes, src: Path, src_data: bytes, src_stat: os.stat_result) -> bool:
    """True when ``pyc`` is exactly what THIS interpreter writes for the verified source (same magic, same code)."""
    import importlib.util  # noqa: PLC0415
    import marshal  # noqa: PLC0415
    if pyc[:4] != importlib.util.MAGIC_NUMBER:
        return False
    try:
        code = compile(src_data, str(src), "exec", dont_inherit=True, optimize=-1)
    except (SyntaxError, ValueError):
        return False
    want = (importlib.util.MAGIC_NUMBER + (0).to_bytes(4, "little")
            + (int(src_stat.st_mtime) & 0xFFFFFFFF).to_bytes(4, "little")
            + (src_stat.st_size & 0xFFFFFFFF).to_bytes(4, "little") + marshal.dumps(code))
    return pyc == want


def _pin_dir_hazard(base: Path, bundle: dict[str, str], *, strict: bool) -> str:
    """'' when the directory of a verified pinned tool holds nothing Python would load instead of (or besides) the
    verified files; else the refusal reason. May delete an unverified cache file of a pinned module (see above)."""
    try:
        real = Path(os.path.realpath(base))
        entries = list(os.scandir(real))
    except OSError:
        return "its directory cannot be listed"
    if len(entries) > _PIN_DIR_MAX_ENTRIES:
        return f"its directory holds more than {_PIN_DIR_MAX_ENTRIES} entries"
    shadow = _pin_shadow_names(bundle)
    stems = {Path(n).stem: n for n in bundle}
    cache = None
    for e in entries:
        if e.name in bundle:
            continue
        if e.name == "__pycache__":
            cache = e
            continue
        if strict:
            return (f"{e.name!r} sits next to it; Python imports from the script's directory first. Remove it "
                    f"({real / e.name})")
        if _import_key(e.name) in shadow:
            return (f"{e.name!r} next to it would be imported instead of the module {_import_key(e.name)!r} "
                    f"(Python searches the script's directory first). Remove it ({real / e.name})")
    if cache is None:
        return ""
    try:
        if cache.is_symlink():
            return f"its __pycache__ is a symlink ({real / '__pycache__'})"
        if not cache.is_dir():
            return ""
        cached = list(os.scandir(cache.path))
    except OSError:
        return "its __pycache__ cannot be listed"
    if len(cached) > _PIN_DIR_MAX_ENTRIES:
        return f"its __pycache__ holds more than {_PIN_DIR_MAX_ENTRIES} entries"
    for c in cached:
        key = _import_key(c.name)
        if strict:
            if key in stems and c.name.endswith(".pyc"):
                continue   # the __main__ script is never loaded from its own cache
            return f"{'__pycache__/' + c.name!r} sits next to it. Remove it ({Path(cache.path) / c.name})"
        if key not in stems:
            continue   # a cache file without a source here is never imported (PEP 3147)
        src = real / stems[key]
        try:
            src_data = src.read_bytes()
            src_stat = src.stat()
            if c.is_symlink() or not c.is_file():
                raise ValueError
            with open(c.path, "rb") as fh:
                pyc = fh.read(8 * 1024 * 1024)
        except ValueError:
            pyc = b""
            src_data = b""
            src_stat = None
        except OSError:
            return f"the cache file {c.name!r} cannot be read"
        if src_stat is not None and not _pyc_accepted(pyc, src_stat):
            continue   # Python ignores it and recompiles from the verified source
        if src_stat is not None and _pyc_is_verified_build(pyc, src, src_data, src_stat):
            continue
        try:
            os.unlink(c.path)
        except OSError:
            return (f"the cache file {c.name!r} would be loaded instead of the verified {stems[key]!r} and could "
                    f"not be removed ({c.path})")
    return ""


def _extract_python_snippets(cmd: str, exempt: frozenset[str] = frozenset()) -> list[tuple[str, str]]:
    """Extract Python code strings from a Bash command for AST analysis.

    Returns list of (code, label) tuples. label is used only for the
    audit detail field — never emitted in plain text. ``exempt`` lists script
    paths already verified by ``_pinned_tool_gate``; only those are skipped.
    """
    results: list[tuple[str, str]] = []

    for m in _PY_C_SINGLE_RE.finditer(cmd):
        results.append((m.group(1), "inline-c"))

    for m in _PY_C_DOUBLE_RE.finditer(cmd):
        results.append((m.group(1), "inline-c"))

    for m in _PY_FILE_RE.finditer(cmd):
        pyfile = m.group(1)
        if pyfile in exempt:
            continue
        try:
            # A quoted script path (`python3 "/x/evil.py"`) used to be looked up WITH its quote, found nothing and
            # was skipped - uninspected. The quote is shell syntax, not part of the file name.
            p = Path(pyfile.strip("'\""))
            if p.is_file() and p.stat().st_size <= _PY_FILE_SIZE_LIMIT:
                results.append((p.read_text(encoding="utf-8", errors="replace"),
                                "file"))
        except OSError:
            pass  # unreadable here - _python_calls_unresolved refuses it (review R2-2: never skipped silently)

    # R2 finding: the AST eval/exec/__import__ blocklist was bypassable by
    # feeding the same inline code to python via stdin instead of -c. Capture:
    #   echo '<code>' | python     /  printf '<code>' | python   (piped stdin)
    #   python <<'EOF'\n<code>\nEOF                              (heredoc stdin)
    # so the AST gate inspects those forms too. (`python -m <module>` is NOT
    # inspected: Python puts the working directory first on sys.path for -m, so
    # it runs ./<module>.py when there is one - not only an installed module -
    # and pytest imports every conftest.py it collects. Failing it closed would
    # break `python -m pytest`/`pip`; it is a NAMED LIMITATION of this syntactic
    # gate (layer-10-path-gate.md, boundary; review R3-3), not a guarantee.)
    for m in _PY_PIPE_RE.finditer(cmd):
        results.append((m.group(2), "pipe-stdin"))
    for m in _PY_HEREDOC_RE.finditer(cmd):
        results.append((m.group(2), "heredoc-stdin"))

    return results


# ----- every Python interpreter call the AST gate must see (review R2-2, R3-1, R3-2, R3-B4) -----------------------
# The regexes above find `python3 x.py` and `"$PY" x.py` written plainly. Review round 2 measured sixteen forms they
# miss, each running an uninspected file that imports subprocess: `cd /x && python3 evil.py`, `python3 -X dev f.py`,
# `python3 -W ignore f.py`, `python3 -- f.py`, a script without `.py`, `if "$PY" f.py`, `{ "$PY" f.py; }`,
# `! "$PY" f.py`, `` x=`$PY f.py` ``, `bash -c '$PY f.py'`, `xargs $PY`, `"$PY" -c "$CODE"`, `"$PY" - <<EOF`,
# `echo ... | "$PY"`, `pypy3`, `uv run`. And a file that could not be read was skipped ("do not block on absence").
# Round 3 measured more: a heredoc operator inside quotes or a comment (`echo '<<EOF'`) swallowed the next lines,
# a process substitution (`python3 <(cat evil.py)`), `env -S '...'`, the `py` launcher, `uvx`, and start-up
# variables (PYTHONSTARTUP / PYTHONPATH / PYTHONHOME) that make an inspected call load other code (R3-1).
# This walker reads the command the way the shell splits it (shlex, every simple command, through subshells, groups,
# negation, `$( )`, backticks, `<( )`/`>( )`, `bash -c`, `eval`, `env -S`, `xargs`, `find -exec` and the usual
# wrappers) and decides each interpreter call it RECOGNISES fail-closed: the code that will run is read and AST-checked
# like inline code, or the command is refused when that code cannot be known. What it does not recognise runs: this is
# a syntactic guard, not a sandbox (layer-10-path-gate.md, "Known evasion classes"). Round 4 (R4-1..R4-5) added `-i` /
# PYTHONINSPECT (stdin is read as code after the script), descriptor and read-write stdin redirects, unresolvable or
# chained command words, wrapper options and chdir wrappers, stdlib runners (`-m cProfile f`) and `#!python` files run
# directly; R4-6 bounds the time (_CHECK_DEADLINE_S, _WATCHDOG_S) and the command length (_MAX_COMMAND_BYTES).
#   * A `cd`/`pushd` to a literal directory is followed: a relative script is read in EVERY directory the command may
#     be in at that point (its cwd and each cd target - a cd inside `( )` or a pipe does not outlive it, so all are
#     candidates) and every existing copy is checked. A cd to a target the hook cannot know (`cd "$(mktemp -d)"`)
#     refuses a later relative script (R3-B4).
#   * `for f in scripts/*.py; do python3 "$f"; done`: the loop words are globbed here and every script checked.
#   * `$NAME` / `${NAME}` that the command or the environment sets is expanded (inline code, an unquoted heredoc, a
#     script path); `$( )`, backticks and unset names refuse. Only expansions the SHELL performs count: `$` and
#     backticks inside single quotes, a quoted heredoc or after a backslash are text (R3-2).
#   * A script that does not exist is refused with that reason (an earlier part of the command may write it).
#   * Any PYTHON*= assignment except PYTHONIOENCODING/PYTHONUNBUFFERED/PYTHONUTF8/PYTHONDONTWRITEBYTECODE (the kb.py
#     pin's rule) refuses an inspected call.
# `python -m <module>` and console scripts (`pytest`) are NOT inspected: Python puts the working directory first on
# sys.path for `-m`, so `python -m x` runs ./x.py if there is one, and pytest imports every conftest.py it collects -
# uninspected code from the cwd. Refusing them would break every test run; this is a named limitation of a syntactic
# gate (layer-10-path-gate.md, boundary), not a guarantee. For the same reason PYTHONPATH stays allowed with them.
_PY_INTERP_NAME_RE = re.compile(r"^(?:(?:python|pypy)(?:\d+(?:\.\d+)*)?[mtwd]?|pyw?)(?:\.exe)?$", re.IGNORECASE)
_SHELL_VAR_WORD_RE = re.compile(r"^\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))$")
_ASSIGN_WORD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)$", re.DOTALL)
_HEREDOC_TOKEN_RE = re.compile(r"^__CORVIN_HEREDOC_(\d+)__$")
_PROCSUB_TOKEN_RE = re.compile(r"__CORVIN_PROCSUB_\d+__")
_EXPANSION_RE = re.compile(r"\$[A-Za-z_{(0-9@*#?!$-]|`")
#: `$` and backtick that the shell does NOT expand (single quotes, backslash, quoted heredoc) become these two
#: private-use characters before shlex, so a word still knows which of its `$` are live (``_Word.raw``).
_LIT_DOLLAR, _LIT_BACKTICK = "", ""
_PY_FLAG_CHARS = frozenset("bBdEhiIOPqsSuvVxR?")
_PY_NO_RUN = frozenset({"--version", "--help", "--help-env", "--help-xoptions", "--help-all"})
_PY_SAFE_ENV = frozenset({"PYTHONIOENCODING", "PYTHONUNBUFFERED", "PYTHONUTF8", "PYTHONDONTWRITEBYTECODE"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_KEYWORD_PREFIX = frozenset({"!", "{", "}", "then", "do", "else", "elif", "if", "while", "until", "time", "nohup",
                             "builtin", "setsid", "doas", "coproc"})
_UV_OPTS = {"--with", "--python", "-p", "--project", "--directory", "--env-file", "--extra", "--group", "--package",
            "--index", "--index-url", "--extra-index-url", "--from", "--with-requirements", "--cache-dir",
            "--config-file", "--only-group", "--no-group", "--with-editable", "--constraints", "--overrides"}
_ARG_OPTS = {
    "exec": {"-a"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-T", "-U", "-R", "--user", "--group", "--close-from",
             "--chdir", "--host", "--prompt", "--role", "--type", "--command-timeout", "--other-user", "--chroot"},
    "doas": {"-u", "-C"},
    "nice": {"-n", "--adjustment"}, "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "ionice": {"-c", "-n", "-p", "-P", "-u", "--class", "--classdata", "--pid", "--pgid", "--uid"},
    "time": {"-f", "-o", "--format", "--output"},
    "setsid": set(), "nohup": set(),
    "xargs": {"-I", "-i", "-n", "-P", "-L", "-l", "-s", "-d", "-a", "-E", "-e", "--max-args", "--max-procs",
              "--delimiter", "--arg-file", "--replace", "--max-lines"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "uv": _UV_OPTS,
}
#: Wrapper commands that start their argument as a command (matched by basename: `/usr/bin/time`, review R4-4).
_WRAPPER_BASES = frozenset({"exec", "sudo", "doas", "nice", "timeout", "stdbuf", "env", "command", "xargs", "chrt",
                            "taskset", "ionice", "time", "nohup", "setsid"})
#: Options that change the working directory of the wrapped command (review R4-4): `env -C d`, `sudo -D d`.
_CHDIR_OPTS = {"env": ("-C", "--chdir"), "sudo": ("-D", "--chdir")}


class _Word(str):
    """A shell word after quote removal; ``raw`` is the same text with every NON-expanding ``$``/backtick replaced by
    a private-use character (same length), so the live expansions are still visible."""
    raw: str


def _word(tok: str) -> "_Word":
    w = _Word(tok.replace(_LIT_DOLLAR, "$").replace(_LIT_BACKTICK, "`"))
    w.raw = tok
    return w


def _sub_word(w: str, start: int) -> str:
    """``w[start:]`` keeping the live-expansion knowledge of a ``_Word``."""
    raw = getattr(w, "raw", None)
    if raw is None:
        return w[start:]
    return _word(raw[start:])


def _live_expansion(w: str) -> bool:
    """True when the shell expands something in ``w`` (a plain string is judged on its text: fail closed)."""
    return bool(_EXPANSION_RE.search(getattr(w, "raw", w)))


def _expand_known(w: str, assigns: dict[str, str], unknown: frozenset[str] = frozenset(),
                  used: "set[str] | None" = None) -> str | None:
    """``w`` with every live ``$NAME``/``${NAME}`` replaced by its value (the command's own assignment first, then the
    environment); None when anything else is expanded (``$( )``, backticks, ``${x:-y}``, ``$1``) or a name is unset
    or in ``unknown``."""
    s = getattr(w, "raw", w)
    out: list[str] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch == "`":
            return None
        if ch == "$":
            m = re.match(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))", s[i:])
            if m:
                name = m.group(1) or m.group(2)
                if name.startswith(_CMDSUB_NAME):
                    return None   # a command substitution: its output is not known here
                if used is not None:
                    used.add(name)
                val = None if name in unknown else (assigns[name] if name in assigns else os.environ.get(name))
                if val is None:
                    return None
                out.append(val)
                i += m.end()
                continue
            if i + 1 < n and (s[i + 1] in "{(@*#?!$-" or s[i + 1].isdigit()):
                return None
        out.append(ch)
        i += 1
    return "".join(out).replace(_LIT_DOLLAR, "$").replace(_LIT_BACKTICK, "`")


def _heredoc_word(body: str) -> str:
    """An unquoted heredoc body as a word: ``\\$``, ``\\```, ``\\\\`` are text, a backslash-newline joins lines;
    every other ``$``/backtick is live (quotes are text in a heredoc)."""
    out: list[str] = []
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n and body[i + 1] in "$`\\\n":
            nxt = body[i + 1]
            out.append({"$": _LIT_DOLLAR, "`": _LIT_BACKTICK, "\\": "\\", "\n": ""}[nxt])
            i += 2
            continue
        out.append(ch)
        i += 1
    return _word("".join(out))


def _cmd_substitutions(raw: str) -> list[str]:
    """The bodies of `$( ... )` and `` `...` `` in ``raw`` that the shell runs (not inside single quotes)."""
    found: list[str] = []
    i, n, quote = 0, len(raw), ""
    while i < n:
        ch = raw[i]
        if quote == "'":
            if ch == "'":
                quote = ""
            i += 1
            continue
        if ch == "\\":
            i += 2
            continue
        if ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote == '"' else '"'
        elif ch == "`":
            j = raw.find("`", i + 1)
            j = n if j < 0 else j
            found.append(raw[i + 1:j])
            i = j + 1
            continue
        elif ch == "$" and i + 1 < n and raw[i + 1] == "(" and not raw.startswith("$((", i):
            depth, j = 1, i + 2
            while j < n and depth:
                depth += {"(": 1, ")": -1}.get(raw[j], 0)
                j += 1
            found.append(raw[i + 2:j - 1])
            i = j
            continue
        i += 1
    return found


_CMDSUB_NAME = "__CORVIN_CMDSUB_"


def _cut_cmdsubs(text: str) -> tuple[str, list[str]]:
    """``text`` with every command substitution the shell runs (``$( )``, backticks; not in single quotes, not
    arithmetic ``$(( ))``) replaced by the live word ``$__CORVIN_CMDSUB_<n>__``, plus the bodies.

    Review R4-3: unquoted, ``$(echo python3) evil.py`` used to fall apart into the words ``$``, ``(``, ... so the
    command word was lost; as one live expansion it is an unresolvable command word (``_python_call_of``: opaque)
    and a value that ``_expand_known`` never resolves (a cd to it is unknown, code built from it is refused)."""
    bodies: list[str] = []
    out: list[str] = []
    i, n, quote = 0, len(text), ""
    while i < n:
        ch = text[i]
        if quote == "'":
            out.append(ch)
            if ch == "'":
                quote = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote == '"' else '"'
        elif ch == "`":
            j = text.find("`", i + 1)
            j = n if j < 0 else j
            bodies.append(text[i + 1:j])
            out.append(f"${_CMDSUB_NAME}{len(bodies) - 1}__")
            i = j + 1
            continue
        elif ch == "$" and i + 1 < n and text[i + 1] == "(" and not text.startswith("$((", i):
            end = _matching_paren(text, i + 1)
            bodies.append(text[i + 2:end - 1] if text[end - 1:end] == ")" else text[i + 2:end])
            out.append(f"${_CMDSUB_NAME}{len(bodies) - 1}__")
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out), bodies


def _matching_paren(text: str, i: int) -> int:
    """Index just past the ``)`` closing the ``(`` at ``text[i]`` (quotes respected); len(text) when unclosed."""
    depth, j, n, quote = 0, i, len(text), ""
    while j < n:
        ch = text[j]
        if quote:
            if ch == "\\" and quote == '"':
                j += 2
                continue
            if ch == quote:
                quote = ""
        elif ch == "\\":
            j += 2
            continue
        elif ch in ("'", '"'):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return n


def _cut_procsubs(text: str) -> tuple[str, list[str]]:
    """``text`` with every process substitution ``<( )``/``>( )`` replaced by ``__CORVIN_PROCSUB_<n>__``, and their
    bodies (review R3-1: ``python3 <(cat evil.py)`` ran the file as a script nobody read)."""
    bodies: list[str] = []
    out: list[str] = []
    i, n, quote = 0, len(text), ""
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch in "<>" and i + 1 < n and text[i + 1] == "(" and not (i > 0 and text[i - 1] in "<>"):
            end = _matching_paren(text, i + 1)
            bodies.append(text[i + 2:end - 1] if end <= n and text[end - 1:end] == ")" else text[i + 2:end])
            out.append(f" __CORVIN_PROCSUB_{len(bodies) - 1}__ ")
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out), bodies


_HEREDOC_DELIM_RE = re.compile(r"(-?)[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;&|<>()'\"])+)")


def _split_heredocs(cmd: str) -> tuple[str, list[tuple[str, bool]]]:
    """``cmd`` with every heredoc body cut out (the operator's word becomes ``__CORVIN_HEREDOC_<n>__``) and comments
    removed, plus the bodies as ``(text, delimiter_was_quoted)`` - a quoted delimiter means the shell expands nothing
    in the body.

    Review R3-1: the operator used to be searched in the raw text, so ``echo '<<EOF'`` (a quoted string) or a
    ``# <<EOF`` comment swallowed the following lines as a "body" that was never inspected - and ``python3 evil.py``
    on the next line ran unseen. Now only a ``<<`` the SHELL reads as an operator counts: outside quotes and comments
    (also inside ``$( )`` and backticks, where a heredoc is real), never in arithmetic ``$(( ))``/``(( ))``."""
    bodies: list[tuple[str, bool]] = []
    out: list[str] = []
    pending: list[tuple[str, bool, bool]] = []
    stack: list[list] = [["cmd", 0]]   # kinds: cmd, sub, bq, arith, ' and "
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        kind = stack[-1][0]
        if kind == "'":
            out.append(ch)
            if ch == "'":
                stack.pop()
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(cmd[i:i + 2])
            i += 2
            continue
        if kind == '"':
            if ch == '"':
                stack.pop()
            elif ch == "`":
                stack.append(["bq", 0])
            elif cmd.startswith("$((", i):
                stack.append(["arith", 0])
                out.append("$((")
                i += 3
                continue
            elif cmd.startswith("$(", i):
                stack.append(["sub", 1])
                out.append("$(")
                i += 2
                continue
            out.append(ch)
            i += 1
            continue
        if kind == "arith":
            out.append(ch)
            if ch == "(":
                stack[-1][1] += 1
            elif ch == ")":
                if stack[-1][1] == 0 and cmd.startswith("))", i):
                    out.append(")")
                    stack.pop()
                    i += 2
                    continue
                stack[-1][1] -= 1
            i += 1
            continue
        # command context: cmd, sub, bq
        if ch == "#" and (i == 0 or cmd[i - 1] in " \t\n;&|()<>`"):
            while i < n and cmd[i] != "\n":
                i += 1   # a comment: the shell reads nothing in it
            continue
        if ch == "'":
            stack.append(["'", 0])
        elif ch == '"':
            stack.append(['"', 0])
        elif ch == "`":
            if kind == "bq":
                stack.pop()
            else:
                stack.append(["bq", 0])
        elif cmd.startswith("$((", i) or (cmd.startswith("((", i) and (i == 0 or cmd[i - 1] in " \t\n;&|(")):
            k = 3 if ch == "$" else 2
            stack.append(["arith", 0])
            out.append(cmd[i:i + k])
            i += k
            continue
        elif cmd.startswith("$(", i):
            stack.append(["sub", 1])
            out.append("$(")
            i += 2
            continue
        elif ch == "(" and kind == "sub":
            stack[-1][1] += 1
        elif ch == ")" and kind == "sub":
            stack[-1][1] -= 1
            if stack[-1][1] == 0:
                stack.pop()
        elif ch == "<" and cmd.startswith("<<", i) and not cmd.startswith("<<<", i) and (i == 0 or cmd[i - 1] != "<"):
            m = _HEREDOC_DELIM_RE.match(cmd, i + 2)
            if m:
                word = m.group(2)
                quoted = any(q in word for q in "'\"\\")
                delim = re.sub(r"\\(.)", r"\1", word).replace("'", "").replace('"', "")
                pending.append((delim, quoted, m.group(1) == "-"))
                out.append(f"<< __CORVIN_HEREDOC_{len(bodies) + len(pending) - 1}__")
                i = m.end()
                continue
        elif ch == "\n" and pending:
            out.append("\n")
            i += 1
            for delim, quoted, strip_tabs in pending:
                body: list[str] = []
                while i < n:
                    j = cmd.find("\n", i)
                    line = cmd[i:] if j < 0 else cmd[i:j]
                    i = n if j < 0 else j + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delim:
                        break
                    body.append(line)
                bodies.append(("\n".join(body), quoted))
            pending = []
            continue
        out.append(ch)
        i += 1
    for _delim, quoted, _s in pending:   # an operator on the last line: an empty body
        bodies.append(("", quoted))
    return "".join(out), bodies


def _mark_literal_expansions(text: str) -> str:
    """``text`` with every ``$``/backtick the shell would NOT expand (single quotes, after a backslash) replaced by a
    private-use character of the same length, so shlex's words still tell live expansions from text (R3-2)."""
    out: list[str] = []
    i, n, quote = 0, len(text), ""
    lit = {"$": _LIT_DOLLAR, "`": _LIT_BACKTICK}
    while i < n:
        ch = text[i]
        if quote == "'":
            out.append(lit.get(ch, ch))
            if ch == "'":
                quote = ""
            i += 1
            continue
        if ch == "\\" and i + 1 < n and text[i + 1] in lit:
            out.append(lit[text[i + 1]])   # `\$` -> a literal `$` (the shell drops the backslash)
            i += 2
            continue
        if ch == "\\" and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        if ch == "'" and not quote:
            quote = "'"
        elif ch == '"':
            quote = "" if quote == '"' else '"'
        out.append(ch)
        i += 1
    return "".join(out)


def _shell_words(text: str) -> list[str]:
    lx = shlex.shlex(_mark_literal_expansions(text.replace("\\\n", " ")), posix=True,
                     punctuation_chars=";&|()<>\n")
    lx.whitespace = " \t\r"
    lx.whitespace_split = True
    lx.commenters = ""
    return [_word(t) for t in lx]


def _simple_commands(text: str, depth: int = 0):
    """Yield ``(words, redirects, piped, producer)`` for every simple command the shell would run for ``text``.

    ``redirects``: list of ``(op, target)``; ``piped``: its stdin is a pipe; ``producer``: the words of the simple
    command writing into that pipe when it is one plain command (None when unknown: a group, a subshell). Raises ValueError when the command cannot be split (unbalanced quotes) or nests too deep."""
    if depth > 6:
        raise ValueError("nested too deep")
    text, procs = _cut_procsubs(text)
    for body in procs:
        yield from _simple_commands(body, depth + 1)
    text, subs = _cut_cmdsubs(text)
    for sub in subs:
        yield from _simple_commands(sub, depth + 1)
    cur: list[str] = []
    redirs: list[tuple[str, str]] = []
    last: list[str] | None = None
    piped = False
    toks = _shell_words(text)
    k = 0
    while k <= len(toks):
        tok = toks[k] if k < len(toks) else None
        is_punct = tok is not None and tok != "" and all(c in ";&|()<>\n" for c in tok)
        if tok is not None and is_punct and ("<" in tok or ">" in tok) and not tok.endswith("("):
            target = toks[k + 1] if k + 1 < len(toks) else ""
            redirs.append((tok, target))
            k += 2
            continue
        if tok is None or is_punct:
            if cur or redirs:
                yield cur, redirs, piped, (last if piped else None)
                last = cur
            else:
                last = None  # `( ... ) | x`: the producer is a group - unknown
            is_pipe = tok is not None and "|" in tok and "||" not in tok.replace("|&", "")
            piped = is_pipe or (piped and not (cur or redirs))
            if not is_pipe and (cur or redirs):
                piped = False
            cur, redirs = [], []
            k += 1
            continue
        cur.append(tok)
        k += 1


def _env_split_string(o: str, w: list[str]) -> str | None:
    """The ``-S``/``--split-string`` value when env option ``o`` carries one (taking it from ``w`` when separate)."""
    if o.startswith("--split-string"):
        if "=" in o:
            return o.split("=", 1)[1]
        return w.pop(0) if w else ""
    if o.startswith("-") and not o.startswith("--") and "S" in o:
        rest = o[o.index("S") + 1:]
        return rest if rest else (w.pop(0) if w else "")
    return None


def _strip_wrappers(words: list[str], assigns: dict[str, str]) -> tuple[list[str], dict]:
    """Drop leading assignments, keywords and wrapper commands; return the words from the real command on and
    facts about the wrappers (``xargs``: arguments come from stdin; ``nested``: strings to scan as commands;
    ``assigned``: names this command assigns for itself)."""
    facts: dict = {"xargs": False, "nested": [], "assigned": []}
    w = list(words)
    while w:
        head = w[0]
        m = _ASSIGN_WORD_RE.match(head)
        if m:
            assigns[m.group(1)] = (assigns.get(m.group(1), "") if m.group(2) else "") + m.group(3)
            facts["assigned"].append(m.group(1))
            w = w[1:]
            continue
        base = head.rsplit("/", 1)[-1]
        if head in _KEYWORD_PREFIX and base not in _WRAPPER_BASES:
            w = w[1:]
            continue
        if base in _WRAPPER_BASES:
            facts["xargs"] = facts["xargs"] or base == "xargs"
            w = w[1:]
            opts = _ARG_OPTS.get(base, set())
            chdir_opts = _CHDIR_OPTS.get(base, ())
            while w and w[0].startswith("-") and w[0] != "-":
                o = w.pop(0)
                if o == "--":
                    break
                if base == "command" and o in ("-v", "-V"):
                    return [], facts  # a lookup, nothing runs
                if base == "env":
                    split = _env_split_string(o, w)
                    if split is not None:
                        # `env -S 'python3 x.py' args`: the string is split into the command (review R3-1)
                        facts["nested"].append(" ".join([split, *(shlex.quote(x) for x in w)]))
                        return [], facts
                # review R4-4: `env -C d` / `--chdir=d` / `-Cd`, `sudo -D d`: the wrapped command runs in d
                for co in chdir_opts:
                    if o == co:
                        facts["chdir"] = w[0] if w else ""
                    elif co.startswith("--") and o.startswith(co + "="):
                        facts["chdir"] = _sub_word(o, len(co) + 1)
                    elif not co.startswith("--") and o.startswith(co) and len(o) > len(co):
                        facts["chdir"] = _sub_word(o, len(co))
                if o in opts and w:
                    w.pop(0)
            if base == "env":
                while w and _ASSIGN_WORD_RE.match(w[0]):
                    m2 = _ASSIGN_WORD_RE.match(w[0])
                    assigns[m2.group(1)] = m2.group(3)
                    facts["assigned"].append(m2.group(1))
                    w.pop(0)
            if base == "timeout" and w:
                w.pop(0)  # DURATION
            if base in ("chrt", "taskset") and w:
                w.pop(0)
            continue
        if base in _SHELLS:
            rest = w[1:]
            while rest and rest[0].startswith("-") and rest[0] not in ("-c", "--"):
                rest = rest[1:]
            if rest[:1] == ["-c"] and len(rest) > 1:
                facts["nested"].append(rest[1])
            return [], facts
        if base == "eval":
            facts["nested"].append(" ".join(w[1:]))
            return [], facts
        if base == "find":
            for j, x in enumerate(w):
                if x in ("-exec", "-execdir", "-ok", "-okdir"):
                    facts["nested"].append(" ".join(shlex.quote(y) for y in w[j + 1:] if y != "+"))
            return [], facts
        break
    return w, facts


def _resolve_var_word(word: str, assigns: dict[str, str]) -> str | None:
    m = _SHELL_VAR_WORD_RE.match(word)
    if not m:
        return word
    name = m.group(1) or m.group(2)
    if name.startswith(_CMDSUB_NAME):
        return None
    if name in assigns:
        return assigns[name]
    return os.environ.get(name)


def _is_interpreter(word: str) -> bool:
    return bool(_PY_INTERP_NAME_RE.match(word.replace("\\", "/").rsplit("/", 1)[-1]))


def _skip_uv_opts(rest: list[str]) -> list[str]:
    rest = list(rest)
    while rest and rest[0].startswith("-"):
        o = rest.pop(0)
        if o == "--":
            break
        if o in _UV_OPTS and rest:
            rest.pop(0)
    return rest


#: `python -m <runner> <file>` runs <file> (review R4-5): options of each runner that take an argument.
_PY_FILE_RUNNERS: dict[str, frozenset[str]] = {
    "runpy": frozenset(),
    "cProfile": frozenset({"-o", "-s", "--outfile", "--sort"}),
    "profile": frozenset({"-o", "-s", "--outfile", "--sort"}),
    "trace": frozenset({"-f", "--file", "-C", "--coverdir", "--ignore-module", "--ignore-dir"}),
    "pdb": frozenset({"-c", "--command"}),
}
#: `python -m timeit [-s SETUP] STMT...` runs SETUP and every STMT as Python code.
_TIMEIT_ARG_OPTS = frozenset({"-n", "--number", "-r", "--repeat", "-u", "--unit"})
_TIMEIT_CODE_OPTS = frozenset({"-s", "--setup"})
_POSITIONAL_HEAD_RE = re.compile(r"^\$(?:\{?[@*]\}?|\{?[1-9]\}?)$")
_POSITIONAL_KEY = "\x00positional"
_POSITIONAL_UNKNOWN = "\x00unknown"


def _brace_expand(word: str, limit: int = 32) -> list[str] | None:
    """Bash brace expansion of a single word (``{a,b}`` lists, nested by repetition), or None when it has none."""
    m = re.match(r"^(.*?)\{([^{}]*,[^{}]*)\}(.*)$", word, re.DOTALL)
    if not m:
        return None
    out: list[str] = []
    for alt in m.group(2).split(","):
        w = m.group(1) + alt + m.group(3)
        more = _brace_expand(w, limit)
        out.extend(more if more is not None else [w])
        if len(out) > limit:
            break
    return out[:limit]


def _python_call_of(words: list[str], assigns: dict[str, str], info: "dict | None" = None,
                    _depth: int = 0) -> tuple[str, str] | None:
    """``(kind, value)`` when ``words`` start a Python interpreter: kind script|code|module|stdin|norun; else None.

    An interpreter named by an unset variable counts as Python (fail closed); a variable that resolves to something
    else (``$EDITOR`` -> vim) does not. ``uv run``, ``uv tool run`` and ``uvx`` run their tool: Python when it is an
    interpreter (or, for ``uv run``, a script path); the ``py`` launcher (Windows) is an interpreter (R3-1).

    ``info`` (review R4) receives what the caller must also look at: ``interactive`` (``-i``: stdin is read as code
    after the script), ``chdir`` (``uv --directory``), ``codes`` (``-m timeit`` statements) and ``opaque`` (the
    command word is an expansion the hook cannot resolve: ``$(...)``, ``${X:-y}``, ``$'...'``, a backtick)."""
    if info is None:
        info = {}
    if not words or _depth > 6:
        return None
    head = words[0]
    rest = words[1:]
    raw_head = getattr(head, "raw", head)
    base = head.rsplit("/", 1)[-1]
    if _POSITIONAL_HEAD_RE.match(raw_head):
        # `set -- python3 f; "$@"` (review R4-3): the positional parameters the command set, else none (bash -c)
        pos = assigns.get(_POSITIONAL_KEY)
        if pos == _POSITIONAL_UNKNOWN:
            info["opaque"] = True    # `set -- $(...)`: the words cannot be known
            return None
        parts = shlex.split(pos) if pos else []
        if raw_head.strip("${}") not in ("@", "*"):
            n = int(raw_head.strip("${}"))
            parts = parts[n - 1:n]
        return _python_call_of([_word(x) for x in parts] + list(rest), assigns, info, _depth + 1)
    if _CMDSUB_NAME in raw_head:
        info["opaque"] = True     # `$(echo python3) f`, `` `echo python3` f `` (review R4-3)
        return None
    if _SHELL_VAR_WORD_RE.match(head) and _live_expansion(head):
        val = _resolve_var_word(head, assigns)
        if val is not None:
            # `A=python3; B=$A; $B f` (review R4-3): resolve a value that is itself an expansion
            for _ in range(4):
                if "$" not in val and "`" not in val:
                    break
                nxt = _expand_known(val, assigns)
                if nxt is None:
                    info["opaque"] = True   # `PY="$(command -v python3)"; "$PY" f`
                    return None
                val = nxt
            else:
                info["opaque"] = True
                return None
            parts = val.split()
            if not parts or not (_is_interpreter(parts[0]) or parts[0].rsplit("/", 1)[-1] in ("uv", "uvx")):
                return None
            return _python_call_of([_word(x) for x in parts] + list(rest), assigns, info, _depth + 1)
    elif "$" in raw_head or "`" in raw_head:
        info["opaque"] = True     # `$(echo python3) f`, `${PY:-python3} f`, `$'\x70ython3' f` (review R4-3)
        return None
    elif "{" in head and "," in head and "}" in head:
        exp = _brace_expand(str(head))       # `{python3,evil.py}` (review R4-3)
        if exp:
            return _python_call_of([_word(x) for x in exp] + list(rest), assigns, info, _depth + 1)
        return None
    elif any(c in head for c in "*?[") and not _is_interpreter(head):
        import glob as _glob  # noqa: PLC0415
        if not os.path.isabs(head):
            info["opaque"] = True
            return None
        hits = sorted(_glob.glob(str(head)))[:32]     # `/usr/bin/pytho? f` (review R4-3)
        if not hits:
            return None
        return _python_call_of([_word(x) for x in hits] + list(rest), assigns, info, _depth + 1)
    elif base in ("uv", "uvx"):
        rest = list(rest)
        if base == "uv":
            # global options may stand before the subcommand (`uv --directory d run ...`, review R4-4)
            while rest and rest[0].startswith("-") and rest[0] != "--":
                o = rest.pop(0)
                if o == "--directory" and rest:
                    info["chdir"] = rest[0]
                elif o.startswith("--directory="):
                    info["chdir"] = _sub_word(o, len("--directory="))
                if o in _UV_OPTS and rest:
                    rest.pop(0)
            if rest[:1] == ["run"]:
                rest, script_ok = rest[1:], True
            elif rest[:2] == ["tool", "run"]:
                rest, script_ok = rest[2:], False
            else:
                return None
        else:
            script_ok = False
        for k, o in enumerate(rest):
            if not o.startswith("-"):
                break
            if o == "--directory" and k + 1 < len(rest):
                info["chdir"] = rest[k + 1]
            elif o.startswith("--directory="):
                info["chdir"] = _sub_word(o, len("--directory="))
        rest = _skip_uv_opts(rest)
        if not rest:
            return None
        if not _is_interpreter(rest[0]):
            nxt = rest[0]
            if script_ok and (nxt.endswith(".py") or "/" in nxt or "\\" in nxt):
                return ("script", nxt)
            return None
        head, rest = rest[0], rest[1:]
    elif not _is_interpreter(head):
        if "/" in head:
            info["direct"] = head   # `./tool`, `scripts/x.py`: a file run by its shebang (the walker reads it)
        return None
    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            return ("script", rest[i + 1]) if i + 1 < len(rest) else ("stdin", "")
        if a == "-":
            return ("stdin", "")
        if a in _PY_NO_RUN:
            return ("norun", "")
        if a.startswith("--"):
            i += 2 if a == "--check-hash-based-pycs" else 1
            continue
        if a.startswith("-") and len(a) > 1:
            body = a[1:]
            for j, ch in enumerate(body):
                if ch == "c":
                    val = _sub_word(a, j + 2) if body[j + 1:] else (rest[i + 1] if i + 1 < len(rest) else "")
                    return ("code", val)
                if ch == "m":
                    if body[j + 1:]:
                        val, after = _sub_word(a, j + 2), list(rest[i + 1:])
                    else:
                        val = rest[i + 1] if i + 1 < len(rest) else ""
                        after = list(rest[i + 2:])
                    return _runner_call(str(val), after, info)
                if ch == "i":
                    info["interactive"] = True   # review R4-1: stdin is read as code after the script / -c / -m
                if ch in ("X", "W", "Q"):
                    if not body[j + 1:]:
                        i += 1  # the argument is the next word
                    break
                if ch in ("h", "V") and len(body) == 1:
                    return ("norun", "")
                if ch not in _PY_FLAG_CHARS:
                    break
            i += 1
            continue
        return ("script", a)
    return ("stdin", "")


def _runner_call(module: str, args: list[str], info: dict) -> tuple[str, str]:
    """``python -m <module> args``: a stdlib runner names the file (or code) it runs (review R4-5); any other module
    stays a module call (uninspected, the named boundary)."""
    if module in _PY_FILE_RUNNERS:
        takes = _PY_FILE_RUNNERS[module]
        k = 0
        while k < len(args):
            a = args[k]
            if a in ("-m", "--module"):
                return ("module", args[k + 1] if k + 1 < len(args) else "")
            if a == "--":
                return ("script", args[k + 1]) if k + 1 < len(args) else ("module", module)
            if a.startswith("-"):
                k += 2 if a in takes else 1
                continue
            return ("script", a)
        return ("module", module)
    if module == "timeit":
        codes: list[str] = []
        k = 0
        while k < len(args):
            a = args[k]
            if a in _TIMEIT_CODE_OPTS and k + 1 < len(args):
                codes.append(args[k + 1])
                k += 2
                continue
            if a.startswith(("--setup=",)):
                codes.append(_sub_word(a, len("--setup=")))
            elif a.startswith("-s") and len(a) > 2:
                codes.append(_sub_word(a, 2))
            elif a in _TIMEIT_ARG_OPTS:
                k += 1
            elif a == "--":
                codes.extend(args[k + 1:])
                break
            elif not a.startswith("-"):
                codes.append(a)
            k += 1
        info["codes"] = codes
    return ("module", module)


_MAX_CD_CANDIDATES = 16


def _python_calls_unresolved(cmd: str, exempt: frozenset[str], cwd: str | None) -> tuple[list[tuple[str, str]], str]:
    """Every Python code the interpreter calls in ``cmd`` will run, as ``(code, label)`` for the AST check, or a
    refusal reason when one of them cannot be known. See the block comment above."""
    try:
        text, bodies = _split_heredocs(cmd)
        commands = list(_simple_commands(text))
    except ValueError:
        if re.search(r"\b(?:python|pypy)|\b(?:pyw?|uvx)\b|\buv\s+(?:tool\s+)?run\b|(?:^|[;&|(!{`\n]|\$\()\s*\"?\$\{?[A-Za-z_]",
                     cmd):
            return [], "the command cannot be split like a shell would (unbalanced quotes) and starts a Python interpreter"
        return [], ""
    first = _walk_python_calls(commands, bodies, exempt, cwd, None)
    if first[1] or first[2] is None:
        return first[0], first[1]
    second = _walk_python_calls(commands, bodies, exempt, cwd, first[2])
    return second[0], second[1]


class _Stale(Exception):
    """A value used for the check may change later in the same command."""


def _walk_python_calls(commands: list, bodies: list, exempt: frozenset[str], cwd: str | None,
                       pre: "dict | None") -> tuple[list[tuple[str, str]], str, "dict | None"]:
    """One pass over the simple commands of ``_python_calls_unresolved``.

    The shell may run a part of the command more than once (``while``/``until``/``for`` bodies), so a value read at one
    point - a variable, the directory a ``cd`` led to, a for-loop's words, a PYTHON* variable - can differ on a later
    round. The first pass (``pre`` None) collects what the WHOLE command does (every cd target, every loop's words,
    every write of a variable, a ``source`` that may set anything); the second starts from that final state and
    refuses a use of a value that is written again later in the command."""
    snippets: list[tuple[str, str]] = []
    try:
        return _walk_python_calls_inner(commands, bodies, exempt, cwd, pre, snippets)
    except _Stale as e:
        return [], str(e), None


def _walk_python_calls_inner(commands, bodies, exempt, cwd, pre, snippets):
    assigns: dict[str, str] = {}
    base_dir = os.path.abspath(cwd or os.getcwd())
    final = pre or {}
    persistent_py: set[str] = set(final.get("persistent_py", ()))   # PYTHON* names set for the rest of the command
    cands: list[str] = list(final.get("cands", [base_dir]))          # every directory the command may be in (R3-B4)
    cd_unknown = final.get("cd_unknown", "")                          # a cd target that could not be known
    loops: dict[str, list[str] | None] = {k: (None if v is None else list(v))   # for-loop variable -> its words
                                          for k, v in final.get("loops", {}).items()}
    writes: dict[str, int] = {}               # how often each variable was written so far
    total_writes: dict[str, int] = final.get("writes", {})
    wild = final.get("wild", "")              # a command that may set any variable (source)
    pending = [(c, 0) for c in commands]

    def _write(name: str) -> None:
        writes[name] = writes.get(name, 0) + 1

    def _note_use(name: str, loop: bool = False) -> None:
        if pre is None:
            return
        if wild:
            raise _Stale(f"${name} is read after `{wild}`, which may set any variable - the value cannot be known here")
        if loop and total_writes.get(name, 0):
            raise _Stale(f"the loop variable ${name} is also set elsewhere in the command - its value cannot be known")
        if not loop and total_writes.get(name, 0) > writes.get(name, 0):
            raise _Stale(f"${name} is set again later in the command (a loop may run that first) - its value "
                         "cannot be known here")

    def _unknown_names() -> frozenset[str]:
        # $PWD/$OLDPWD are the SHELL's, not the hook's: known only while no cd has happened
        return frozenset() if len(cands) == 1 and not cd_unknown else frozenset({"PWD", "OLDPWD"})

    def _expand(w: str) -> str | None:
        a = dict(assigns)
        a.setdefault("PWD", base_dir)
        used: set[str] = set()
        out = _expand_known(w, a, _unknown_names(), used)
        for n in sorted(used):
            _note_use(n)
        return out

    def _script_names(value: str) -> tuple[list[str], str]:
        """The file names ``value`` stands for (a for-loop variable: all of its globbed words)."""
        m = _SHELL_VAR_WORD_RE.match(value)
        if m and _live_expansion(value) and (m.group(1) or m.group(2)) in loops:
            _note_use(m.group(1) or m.group(2), loop=True)
            items = loops[m.group(1) or m.group(2)]
            if items is None:
                return [], f"the Python script {value!r} comes from a loop over words that cannot be known here"
            names: list[str] = []
            for it in items:
                exp = _expand(it)
                if exp is None:
                    return [], f"the Python script {value!r} comes from a loop over {it!r}, which cannot be known here"
                exp = os.path.expanduser(exp)
                if any(c in exp for c in "*?[") and not _live_expansion(it.replace("$", "")):
                    import glob as _glob  # noqa: PLC0415
                    hits: list[str] = []
                    for c in ([""] if os.path.isabs(exp) else cands):
                        hits += [h if os.path.isabs(exp) else os.path.relpath(h, c)
                                 for h in sorted(_glob.glob(os.path.join(c, exp)))]
                    names += sorted(set(hits)) or [exp]
                else:
                    names.append(exp)
            return names, ""
        exp = _expand(value)
        if exp is None:
            return [], f"the Python script {value!r} is named through a variable that is not set - it cannot be inspected"
        return [os.path.expanduser(exp)], ""

    exec_stdin = final.get("exec_stdin", "")  # `exec < f` / `exec 0< f`: the shell's own stdin was replaced

    def _stdin_source(redirs, piped, piped_from, facts):
        """What the interpreter reads on stdin: ``(("code"|"file", text, label) | None, refusal)``. Only "no
        redirect and no pipe" (and no earlier `exec <`) counts as nothing on stdin (review R4-2)."""
        if facts["xargs"]:
            return None, "the Python script comes from xargs' input - it cannot be inspected"
        src = None
        for op, target in redirs:
            if "<" not in op:
                continue
            hd = _HEREDOC_TOKEN_RE.match(target)
            if op == "<<" and hd and int(hd.group(1)) < len(bodies):
                body, quoted = bodies[int(hd.group(1))]
                if not quoted:
                    body = _expand(_heredoc_word(body))
                    if body is None:
                        return None, ("the Python code in the heredoc contains a shell expansion that cannot be known "
                                      "($( ), backticks or an unset variable) - quote its delimiter (<<'EOF')")
                src = ("code", body, "heredoc-stdin")
            elif op == "<<<":
                code = _expand(target) if _live_expansion(target) else str(target)
                if code is None:
                    return None, "the Python code in the here-string contains shell expansions"
                src = ("code", code, "herestring-stdin")
            elif op == "<":
                if _PROCSUB_TOKEN_RE.search(target):
                    return None, "Python reads its code from a process substitution <( ) - it cannot be inspected"
                src = ("file", target, "file")
            else:
                # `<&3`, `<>`, `<&-`: stdin from a descriptor or a read-write open (review R4-2)
                return None, (f"Python reads stdin through the redirect {op!r} {target!r} (a file descriptor or a "
                              "read-write open) - the code on it cannot be inspected")
        if src is None and piped:
            prod, _pf = _strip_wrappers(piped_from or [], dict(assigns))
            pname = prod[0].rsplit("/", 1)[-1] if prod else ""
            if pname in ("echo", "printf"):
                args = [x for x in prod[1:] if not (pname == "echo" and x in ("-n", "-e", "-E"))]
                parts = [(_expand(x) if _live_expansion(x) else str(x)) for x in args]
                if any(p is None for p in parts):
                    return None, "the Python code piped in is built from a shell expansion - it cannot be inspected"
                src = ("code", " ".join(parts).replace("\\n", "\n"), "pipe-stdin")
            elif pname == "cat" and len(prod) == 2:
                src = ("file", prod[1], "file")
            else:
                return None, (f"Python reads its code from the output of another command ({pname or '?'}) - "
                              "it cannot be inspected")
        if src is None and exec_stdin:
            return None, (f"the shell's stdin was redirected earlier in the command ({exec_stdin}) - the Python "
                          "code read from it cannot be inspected")
        return src, ""

    def _inspect_script(value, where: "list[str] | None" = None, where_unknown: str = "") -> str:
        """AST-check the script file(s) ``value`` names; return a refusal reason or ""."""
        if value in exempt:
            return ""
        names, why = _script_names(value)
        if why:
            return why
        dirs = cands if where is None else where
        for fname in names:
            if fname in exempt:
                continue
            if os.path.isabs(fname):
                paths = [Path(fname)]
            elif where_unknown or (where is None and cd_unknown):
                return (f"the Python script {value!r} is a relative path after a 'cd' to "
                        f"{where_unknown or cd_unknown!r}, a directory not known here - write its absolute path")
            else:
                paths = [Path(c) / fname for c in dirs]
            found = False
            for p in paths:
                try:
                    if not p.exists():
                        continue
                    if not p.is_file():
                        return f"the Python script {value!r} ({p}) is not a regular file - it cannot be inspected"
                    if p.stat().st_size > _PY_FILE_SIZE_LIMIT:
                        return f"the Python script {value!r} is too large to inspect (over {_PY_FILE_SIZE_LIMIT} bytes)"
                    snippets.append((p.read_text(encoding="utf-8", errors="replace"), "file"))
                    found = True
                except OSError:
                    return f"the Python script {value!r} cannot be read - it cannot be inspected"
            if not found:
                where_s = ", ".join(str(p) for p in paths[:3])
                return (f"the Python script {value!r} does not exist (looked for {where_s}) - nothing to inspect; "
                        "check the path")
        return ""

    def _opaque_candidates(real, redirs, dirs) -> str:
        """Review R4-3: the command word is an expansion the hook cannot resolve (``$(echo python3)``,
        ``${PY:-python3}``, ``$'\\x70ython3'``). It may be Python, so every existing file it is handed that holds
        Python code (parses) is AST-checked, and so is a ``-c`` value that parses. A file that is not Python
        (data.json parses too and passes; a shell script does not parse) and an unknown argument stay allowed:
        refusing every such command would refuse `${EDITOR:-vi} notes.md` (documented boundary)."""
        import ast as _ast  # noqa: PLC0415
        args = list(real[1:])
        files: list[str] = [t for op, t in redirs if op == "<"]
        k = 0
        while k < len(args):
            a = args[k]
            if a == "-c" and k + 1 < len(args):
                code = _expand(args[k + 1]) if _live_expansion(args[k + 1]) else str(args[k + 1])
                if code is not None:
                    try:
                        _ast.parse(code)
                        snippets.append((code, "inline-c"))
                    except SyntaxError:
                        pass
                k += 2
                continue
            if not a.startswith("-"):
                files.append(a)
            k += 1
        for f in files:
            exp = _expand(f) if _live_expansion(f) else str(f)
            if exp is None:
                continue
            exp = os.path.expanduser(exp)
            for p in ([Path(exp)] if os.path.isabs(exp) else [Path(c) / exp for c in dirs]):
                try:
                    if not p.is_file() or p.stat().st_size > _PY_FILE_SIZE_LIMIT:
                        continue
                    text = p.read_text(encoding="utf-8", errors="replace")
                    _ast.parse(text)
                except (OSError, SyntaxError, ValueError):
                    continue
                snippets.append((text, "file"))
        return ""

    def _shebang_python(head, dirs) -> None:
        """A file run directly (``./tool``) whose ``#!`` line names Python is a Python script: AST-check it. A file
        that is not there or has another interpreter is not this gate's business (PATH lookups are not followed)."""
        exp = _expand(head) if _live_expansion(head) else str(head)
        if exp is None:
            return
        exp = os.path.expanduser(exp)
        for p in ([Path(exp)] if os.path.isabs(exp) else [Path(c) / exp for c in dirs]):
            try:
                if not p.is_file():
                    continue
                with p.open("rb") as fh:
                    first = fh.readline(256)
                if not (first.startswith(b"#!") and re.search(rb"\b(?:python|pypy)[\d.]*\b", first)):
                    continue
                if p.stat().st_size > _PY_FILE_SIZE_LIMIT:
                    snippets.append(("(", "file"))   # too large to read: refused as unparseable
                    continue
                snippets.append((p.read_text(encoding="utf-8", errors="replace"), "file"))
            except OSError:
                continue

    while pending:
        _deadline_tick()
        (words, redirs, piped, piped_from), depth = pending.pop(0)
        if words[:1] == ["exec"] and all(re.fullmatch(r"\d+", x) for x in words[1:]):
            # `exec 3< f` / `exec < f`: a redirect of the shell itself; fd 0 changes stdin for the rest (R4-2)
            for op, target in redirs:
                if "<" in op and (op != "<" or not words[1:] or words[1:] == ["0"]):
                    exec_stdin = exec_stdin or f"exec {' '.join(words[1:])}{op} {target}".replace("  ", " ")
            continue
        real, facts = _strip_wrappers(words, assigns)
        for n in facts["assigned"]:
            _write(n)
        for nested in facts["nested"]:
            if depth > 5:
                return [], "commands nested too deep to inspect", None
            try:
                pending[0:0] = [(c, depth + 1) for c in _simple_commands(nested)]
            except ValueError:
                if re.search(r"\b(?:python|pypy)|\b(?:pyw?|uvx)\b|\buv\s+(?:tool\s+)?run\b|\$", nested):
                    return [], "a nested shell command cannot be split and may start a Python interpreter", None
        if not real:
            persistent_py.update(n for n in facts["assigned"] if n.startswith("PYTHON"))
            continue
        name = real[0].rsplit("/", 1)[-1]
        if name in ("for", "select"):
            if len(real) >= 2:
                items = list(real[3:]) if real[2:3] == ["in"] else None
                old = loops.get(real[1], [])
                loops[real[1]] = None if (items is None or (real[1] in loops and old is None)) else \
                    (old or []) + [x for x in items if x not in (old or [])]   # every loop over the name: union
            continue
        if name in ("read", "mapfile", "readarray", "getopts", "unset"):
            for x in real[1:]:
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", x):
                    _write(x)
            continue
        if name == "printf" and "-v" in real[1:]:
            i = list(real[1:]).index("-v") + 1
            if i < len(real) - 1:
                _write(real[1 + i])
        if name in ("source", ".", "set"):
            if name != "set" or any(a.startswith(("-a", "+a")) or a == "-o" for a in real[1:]):
                wild = wild or " ".join(real[:2])
            if name == "set":
                args = list(real[1:])
                if "--" in args:
                    args = args[args.index("--") + 1:]
                elif args and args[0].startswith(("-", "+")):
                    args = None
                if args is not None and (args or "--" in real[1:]):
                    # `set -- python3 f; "$@"` (review R4-3): the positional parameters
                    assigns[_POSITIONAL_KEY] = (_POSITIONAL_UNKNOWN if any(_live_expansion(x) for x in args)
                                                else shlex.join(str(x) for x in args))
                continue
        if name in ("cd", "pushd", "popd"):
            args = [a for a in real[1:] if not (a.startswith("-") and a != "-")]
            if name == "popd" or args[:1] == ["-"]:
                continue   # back to a directory already in the candidate list
            if not args:
                home = assigns.get("HOME") or os.environ.get("HOME")
                if home and os.path.abspath(home) in cands:
                    continue
                if home and len(cands) < _MAX_CD_CANDIDATES:
                    cands.append(os.path.abspath(home))
                else:
                    cd_unknown = cd_unknown or "~"
                continue
            _write("PWD")
            _write("OLDPWD")
            target = _expand(args[0])
            if target is None:
                cd_unknown = cd_unknown or str(args[0])
                continue
            target = os.path.expanduser(target)
            if os.path.isabs(target):
                new = [os.path.normpath(target)]
            elif assigns.get("CDPATH") or os.environ.get("CDPATH"):
                cd_unknown = cd_unknown or target   # CDPATH may send a relative cd anywhere
                continue
            else:
                new = [os.path.normpath(os.path.join(c, target)) for c in cands]
            # Bounded (review R5-2): each relative cd doubled the list (`cd d0; ...; cd d7` = 256 directories, every
            # later check walked all of them - 2.8 s and a refusal "too long to check"). Past the bound the
            # directory counts as unknown: a later relative script is refused with that reason, nothing else is.
            for d in new:
                if d in cands:
                    continue
                if len(cands) >= _MAX_CD_CANDIDATES:
                    cd_unknown = cd_unknown or target
                    break
                cands.append(d)
            continue
        if name in ("export", "declare", "typeset", "local", "readonly"):
            for x in real[1:]:
                m = _ASSIGN_WORD_RE.match(x)
                if m:
                    assigns[m.group(1)] = m.group(3)
                    _write(m.group(1))
                    if m.group(1).startswith("PYTHON"):
                        persistent_py.add(m.group(1))
            continue
        vm = _SHELL_VAR_WORD_RE.match(real[0])
        if vm and _live_expansion(real[0]):
            _note_use(vm.group(1) or vm.group(2))
        info: dict = {}
        call = _python_call_of(real, assigns, info)
        # the directory the call runs in: a chdir wrapper (`env -C d`, `sudo -D d`, `uv --directory d`, R4-4)
        where: "list[str] | None" = None
        where_unknown = ""
        chdir = info.get("chdir", facts.get("chdir"))
        if chdir is not None:
            d = _expand(chdir) if _live_expansion(chdir) else str(chdir)
            if d is None or not d:
                where, where_unknown = [], str(chdir) or "?"
            else:
                d = os.path.expanduser(d)
                where = [os.path.normpath(d)] if os.path.isabs(d) else [os.path.normpath(os.path.join(c, d))
                                                                        for c in cands]
                if not os.path.isabs(d) and cd_unknown:
                    where_unknown = cd_unknown
        if info.get("opaque"):
            _opaque_candidates(real, redirs, where if where else cands)
            continue
        if info.get("direct"):
            _shebang_python(info["direct"], where if where else cands)
            continue
        if call is None:
            continue
        kind, value = call
        assigned_py = persistent_py | {n for n in facts["assigned"] if n.startswith("PYTHON")}
        interactive = bool(info.get("interactive") or "PYTHONINSPECT" in assigned_py
                           or os.environ.get("PYTHONINSPECT"))
        if interactive:
            # review R4-1: `python3 -i f.py < code` runs f.py, then reads stdin as Python (also after SystemExit)
            if kind == "script" and (value in exempt or str(value) in exempt):
                return [], ("a pinned tool is never run with -i / PYTHONINSPECT: after the tool, the interpreter "
                            "would run whatever stdin holds"), None
            src, why = _stdin_source(redirs, piped, piped_from, facts)
            if why:
                return [], f"-i reads stdin as Python after the script: {why}", None
            if src is not None:
                if src[0] == "code":
                    snippets.append((src[1], src[2]))
                else:
                    why = _inspect_script(src[1], where, where_unknown)
                    if why:
                        return [], why, None
        for code in info.get("codes", ()):
            c = _expand(code) if _live_expansion(code) else str(code)
            if c is None:
                return [], "the `-m timeit` statement is built from a shell expansion - it cannot be inspected", None
            snippets.append((c, "inline-c"))
        if kind in ("module", "norun"):
            continue
        py_env = sorted(n for n in assigned_py if n not in _PY_SAFE_ENV)
        if py_env:
            return [], (f"{', '.join(py_env)} is set for a Python call: it makes the interpreter load code the gate "
                        "does not read (only PYTHONIOENCODING, PYTHONUNBUFFERED, PYTHONUTF8 and "
                        "PYTHONDONTWRITEBYTECODE pass; `python -m` keeps it)"), None
        if kind == "code":
            if _PROCSUB_TOKEN_RE.search(value):
                return [], "the inline Python code comes from a process substitution <( ) - it cannot be inspected", None
            code = _expand(value) if _live_expansion(value) else str(value)
            if code is None:
                return [], ("inline Python code is built from a shell expansion ($( ), backticks or a variable that is "
                            "not set) - it cannot be inspected; single-quote the code"), None
            snippets.append((code, "inline-c"))
            continue
        if kind == "script" and _PROCSUB_TOKEN_RE.search(value):
            return [], "the Python script is a process substitution <( ) - its code cannot be inspected", None
        if kind == "script" and facts["xargs"] and value in ("{}", "%", "_"):
            return [], "the Python script comes from xargs' input - it cannot be inspected", None
        if kind == "stdin":
            if interactive:
                continue   # stdin was inspected above
            src, why = _stdin_source(redirs, piped, piped_from, facts)
            if why:
                return [], why, None
            if src is None:
                continue  # an interpreter with no redirect and no pipe has nothing on stdin
            if src[0] == "code":
                snippets.append((src[1], src[2]))
                continue
            kind, value = "script", src[1]
        why = _inspect_script(value, where, where_unknown)
        if why:
            return [], why, None
    state = {"persistent_py": set(persistent_py), "cands": list(cands), "cd_unknown": cd_unknown, "loops": loops,
             "writes": dict(writes), "wild": wild, "exec_stdin": exec_stdin}
    return snippets, "", state


#: Names the pinned build_plugin.py decides with (who asks, which console, which source and checkout): a command that
#: changes them for the pinned run is refused (review A18, R2-3).
_BUILD_PLUGIN_GUARDED_ENV = re.compile(
    r"\b(?:CORVIN_(?:SENDER_ROLE|CHANNEL_ID|PLUGIN_SOURCE|DIR|URL|HOME|TENANT_ID)|BUILD_PLUGIN_[A-Z_]*)\b")
_ENV_CLEARING_OPTS = frozenset({"-i", "-", "--ignore-environment", "-u", "--unset", "-S", "--split-string"})
_DECLARING_CMDS = frozenset({"export", "unset", "declare", "typeset", "readonly", "local", "read", "mapfile",
                             "readarray", "printf", "let", "eval", "source", ".", "set"})


def _env_tamper(cmd: str, guarded: "re.Pattern[str]") -> str:
    """Why ``cmd`` changes a guarded variable for what it runs, or "" - judged on COMMAND words only.

    Review R2-B1: the first version searched the whole command text for "export"/"unset", so every call whose
    ``--text`` carried such a word (a helper's result "nightly export job") was refused and the engine rewrote the
    user's content to get past it. Now only assignments, declaring builtins and the options of env/exec count;
    the arguments of any other command - the pinned script's own ``--text`` - are data."""
    try:
        text, _bodies = _split_heredocs(cmd)
        pending = list(_simple_commands(text))
    except ValueError:
        return "the command cannot be split like a shell would"
    depth = 0
    while pending:
        words, _r, _p, _q = pending.pop(0)
        w = list(words)
        while w:
            head = w[0]
            m = _ASSIGN_WORD_RE.match(head)
            if m:
                if guarded.search(m.group(1)):
                    return f"it assigns {m.group(1)}"
                w = w[1:]
                continue
            base = head.rsplit("/", 1)[-1]
            if base in _KEYWORD_PREFIX:
                w = w[1:]
                continue
            if base == "env":
                rest = w[1:]
                while rest and (rest[0].startswith("-") or _ASSIGN_WORD_RE.match(rest[0])):
                    o = rest.pop(0)
                    if o in _ENV_CLEARING_OPTS or o.startswith(("-u", "--unset", "-S", "--split")):
                        return f"env {o} changes the environment"
                    m2 = _ASSIGN_WORD_RE.match(o)
                    if m2 and guarded.search(m2.group(1)):
                        return f"it assigns {m2.group(1)}"
                w = rest
                continue
            if base == "exec":
                rest = w[1:]
                while rest and rest[0].startswith("-"):
                    o = rest.pop(0)
                    if "c" in o.lstrip("-"):
                        return "exec -c clears the environment"
                    if o == "-a" and rest:
                        rest.pop(0)
                w = rest
                continue
            if base in ("time", "nohup", "nice", "timeout", "stdbuf", "sudo", "command", "builtin", "setsid", "xargs"):
                w = w[1:]
                continue
            if base in _DECLARING_CMDS and any(guarded.search(x) for x in w[1:]):
                return f"{base} changes {guarded.search(' '.join(w[1:])).group(0)}"
            if base in _SHELLS:
                rest = w[1:]
                while rest and rest[0].startswith("-") and rest[0] != "-c":
                    rest = rest[1:]
                if rest[:1] == ["-c"] and len(rest) > 1:
                    depth += 1
                    if depth > 6:
                        return "commands nested too deep to inspect"
                    try:
                        pending.extend(_simple_commands(rest[1]))
                    except ValueError:
                        return "a nested shell command cannot be split"
            if base in ("eval", "source", ".") and any(guarded.search(x) for x in w[1:]):
                return f"{base} changes the environment"
            break
    return ""


# ----- bash extraction ----------------------------------------------------

# Sentinel returned by _bash_targets when the command is too ambiguous to
# parse safely AND references a protected path component.
UNPARSEABLE = "<unparseable>"

# Bash output-redirect detection. Two hardening fixes (R6):
#   #4 clobber-override operator `>|` (and numbered-fd form `N>|`, e.g. `1>|`):
#      `echo x >| audit.jsonl` writes but the old alternation `(?:>{1,2}|&>|>&)`
#      did not list `>|`, so it slipped through undetected. Added `>\|`. The
#      `\d*` prefix already covers the numbered-fd form `N>|`.
#   #5 space-less redirect `cmd>file` (bash allows `echo x>file`): the old
#      `(?:^|[\s;&|])` lead-anchor required whitespace/separator before the
#      operator, so `word>protected` was missed. The lead-anchor is dropped so
#      a redirect with no preceding space is still detected. Captured tokens
#      that don't resolve to a protected path are harmless (allowed at resolve
#      time); the gate only denies when a captured target resolves protected —
#      so dropping the anchor cannot over-block legitimate non-protected writes.
_REDIRECT_RE  = re.compile(r"\d*(?:>{1,2}|>\||&>|>&)\s*([^\s;&|<>]+)")
_PY_OPEN_RE   = re.compile(
    r"""open\(\s*['"]([^'"]+)['"]\s*,\s*['"][rwax+b]*[wax]+[rwax+b]*['"]""")
# Inline interpreter one-liners (`python -c '...'`, `perl -e`, `ruby -e`, node
# `-e`) can write via any of open(mode="w") / os.open / pathlib.write_text /
# fs.writeFileSync — forms _PY_OPEN_RE cannot enumerate. When such a one-liner
# also mentions a protected hint, the write target is opaque, so fail closed
# (mirrors the `bash -c` / eval treatment). Absolute non-protected writes are
# unaffected because _looks_protected gates the fail-closed.
_INLINE_INTERP_RE = re.compile(
    r"\b(?:python[0-9.]*|perl|ruby|node|deno|php|osascript)\b[^|;&]*\s-(?:c|e)\b")

# Layer-16 v2 — additional Bash vectors. fail-closed on any of these when
# the surrounding command contains a protected hint, because the actual
# write target is opaque at parse time:
#   >(<inner>)        process substitution writing into a sub-shell
#   bash -c '...'     sh -c '...'   recursive shell
#   xargs ...         deferred substitution via {}
#   awk -i inplace    in-place rewrite of the positional file argument
#   <<              heredoc (the body content can contain redirects we miss)
_PROC_SUBST_OUT_RE = re.compile(r">\(([^)]*)\)")
_RECURSIVE_SHELL_RE = re.compile(r"\b(?:ba)?sh\s+-c\b")
_XARGS_RE = re.compile(r"\bxargs\b")
_AWK_INPLACE_RE = re.compile(r"\bawk\b[^|;&]*-i\s+(?:inplace|['\"]inplace['\"])\b")
_HEREDOC_RE = re.compile(r"<<-?\s*['\"]?\w+['\"]?")

_DEST_LAST_CMDS = ("mv", "cp", "install", "rsync")
# Commands whose EVERY non-flag argument is a candidate path that can wipe,
# truncate, perm-downgrade, symlink-replace, or delete a protected file. Each
# arg is checked against is_protected_path(); non-path args (e.g. a chmod mode
# `666`, a truncate size `0`) are harmless — they simply don't resolve to a
# protected path. Without these, `truncate -s0 audit.jsonl`, `rm audit.jsonl`,
# `chmod 666 audit.jsonl`, and `ln -sf /tmp/evil forge/tools/x.py` ALL passed
# the gate (no target extracted → allow), defeating the L10 write-protection
# boundary for the L16 chain and the Forge tool workspace.
_TARGET_ALL_CMDS = ("truncate", "ln", "chmod", "chown", "chgrp", "chattr",
                    "rm", "rmdir", "unlink", "shred")
# Scripted line editors: the edit program arrives via stdin / `-c` and is opaque
# to static parsing, so a protected file argument is fail-closed.
_SCRIPTED_EDITORS = ("ex", "ed")
#: Commands whose path arguments CREATE or OVERWRITE a file but do not destroy
#: a tree (review R9-4): every non-flag argument is checked with
#: is_protected_path only — no tree rule, so `mkdir outputs` in a session
#: workdir (which lives under the corvin home) is not blocked.
_CREATE_PATH_CMDS = ("mkdir", "touch", "patch", "xxd", "uniq", "split", "csplit",
                     "tac", "mkfifo", "mknod")
#: Output options that name the file a command writes — only for commands
#: where they DO (`grep -o`/`ls -o` take no file; applying the flags to every
#: command blocked read-only searches, review R10-3). Also the run-together
#: form `-o<path>` (R10-1).
_OUTPUT_FLAGS = ("-o", "-O", "--output", "--output-document", "-out", "--out")
_OUTPUT_FLAG_CMDS = ("curl", "wget", "sort", "openssl", "pandoc", "gcc", "cc", "clang",
                     "g++", "go", "rustc", "xz", "zstd", "gzip", "convert", "magick",
                     "ffmpeg", "pdftotext", "dot", "plantuml")
#: Read-only commands allowed after a `cd` INTO a ledger-class store.
_READ_ONLY_CMDS = ("cd", "pushd", "popd", "cat", "less", "more", "head", "tail", "ls",
                   "wc", "grep", "rg", "stat", "file", "jq", "echo", "pwd", "true",
                   # pure readers (no output-file argument; a redirect is
                   # checked separately)
                   "egrep", "fgrep", "zgrep", "zcat", "bzcat", "xzcat", "sha256sum",
                   "sha1sum", "md5sum", "cksum", "b2sum", "diff", "cmp", "du", "cut",
                   "od", "hexdump", "strings", "nl", "realpath", "readlink",
                   "basename", "dirname", "test", "[", "printf", "tree", "column")
#: Commands that rewrite a file argument IN PLACE whenever they run on one. The
#: write-target extraction used to know `sed -i` (exact short form) only, so
#: `sed --in-place`, `sed -Ei`, `perl -pi`, `gzip`, `sponge`, `shuf -o`,
#: `vim -c`, `sqlite3 <db> 'delete ...'` on a protected file all passed
#: (review 2026-11-19 SEC-2). Every path argument of these is a write target.
_INPLACE_ALWAYS_CMDS = ("patch", "sponge", "sqlite3", "sqlite",
                        "vi", "vim", "nvim", "view", "nano", "pico", "emacs",
                        "emacsclient", "ed", "ex", "joe", "micro", "ne")
#: PowerShell read cmdlets / aliases (compared lower-case; PowerShell tool only).
_PS_READ_ONLY_CMDS = frozenset({
    "get-content", "gc", "type", "get-childitem", "gci", "dir", "select-string", "sls",
    "get-item", "gi", "test-path", "get-filehash", "measure-object", "write-output",
    "write-host", "get-acl", "get-itemproperty", "resolve-path", "get-location",
    "set-location", "sl", "push-location", "pop-location",
})
#: In-place (de)compressors: they replace the file unless told to write stdout
#: or only to list / test.
_COMPRESS_CMDS = ("gzip", "gunzip", "bzip2", "bunzip2", "xz", "unxz", "lzma", "unlzma",
                  "zstd", "unzstd", "lz4", "unlz4", "compress", "uncompress", "pigz",
                  "pbzip2", "lzip")
_COMPRESS_READ_FLAGS = ("-c", "--stdout", "--to-stdout", "-l", "--list", "-t", "--test")
#: git subcommands whose path arguments are rewritten / removed in the work tree.
_GIT_PATH_WRITERS = ("checkout", "restore", "rm", "mv")
#: The ledger / anchor / queue stores, as PATH fragments: a bare word
#: ("session_ledger" in a commit message) is not a hint (R7-5), a path is.
_LEDGER_HINTS = ("session_ledger/", ".corvin-ledger/", "cel_anchors/", "secrets/personal_kb/",
                 "pending_notifications/", "child_safety/", "corvinlabs.guardian")
_PROTECTED_HINTS = ("forge", "skill-forge", "audit.jsonl", "policy.json",
                    ".corvin", *_LEDGER_HINTS,
                    "secrets.json", "corvin-voice",
                    # Review 2026-11-19 SEC-3 - the gate sources, the chain's
                    # out-of-tree anchors, the hook registration and the L44
                    # policy. Path fragments, so a bare word in a message is
                    # not a hint.
                    "path_gate.py", "voice/hooks/", "hooks.json", "with_python.sh",
                    "security_events.py", "tripwire.py", "core/paths/",
                    "shared/paths.py", "audit_anchor", "audit_mac_active",
                    "chain_ids/", "chain_tails/", "mac_active_chains/",
                    "chain_witness/", "chain_witness_retired/", "chain_ids_retired/",
                    ".claude/plugins",
                    ".claude/settings", "house_rules.yaml", "house_rules.py",
                    # ADR-0012 — data-locality operator policy
                    "data_policy.yaml", "data_policy.yml",
                    "data_policy.json",
                    # ADR-0013 — compute worker tree + socket
                    "compute", "worker.sock",
                    # ADR-0026 — Compute Fabric artifact store, plugin installs,
                    # datasource manifests/checkpoints, and custom adapter code.
                    # These are all under <corvin_home>/**/compute/ which is
                    # already covered by the "compute" hint above, but we list
                    # them explicitly for clarity and for Bash fail-closed matching.
                    "compute/artifacts", "compute/plugins",
                    "compute/datasources", "compute/datasource-adapters",
                    # ADR-0014 — admin-UI plugin trust artefacts
                    "operator_tokens", "admin/sessions",
                    "csrf_secrets", "admin/static",
                    # ADR-0017 — license-gate token + grace state + pubkey
                    "license.jwt", "license/state.json",
                    "license/pubkey.pem",
                    # ADR-0111 — SOB client key material + encrypted bundle
                    "sob.enc", "sub_private.key",
                    "license/sob.enc", "license/sub_private.key",
                    "license_manifest.json",
                    # ADR-0093 M1.3 — license plugin source tree:
                    # an LLM-instructed patch to verifier.py or tier_flags.py
                    # would bypass has_flag() locally. Deny writes to these
                    # files so path_gate.denied lands in the audit chain.
                    "corvin_license/verifier.py",
                    "corvin_license/tier_flags.py",
                    # Layer 10 v2 / 29.3a — cowork persona + bridge settings
                    # carry the delegate security floors. Bash that mentions
                    # them must fail-closed on ambiguity.
                    "cowork/personas/", "claude-cowork/personas/",
                    "bridges/discord/settings", "bridges/telegram/settings",
                    "bridges/whatsapp/settings", "bridges/slack/settings",
                    "bridges/email/settings", "bridges/teams/settings",
                    "bridges/signal/settings", "bridges/shared/settings",
                    # Layer 29.4a — tenant policy file
                    "tenant.corvin.yaml", "tenant.corvin.yml",
                    "tenant.corvin.json",
                    # ADR-0021 Layer 31 — supply-chain manifest + SBOM +
                    # pin-hash + per-plugin capability declaration. Bash
                    # that mentions them must fail-closed on ambiguity.
                    "requirements.txt", "package-lock.json",
                    "sbom.cdx.json", "plugin.corvin.yaml",
                    "supply_chain.yaml", "supply_chain.yml",
                    "supply_chain.json",
                    # ADR-0032 — AWPKG installed-package tree
                    "packages", "_awpkg_meta.json",
                    # ADR-0096 — MCP Plugin Manager catalog + active list
                    "mcp-tools", "mcp_manager")


#: A hint that is a plain word (``forge``, ``compute``, ``packages``) counts only as a word of its own: "don't
#: forget", "computer" and "subpackages" in a message are not the protected trees (observation, review round 5).
_WORD_HINTS = tuple(h.lower() for h in _PROTECTED_HINTS if re.fullmatch(r"[A-Za-z][A-Za-z_-]*", h))
_WORD_HINTS_RE = re.compile(r"(?<![a-z0-9])(?:" + "|".join(re.escape(h) for h in _WORD_HINTS) + r")(?![a-z0-9])")
_PATH_HINTS = tuple(h.lower() for h in _PROTECTED_HINTS if h.lower() not in _WORD_HINTS)


def _looks_protected(s: str) -> bool:
    # Case-fold before matching so FORGE/ or Audit.JSONL are caught on
    # case-insensitive filesystems (macOS HFS+, Windows NTFS default).
    s_lower = s.lower()
    return any(h in s_lower for h in _PATH_HINTS) or bool(_WORD_HINTS_RE.search(s_lower))


def _quoted_bodies(cmd: str) -> list[str]:
    """The text of every quoted string ``_mask_quoted_text`` treats as data (same scan)."""
    out: list[str] = []
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\":
            i += 2
            continue
        if ch in ("'", '"'):
            j = i + 1
            while j < n and cmd[j] != ch:
                j += 2 if (ch == '"' and cmd[j] == "\\") else 1
            body = cmd[i + 1:min(j, n)]
            if ch == "'" or ("$(" not in body and "`" not in body):
                out.append(body)
            i = j + 1
            continue
        i += 1
    return out


def _split_segments(cmd: str) -> list[str]:
    """Split a bash command on top-level separators (; & | && || and newlines).
    Separators inside quoted DATA (single quotes; double quotes without ``$(`` or a backtick - see
    ``_mask_quoted_text``) do not split (review round 5: ``--text "Call Anna; don't forget"`` became the segment
    ``don't forget"``, which shlex could not read and which "looked protected" because of "forget"). Text the shell
    runs - ``"$(a; b)"`` - is still cut. The individual segments still go through shlex below.

    Newlines/CR are genuine command separators in bash: without them a payload
    like ``echo ok\\nrm -f ~/.corvin/.../audit.jsonl`` was split into a single
    benign ``echo`` segment and the destructive second line was never inspected
    (fail-open). Treating \\n\\r as separators is purely additive strictness."""
    return [s for s, _sep in _split_segments_seps(cmd)]


def _split_segments_seps(cmd: str) -> list[tuple[str, str]]:
    """``_split_segments`` with the separator that PRECEDES each segment ('' for the first)."""
    masked = _mask_quoted_text(cmd)
    out: list[tuple[str, str]] = []
    last, sep = 0, ""
    for m in re.finditer(r"\|\||&&|[;&|\n\r]", masked):
        piece = cmd[last:m.start()].strip()
        if piece:
            out.append((piece, sep))
            sep = m.group(0)
        else:
            sep = sep if sep in ("|", "||", "&") else m.group(0) if sep in ("", ";", "\n", "\r") else sep
        last = m.end()
    piece = cmd[last:].strip()
    if piece:
        out.append((piece, sep))
    return out


def _cwd_left_behind(cmd: str) -> list[bool]:
    """Per segment of ``_split_segments(cmd)``: True when the shell has certainly left its starting directory there.
    The command begins with ``cd <literal dir>`` (after an optional ``set -e``) to a directory that EXISTS and is
    enterable now - so the cd succeeds - or every separator up to the segment is ``&&`` (or ``;``/newline under
    ``set -e``), so a failing cd would have stopped it; and no ``|``, ``||`` or ``&`` lies in between (a pipe or a
    background job runs in a subshell, ``||`` runs on failure). Review R5-B3 (also measured in the round-5 E2E:
    ``cd ~/devproj && git ls-files '*.pyc'; find . -name '*.pyc' -delete`` was refused): the session directory is not
    where such a command deletes. Same time-of-check boundary as every file the hook reads."""
    parts = _split_segments_seps(cmd)
    out = [False] * len(parts)
    errexit = False
    cd_seen = False
    cd_sure = False
    for i, (seg, sep) in enumerate(parts):
        try:
            toks = _split_tokens(seg)
        except ValueError:
            break
        if i > 0:
            if sep in ("|", "||", "&"):
                break
            if not (cd_sure or sep == "&&" or (errexit and sep in (";", "\n", "\r"))):
                break
        if cd_seen:
            out[i] = True
            continue
        head = toks[0] if toks else ""
        if head == "set" and any((t.startswith("-") and not t.startswith("--") and "e" in t)
                                 or t == "errexit" for t in toks[1:]):
            errexit = True
            continue
        if head == "cd" and len(toks) == 2 and not toks[1].startswith("-") and not _EXPANSION_RE.search(seg):
            cd_seen = True
            try:
                d = os.path.expanduser(toks[1])
                cd_sure = os.path.isdir(d) and os.access(d, os.X_OK)
            except (OSError, ValueError):
                cd_sure = False
            continue
        break
    return out


def _last_nonflag(tokens: list[str]) -> str | None:
    for t in reversed(tokens):
        if t.startswith("-"):
            continue
        return t
    return None


def _all_nonflag(tokens: list[str]) -> list[str]:
    """Every non-flag token (candidate paths). Non-path args resolve to a
    non-protected path and are harmless."""
    return [t for t in tokens if not t.startswith("-")]


# Command wrappers that simply EXEC the command following them. The gate keyed
# every per-command check on toks[0]; a wrapper in toks[0] (`env rm -rf ~/.corvin`,
# `busybox rm …`, `nice`/`timeout`/`sudo`/`setsid`/`nohup`/`stdbuf`/`ionice`/`time`)
# put the wrapper — not `rm` — in cmd_name and slipped past ALL of them, including
# the leaf-name guard (round-4, empirically confirmed: `env rm audit.jsonl` was
# ALLOW while `rm audit.jsonl` was DENY). We unwrap to the real command first.
_CMD_WRAPPERS = {
    "env", "command", "builtin", "exec", "nice", "ionice", "nohup", "setsid",
    "stdbuf", "time", "timeout", "sudo", "doas", "busybox", "unbuffer",
}
# wrapper → set of option flags that consume a following value (so we skip both)
_WRAPPER_ARG_OPTS = {
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-t"},
    "sudo": {"-u", "--user", "-g", "--group", "-C", "-p", "--prompt", "-U", "-h",
             "-R", "-D", "--chdir"},
    "doas": {"-u", "-C", "--chdir"},
}


def _strip_cmd_wrappers(toks: list[str], _depth: int = 0) -> list[str]:
    """Return the token list starting at the REAL command, peeling leading exec
    wrappers and their own args. Conservative: only wrappers with a parseable arg
    grammar are peeled; an unrecognized structure stops the peel (fail-closed
    downstream — the destructive-verb + corvin-tree backstop still fires)."""
    if _depth > 8 or not toks:
        return toks
    head = toks[0].rsplit("/", 1)[-1]
    if head not in _CMD_WRAPPERS:
        return toks
    rest = toks[1:]
    if head == "env":
        i = 0
        while i < len(rest):
            t = rest[i]
            if "=" in t and not t.startswith("-"):
                i += 1  # VAR=VAL assignment
            elif t in _WRAPPER_ARG_OPTS["env"]:
                i += 2
            elif t.startswith("-"):
                i += 1
            else:
                break
        return _strip_cmd_wrappers(rest[i:], _depth + 1)
    if head == "busybox":
        # `busybox <applet> …` — the applet is the real command.
        return _strip_cmd_wrappers(rest, _depth + 1)
    arg_opts = _WRAPPER_ARG_OPTS.get(head, set())
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        i += (2 if rest[i] in arg_opts else 1)
    # timeout takes a mandatory DURATION positional before the command.
    if head == "timeout" and i < len(rest):
        i += 1
    return _strip_cmd_wrappers(rest[i:], _depth + 1)


# Archive extractors — none were in any command set, so `tar -C ~/.corvin -xf
# evil.tar` / `unzip -o evil.zip -d ~/.corvin` could OVERWRITE the hash-chained
# audit.jsonl (round-4). Reading the tree INTO an archive is a read (not gated);
# only EXTRACTION whose destination touches the corvin tree fails closed.
_ARCHIVE_CMDS = ("tar", "gtar", "bsdtar", "unzip", "cpio", "pax",
                 "7z", "7za", "7zr")


def _dir_at_or_under_corvin_home(d: str) -> bool:
    """chdir-context test: is dir *d* the corvin home or INSIDE it? Unlike
    _touches_corvin_tree this EXCLUDES ancestors of home — after `cd <ancestor>`
    a relative destructive target (`rm -rf build`) descends AWAY from the tree, so
    flagging ancestors over-blocked common workflows like `cd ~ && rm -rf
    Downloads/x` and `cd <repo> && rm -rf dist` (round-5 over-block fix)."""
    try:
        abs_d = _abs(d)
    except Exception:  # noqa: BLE001 — unresolvable → fail closed (mirrors
        # _touches_corvin_tree). An unresolvable cd-target (e.g. a NUL byte
        # that _abs()/Path.resolve() chokes on) must NOT be silently treated
        # as "not chdir'd into the tree" — the real shell can still land
        # inside the corvin home once such poisoning is stripped/normalised
        # at execution time, so treating "unresolvable" as "cd'd into the
        # tree" is the only safe default here.
        return True
    if is_protected_path(abs_d):
        return True
    sep = os.sep
    abs_str = str(abs_d).rstrip(sep) or sep
    # A directory strictly inside the session working directory (R5-B3): its relative targets are checked one by one
    # (_touches_corvin_tree resolves them against this cd target too).
    if _inside_session_workdir(abs_str) and not _removes_guard_root(abs_str):
        return False
    # Protected tree roots for cd-context: the corvin runtime home AND the
    # voice config dir (~/.config/corvin-voice), which holds the secret vault +
    # BYOK token. Without the voice dir here, `cd ~/.config/corvin-voice && :
    # > secrets.json` was not recognised as a cd-into-tree (bypass A) because
    # that dir is not under CORVIN_HOME.
    roots: list[str] = []
    for _resolver in (_corvin_home, lambda: _vault_path().parent):
        try:
            r = _ref(_resolver()).rstrip(sep)
            if r:
                roots.append(r)
        except Exception:  # noqa: BLE001
            pass
    return any(abs_str == r or abs_str.startswith(r + sep) for r in roots)


def _is_read_only_tree(d: str) -> bool:
    """A directory after a ``cd`` into which only reads may follow: a
    ledger-class / audit-integrity store or a protected tree of the RUNTIME root (``<home>/**/forge``, ``compute``,
    ``memory``, ...). A relative name written there lands in the protected
    store although the hook resolved it against its own cwd. Protected SOURCE
    trees of a checkout are not included: ``cd <hooks dir> && pytest`` is a
    test run, and a write to a file in it is still caught by its target."""
    if _is_strict_store_path(d):
        return True
    try:
        abs_str = str(_abs(d)).rstrip(os.sep)
        home_str = _ref(_corvin_home())
    except Exception:  # noqa: BLE001
        return True
    return abs_str.startswith(home_str + os.sep) and is_protected_path(abs_str)


def _seg_chdirs_into_tree(seg: str) -> bool:
    """True when a segment changes the working directory INTO (at/under) the corvin
    tree via `cd`, `pushd`, or a wrapper chdir flag (`env -C/--chdir`,
    `sudo -D/--chdir`, `doas -C`) — after which a relative destructive target
    (`rm -rf tenants`) lands inside the protected tree at run time even though the
    hook resolved it against its own cwd (round-4/round-5)."""
    try:
        raw = _split_tokens(seg)
    except ValueError:
        return False
    if not raw:
        return False
    hit = _dir_at_or_under_corvin_home
    head = raw[0].rsplit("/", 1)[-1]
    if head in ("cd", "pushd") and len(raw) > 1 and hit(raw[1]):
        return True
    # wrapper chdir flags — env/sudo/doas can chdir before exec'ing the command.
    if head in ("env", "sudo", "doas"):
        _chdir_flags = ("-C", "--chdir") if head != "sudo" else ("-C", "-D", "--chdir")
        for i, t in enumerate(raw):
            if t in _chdir_flags and i + 1 < len(raw) and hit(raw[i + 1]):
                return True
            if t.startswith("--chdir=") and hit(t.split("=", 1)[1]):
                return True
            if t.startswith(("-C", "-D")) and len(t) > 2 and hit(t[2:]):
                return True
    return False


def _archive_dest_dirs(cmd_name: str, arg_toks: list[str]) -> list[str]:
    """Extraction-destination dirs for an archive command (tar -C, unzip -d,
    cpio -D, 7z -o<dir>)."""
    dests: list[str] = []
    for idx, t in enumerate(arg_toks):
        if cmd_name in ("tar", "gtar", "bsdtar", "cpio", "pax"):
            if t in ("-C", "--directory", "-D", "--directory=") and idx + 1 < len(arg_toks):
                dests.append(arg_toks[idx + 1])
            elif t.startswith("--directory="):
                dests.append(t.split("=", 1)[1])
            elif t.startswith("-C") and len(t) > 2:
                dests.append(t[2:])
        elif cmd_name == "unzip":
            if t == "-d" and idx + 1 < len(arg_toks):
                dests.append(arg_toks[idx + 1])
        elif cmd_name in ("7z", "7za", "7zr"):
            if t.startswith("-o") and len(t) > 2:
                dests.append(t[2:])
    return dests


# `find` mutating actions — these WRITE (delete, rewrite, or run an opaque
# command on) the matched files, so a find rooted at / matching a protected
# path is a write vector. Same bypass class as the previously-patched
# truncate/rm/ln vectors: `find <home> -name audit.jsonl -delete` extracted no
# target and was allowed, deleting the hash-chained audit log (path-audit
# 2026-07-06, empirically confirmed).
_FIND_MUTATING = ("-delete", "-exec", "-execdir", "-ok", "-okdir",
                  "-fprint", "-fprint0", "-fprintf", "-fls")
# `find` and its common aliases (GNU coreutils `gfind` on macOS/Homebrew,
# BSD `bfind`). Matching only the literal "find" let `gfind ... -delete` skip
# the whole branch (path-audit 2026-07-07 round-2).
_FIND_CMDS = ("find", "gfind", "bfind")


_SESSION_WD_CACHE: dict = {}


def _session_workdir() -> str:
    """The worker's session working directory in ``_abs`` form, or ''. Claude Code starts the hook in the worker's
    cwd; a console chat or bridge worker runs in ``<home>/tenants/<tid>/sessions/<chat...>`` (legacy:
    ``<home>/sessions/<chat...>``). Only a directory at least one level BELOW ``sessions`` counts."""
    try:
        cwd = os.getcwd()
    except OSError:
        return ""
    key = (cwd, os.environ.get("CORVIN_HOME", ""), os.environ.get("HOME", ""))
    hit = _SESSION_WD_CACHE.get(key)
    if hit is not None:
        return hit
    out = ""
    try:
        sep = os.sep
        wd = str(_abs(cwd)).rstrip(sep)
        home = str(_abs(_corvin_home())).rstrip(sep)
        if wd.startswith(home + sep):
            rel = wd[len(home):].lstrip(sep).split(sep)
            if ((len(rel) >= 4 and rel[0] == "tenants" and rel[2] == "sessions")
                    or (len(rel) >= 2 and rel[0] == "sessions")):
                if not is_protected_path(wd):
                    out = wd
    except Exception:  # noqa: BLE001 -- unresolvable: no relaxation
        out = ""
    _SESSION_WD_CACHE.clear()
    _SESSION_WD_CACHE[key] = out
    return out


def _inside_session_workdir(abs_str: str) -> bool:
    wd = _session_workdir()
    return bool(wd) and abs_str.startswith(wd + os.sep)


def _glob_matches_clean(pattern: str) -> bool:
    """Every path a glob matches NOW (shell rules: a leading ``.`` is matched only by a pattern that starts with one)
    is neither protected nor a guard root. Too many matches, or an error, is not clean."""
    import glob as _glob  # noqa: PLC0415
    try:
        n = 0
        for m in _glob.iglob(pattern):
            n += 1
            if n > 5000:
                return False
            _deadline_tick()
            if is_protected_path(m) or _removes_guard_root(str(_abs(m))) or not _inside_session_workdir(str(_abs(m))):
                return False
    except _DeadlineExceeded:
        raise
    except Exception:  # noqa: BLE001
        return False
    return True


def _touches_corvin_tree(target: str) -> bool:
    """True when a recursive / forcible / glob operation on *target* could reach
    a protected file inside the corvin runtime tree.

    Covers every direction that is_protected_path (which only flags specific leaf
    names / subdir tokens) misses, all empirically proven bypasses:
      * target IS a protected leaf/subdir (is_protected_path), OR
      * target == the corvin home root — `rm -rf ~/.corvin` wipes every
        hash-chained audit.jsonl, OR
      * target is UNDER the home — `rm -rf ~/.corvin/tenants`,
        `rm ~/.corvin/*.jsonl` (glob), `chmod -R ~/.corvin/global`, OR
      * target is an ANCESTOR of the home — `find ~ -name '*.jsonl' -delete`,
        `rm -rf ~`.
    Applies to both `find` mutating roots and the recursive/glob destructive
    commands (rm/mv/chmod/...). Fail closed — audit-chain integrity is a
    CLAUDE.md load-bearing red-line (path-audit 2026-07-06/07)."""
    try:
        abs_t = _abs(target)
    except Exception:  # noqa: BLE001 — unresolvable → fail closed
        return True
    if is_protected_path(abs_t):
        return True
    sep = os.sep
    abs_str = str(abs_t).rstrip(sep) or sep
    # Review R5-B3: a console / bridge worker runs IN the runtime tree (<home>/tenants/<tid>/sessions/<chat>), so
    # every relative name it removes or moves there was "under the home" and refused - `rm -rf dist`,
    # `mv a.txt b.txt`. A path strictly inside that session working directory is the worker's own file: it is
    # decided by is_protected_path (above), the guard roots (`.claude/`, below) and, for a glob, by what the glob
    # matches now. `..` out of it, the directory itself and anything else under the home stay refused.
    if _inside_session_workdir(abs_str):
        if any(c in target for c in "*?["):
            if not _glob_matches_clean(str(abs_t)):
                return True
        try:
            return _removes_guard_root(abs_str)
        except Exception:  # noqa: BLE001
            return True
    # Protected roots: the corvin runtime home AND the voice config dir
    # (~/.config/corvin-voice, which holds the BYOK secret vault + profile).
    # BOTH must be covered here or a direct `rm -rf ~/.config/corvin-voice`,
    # `mv`, or `tar -czf` of that dir escaped the gate — deleting or EXFILTRATING
    # the secret vault — even though the file-level is_protected_path flags
    # secrets.json. Mirror the cd-context roots in _dir_at_or_under_corvin_home.
    roots: list[str] = []
    for _resolver in (_corvin_home, lambda: _vault_path().parent):
        try:
            r = _ref(_resolver()).rstrip(sep)
            if r:
                roots.append(r)
        except Exception:  # noqa: BLE001
            pass
    # target == root, target under root, or target an ancestor of root
    if any(abs_str == r
           or abs_str.startswith(r + sep)
           or r.startswith(abs_str + sep)
           for r in roots):
        return True
    # Round 2 (R2-SEC-3 / R2-SEC-4): the guard roots - equal or ancestor only.
    # A path UNDER one of them is decided by is_protected_path above, so a
    # session's own files below ~/.claude or beside a non-default key stay free.
    try:
        return _removes_guard_root(abs_str)
    except Exception:  # noqa: BLE001
        return True


def _find_root_touches_protected(root: str) -> bool:
    """A `find` search root touches the corvin tree — see _touches_corvin_tree."""
    return _touches_corvin_tree(root)
    return False


def _find_roots(arg_toks: list[str]) -> list[str]:
    """Return the search-root path args of a `find` invocation.

    Layout: ``find [-H|-L|-P|-D x|-O n] [path...] [expression]``. The roots are
    the leading non-flag tokens after any global options, up to the first
    expression predicate (which starts with ``-``, ``(``, ``!`` or ``,``)."""
    roots: list[str] = []
    i = 0
    while i < len(arg_toks):
        t = arg_toks[i]
        if t in ("-H", "-L", "-P"):
            i += 1
            continue
        if t in ("-D", "-O") and i + 1 < len(arg_toks):  # -D debugopts / -O level
            i += 2
            continue
        break
    while i < len(arg_toks):
        t = arg_toks[i]
        if t.startswith("-") or t in ("(", "!", ","):
            break
        roots.append(t)
        i += 1
    return roots


def _target_dir_flag(arg_toks: list[str], abbrev: bool = True) -> str | None:
    """Resolve a -t <dir> / -t<dir> / --target-directory=<dir> destination, if any.

    GNU mv/cp/install/rsync all accept this; previously only `install` honoured
    it, so `cp -t <protected_dir> src` (and `--target-directory=`) bypassed the
    gate because _last_nonflag returned the SOURCE, not the protected dest."""
    for i, tok in enumerate(arg_toks):
        if tok in ("-t", "--target-directory") and i + 1 < len(arg_toks):
            return arg_toks[i + 1]
        if tok.startswith("--target-directory="):
            return tok.split("=", 1)[1]
        # GNU prefix abbreviation: `cp --t=<dir>`, `mv --targ <dir>` (round 3).
        # Not for rsync (popt, no abbreviations; `--timeout=` is not a directory).
        if abbrev and len(tok) >= 3 and _long_opt_is(tok, "--target-directory"):
            val = _long_opt_value(arg_toks, i)
            if val is not None:
                return val
        if tok.startswith("-t") and len(tok) > 2 and not tok.startswith("--"):
            return tok[2:]  # glued GNU short form -t<dir>
    return None


def _short_cluster_has(tok: str, flag: str, arg_flags: str) -> bool:
    """True when the short-option cluster *tok* (``-Ei``, ``-pi.bak``, ``-ni``)
    carries *flag* before any option that consumes the rest of the cluster as
    its argument (``-e SCRIPT`` glued as ``-es/i/x/``)."""
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return False
    for ch in tok[1:]:
        if ch == flag:
            return True
        if ch in arg_flags:
            return False
    return False


def _path_candidates(arg_toks: list[str]) -> list[str]:
    """Every token that can name a path: the non-flag arguments plus the value
    of ``--opt=value`` and of the glued short forms ``-o<path>`` / ``-C<dir>``."""
    out: list[str] = []
    for t in arg_toks:
        if t.startswith("-"):
            if "=" in t:
                out.append(t.split("=", 1)[1])
            elif len(t) > 2 and not t.startswith("--"):
                out.append(t[2:])
            continue
        out.append(t)
    return [c.strip("\"'") for c in out if c]


def _inplace_write_candidates(cmd_name: str, arg_toks: list[str]) -> list[str]:
    """Path arguments a command rewrites in place, or [] when this invocation
    is not an in-place writer. Candidates are checked by the caller with
    ``is_protected_path`` - a non-path argument (a sed script) resolves to an
    unprotected path and is harmless."""
    if cmd_name in _INPLACE_ALWAYS_CMDS:
        return _path_candidates(arg_toks)
    if cmd_name in _COMPRESS_CMDS:
        if any(t in _COMPRESS_READ_FLAGS for t in arg_toks):
            return []
        return _path_candidates(arg_toks)
    if cmd_name in ("sed", "gsed"):
        if any(_long_opt_is(t, "--in-place")
               or _short_cluster_has(t, "i", "efl") for t in arg_toks):
            return _path_candidates(arg_toks)
        # `w FILE` / `W FILE` / `s///w FILE` inside the script name a file sed
        # truncates and writes (round 3). Loose on purpose: candidates only.
        return [m.group(1) for t in arg_toks if not t.startswith("-")
                for m in _SED_WRITE_TARGET_RE.finditer(t)]
    if cmd_name in ("perl", "ruby"):
        if any(_short_cluster_has(t, "i", "eEmMIxCd") for t in arg_toks):
            return _path_candidates(arg_toks)
        return []
    if cmd_name in ("awk", "gawk", "mawk", "nawk"):
        for i, t in enumerate(arg_toks):
            nxt = arg_toks[i + 1] if i + 1 < len(arg_toks) else ""
            if ((t in ("-i", "--include") and "inplace" in nxt)
                    or (t.startswith(("-i", "--include=")) and "inplace" in t)):
                return _path_candidates(arg_toks)
        return []
    if cmd_name == "yq":
        if any(t in ("-i", "--inplace") or t.startswith("--inplace=")
               or _short_cluster_has(t, "i", "") for t in arg_toks):
            return _path_candidates(arg_toks)
        return []
    if cmd_name == "shuf":
        return [arg_toks[i + 1] for i, t in enumerate(arg_toks)
                if (t == "-o" or (_long_opt_is(t, "--output") and "=" not in t))
                and i + 1 < len(arg_toks)] + [
            t.split("=", 1)[1] for t in arg_toks
            if _long_opt_is(t, "--output") and "=" in t] + [
            t[2:] for t in arg_toks
            if t.startswith("-o") and len(t) > 2 and not t.startswith("--")]
    if cmd_name == "wget":
        return [arg_toks[i + 1] for i, t in enumerate(arg_toks)
                if t in ("-P", "--directory-prefix") and i + 1 < len(arg_toks)] + [
            t.split("=", 1)[1] for t in arg_toks if t.startswith("--directory-prefix=")] + [
            t[2:] for t in arg_toks if t.startswith("-P") and len(t) > 2]
    if cmd_name == "xxd" and any(_short_cluster_has(t, "r", "") or t in ("-revert", "--revert")
                                 for t in arg_toks):
        return _path_candidates(arg_toks)
    if cmd_name == "xxd" or cmd_name == "uniq":
        # INPUT [OUTPUT]: only the second positional is written (R3-SEC-9).
        nf = [t for t in _all_nonflag(arg_toks) if not _NUMERIC_ARG_RE.fullmatch(t)]
        return nf[1:]
    if cmd_name in ("split", "csplit"):
        return _path_candidates(arg_toks)
    return []


# ----- reader invocations (review 2026-11-19 round 2, R2-SEC-5) ------------
#
# Round 1 made every non-read command that NAMES a strict store (the audit
# chain, a ledger) fail closed. The read list was a list of command NAMES, so
# every analysis tool an operator session uses on the chain was refused:
# ``awk '{print $1}' audit.jsonl``, ``sort``, ``xxd | head``, ``perl -ne``,
# ``tar czf /tmp/c.tgz audit.jsonl``, ``gzip -c``, ``python3 -m json.tool``, a
# ``for`` loop over the file, ``cp <gate source> /tmp/x``. A command name does
# not say whether an invocation writes; its ARGUMENTS do. The functions below
# decide per invocation, conservatively: anything they cannot prove to be a read
# stays a non-read and fails closed exactly as before.

_AWK_NAMES = ("awk", "gawk", "mawk", "nawk")
#: awk program text that writes or runs something: ``print > "f"``,
#: ``print | "cmd"``, ``system(...)``, ``close(...)`` of an output.
_AWK_WRITE_RE = re.compile(
    r"\bsystem\s*\(|\bprintf?\b[^;}]*(?:>|\|)|\|\s*&"
    # round 3: `"cmd" | getline` runs a command, `@load` / `@include` pull code in.
    r"|\|\s*getline\b|@\s*(?:load|include|namespace)\b")
#: perl / ruby one-liner text that can write, delete or run something.
_SCRIPT_WRITE_RE = re.compile(
    r">|\bopen\b|\bunlink\b|\brename\b|\btruncate\b|\bsystem\b|\bexec\b|`|\bqx\b"
    r"|\bFile\b|\bIO\b|\bsyswrite\b|\bsysopen\b|\bmkdir\b|\brmdir\b|\bchmod\b|\bchown\b"
    r"|\butime\b|\blink\b|\bsymlink\b|\bFileUtils\b|\bKernel\b|\brequire\b|\buse\b|\beval\b"
    # perl's in-place switch set from inside the program, `do FILE`, sockets.
    r"|\$\^I|INPLACE_EDIT|\bdo\b|\bsocket\b|\bspawn\b|\bfork\b")
#: The file a sed ``w`` / ``W`` command (or ``s///w``) names - a write TARGET.
#: Deliberately loose (any ``w<space>path``): it only adds candidates that are
#: then checked with ``is_protected_path``. Whether a sed script is a pure read
#: is decided by ``_sed_script_reads_only``, never by a regex (round 3,
#: R3-SEC-1: ``$w F``, ``1,$w F``, ``0~1w F``, ``s/a/b/gw F``, ``1e cmd`` all
#: slipped a regex that wanted ``^ ; { } \\s /`` before the command letter).
_SED_WRITE_TARGET_RE = re.compile(r"[wW](?:\s+|(?=[/~]))([^\s;}]+)")
#: A perl / ruby regex literal in OPERAND position (after ``if`` / ``unless`` /
#: ``=~`` / ``(`` / ``&&`` / ``||`` / ``and`` / ``or`` or at the start) whose body
#: is plain text: no ``(``, ``{``, ``@``, backslash or quote, so nothing in it
#: can run. Removed before the write scan so ``print if /open/`` is a read
#: (R3-SEC-9). A ``/`` after an operand is DIVISION (``1 / unlink / 1`` runs
#: ``unlink``) and is never stripped.
_SCRIPT_PLAIN_REGEX_RE = re.compile(
    r"(?:^|(?<=\bif)|(?<=\bunless)|(?<==~)|(?<=!~)|(?<=\()|(?<=&&)|(?<=\|\|)"
    r"|(?<=\band)|(?<=\bor))\s*/[A-Za-z0-9_ .^*+?|:,=-]*\$?/[a-z]*")
_TAR_NAMES = ("tar", "gtar", "bsdtar")
#: Keyword-only shell segments that run nothing themselves.
_SHELL_NOOP_WORDS = frozenset({"done", "fi", "esac", "then", "else", "do", "{", "}", "(", ")"})
#: Leading shell keywords after which the real command of the segment follows.
_SHELL_LEAD_WORDS = frozenset({"do", "then", "else", "{", "!", "time", "if", "elif",
                               "while", "until"})


def _strip_shell_keywords(toks: list[str]) -> list[str]:
    """Peel ``do`` / ``then`` / ``else`` / ``if`` / ``while`` ... so the token list
    starts at the command the segment runs (``do wc -l "$f"`` -> ``wc -l "$f"``)."""
    i = 0
    while i < len(toks) and toks[i] in _SHELL_LEAD_WORDS:
        i += 1
    return toks[i:]


def _for_loop_words(toks: list[str]) -> "list[str] | None":
    """The word list of a ``for NAME in WORDS`` segment, or None if not one."""
    if len(toks) >= 3 and toks[0] == "for" and toks[2] == "in":
        return [t.strip("\"'") for t in toks[3:]]
    return None


def _loop_word_is_protected(word: str) -> bool:
    """A ``for`` word that hands the loop body a protected path: a strict store
    or protected file named literally, or a glob that matches one now (or, when
    it matches nothing yet, names a chain / ledger by hint). NOT the whole
    runtime tree: a session workdir lives under the corvin home, and
    ``for f in *.txt; do mv "$f" out/; done`` there is ordinary work."""
    word = (word or "").strip("\"'")
    if not word or word.startswith("-"):
        return False
    if "$" in word or "`" in word:
        return _looks_protected(word)
    if any(c in word for c in "*?["):
        import glob as _glob  # noqa: PLC0415
        try:
            matches = _glob.glob(str(_abs(word)), recursive=True)
        except Exception:  # noqa: BLE001
            return True
        if matches:
            return any(_is_strict_store_path(m) or is_protected_path(m) for m in matches)
        low = word.lower()
        return any(h in low for h in ("audit.jsonl", "audit_anchor", "chain_", *_LEDGER_HINTS))
    return _is_strict_store_path(word) or is_protected_path(word)


def _long_opt_name(tok: str) -> str:
    """``--name`` of a long option token (``--name=value`` included), else ''."""
    if tok.startswith("--") and len(tok) > 2:
        return tok.split("=", 1)[0]
    return ""


def _long_opt_is(tok: str, *fulls: str) -> bool:
    """True when *tok* is one of the long options *fulls* or a prefix of one.

    GNU getopt_long accepts any unambiguous prefix: ``sed --in-pl`` and
    ``sed --i`` are ``--in-place``, ``sort --outp`` is ``--output``,
    ``tar --rem`` is ``--remove-files``. Comparing the exact spelling let every
    abbreviation through (round 3, R3-SEC-1). An ambiguous prefix is refused by
    the tool itself, so matching it here only errs towards a deny."""
    name = _long_opt_name(tok)
    return bool(name) and any(f.startswith(name) for f in fulls)


def _long_opt_value(arg_toks: list[str], i: int) -> "str | None":
    """Value of the long option at *i*: after ``=``, else the next token."""
    t = arg_toks[i]
    if "=" in t:
        return t.split("=", 1)[1]
    return arg_toks[i + 1] if i + 1 < len(arg_toks) else None


def _has_unknown_long_opt(args: list[str], known: "frozenset[str]") -> bool:
    """A long option that is not spelled exactly like a known harmless one.
    That covers every abbreviation and every option this gate has not vetted:
    the invocation is then not a proven read."""
    for t in args:
        if t == "--":
            break
        name = _long_opt_name(t)
        if name and name not in known:
            return True
    return False


_SED_READ_LONG = frozenset({"--quiet", "--silent", "--expression", "--regexp-extended",
                            "--null-data", "--separate", "--unbuffered", "--line-length",
                            "--posix", "--debug", "--sandbox", "--help", "--version"})
_SORT_READ_LONG = frozenset({
    "--check", "--unique", "--reverse", "--numeric-sort", "--key", "--field-separator",
    "--ignore-case", "--stable", "--general-numeric-sort", "--human-numeric-sort",
    "--month-sort", "--version-sort", "--random-sort", "--sort", "--merge",
    "--zero-terminated", "--dictionary-order", "--ignore-leading-blanks",
    "--ignore-nonprinting", "--buffer-size", "--parallel", "--batch-size", "--debug",
    "--files0-from", "--random-source", "--help", "--version"})
_UNIQ_READ_LONG = frozenset({"--count", "--repeated", "--all-repeated", "--skip-fields",
                             "--group", "--ignore-case", "--skip-chars", "--unique",
                             "--zero-terminated", "--check-chars", "--help", "--version"})
_AWK_READ_LONG = frozenset({"--field-separator", "--assign", "--re-interval", "--posix",
                            "--traditional", "--characters-as-bytes", "--sandbox",
                            "--version", "--help", "--non-decimal-data", "--use-lc-numeric",
                            "--bignum", "--csv", "--no-optimize", "--optimize"})
_TAR_READ_LONG = frozenset({
    "--create", "--list", "--diff", "--compare", "--file", "--gzip", "--gunzip", "--bzip2",
    "--xz", "--zstd", "--lzma", "--lzip", "--lzop", "--auto-compress", "--verbose",
    "--exclude", "--exclude-from", "--exclude-vcs", "--exclude-vcs-ignores",
    "--exclude-caches", "--exclude-backups", "--directory", "--files-from", "--null",
    "--totals", "--numeric-owner", "--owner", "--group", "--mode", "--mtime", "--sort",
    "--format", "--transform", "--xform", "--dereference", "--hard-dereference",
    "--one-file-system", "--no-recursion", "--recursion", "--absolute-names",
    "--ignore-failed-read", "--warning", "--anchored", "--no-anchored", "--wildcards",
    "--no-wildcards", "--checkpoint", "--verify", "--sparse", "--acls", "--no-acls",
    "--xattrs", "--no-xattrs", "--selinux", "--no-selinux", "--blocking-factor",
    "--record-size", "--strip-components", "--newer", "--after-date", "--newer-mtime",
    "--full-time", "--utc", "--quoting-style", "--show-transformed-names", "--help",
    "--version", "--posix", "--no-auto-compress", "--ignore-zeros", "--block-number",
    "--to-stdout", "--label", "--seek", "--no-seek", "--force-local", "--pax-option",
    "--clamp-mtime", "--no-same-owner", "--no-same-permissions"})
#: tar options that delete, overwrite or run something although the mode is
#: create / list (compared as PREFIXES, see ``_long_opt_is``).
_TAR_SIDE_EFFECT_LONG = ("--remove-files", "--delete", "--unlink-first", "--recursive-unlink",
                         "--to-command", "--checkpoint-action", "--use-compress-program",
                         "--rsh-command", "--info-script", "--new-volume-script",
                         "--index-file", "--listed-incremental", "--volno-file")
_TAR_MODE_LONG = {"--create": "c", "--list": "t", "--extract": "x", "--get": "x",
                  "--append": "r", "--update": "u", "--catenate": "A",
                  "--concatenate": "A", "--delete": "D", "--diff": "d", "--compare": "d"}
#: Short tar options that take an argument (old-style clusters consume the
#: following words in this order: ``tar cfg ARCHIVE SNAPSHOT``).
_TAR_ARG_LETTERS = "fbCTXgIKLNVFH"
#: Short tar options a create / list / compare run may carry and still be a read.
_TAR_READ_LETTERS = frozenset("ctdfvzjJaWhpPlSCTXbBioON")
_CP_READ_LONG = frozenset({
    "--archive", "--recursive", "--preserve", "--no-preserve", "--force", "--verbose",
    "--no-clobber", "--update", "--dereference", "--no-dereference", "--parents",
    "--reflink", "--sparse", "--target-directory", "--no-target-directory",
    "--one-file-system", "--strip-trailing-slashes", "--help", "--version"})
_COMPRESS_READ_LONG = frozenset({
    "--stdout", "--to-stdout", "--list", "--test", "--keep", "--verbose", "--quiet",
    "--decompress", "--uncompress", "--force", "--fast", "--best", "--threads",
    "--no-name", "--name", "--long", "--ultra", "--help", "--version", "--robot",
    "--format", "--check", "--memlimit", "--single-stream", "--no-sparse"})
_ZIP_READ_LONG = frozenset({"--recurse-paths", "--quiet", "--verbose", "--junk-paths",
                            "--symlinks", "--exclude", "--include"})
#: Commands whose arguments carry a PROGRAM (a sed / awk / perl script): a
#: protected path can sit inside such a token, relative to the cwd.
_SCRIPT_ARG_CMDS = ("sed", "gsed", "awk", "gawk", "mawk", "nawk", "perl", "ruby")
_NUMERIC_ARG_RE = re.compile(r"[+-]?(?:0[xX][0-9A-Fa-f]+|\d+)[kKmMgG]?")


def _sed_scripts(args: list[str]) -> "list[str] | None":
    """The script texts of a sed invocation (every ``-e`` / ``--expression``
    value, else the first positional), or None when the option set is not one
    a pure read can carry (``-i``, ``-f``, an unknown short option)."""
    scripts: list[str] = []
    positional: list[str] = []
    explicit = False
    i = 0
    while i < len(args):
        t = args[i]
        if t == "--":
            positional.extend(args[i + 1:])
            break
        if t.startswith("--"):
            name = _long_opt_name(t)
            if name == "--expression":
                explicit = True
                val = _long_opt_value(args, i)
                if val is None:
                    return None
                scripts.append(val)
                if "=" not in t:
                    i += 1
            elif name == "--line-length" and "=" not in t:
                i += 1
        elif t.startswith("-") and len(t) > 1:
            cluster = t[1:]
            for j, ch in enumerate(cluster):
                if ch == "e":
                    explicit = True
                    rest = cluster[j + 1:]
                    if rest:
                        scripts.append(rest)
                    elif i + 1 < len(args):
                        scripts.append(args[i + 1])
                        i += 1
                    else:
                        return None
                    break
                if ch == "l":
                    if not cluster[j + 1:]:
                        i += 1
                    break
                if ch not in "nEruzs":
                    return None
        else:
            positional.append(t)
        i += 1
    if not explicit:
        if not positional:
            return None
        scripts.append(positional[0])
    return scripts


def _sed_script_reads_only(script: str) -> bool:
    """True when *script* is a sed program that can only print, delete or
    transform the pattern space: addresses plus ``p P d D q Q n N l h H g G x =
    z F``, ``s`` without the ``w`` / ``e`` flags, ``y``, labels and branches,
    ``a`` / ``i`` / ``c`` text and ``r`` / ``R`` (which read). Any ``w``, ``W``
    or ``e`` command, any ``s///w`` / ``s///e`` and anything this parser does
    not recognise make it False.

    A real parser, not a regex: the text inside ``/.../`` is an address or a
    pattern, never a command, so ``/write w something/p`` is a read while
    ``$w F``, ``1,$w F``, ``0~1w F``, ``s/a/b/gw F`` and ``1e cmd`` are not."""
    s = script
    n = len(s)
    i = 0

    def _delimited(i: int, d: str) -> int:
        """Index after the next unescaped *d* from *i*, or -1."""
        while i < n:
            if s[i] == "\\":
                i += 2
                continue
            if s[i] == d:
                return i + 1
            i += 1
        return -1

    def _digits(i: int) -> int:
        while i < n and s[i].isdigit():
            i += 1
        return i

    def _address(i: int) -> int:
        """Index after one address at *i* (unchanged when there is none), -1 on error."""
        if i < n and s[i].isdigit():
            i = _digits(i)
            if i < n and s[i] == "~":
                i = _digits(i + 1)
            return i
        if i < n and s[i] == "$":
            return i + 1
        if i < n and s[i] in "/\\":
            if s[i] == "\\":
                i += 1
                if i >= n:
                    return -1
            i = _delimited(i + 1, s[i])
            if i < 0:
                return -1
            while i < n and s[i] in "IM":
                i += 1
            return i
        return i

    def _blank(i: int) -> int:
        while i < n and s[i] in " \t":
            i += 1
        return i

    def _to_eol(i: int) -> int:
        while i < n and s[i] != "\n":
            if s[i] == "\\":
                i += 1
            i += 1
        return i

    while True:
        while i < n and s[i] in " \t\n;}":
            i += 1
        if i >= n:
            return True
        j = _address(i)
        if j < 0:
            return False
        if j != i:
            i = _blank(j)
            if i < n and s[i] == ",":
                i = _blank(i + 1)
                if i < n and s[i] in "+~":
                    i += 1
                j = _address(i)
                if j < 0 or j == i:
                    return False
                i = j
        i = _blank(i)
        while i < n and s[i] == "!":
            i = _blank(i + 1)
        if i >= n:
            return False
        c = s[i]
        i += 1
        if c == "{":
            continue
        if c == "#":
            i = _to_eol(i)
            continue
        if c in ":btT":
            while i < n and s[i] not in ";\n":
                i += 1
            continue
        if c in "aicrR":
            i = _to_eol(i)
            continue
        if c == "s" or c == "y":
            if i >= n or s[i] in " \n\\":
                return False
            d = s[i]
            i = _delimited(i + 1, d)
            if i < 0:
                return False
            i = _delimited(i, d)
            if i < 0:
                return False
            if c == "s":
                while i < n and s[i] in "gpiIMm0123456789":
                    i += 1
        elif c in "qQlL":
            i = _digits(_blank(i))
        elif c not in "pPdDnNhHgGx=zF":
            return False  # w, W, e, or something this parser does not know
        i = _blank(i)
        if i < n and s[i] not in ";\n}":
            return False  # s///w FILE, s///e, trailing text after a command


def _script_one_liner_reads_only(args: list[str]) -> bool:
    """perl / ruby: every ``-e`` / ``-E`` program (also glued, ``-e'...'``) is
    free of anything that writes, deletes or runs, and no other option loads
    code or edits in place. No inline program -> not a proven read."""
    has_inline = False
    i = 0
    while i < len(args):
        t = args[i]
        if t == "--":
            break
        if t.startswith("--"):
            return False
        if t.startswith("-") and len(t) > 1:
            cluster = t[1:]
            for j, ch in enumerate(cluster):
                if ch in "eE":
                    rest = cluster[j + 1:]
                    if rest:
                        code = rest
                    elif i + 1 < len(args):
                        code = args[i + 1]
                        i += 1
                    else:
                        return False
                    has_inline = True
                    if _SCRIPT_WRITE_RE.search(_SCRIPT_PLAIN_REGEX_RE.sub(" 1 ", code)):
                        return False
                    break
                if ch == "F":
                    break  # -F<pattern>: the rest is the split pattern
                if ch not in "nplawWcTtUuX0123456789":
                    return False  # -i, -M, -m, -I, -r, -s, -x, -S, -d, -C ...
        i += 1
    return has_inline


def _tar_parse(arg_toks: list[str]) -> "tuple[str | None, str, bool]":
    """(archive file, mode letters, plain) of a tar invocation. ``plain`` is
    False when a short option outside ``_TAR_READ_LETTERS`` is present (``g``
    writes a snapshot file, ``I`` / ``F`` run a program, ``x`` extracts ...)."""
    modes = ""
    archive: "str | None" = None
    plain = True
    i = 0
    first = True
    while i < len(arg_toks):
        t = arg_toks[i]
        cluster = ""
        old_style = False
        if t.startswith("--"):
            name = _long_opt_name(t)
            for full, letter in _TAR_MODE_LONG.items():
                if name and full.startswith(name):
                    modes += letter
            if name and "--file".startswith(name) and name != "--":
                val = _long_opt_value(arg_toks, i)
                if val is not None:
                    archive = val
                    if "=" not in t:
                        i += 1
        elif t.startswith("-") and len(t) > 1:
            cluster = t[1:]
        elif first and re.fullmatch(r"[A-Za-z]+", t):
            cluster = t  # old style: `tar czf a.tgz`
            old_style = True
        if cluster:
            for j, ch in enumerate(cluster):
                if ch in "ctxruAd":
                    modes += ch
                if ch not in _TAR_READ_LETTERS:
                    plain = False
                if ch in _TAR_ARG_LETTERS:
                    val = None
                    if not old_style and cluster[j + 1:]:
                        val = cluster[j + 1:]
                    elif i + 1 < len(arg_toks):
                        val = arg_toks[i + 1]
                        i += 1
                    if ch == "f" and val is not None:
                        archive = val
                    if not old_style:
                        break
        first = False
        i += 1
    return archive, modes, plain


def _tar_has_side_effect_opt(arg_toks: list[str]) -> bool:
    return any(_long_opt_is(t, *_TAR_SIDE_EFFECT_LONG) for t in arg_toks)


def _tar_archive_file(arg_toks: list[str]) -> "tuple[str | None, str]":
    """Compatibility wrapper around ``_tar_parse``."""
    archive, modes, _plain = _tar_parse(arg_toks)
    return archive, modes


def _embedded_path_pieces(tok: str) -> list[str]:
    """Path-shaped fragments INSIDE one argument: a sed ``w <file>``, an awk
    string, ``exec=rm <file>`` in a tar checkpoint action. The pieces of the
    token split at shell / script punctuation, plus - for a piece like
    ``w/abs/file`` - the part from its first ``/`` on. The whole token itself
    is not returned (the caller checks it)."""
    out: list[str] = []
    for piece in re.split(r"[\s\"'=,;(){}<>|&`]+", tok):
        piece = piece.strip()
        if not piece:
            continue
        if piece != tok:
            out.append(piece)
        if "/" in piece and not piece.startswith(("/", "~")):
            out.append(piece[piece.index("/"):])
    return out


def _copy_source_readable(src: str) -> bool:
    """A protected path a COPY tool may read: an audit chain file or a gate
    source FILE named literally. Never a glob, a tree, the anchor key / its
    marker trees or the secret vault - copying those out is not an analysis read
    (the key forges the chain)."""
    src = src.strip("\"'")
    if not src or any(c in src for c in "*?[{"):
        return False
    try:
        abs_p = _abs(src)
        abs_str = str(abs_p)
    except Exception:  # noqa: BLE001
        return False
    if any(abs_str == d or abs_str.startswith(d + os.sep) for d in _audit_key_dirs()):
        return False
    try:
        if abs_p.is_dir():
            return False
    except OSError:
        return False
    name = abs_p.name
    if name == "audit.jsonl" or name.startswith("audit.jsonl."):
        return True
    return _is_gate_source_path(abs_p, abs_str)


def _write_dest_clean(dest: "str | None", rel_ok: bool = True) -> bool:
    """True when *dest* is a concrete path OUTSIDE every protected tree.
    ``rel_ok=False`` (after a ``cd`` the hook cannot follow) additionally
    requires an absolute path: a relative name lands in the cd target."""
    if not dest:
        return False
    dest = dest.strip("\"'")
    if not dest or dest == "-":
        return bool(dest)
    if not rel_ok and not dest.startswith(("/", "~")):
        return False
    if "$" in dest or "`" in dest or any(c in dest for c in "*?["):
        return False
    return not _touches_corvin_tree(dest) and not is_protected_path(dest)


def _is_reader_invocation(toks: list[str], rel_ok: bool = True) -> bool:
    """True when this command invocation only READS its file arguments, any
    output going to stdout or to a path outside the protected trees. *toks*
    starts at the real command (wrappers and shell keywords peeled).
    Conservative: unknown command or unprovable form -> False."""
    if not toks:
        return True
    if len(toks) == 1 and toks[0] in _SHELL_NOOP_WORDS:
        return True
    name = toks[0].rsplit("/", 1)[-1]
    args = toks[1:]
    if name in _READ_ONLY_CMDS or name in ("tac", "rev", "fold", "expand", "paste", "comm",
                                           "join", "tr", "numfmt", "seq", "date", "sleep",
                                           "base64", "base32", "sha512sum", "sha224sum",
                                           "sha384sum", "zstdcat", "lz4cat", "bat"):
        if name in ("base64", "base32"):
            return not any(t == "-o" or _long_opt_is(t, "--output")
                           or (t.startswith("-o") and not t.startswith("--")) for t in args)
        # The few "read" tools that can still write a file or run a program.
        if name == "tree":
            return not any(_short_cluster_has(t, "o", "LPIH") or _long_opt_is(t, "--output")
                           for t in args)
        if name == "rg":
            return not any(_long_opt_name(t) in ("--pre", "--hostname-bin") for t in args)
        if name in ("less", "more"):
            return not any(_short_cluster_has(t, "o", "bhjkPpTtxyz#") or
                           _short_cluster_has(t, "O", "bhjkPpTtxyz#")
                           or _long_opt_is(t, "--log-file", "--LOG-FILE") for t in args)
        if name in ("zstdcat", "lz4cat"):
            if _has_unknown_long_opt(args, _COMPRESS_READ_LONG):
                return False
            if any(t.startswith("-") and not t.startswith("--") and "o" in t for t in args):
                return False
            return name != "lz4cat" or len(_all_nonflag(args)) <= 1
        return True
    if name in _AWK_NAMES:
        if _has_unknown_long_opt(args, _AWK_READ_LONG):
            return False
        if any((t in ("-i", "--include") or t.startswith(("-i", "--include=")))
               for t in args):
            return False
        if any(t in ("-f", "--file", "-E", "--exec", "-l", "--load") or t.startswith("--file=")
               for t in args):
            return False  # program / extension from a file: not inspected
        # gawk options that WRITE a file: -o/--pretty-print, -p/--profile,
        # -d/--dump-variables, -D/--debug (interactive, can write).
        if any(t[:2] in ("-o", "-p", "-d", "-D") and not t.startswith("--")
               or t.startswith(("--pretty-print", "--profile", "--dump-variables", "--debug"))
               for t in args):
            return False
        return not any(_AWK_WRITE_RE.search(t) for t in args)
    if name == "sort":
        # `--output` spelled out (`=value` or next word) or `-o`: a read of the
        # inputs when the output lies outside every protected tree. Every other
        # long option that is not a vetted one - each ABBREVIATION of --output
        # (`--out=`, `--outp`), --compress-program, --temporary-directory - makes
        # the invocation unproven.
        dests: list[str] = []
        rest: list[str] = []
        i = 0
        while i < len(args):
            t = args[i]
            if t in ("-o", "--output"):
                if i + 1 >= len(args):
                    return False
                dests.append(args[i + 1])
                i += 2
                continue
            if t.startswith("--output="):
                dests.append(t.split("=", 1)[1])
            elif t.startswith("-o") and not t.startswith("--") and len(t) > 2:
                dests.append(t[2:])
            else:
                rest.append(t)
            i += 1
        if _has_unknown_long_opt(rest, _SORT_READ_LONG):
            return False
        if any(t == "-T" or _short_cluster_has(t, "o", "kStT")
               or _short_cluster_has(t, "T", "kSto") for t in rest):
            return False
        return all(_write_dest_clean(d, rel_ok) for d in dests)
    if name in ("uniq", "xxd"):
        if name == "xxd" and any(_short_cluster_has(t, "r", "") or t in ("-revert", "--revert")
                                 for t in args):
            return False
        if name == "uniq" and _has_unknown_long_opt(args, _UNIQ_READ_LONG):
            return False
        # INPUT [OUTPUT]: the first positional is read. A second one is the
        # output file - a read of INPUT as long as it lies outside every
        # protected tree (R3-SEC-9: `uniq CHAIN /tmp/out.txt`).
        nf = [t for t in _all_nonflag(args) if not _NUMERIC_ARG_RE.fullmatch(t)]
        if len(nf) <= 1:
            return True
        return len(nf) == 2 and _write_dest_clean(nf[1], rel_ok)
    if name in ("sed", "gsed"):
        if _has_unknown_long_opt(args, _SED_READ_LONG):
            return False  # --in-place, --file and every abbreviation (`--in-pl`, `--i`)
        scripts = _sed_scripts(args)
        if scripts is None:
            return False  # -i, -f, an option this gate has not vetted
        return all(_sed_script_reads_only(sc) for sc in scripts)
    if name in ("perl", "ruby"):
        return _script_one_liner_reads_only(args)
    if name in _COMPRESS_CMDS:
        if _has_unknown_long_opt(args, _COMPRESS_READ_LONG):
            return False  # --rm, --output*, anything not vetted
        if any(t.startswith("-") and not t.startswith("--") and "o" in t for t in args):
            return False  # zstd -o FILE
        if name in ("lz4", "unlz4") and len(_all_nonflag(args)) > 1:
            return False  # lz4 INPUT OUTPUT
        return any(t in _COMPRESS_READ_FLAGS or _short_cluster_has(t, "c", "S")
                   or _short_cluster_has(t, "l", "S") or _short_cluster_has(t, "t", "S")
                   for t in args)
    if name in _TAR_NAMES:
        archive, modes, plain = _tar_parse(args)
        if not plain or not modes or any(m in modes for m in "xruAD"):
            return False
        if _has_unknown_long_opt(args, _TAR_READ_LONG) or _tar_has_side_effect_opt(args):
            return False  # --remove-files, --checkpoint-action, ... and abbreviations
        if "c" in modes:
            return _write_dest_clean(archive, rel_ok)
        return True  # list / compare
    if name == "zip":
        if _has_unknown_long_opt(args, _ZIP_READ_LONG):
            return False
        if any(t in ("-m", "--move", "-d", "--delete", "-T", "-TT", "--unzip-command",
                     "-O", "--output-file", "--out", "-b", "--temp-path")
               or t.startswith(("--output-file=", "--out="))
               or _short_cluster_has(t, "m", "bnitx") for t in args):
            return False
        nf = _all_nonflag(args)
        return bool(nf) and _write_dest_clean(nf[0], rel_ok)
    if name == "cp":
        if _has_unknown_long_opt(args, _CP_READ_LONG):
            return False  # --remove-destination, --link, --backup, abbreviations
        if any(t in ("-l", "-s") or _short_cluster_has(t, "l", "tS")
               or _short_cluster_has(t, "s", "tS") for t in args):
            return False
        nf = [t for t in _all_nonflag(args)]
        dest = _target_dir_flag(args) or (nf[-1] if nf else None)
        if not _write_dest_clean(dest, rel_ok):
            return False
        sources = nf if _target_dir_flag(args) else nf[:-1]
        if not sources:
            return False
        return all((not _touches_corvin_tree(src)) or _copy_source_readable(src)
                   for src in sources)
    if name in ("python", "python3") or re.fullmatch(r"python3\.\d+", name):
        # `python3 -m json.tool FILE` pretty-prints to stdout; a second
        # positional is its OUTPUT file.
        if len(args) >= 2 and args[0] == "-m" and args[1] == "json.tool":
            return len(_all_nonflag(args[2:])) <= 1
        return False
    return False


def _git_write_check(arg_toks: list[str]) -> tuple[list[str], bool]:
    """(write_targets, fail_closed) for a ``git`` invocation.

    ``git -C <dir> clean -fdx`` deletes every ignored file below ``<dir>`` -
    the runtime root of a checkout (``<repo>/.corvin``, git-ignored) with its
    audit chain included; ``git checkout/restore/rm/mv -- <path>`` rewrites or
    removes the named work-tree file. Whole-tree operations without a path
    (``reset --hard``, ``stash``, a branch switch) restore COMMITTED content
    and are not gated."""
    base = ""
    i = 0
    while i < len(arg_toks):
        t = arg_toks[i]
        if t == "-C" and i + 1 < len(arg_toks):
            base = os.path.join(base, arg_toks[i + 1]) if base else arg_toks[i + 1]
            i += 2
        elif t.startswith("-C") and len(t) > 2:
            base = os.path.join(base, t[2:]) if base else t[2:]
            i += 1
        elif t == "--work-tree" and i + 1 < len(arg_toks):
            base = arg_toks[i + 1]
            i += 2
        elif t.startswith("--work-tree="):
            base = t.split("=", 1)[1]
            i += 1
        elif t in ("-c", "--git-dir", "--namespace", "--exec-path", "--super-prefix",
                   "--config-env") and i + 1 < len(arg_toks):
            i += 2
        elif t.startswith("-"):
            i += 1
        else:
            break
    if i >= len(arg_toks):
        return [], False
    sub, rest = arg_toks[i], arg_toks[i + 1:]

    def _in_base(a: str) -> str:
        a = a.strip("\"'")
        if base and not a.startswith(("/", "~", "$")):
            return os.path.join(base, a)
        return a

    if sub == "clean":
        if any(t in ("-n", "--dry-run") or _short_cluster_has(t, "n", "e") for t in rest):
            return [], False
        paths = [_in_base(a) for a in _all_nonflag(rest)]
        removes_ignored = any(_short_cluster_has(t, "x", "e") or _short_cluster_has(t, "X", "e")
                              for t in rest)
        roots = paths or [base or "."]
        for r in roots:
            if is_protected_path(r) or _dir_at_or_under_corvin_home(r):
                return [], True
            if removes_ignored and _touches_corvin_tree(r):
                return [], True
        return [], False
    if sub in _GIT_PATH_WRITERS:
        return [_in_base(a) for a in _all_nonflag(rest)], False
    return [], False


#: Why the last ``_bash_targets`` call failed closed ("" = the generic reason).
#: A module global on purpose: the function has ~40 ``return [], True`` sites
#: and one process handles one hook call.
_FAIL_DETAIL = ""


def _fail(detail: str = "") -> tuple[list[str], bool]:
    global _FAIL_DETAIL
    _FAIL_DETAIL = detail
    return [], True


def _strict_store_detail(cmd_name: str, target: str) -> str:
    return ("`" + cmd_name[:40] + "` names " + target[:160] + ", a strict store (audit chain, "
            "its anchors, a session ledger), and this invocation is not a proven read")


def _fail_closed_message(cmd: str) -> str:
    """The deny text for a fail-closed Bash verdict (R2-SEC-5). The old text -
    "Bash command unparseable ... use the forge MCP tools" - was wrong for the
    common case: a perfectly parseable `awk ... audit.jsonl`, for which no MCP
    tool is the answer."""
    why = _FAIL_DETAIL or (
        "the command references a protected path (audit chain, session ledger, gate "
        "source, secrets, runtime tree) in a form the gate cannot prove to be read-only "
        "(command substitution, heredoc, inline interpreter, eval/xargs/sh -c, or an "
        "unparseable segment)")
    return (
        "path_gate: denied (fail-closed) - " + why + ". Reading is allowed: cat, head, "
        "tail, grep, jq, wc, sort, uniq, awk/sed/perl without an output file, sha256sum, "
        "xxd, `tar c`/`gzip -c`/`cp` to a path OUTSIDE the protected trees. Writes to "
        "forge / skill-forge state go through their MCP tools; a gate source file is "
        "edited in a git worktree and merged (docs/claude-ref/layer-10-path-gate.md). "
        "Command (first 80 chars): " + cmd[:80]
    )


def _mask_quoted_text(cmd: str) -> str:
    """``cmd`` with the text inside quotes replaced by ``_`` (same length, quotes kept): a ``>`` there is data, not
    a redirect. Single-quoted text always; double-quoted text only when it holds no ``$(`` or backtick (the shell
    runs those, so a redirect inside them is real and stays visible). A backslash-escaped quote is kept as is."""
    out = list(cmd)
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\":
            i += 2
            continue
        if ch in ("'", '"'):
            j = i + 1
            while j < n and cmd[j] != ch:
                j += 2 if (ch == '"' and cmd[j] == "\\") else 1
            body = cmd[i + 1:min(j, n)]
            if ch == "'" or ("$(" not in body and "`" not in body):
                for k in range(i + 1, min(j, n)):
                    out[k] = "_"
            i = j + 1
            continue
        i += 1
    return "".join(out)


def _bash_targets(cmd: str, *, powershell: bool = False) -> tuple[list[str], bool]:
    """Return (target_paths, fail_closed).

    ``powershell`` is True for the PowerShell tool: its read cmdlets and the
    ``$x = <read cmdlet> <path>`` assignment form count as reads there (in a
    POSIX shell ``$x = cat f`` RUNS ``$x``, so the form is never a read).

    fail_closed=True means we could not parse safely AND the command looks
    like it might touch a protected path. The caller treats this as a deny.
    """
    global _FAIL_DETAIL
    _FAIL_DETAIL = ""
    targets: list[str] = []

    # eval / exec → only fail-closed if a protected hint is in the command,
    # otherwise normal commands like `eval $PROMPT` (touching nothing of
    # ours) stay allowed.
    if re.search(r"(?:^|[\s;&|])(?:eval|exec)\b", cmd) and _looks_protected(cmd):
        return [], True

    # V-007: exec N> file descriptor redirect — e.g. `exec 3> /protected/path`.
    # The exec+digit pattern is distinct from the generic eval/exec block above
    # because `exec 3>` does NOT match \bexec\b followed by a word boundary
    # that would be caught before. Extract the target path when possible;
    # fail-closed on ambiguity when the command carries a protected hint.
    if re.search(r'\bexec\s+\d+>', cmd):
        m = re.search(r'\bexec\s+\d+>\s*([^\s;&|<>]+)', cmd)
        if m:
            targets.append(m.group(1))
        elif _looks_protected(cmd):
            return [], True  # fail-closed: exec fd redirect with protected hint

    # Command substitution with a protected hint inside → fail-closed.
    if (re.search(r"\$\(", cmd) or "`" in cmd) and _looks_protected(cmd):
        return [], True


    # V-013: Command substitution in pipe position — e.g.
    # `$(output) | tee forge/out.py` or `echo x | tee $(some_path)`.
    # The general $() check above already catches many of these; this
    # pattern is kept explicit for documentation and for cases where the
    # protected hint appears only in the tee destination, not in the
    # substitution body.
    if (re.search(r'(\$\(|`)[^)]*(\)|`)\s*\|', cmd)
            or re.search(r'\|\s*tee\b.*(\$\(|`)', cmd)):
        if _looks_protected(cmd):
            return [], True  # fail-closed: substitution in write-adjacent position

    # Layer-16 v2 vectors — opaque write targets, fail-closed on hint:

    # V-007: mkfifo — named pipe creation that could proxy a write to a
    # protected path. The actual write target is determined at runtime by
    # whatever consumer reads from the named pipe, so we cannot resolve it
    # statically; fail-closed when a protected hint is present.
    if re.search(r'\bmkfifo\b', cmd) and _looks_protected(cmd):
        return [], True  # fail-closed

    # V-007: >(cmd) process substitution write side — can proxy writes to
    # protected paths through a sub-shell. Checked here (before the inner-
    # content check below) to catch the case where the hint is in the
    # surrounding command rather than inside the substitution body.
    if re.search(r'>\s*\(', cmd) and _looks_protected(cmd):
        return [], True  # fail-closed

    # Process substitution >(<inner>) — sub-shell writes whatever it wants.
    # If the inner part references a protected hint, deny.
    for m in _PROC_SUBST_OUT_RE.finditer(cmd):
        if _looks_protected(m.group(1)):
            return [], True

    # Recursive shell wrappers (bash -c, sh -c, env -i bash -c, etc.).
    # The single-string body can hide arbitrary redirects from our parsers.
    if _RECURSIVE_SHELL_RE.search(cmd) and _looks_protected(cmd):
        return [], True

    # xargs — replacement {} is filled at runtime; we cannot resolve the
    # actual write target.
    if _XARGS_RE.search(cmd):
        if _looks_protected(cmd):
            return [], True
        # `find <corvin-tree> -name '*.jsonl' | xargs rm` — the find is read-only
        # (no -delete) so the find branch never fires, and a glob carries no
        # literal protected hint, yet xargs feeds the matched audit logs to rm.
        # Catch the pipe-to-destructive form: any bare path token that touches the
        # corvin tree, when a destructive verb is present (round-3).
        _XARGS_DESTRUCTIVE = ("rm", "rmdir", "unlink", "shred", "truncate",
                              "chmod", "chown", "chgrp", "mv", "ln")
        _cmd_toks = re.split(r"\s+", cmd)
        if any(v in _cmd_toks for v in _XARGS_DESTRUCTIVE):
            for _tk in _cmd_toks:
                if _tk and not _tk.startswith("-") and _touches_corvin_tree(_tk):
                    return [], True

    # awk -i inplace — rewrites the positional file arg in place. The
    # positional arg can drift across pipes and substitutions; fail-closed
    # is the safer call.
    if _AWK_INPLACE_RE.search(cmd) and _looks_protected(cmd):
        return [], True

    # Heredoc with a protected hint — the body content may contain a
    # redirect we cannot enumerate. Strict but small false-positive surface.
    if _HEREDOC_RE.search(cmd) and _looks_protected(cmd):
        return [], True

    # Inline interpreter one-liner touching a protected hint → opaque write, fail
    # closed (open(mode="w") / os.open / write_text / fs.writeFileSync evade the
    # positional-open regex below).
    if _INLINE_INTERP_RE.search(cmd) and _looks_protected(cmd):
        return [], True

    _masked = _mask_quoted_text(cmd)
    for m in _REDIRECT_RE.finditer(_masked):
        # Strip surrounding quotes: `> "$HOME/.corvin/audit.jsonl"` captured the
        # quotes as literal path chars, so _abs treated the leading `"` as a
        # non-absolute token that never matched the protected tree (bypass C).
        # The operator is found on the MASKED text (a `>` inside quotes is no redirect, review R2 E2E: a
        # helper result "cache never expires -> memory grows" was read as `> memory`), the target is read
        # from the original at the same span.
        targets.append(cmd[m.start(1):m.end(1)].strip("'\""))
    for m in _PY_OPEN_RE.finditer(cmd):
        targets.append(m.group(1))

    # Quoted text is data to _split_segments; a quoted string that holds a command separator AND names a protected
    # path may still be run by the command it is handed to (`flock f -c "...; rm <chain>"`, `su -c`, `watch`):
    # fail closed on it, as the naive split did before (it produced an unparseable fragment that looked protected).
    # A message printed or searched for (echo / printf / grep) is not run - unless the command pipes it on.
    segs = _split_segments(cmd)
    _piped = "|" in _mask_quoted_text(cmd)
    for _seg in segs:
        _head = _seg.split(None, 1)[0].rsplit("/", 1)[-1] if _seg.split() else ""
        if not _piped and _head in ("echo", "printf", "grep", "egrep", "fgrep", "rg"):
            continue
        for _qb in _quoted_bodies(_seg):
            if re.search(r"[;&|\n\r]", _qb) and _looks_protected(_qb):
                return _fail("a quoted command string names a protected path: " + _qb[:80])
    # Literal `cd` / `pushd` destinations of this command: a relative write
    # target in a later segment lands under one of them (review 2026-11-19 SEC-2).
    _cd_dirs: list[str] = []
    for _seg in segs:
        _deadline_tick()
        try:
            _ct = _split_tokens(_seg)
        except ValueError:
            continue
        if (_ct and _ct[0].rsplit("/", 1)[-1] in ("cd", "pushd") and len(_ct) > 1
                and not _ct[1].startswith("-")):
            _cd_dirs.append(_ct[1])
    # Review R5-B3: a removed / moved / copied relative name is checked where the shell resolves it - the hook's cwd
    # (the cd may fail or sit in a subshell) AND every literal cd target - and a `$NAME` the same command assigns a
    # literal value is expanded first (`X=/tmp/idx.1; rm -f "$X"`).
    _bt_assign = {k: v.strip("'\"") for k, v in
                  re.findall(r"(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=([^\s;&|]+)", cmd)}

    _left = _cwd_left_behind(cmd)
    _cur_seg = [0]

    def _touch(a: str) -> bool:
        a = a.strip("'\"")
        for _n, _v in _bt_assign.items():
            if "$(" in _v or "`" in _v:
                continue
            a = re.sub(r"\$\{?" + _n + r"\}?(?![A-Za-z0-9_])", lambda _m, _v=_v: _v, a)
        variants = [a]
        if a and not a.startswith(("/", "~", "$")) and _cd_dirs:
            joined = [os.path.join(_d.strip("'\""), a) for _d in _cd_dirs]
            i = _cur_seg[0]
            variants = joined if (i < len(_left) and _left[i]) else variants + joined
        return any(_touches_corvin_tree(v) for v in variants)

    # cd-into-tree backstop (round-4): the hook runs in its own subprocess and
    # cannot observe a `cd`, so `cd ~/.corvin && rm -rf tenants` resolved the
    # relative `tenants` against the hook's cwd and passed. If ANY segment cd's
    # into the corvin tree AND ANY segment runs a destructive command, fail
    # closed — the relative target would land inside the protected tree at run
    # time. (cd into an unrelated dir, or cd-into-tree + a read like cat/ls, is
    # not blocked.)
    # A `cd` INTO a ledger-class store (session ledger, anchors, notification
    # queue, console turn logs): only reads may follow, any write — `sed -i`,
    # `sort -o`, `patch`, `touch`, a redirect — to a relative name lands in the
    # record (review R10-2).
    for _seg in segs:
        try:
            _ct = _split_tokens(_seg)
        except ValueError:
            continue
        _deadline_tick()
        if (_ct and _ct[0].rsplit("/", 1)[-1] in ("cd", "pushd") and len(_ct) > 1
                and _is_read_only_tree(_ct[1])):
            for _other in segs:
                _deadline_tick()
                try:
                    _ot = _strip_cmd_wrappers(_strip_shell_keywords(_split_tokens(_other)))
                except ValueError:
                    return _fail("a command after `cd` into a read-only store could not be parsed")
                # Only reads may follow. A reader invocation (R2-SEC-5: `sort`,
                # `awk '{print}'`, `sha256sum`, ...) counts; any redirect does
                # not - its relative target would land in the store.
                if _ot and (not _is_reader_invocation(_ot, rel_ok=False)
                            or _REDIRECT_RE.search(_other)):
                    return _fail(
                        "`cd` into a read-only store (audit chain / session ledger / "
                        "protected runtime tree) followed by `" + _ot[0][:40] + "`, which the "
                        "gate cannot prove to be a read")
            break   # every other segment was checked once: a second such cd checks the same (review R4-6)
    _cd_into_tree = any(_seg_chdirs_into_tree(_seg) for _seg in segs)
    if _cd_into_tree:
        _DESTRUCTIVE_ALL = (_TARGET_ALL_CMDS + _DEST_LAST_CMDS + _FIND_CMDS
                            + _ARCHIVE_CMDS + ("dd", "tee"))
        for _seg in segs:
            _deadline_tick()
            try:
                _st = _strip_cmd_wrappers(_split_tokens(_seg))
            except ValueError:
                return [], True
            if (_st and _st[0].rsplit("/", 1)[-1] in _DESTRUCTIVE_ALL
                    # R2-SEC-5: `tar cf /abs/outside.tar <file>` / `cp <file>
                    # /abs/outside` after the cd only read the tree.
                    and not _is_reader_invocation(_st, rel_ok=False)):
                return _fail("`" + _st[0][:40] + "` after a `cd` into the protected runtime "
                             "tree: a relative target would land inside it")
            # A write-redirect with a RELATIVE target after a cd into the tree
            # lands inside the protected tree at run time (bypass A): `: >
            # audit.jsonl`, `printf {} > secrets.json` use builtins not in
            # _DESTRUCTIVE_ALL, so cover the redirect vector itself. Absolute
            # targets are resolvable and handled by the normal target path, so
            # only relative ones fail closed here.
            for _rm in _REDIRECT_RE.finditer(_seg):
                _rt = _rm.group(1).strip("'\"")
                if _rt and not _rt.startswith(("/", "~", "$")):
                    return [], True

    # sed -i takes its target as the last positional arg of the segment.
    for _si, seg in enumerate(segs):
        _cur_seg[0] = _si
        _deadline_tick()
        try:
            toks = _split_tokens(seg)
        except ValueError:
            if _looks_protected(seg):
                return [], True
            continue
        if not toks:
            continue
        # Peel leading exec wrappers (`env`/`sudo`/`nice`/`timeout`/`busybox`/…)
        # so cmd_name is the REAL command, not the wrapper (round-4 CRITICAL).
        toks = _strip_cmd_wrappers(_strip_shell_keywords(toks))
        if not toks:
            continue
        cmd_name = toks[0].rsplit("/", 1)[-1]
        # `for f in <words>`: the word list itself runs nothing. When it names a
        # strict store, the loop body receives that path in a variable the hook
        # cannot follow, so every OTHER segment must be a proven read
        # (`for f in audit.jsonl; do wc -l "$f"; done` yes, `...; do rm "$f"` no).
        _loop_words = _for_loop_words(toks)
        if _loop_words is not None:
            if any(_loop_word_is_protected(_w) for _w in _loop_words):
                for _other in segs:
                    if _other is seg:
                        continue
                    try:
                        _ot = _strip_cmd_wrappers(_strip_shell_keywords(_split_tokens(_other)))
                    except ValueError:
                        return _fail("a command in a loop over a protected path could not be parsed")
                    if _ot and (not _is_reader_invocation(_ot) or _REDIRECT_RE.search(_other)
                                and not all(_write_dest_clean(_m.group(1))
                                            for _m in _REDIRECT_RE.finditer(_other))):
                        return _fail(
                            "a loop over a protected path runs `" + _ot[0][:40] + "`, which "
                            "the gate cannot prove to be a read")
            continue
        _reader = _is_reader_invocation(toks)
        # A non-read command with a ledger-class store path ANYWHERE in its
        # arguments (also `-P`/`-C`/`-o<path>` forms) fails closed: in-place
        # editors (`perl -i -pe`, `ruby -i`, `gawk -i inplace`, vi/vim/nano/
        # emacs), downloaders (`wget -P`), `git -C`, `zip`, `base64 -o` — the
        # list of writers is open-ended, the list of these stores is not
        # (review R10-3). Reads (cat/grep/…) stay allowed.
        _ro_toks = toks
        if powershell and len(toks) >= 3 and toks[0].startswith("$") and toks[1] == "=":
            _ro_toks = toks[2:]
        _ro_name = _ro_toks[0].rsplit("/", 1)[-1]
        _is_read = (_reader
                    or (_ro_toks is not toks and _is_reader_invocation(_ro_toks))
                    or (powershell and _ro_name.lower() in _PS_READ_ONLY_CMDS))
        if not _is_read:
            for _t in toks[1:]:
                _cand = _t
                if _t.startswith("-") and "=" in _t:
                    _cand = _t.split("=", 1)[1]
                elif _t[:2] in ("-o", "-O", "-P", "-C") and len(_t) > 2:
                    _cand = _t[2:]
                _cand = _cand.strip("\"'")
                if _cand.startswith("-") or not _cand:
                    continue
                if _is_strict_store_path(_cand):
                    return _fail(_strict_store_detail(cmd_name, _cand))
                # A relative name after a literal `cd <dir>` is resolved by the
                # shell against <dir>, not against the hook's cwd.
                if not _cand.startswith(("/", "~", "$")) and any(
                        _is_strict_store_path(os.path.join(_d, _cand)) for _d in _cd_dirs):
                    return _fail(_strict_store_detail(cmd_name, _cand))
                # The path INSIDE a token (round 3, R3-SEC-1): `sed -n 'w <chain>'`,
                # `sed '1e unlink <ledger>'`, an awk string, `--checkpoint-action=
                # exec=rm <ledger>`. git / gh carry free text (a commit message
                # may name the chain) and have their own write check.
                if cmd_name in ("git", "gh"):
                    continue
                for _piece in _embedded_path_pieces(_t):
                    if _piece.startswith(("/", "~")):
                        if _is_strict_store_path(_piece):
                            return _fail(_strict_store_detail(cmd_name, _piece))
                    elif (cmd_name in _SCRIPT_ARG_CMDS
                          and re.fullmatch(r"[\w./+-]+", _piece)
                          and ("." in _piece or "/" in _piece)):
                        if (_is_audit_integrity_path(_piece)
                                or ("/" in _piece and _is_ledger_store_path(_piece))
                                or any(_is_strict_store_path(os.path.join(_d, _piece))
                                       for _d in _cd_dirs)):
                            return _fail(_strict_store_detail(cmd_name, _piece))
        # In-place writers and git path writers: every path argument is a write
        # target, checked against the FULL protected set (review 2026-11-19 SEC-2).
        if not _reader:
            targets.extend(_inplace_write_candidates(cmd_name, toks[1:]))
        if cmd_name == "git":
            _git_targets, _git_closed = _git_write_check(toks[1:])
            if _git_closed:
                return [], True
            targets.extend(_git_targets)
        # The output option of a command that writes a file names a target (R9-4).
        if cmd_name in _OUTPUT_FLAG_CMDS:
            for _i, _t in enumerate(toks[1:], 1):
                if _t in _OUTPUT_FLAGS and _i + 1 < len(toks):
                    targets.append(toks[_i + 1])
                elif _t.startswith(("--output=", "--output-document=", "-out=")):
                    targets.append(_t.split("=", 1)[1])
                elif len(_t) >= 4 and _long_opt_is(_t, "--output", "--output-document"):
                    # GNU prefix abbreviation: `sort --outp F`, `sort --out=F`.
                    _ov = _long_opt_value(toks, _i)
                    if _ov is not None:
                        targets.append(_ov)
                elif _t[:2] in ("-o", "-O") and len(_t) > 2 and not _t.startswith("--"):
                    targets.append(_t[2:])
        if cmd_name in _ARCHIVE_CMDS:
            # Archive EXTRACTION whose destination touches the corvin tree can
            # overwrite audit.jsonl. Fail closed on an explicit -C/-d/-D/-o dest
            # under/at/ancestor-of the home; also on any bare token touching the
            # tree (belt-and-suspenders for odd flag forms). Reading the tree into
            # an archive is a read and stays allowed (round-4).
            arg_toks = toks[1:]
            for d in _archive_dest_dirs(cmd_name, arg_toks):
                if _touch(d):
                    return [], True
            # `tar cf o.tar <file> --remove-files` (also `--rem`) deletes its
            # members, `--checkpoint-action=exec=...` / `--to-command` run a
            # program: every member is a write target then (round 3).
            if cmd_name in _TAR_NAMES and _tar_has_side_effect_opt(arg_toks):
                for a in _all_nonflag(arg_toks):
                    if _touch(a):
                        return _fail("`" + cmd_name + "` with an option that deletes its "
                                     "members or runs a program, on a path inside the "
                                     "protected runtime tree: " + a[:120])
                targets.extend(_all_nonflag(arg_toks))
        elif cmd_name == "sed" and any(t == "-i" or t.startswith("-i") for t in toks[1:]):
            t = _last_nonflag(toks[1:])
            if t:
                targets.append(t)
        elif cmd_name == "tee":
            # tee writes to ALL non-flag arguments — capture every one.
            # Flags: -a/--append, -i/--ignore-interrupts, -p/--output-error,
            # --output-error=<mode>, -- (end-of-options).
            # V-015: 'echo x | tee /tmp/safe /forge/audit.jsonl' must deny
            # on the second argument as well as the first.
            past_opts = False
            for tok in toks[1:]:
                if past_opts:
                    targets.append(tok)
                elif tok == "--":
                    past_opts = True
                elif tok.startswith("-"):
                    pass  # skip flag (tee flags are boolean or =value; no separate arg)
                else:
                    targets.append(tok)
        elif cmd_name == "dd":
            # dd of=<path> — scan all tokens, since `of=` may appear
            # anywhere on the command line (after if=, bs=, etc.).
            for tok in toks[1:]:
                if tok.startswith("of="):
                    targets.append(tok[3:])
        elif cmd_name in _DEST_LAST_CMDS:
            # mv/cp/install/rsync: destination is -t/--target-directory= when
            # present (GNU — for ALL four, not just install), else the last
            # non-flag arg (standard `cp src dest` form).
            arg_toks = toks[1:]
            # A mv/cp/rsync that MOVES a protected SOURCE away (or over the corvin
            # tree recursively/by glob) is destructive — `mv ~/.corvin/tenants
            # /tmp/x` relocates the audit trees but only the (unprotected) dest was
            # checked before. Fail closed on ANY arg touching the corvin tree
            # (round-3). R2-SEC-5: a plain `cp` of an audit chain file or a gate
            # source to a destination outside every protected tree is a read
            # (`_is_reader_invocation`) - that is how a worktree copy of a gate
            # source or an offline copy of the chain is made.
            if not (cmd_name == "cp" and _reader):
                for a in _all_nonflag(arg_toks):
                    if _touch(a):
                        return _fail(
                            "`" + cmd_name + "` with an argument inside (or above) the "
                            "protected runtime tree: " + a[:120])
            dest = (_target_dir_flag(arg_toks, abbrev=cmd_name != "rsync")
                    or _last_nonflag(arg_toks))
            if dest:
                targets.append(dest)
        elif cmd_name in _FIND_CMDS:
            # find (and gfind/bfind aliases) with a mutating action (-delete /
            # -exec rm / -fprintf ...) is a write vector. It fails closed when
            # ANY search root touches a protected tree — in EITHER direction:
            # a root under protection, OR a root that is an ANCESTOR of the
            # corvin home (find recurses down into it). The ancestor case is the
            # glob bypass: `find ~ -name '*.jsonl' -delete` never names the
            # protected file literally and its root isn't itself protected, yet
            # it deletes ~/.corvin/audit.jsonl (path-audit 2026-07-07 round-2).
            # Read-only finds (no mutating action) are untouched. The literal
            # protected-hint check and -fprint*/-fls target capture stay as
            # belt-and-suspenders.
            arg_toks = toks[1:]
            if any(t in _FIND_MUTATING for t in arg_toks):
                roots = _find_roots(arg_toks) or ["."]  # no explicit root → cwd
                if any(_touch(r) for r in roots):
                    return [], True  # fail-closed: mutating find over a protected tree
                for idx, t in enumerate(arg_toks):
                    if t in ("-fprint", "-fprint0", "-fprintf", "-fls") and idx + 1 < len(arg_toks):
                        targets.append(arg_toks[idx + 1])
                if _looks_protected(seg):
                    return [], True  # fail-closed: mutating find touching a protected hint
        elif cmd_name in _CREATE_PATH_CMDS:
            # Only the ledger-class stores: a session workdir sits under the
            # corvin home, and the full protected set (memory/, admin/,
            # compute/, …) blocked `mkdir memory` in it (review R10-3).
            # The tenant learning/skills rule is anchored at the tenant root, so
            # it has no such false positive and is checked here too.
            if not _reader and any(_is_strict_store_path(a) or _is_tenant_learning_path(a)
                                   for a in _all_nonflag(toks[1:])):
                return _fail(_strict_store_detail(cmd_name, "a protected store path"))
        elif cmd_name in _TARGET_ALL_CMDS:
            # truncate/ln/chmod/chown/chattr/rm/rmdir/unlink/shred/...: EVERY
            # non-flag arg is a candidate path that can wipe / truncate /
            # perm-downgrade / symlink-replace / delete a protected file.
            nonflag = _all_nonflag(toks[1:])
            # Recursive / glob / root destructive op over the corvin tree fails
            # closed: `rm -rf ~/.corvin`, `rm ~/.corvin/*.jsonl`, `chmod -R
            # ~/.corvin/tenants`, `rm -rf ~/.corvin/global` all reach hash-chained
            # audit logs but name no protected leaf literally, so is_protected_path
            # alone missed them (round-3, empirically confirmed).
            for a in nonflag:
                if _touch(a):
                    return [], True
            # is_protected_path() still filters non-path args (a mode, a size);
            # for `ln` this captures both the link source and the protected target.
            targets.extend(nonflag)
        elif cmd_name in _SCRIPTED_EDITORS or (
            cmd_name in ("vi", "vim", "nvim")
            and any(t == "-es" or t == "-e" or t == "-s" or t.startswith("-es") for t in toks[1:])
        ):
            # ex/ed/scripted-vi: the edit program is opaque (stdin / -c), so a
            # protected target is fail-closed. (e.g. `printf '1d\nwq\n' | ex audit.jsonl`)
            if _looks_protected(seg):
                return [], True
            t = _last_nonflag(toks[1:])
            if t:
                targets.append(t)

    # The same targets as the shell resolves them after a literal `cd <dir>`.
    if _cd_dirs:
        for _t in list(targets):
            _tn = _t.strip("\"'")
            if _tn and not _tn.startswith(("/", "~", "$", "-")):
                targets.extend(os.path.join(_d, _tn) for _d in _cd_dirs)

    return targets, False


# ----- PowerShell tool (native Windows) -----------------------------------
#
# Claude Code on native Windows exposes its shell tool as ``PowerShell`` (not
# ``Bash``) when it runs commands through PowerShell. Neither hooks.json's
# matcher nor check() knew that tool name, so on such a host
# ``Remove-Item ~\.corvin\...\audit.jsonl`` or ``Set-Content <forge>\policy.json``
# never reached a single L10 check (2026-11-02, verified live: the PowerShell
# tool is what Claude Code 2.1.x offers on Windows without Git Bash). The Bash
# checks still apply (redirects ``>``, inline interpreters, pinned tools, the
# Python AST gate); on top, the cmdlets / aliases that write are mapped onto
# the same target classes the Bash parser uses.

#: Destructive: every positional arg is checked with _touches_corvin_tree, as
#: for rm/mv/chmod in _bash_targets.
_PS_DESTRUCTIVE = frozenset({
    "remove-item", "ri", "rm", "rmdir", "rd", "del", "erase",
    "move-item", "mi", "mv", "move", "rename-item", "ren", "rni",
    "clear-content", "clc", "clear-item", "cli", "set-acl",
    # native tools that change attributes / ACLs / ownership of a protected file
    "icacls", "takeown", "cacls", "attrib",
})
#: Writers: every positional / ``-Param:value`` arg is checked with
#: is_protected_path (a write target, like a redirect or a cp destination).
_PS_WRITERS = frozenset({
    "set-content", "sc", "add-content", "ac", "out-file", "tee-object", "tee",
    "new-item", "ni", "md", "mkdir", "set-item", "si", "copy-item", "cpi",
    "cp", "copy", "expand-archive", "compress-archive", "export-csv",
    "export-clixml", "invoke-webrequest", "iwr", "invoke-restmethod", "irm",
    "start-bitstransfer", "new-itemproperty", "set-itemproperty",
    "robocopy", "xcopy",
})
#: Writers whose ONLY path is the first positional (or -Path/-FilePath/...);
#: later positionals are values, so an unresolved ``$x`` there is not a path.
_PS_FIRST_POSITIONAL_ONLY = frozenset({
    "set-content", "sc", "add-content", "ac", "out-file", "tee-object", "tee",
    "new-item", "ni", "set-item", "si", "export-csv", "export-clixml",
    "new-itemproperty", "set-itemproperty",
})
_PS_PATH_PARAMS = frozenset({
    "path", "filepath", "literalpath", "destination", "outfile", "target", "pspath",
})
_PS_ENC_RE = re.compile(
    r"(?i)(?:^|\s)-(?:ec|" + "|".join("encodedcommand"[:k] for k in range(1, 15)) + r")\s+(\S+)")
#: Opaque: the real target is decided at run time — fail closed when the
#: command carries a protected hint.
_PS_OPAQUE_RE = re.compile(
    r"(?i)(?:^|[\s;|&({])(?:invoke-expression|iex|start-process|saps|start|"
    r"invoke-command|icm|cmd(?:\.exe)?|powershell(?:\.exe)?|pwsh(?:\.exe)?|"
    r"wsl(?:\.exe)?|bash(?:\.exe)?|sh(?:\.exe)?)(?=$|[\s;|&)}])"
    r"|\[[\w.]*(?:file|directory|stream|writer|path)[\w.]*\]\s*::"
    r"|\.(?:writealltext|writeallbytes|writealllines|appendalltext|"
    r"appendalllines|delete|moveto|copyto|replace|create|createtext|"
    r"appendtext|openwrite|setaccesscontrol)\s*\("
    r"|&\s*\{|\.\s*\{|-encodedcommand\b|-enc\b"
    r"|(?:^|[\s;|&({])(?:new-object|add-type)(?=$|[\s;|&)}])"
)
_PS_ENV_RE = re.compile(r"(?i)\$env:([A-Za-z_][A-Za-z0-9_]*)")
_PS_HOME_RE = re.compile(r"(?i)\$home(?![A-Za-z0-9_])")


def _ps_expand(tok: str) -> str:
    """PowerShell variable forms ``_abs`` (os.path.expandvars) does not know."""
    tok = tok.strip("'\"")
    tok = _PS_ENV_RE.sub(lambda m: os.environ.get(m.group(1), m.group(0)), tok)
    return _PS_HOME_RE.sub(lambda m: str(Path.home()).replace("\\", "/"), tok)


def _ps_mentions_protected(text: str) -> bool:
    """Fail-closed hint for a command whose path operand is decided at run time
    (``$p = '...policy.json'; Set-Content $p``, ``... | Remove-Item``): does the
    command text name the corvin home / a protected leaf at all? Narrower than
    _looks_protected (no bare ``forge``/``compute``), so dev work in a repo
    directory called forge/compute is not caught."""
    low = text.lower().replace("/", "\\")
    if any(h in low for h in (".corvin", "corvin_home", "audit.jsonl", "policy.json",
                              "secrets.json", "license.jwt", "session_ledger")):
        return True
    try:
        home = _ref(_corvin_home()).lower().replace("/", "\\")
    except Exception:  # noqa: BLE001 - unresolvable -> fail closed
        return True
    return bool(home) and home in low


def _powershell_deny(cmd: str, _depth: int = 0) -> str:
    """Return a deny target/description for a PowerShell command, or ''."""
    if _PS_OPAQUE_RE.search(cmd) and _looks_protected(cmd):
        return cmd[:80]
    if _depth < 3:
        for m in _PS_ENC_RE.finditer(cmd):  # powershell -EncodedCommand <UTF-16LE base64>
            try:
                import base64  # noqa: PLC0415
                inner = base64.b64decode(m.group(1), validate=True).decode("utf-16-le")
            except Exception:  # noqa: BLE001 - undecodable payload: cannot be inspected
                return cmd[:80]
            hit = _powershell_deny(inner, _depth + 1)
            if hit or _ps_mentions_protected(inner):
                return hit or inner[:80]
    # ``${env:X}`` -> ``$env:X``; script-block braces are statement separators
    # (``... | ForEach-Object { Remove-Item $_.FullName }``).
    norm = re.sub(r"\$\{(env:)?([^}]+)\}", lambda m: "$" + (m.group(1) or "") + m.group(2), cmd)
    norm = re.sub(r"[{}]", ";", norm)
    unresolved_hint = _ps_mentions_protected(cmd)
    for seg in _split_segments(norm):
        try:
            toks = _split_tokens(seg)
        except ValueError:
            if _looks_protected(seg):
                return seg[:80]
            continue
        if not toks:
            continue
        name = toks[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
        if name.endswith(".exe"):
            name = name[:-4]
        if name not in _PS_DESTRUCTIVE and name not in _PS_WRITERS:
            continue
        first_only = name in _PS_FIRST_POSITIONAL_ONLY
        positional = 0
        has_path_arg = False
        pending = ""  # name of a preceding ``-Param`` awaiting its value
        for raw in toks[1:]:
            cand = raw
            is_path = False
            if raw.startswith("-") and len(raw) > 1 and not raw[1].isdigit():
                pname, colon, val = raw[1:].partition(":")
                if not colon:
                    pending = pname.lower()
                    continue  # a parameter name; its value is the next token
                cand = val
                is_path = pname.lower() in _PS_PATH_PARAMS
            elif pending:
                is_path = pending in _PS_PATH_PARAMS
                pending = ""
            else:
                is_path = (positional == 0) if first_only else True
                positional += 1
            cand = _ps_expand(cand)
            if not cand:
                continue
            for part in cand.split(","):  # -Path a,b
                part = part.strip().strip("'\"")
                if not part:
                    continue
                if is_path:
                    has_path_arg = True
                if "$" in part and (_looks_protected(part) or (is_path and unresolved_hint)):
                    return part  # unresolvable variable that may name a protected path
                if name in _PS_DESTRUCTIVE:
                    if _touches_corvin_tree(part):
                        return part
                elif is_protected_path(part):
                    return part
        # ``Get-ChildItem <protected> | Remove-Item``: the target arrives on the pipeline.
        if name in _PS_DESTRUCTIVE and not has_path_arg and unresolved_hint:
            return seg[:80]
    return ""


# ----- main check ---------------------------------------------------------

_OTA_GATED_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "Bash", "PowerShell", "WebFetch")


def _ota_license_token_present() -> bool:
    """True when a license token is configured on this host (env or key file).

    Mirrors validator._find_token()'s discovery sources EXACTLY (review LOW: a
    drift here false-denies every write-class tool on a paid install): the
    CORVIN_LICENSE_KEY env var, ``<config_dir>/session.key`` (config dir honours
    XDG_CONFIG_HOME, like validator._config_dir), and
    ``<corvin_home>/global/license.key``. It does NOT look for ``license.key`` in
    the config dir — the validator never loads that path, so treating it as a
    token would deny on a key the validator can't use. A token PRESENT but
    failing to validate is the tamper signal M5 observes from the hook
    subprocess (which cannot see the in-process canary).
    """
    # A key file counts as a token only when its content is NON-EMPTY after
    # strip — matching validator._find_token()'s `if t:` guard. A zero-byte /
    # whitespace-only key (corruption, truncated write) reads as "no token" on
    # both sides, so the free tier (no usable token) never false-denies under
    # the opt-in M5 gate (review LOW: keeps the "mirrors EXACTLY" claim true).
    def _nonempty_file(p: "Path") -> bool:
        try:
            return p.is_file() and bool(p.read_text("utf-8").strip())
        except OSError:
            return False

    if os.environ.get("CORVIN_LICENSE_KEY", "").strip():
        return True
    cfg_base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    cfg = Path(os.path.expanduser(cfg_base)) / "corvin-voice"
    if _nonempty_file(cfg / "session.key"):
        return True
    try:
        if _nonempty_file(_corvin_home() / "global" / "license.key"):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _ota_structural_deny(tool: str) -> "tuple[bool, str]":
    """ADR-0154 M5 (Structural Embedding) — opt-in, default OFF.

    The path-gate hook runs as a FRESH subprocess per tool call, so it cannot
    observe the adapter's in-process tamper canary. The signal it *can* observe
    is a license token that is **present on disk but fails to validate** — a
    tampered / corrupted / wrong-key license. When ``CORVIN_OTA_PATH_GATE=1`` and
    that condition holds, the gate denies all write-class tools.

    This is the M5 "wrong license → writes blocked" deterrent, in the ONLY
    direction a fail-closed compliance gate may move — toward MORE protection,
    never less (CLAUDE.md / GDPR Art. 32: path-gate must never fail-open).

    Free-tier-safe: with NO token present (Apache-core), this never denies.
    Default OFF (ADR-0154 § Accepted Risks): with the flag unset the gate is
    byte-for-byte unchanged. Best-effort: any import/compute failure falls
    through to the base gate (a healthy install is never bricked by infra error).
    """
    if os.environ.get("CORVIN_OTA_PATH_GATE") != "1":
        return False, ""
    if tool not in _OTA_GATED_TOOLS:
        return False, ""
    if not _ota_license_token_present():
        return False, ""  # free tier / no license — nothing to validate
    try:
        import sys as _sys
        _op = str(Path(__file__).resolve().parents[2])  # operator/ for license.*
        if _op not in _sys.path:
            _sys.path.insert(0, _op)
        from license.validator import load_license_from_env, is_loaded  # type: ignore

        load_license_from_env()  # idempotent; loads once per subprocess
        # A token is present but did NOT activate → present-but-invalid =
        # tampered/wrong/corrupt license. Deny gated writes.
        if not is_loaded():
            return True, (
                "path_gate: license integrity assertion failed — write-class "
                "tools are blocked until the instance is re-validated. "
                "(ADR-0154 M5)"
            )
    except Exception:  # noqa: BLE001
        # Never brick on infra failure — fall through to the base gate.
        return False, ""
    return False, ""


#: A worker starting the skill-forge / forge MCP server itself (refutation 2026-11-05,
#: RL-5): such a server reads its caller persona from the env the WORKER gave it. An
#: interpreter followed - in the same command segment - by the server module/script.
#: Reading the file (cat, grep, sed) is untouched. A naive-start guard, not isolation.
_MCP_SERVER_SELF_START_RE = re.compile(
    r"(?:^|[\s/=])(?:python[0-9.]*|pypy[0-9.]*|py|uv|uvx)(?:\s|$)[^;&|\n\r]*?"
    r"(?:-m\s*skill_forge\.mcp_server\b|skill_forge[/\\]*mcp_server\.py\b"
    r"|forge\.py\s+mcp\b|-m\s*forge\s+mcp\b)")
# The mail routes of the console belong to the person: a worker that calls them from its shell would release a mail
# nobody looked at. Like every rule here it stops the naive call, not a program written to get around it.
_MAIL_ROUTE_RE = re.compile(r"/console/+mail/+(?:drafts|accounts|calendar)\b")
_WEB_CALL_RE = re.compile(r"(?i)\b(?:curl|wget|https?|xh|node|deno|bun|ncat?|socat|telnet|invoke-webrequest|invoke-restmethod|iwr|irm)(?:\.exe)?\s")
_unquote_url = urllib.parse.unquote
_MAIL_ROUTE_HINT = (
    "path_gate: the mail and calendar routes of the console are for the person. Use the tool assistant.mail: it reads, "
    "drafts and proposes; the person checks and sends in the Mail panel.")
_MCP_SERVER_SELF_START_HINT = (
    "path_gate: a worker may not start the skill-forge / forge MCP server itself - its "
    "caller persona would be whatever this command sets (attribution, not identity). "
    "Use the mcp__skill_forge__* / mcp__forge__* tools this session already has.")


# ----- time and size bounds (review R4-6, 2026-12-07) ------------------------------------------------------------
# hooks.json gives this hook 3 s. A hook that overruns is killed and Claude Code treats that as a NON-blocking error:
# the tool call runs. Round 4 measured 40 KB of `cp a b; ` at 4.3 s and 80 KB at 16 s. So the gate bounds itself:
#   * a Bash/PowerShell command over _MAX_COMMAND_BYTES is refused unread ("too long to check") - commands that long
#     are generated file contents, which belong in the Write tool;
#   * check() carries a cooperative deadline (_CHECK_DEADLINE_S): the loops over segments, targets and simple
#     commands tick it, and an overrun is a DENY;
#   * main() runs check() in a worker thread and answers exit 2 itself when it has not returned after _WATCHDOG_S
#     (a backstop for work between ticks), still inside the 3 s budget.
_MAX_COMMAND_BYTES = 32 * 1024
_CHECK_DEADLINE_S = 2.0
_WATCHDOG_S = 2.4
_DEADLINE = [0.0]
# Review R5-2: the 3 s hook timeout runs from the moment Claude Code starts `sh with_python.sh`, not from check().
# Interpreter start, compiling this module (it is run as __main__, never from a cache) and the audit write after a
# deny all count; a hook killed at 3 s is a NON-BLOCKING error, i.e. the command runs. So when run as the hook, the
# budget is anchored at the PROCESS start (/proc: the launcher's start when it is with_python.sh; elsewhere the first
# line of this module): the check must decide by +1.5 s, the watchdog answers by +1.7 s, the denial record gets until
# +1.95 s and the process exits 2 then even when the record has not been written (the exit code, not the record, is the
# guarantee). Under a load where even that does not fit (a host so saturated that starting Python takes 3 s) no hook
# can answer in time: Claude Code then reports a hook error and runs the command - the stated limit.
_HOOK_T0: list = [None]          # set by the __main__ block; None in-process (tests): budgets count from main()
_PROC_DEADLINE = [0.0]           # absolute monotonic deadline from the process start, 0 = none
_RECORD_PENDING = [False]        # a denial record still being written when the budget ran out
_DECIDE_BY_S = 1.5
_WATCHDOG_BY_S = 1.7
_RECORD_BY_S = 1.95


def _process_start_monotonic() -> float:
    """time.monotonic() at the start of this hook process - of its with_python.sh launcher when that started it.
    Linux reads /proc; elsewhere (or on any error) the first line of this module."""
    try:
        with open("/proc/uptime", encoding="ascii") as fh:
            up = float(fh.read().split()[0])
        tck = os.sysconf("SC_CLK_TCK")

        def _age(pid: str) -> float:
            with open(f"/proc/{pid}/stat", "rb") as fh2:
                data = fh2.read()
            return up - int(data[data.rindex(b")") + 2:].split()[19]) / tck

        ages = [_age("self")]
        ppid = os.getppid()
        with open(f"/proc/{ppid}/cmdline", "rb") as fh3:
            if b"with_python.sh" in fh3.read():
                ages.append(_age(str(ppid)))
        age = min(max(0.0, max(ages)), 10.0)
        return min(time.monotonic() - age, _MODULE_T0)
    except Exception:  # noqa: BLE001
        return _MODULE_T0
_TOO_LONG = "path_gate: denied (fail-closed) - the command is too long to check"


class _DeadlineExceeded(BaseException):
    """The check ran past its deadline. A BaseException so no `except Exception` on the way swallows it."""


def _deadline_tick() -> None:
    d = _DEADLINE[0]
    if d and time.monotonic() > d:
        raise _DeadlineExceeded()


def check(payload: dict) -> tuple[bool, str]:
    """Return (allow, reason). allow=False means deny.

    FAIL-CLOSED (F-A8, 2026-09-07): any exception inside the gate is a DENY,
    never an allow. Before this wrapper an uncaught error propagated out of
    ``main()`` as a traceback with a non-2 exit status, which Claude Code
    treats as a *non-blocking* hook error — i.e. the protected write went
    through. ``docs/claude-ref/layer-10-path-gate.md``: "Don't fail-open".
    """
    inp = payload.get("tool_input") if isinstance(payload, dict) else None
    cmd = inp.get("command") if isinstance(inp, dict) else None
    if (isinstance(payload, dict) and payload.get("tool_name") in ("Bash", "PowerShell") and isinstance(cmd, str)
            and len(cmd.encode("utf-8", "surrogatepass")) > _MAX_COMMAND_BYTES):
        return False, (f"{_TOO_LONG} ({len(cmd.encode('utf-8', 'surrogatepass'))} bytes, the limit is "
                       f"{_MAX_COMMAND_BYTES}). Write long content with the Write tool, or split the command.")
    _DEADLINE[0] = time.monotonic() + _CHECK_DEADLINE_S
    if _PROC_DEADLINE[0]:
        _DEADLINE[0] = min(_DEADLINE[0], _PROC_DEADLINE[0])
    try:
        return _check_unguarded(payload)
    except _DeadlineExceeded:
        return False, (f"{_TOO_LONG} within {_CHECK_DEADLINE_S:g} s. Split it into smaller commands.")
    except Exception as exc:  # noqa: BLE001 — a gate that cannot decide denies
        return False, f"path_gate internal error ({type(exc).__name__}) — fail-closed deny"
    finally:
        _DEADLINE[0] = 0.0


def _check_unguarded(payload: dict) -> tuple[bool, str]:
    tool = payload.get("tool_name", "")
    inp = payload.get("tool_input") or {}
    if not isinstance(inp, dict):
        return True, ""

    # ADR-0154 M5 (gated, default OFF): structural license-integrity coupling.
    _ota_deny, _ota_reason = _ota_structural_deny(tool)
    if _ota_deny:
        return False, _ota_reason

    if tool in ("Write", "Edit", "MultiEdit"):
        p = inp.get("file_path") or inp.get("path")
        if isinstance(p, str) and is_protected_path(p):
            return False, _deny_msg(tool, p)
        # MultiEdit carries a list of {file_path, ...} dicts — each must be checked.
        if tool == "MultiEdit":
            for edit in (inp.get("edits") or []):
                if not isinstance(edit, dict):
                    continue
                ep = edit.get("file_path") or edit.get("path")
                if isinstance(ep, str) and is_protected_path(ep):
                    return False, _deny_msg("MultiEdit", ep)

    elif tool == "NotebookEdit":
        p = inp.get("notebook_path") or inp.get("file_path")
        if isinstance(p, str) and is_protected_path(p):
            return False, _deny_msg(tool, p)

    elif tool in ("Bash", "PowerShell"):
        cmd = inp.get("command", "")
        if not isinstance(cmd, str) or not cmd:
            return True, ""
        if _MCP_SERVER_SELF_START_RE.search(re.sub(r"[\"'\\]", "", cmd)):
            return False, _MCP_SERVER_SELF_START_HINT  # RL-5
        _plain = re.sub(r"/(?:\./+)+", "/", _unquote_url(re.sub(r"[\"'\\]", "", cmd)))
        if _MAIL_ROUTE_RE.search(_plain) and _WEB_CALL_RE.search(_plain):
            return False, _MAIL_ROUTE_HINT
        if tool == "PowerShell":
            _ps_t = _powershell_deny(cmd)
            if _ps_t:
                return False, _deny_msg("PowerShell", _ps_t, command=cmd[:80])
        targets, fail_closed = _bash_targets(cmd, powershell=(tool == "PowerShell"))
        if fail_closed:
            return False, _fail_closed_message(cmd)
        # Shell assignments in the same command (`D=…; echo x >> $D/f`): the
        # shell expands them, so the hook must too (review R5-1).
        _assign = dict(re.findall(r"(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=([^\s;&|]+)", cmd))
        _seen_targets: set[str] = set()
        for t in targets:
            _deadline_tick()
            if t in _seen_targets:
                continue   # `> a; > a; ...`: one decision per distinct target (review R4-6)
            _seen_targets.add(t)
            # The shell removes quotes and backslashes before it opens a path:
            # `session""_ledger` and `sess\ion_ledger` name the protected
            # directory (review R6-2).
            t_norm = re.sub(r"[\"'\\]", "", t)
            for _name, _val in _assign.items():
                t_norm = re.sub(r"\$\{?" + _name + r"\}?", re.sub(r"[\"']", "", _val), t_norm)
            if is_protected_path(t) or is_protected_path(t_norm):
                return False, _deny_msg("Bash", t, command=cmd[:80])
            # A write target the hook cannot resolve (an unassigned variable)
            # that names a protected file fails closed. Only WRITE targets —
            # applying this to the whole command blocked `grep "$PAT" …` and
            # any command whose cwd path contains ".corvin" (review R6-5).
            # Only when the variable cannot be resolved even from the process
            # environment, and only for the ledger-class stores: `pip freeze >
            # "$PWD/requirements.txt"` resolves and was wrongly denied (R9-5).
            _expanded = os.path.expandvars(t_norm)
            if "$" in _expanded and any(h in _expanded for h in _LEDGER_HINTS):
                return False, _deny_msg("Bash", t, command=cmd[:80])
            t = t_norm
            # A glob in a target is expanded by the shell, not by this hook:
            # `cat x > .corvin-led?er/ledger.jsonl` named no protected path
            # literally (review R5-1). Check what it matches NOW, and fail
            # closed when it carries a protected hint but matches nothing yet.
            if any(c in t for c in "*?["):
                import glob as _glob  # noqa: PLC0415
                try:
                    matches = _glob.glob(str(_abs(t)), recursive=True)
                except Exception:  # noqa: BLE001
                    matches = []
                if any(is_protected_path(m) for m in matches) or (
                        not matches and _looks_protected(t)):
                    return False, _deny_msg("Bash", t, command=cmd[:80])

        # Gate 1: Python AST analysis — inspect any Python code that would
        # be executed by this Bash command before it runs.
        exempt, pin_deny = _pinned_tool_gate(cmd)
        if pin_deny:
            _emit_code_exec_audit(payload, outcome="blocked", blocked_reason=pin_deny)
            return False, f"path_gate: {pin_deny}"
        snippets = _extract_python_snippets(cmd, exempt)
        # Bash only: PowerShell has its own grammar ($x = ... is an assignment there), its calls keep the regexes above.
        more, unresolved = (_python_calls_unresolved(cmd, exempt, payload.get("cwd") if isinstance(payload.get("cwd"), str)
                                                     else None) if tool == "Bash" else ([], ""))
        if unresolved:
            msg = (f"path_gate: AST gate cannot inspect the Python code this command runs: {unresolved}. Name an "
                   "existing script by its absolute path (or use forge_exec, sandboxed, for LLM-generated code)."
                   + _pin_hint(cmd))
            _emit_code_exec_audit(payload, outcome="blocked", blocked_reason=unresolved)
            return False, msg
        snippets = snippets + more
        for code, label in snippets:
            safe, reason = _python_ast_check(code)
            if not safe:
                msg = (
                    f"path_gate: AST gate blocked Python execution: {reason}. "
                    f"Use forge_exec (sandboxed) instead of Bash for "
                    f"LLM-generated code." + _pin_hint(cmd)
                )
                _emit_code_exec_audit(payload, outcome="blocked",
                                      blocked_reason=reason)
                return False, msg
        if snippets:
            _emit_code_exec_audit(payload, outcome="allowed")
        if exempt:
            _emit_code_exec_audit(payload, outcome="allowed_pinned")

    elif tool == "WebFetch":
        url = inp.get("url", "")
        if isinstance(url, str) and url.startswith("file://"):
            p = url[len("file://"):]
            if is_protected_path(p):
                return False, _deny_msg("WebFetch", p)

    return True, ""


def _deny_msg(tool: str, target: str, *, command: str | None = None) -> str:
    base = (
        f"path_gate: {tool} write to protected forge/skill-forge path "
        f"is denied: {target}. These paths are managed exclusively by the "
        f"forge / skill-forge MCP servers — use mcp__forge__forge_tool, "
        f"mcp__skill_forge__skill_create, etc. instead of editing the "
        f"workspace files directly."
    )
    if command:
        base += f" (bash: {command!r})"
    return base


_SHARED_PATHS = None


def _tenant_audit_chain(tenant_id: str | None = None) -> Path:
    """THE tenant chain — ``bridges/shared/paths.py::tenant_audit_chain``.

    Loaded BY FILE PATH from this checkout (voice/hooks → corvin_operator →
    bridges/shared), the same rule ``data_classification._sibling_paths``
    follows: a bare ``import paths`` binds whatever ``paths`` is first on
    sys.path and a dotted name can land in another checkout. The hook used to
    compose ``<home>/global/forge/audit.jsonl`` (the legacy host-wide chain)
    and ``<home>/tenants/<tid>/global/audit.jsonl`` by hand — neither is the
    chain the boot tripwire, ``audit_query`` or any compliance report reads.
    """
    global _SHARED_PATHS
    if _SHARED_PATHS is None:
        import importlib.util as _ilu  # noqa: PLC0415

        spec = _ilu.spec_from_file_location(
            "_paths_path_gate",
            Path(__file__).resolve().parents[2] / "bridges" / "shared" / "paths.py",
        )
        mod = _ilu.module_from_spec(spec)  # type: ignore[arg-type]
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        _SHARED_PATHS = mod
    return Path(_SHARED_PATHS.tenant_audit_chain(tenant_id))


def _emit_audit(payload: dict, reason: str) -> None:
    """Best-effort — write a path_gate.denied event into the unified
    forge audit chain. Silent on failure: audit is observability, not a
    second deny gate. The deny itself happens via exit code 2 in main()."""
    try:
        # Make `forge` package importable when called as a hook subprocess.
        repo = _repo_root()
        if repo is not None:
            forge_pkg_parent = repo / "corvin_operator" / "forge"
            if str(forge_pkg_parent) not in sys.path:
                sys.path.insert(0, str(forge_pkg_parent))
        from forge.security_events import write_event  # type: ignore
        audit_path = _tenant_audit_chain()
    except Exception as _exc:  # noqa: BLE001 — deny still holds via exit 2; never silent
        sys.stderr.write(f"path_gate: audit unavailable, denial not recorded: {_exc}\n")
        return
    tool = payload.get("tool_name", "")
    inp = payload.get("tool_input") or {}
    target = (
        inp.get("file_path") or inp.get("path")
        or inp.get("notebook_path") or inp.get("url") or ""
    )
    cmd = inp.get("command", "") if tool in ("Bash", "PowerShell") else ""
    details = {
        "tool_name":  tool,
        "target":     target if isinstance(target, str) else "",
        "command":    cmd[:200] if isinstance(cmd, str) else "",
        "persona":    _resolve_aliased_env("CORVIN_CALLER_PERSONA") or "",
        "channel_id": _resolve_aliased_env("CORVIN_CHANNEL_ID") or "",
        "reason":     reason[:300],
    }
    try:
        write_event(audit_path, "path_gate.denied", tool=tool, details=details)
    except Exception as _exc:
        # Observability is best-effort; deny is enforced by exit code.
        # Log the failure so operators can diagnose misconfiguration.
        import sys as _sys
        _sys.stderr.write(f"path_gate: audit write failed: {_exc}\n")


def _emit_code_exec_audit(
    payload: dict,
    *,
    outcome: str,
    blocked_reason: str = "",
) -> None:
    """Best-effort audit for Gate 4: emit code.exec_attempt / code.exec_blocked.

    Metadata only — no code content ever enters the chain.
    """
    try:
        repo = _repo_root()
        if repo is not None:
            forge_pkg_parent = repo / "corvin_operator" / "forge"
            if str(forge_pkg_parent) not in sys.path:
                sys.path.insert(0, str(forge_pkg_parent))
        from forge.security_events import write_event  # type: ignore
        audit_path = _tenant_audit_chain()
    except Exception as _exc:  # noqa: BLE001
        sys.stderr.write(f"path_gate: code-exec audit unavailable: {_exc}\n")
        return
    event_type = "code.exec_blocked" if outcome == "blocked" else "code.exec_attempt"
    details: dict = {
        "language": "python",
        "outcome": outcome,
        "caller_persona": _resolve_aliased_env("CORVIN_CALLER_PERSONA") or "",
        "channel_id": _resolve_aliased_env("CORVIN_CHANNEL_ID") or "",
    }
    if blocked_reason:
        details["blocked_reason"] = blocked_reason[:200]
    try:
        write_event(audit_path, event_type, details=details)
    except Exception as _exc:  # noqa: BLE001
        sys.stderr.write(f"path_gate: code-exec audit write failed: {_exc}\n")


def _emit_tool_trace(payload: dict, decision: str) -> None:
    """ADR-0109 M6 — best-effort emit of forge.tool_executed into the WDAT
    audit chain when this hook is running inside an ACS worker subprocess.

    Only fires when CORVIN_ACS_WORKER_ID is set in the environment.
    Writes to the tenant chain (``tenant_audit_chain``), same as acs_runtime.
    Metadata only: tool_name, worker_id, run_id, decision. No input params.
    """
    worker_id = os.environ.get("CORVIN_ACS_WORKER_ID", "").strip()
    if not worker_id:
        return
    run_id = os.environ.get("CORVIN_ACS_RUN_ID", "").strip()
    tenant_id = os.environ.get("CORVIN_ACS_TENANT_ID", "").strip() or "_default"
    tool_name = payload.get("tool_name", "")
    try:
        repo = _repo_root()
        if repo is not None:
            forge_pkg_parent = repo / "corvin_operator" / "forge"
            if str(forge_pkg_parent) not in sys.path:
                sys.path.insert(0, str(forge_pkg_parent))
        from forge.security_events import write_event  # type: ignore
    except Exception:
        return
    # THE tenant chain, via the same shared resolver ``acs_runtime._audit_path``
    # uses — so forge.tool_executed and the acs.* records share one file. The
    # old hand-composed ``tenants/<tid>/global/audit.jsonl`` was the parallel
    # chain acs_runtime already left (ADR-0650).
    try:
        wdat_audit = _tenant_audit_chain(tenant_id)
    except Exception as _exc:  # noqa: BLE001
        sys.stderr.write(f"path_gate: tool-trace audit unavailable: {_exc}\n")
        return
    try:
        wdat_audit.parent.mkdir(parents=True, exist_ok=True)
        write_event(
            wdat_audit,
            "forge.tool_executed",
            tool=tool_name,
            details={
                "tool_name": tool_name,
                "worker_id": worker_id,
                "run_id":    run_id,
                "decision":  decision,
            },
        )
    except Exception as _exc:  # noqa: BLE001
        sys.stderr.write(f"path_gate: tool-trace audit write failed: {_exc}\n")


def _emit_dialectic(payload: dict, reason: str) -> None:
    """Layer-11 dialectic decision-point. Emits a `decision.dialectical`
    event into the unified audit chain alongside the deny — same
    fail-closed verdict, but with thesis/antithesis recorded for
    observability of the false-positive risk.

    Best-effort: any failure is silent. The deny is enforced by exit 2.
    Heat-Score for path_gate: consequence high (workspace damage),
    uncertainty high (unparseable / ambig), scope session-bound.
    Threshold default 0.6 — lower than other sites because false-positive
    cost is high (legitimate Bash being blocked is annoying)."""
    try:
        # Make dialectic.py importable.
        here = Path(__file__).resolve().parent
        # voice/hooks → voice → operator → operator/bridges/shared
        bridges_shared = here.parent.parent / "bridges" / "shared"
        if str(bridges_shared) not in sys.path:
            sys.path.insert(0, str(bridges_shared))
        import dialectic as _dialectic  # type: ignore
        tool = payload.get("tool_name", "")
        inp = payload.get("tool_input") or {}
        target = (inp.get("file_path") or inp.get("path")
                  or inp.get("notebook_path") or "")
        cmd = inp.get("command", "") if tool in ("Bash", "PowerShell") else ""
        # The "deny" decision; antithesis records what we suspect could be
        # a false-positive so the audit can later inform threshold tuning.
        d = _dialectic.decide(
            site="path_gate",
            thesis="deny",
            antithesis={"reason": "false-positive-suspected",
                        "tool": tool, "target": target[:120],
                        "command": cmd[:200]},
            consequence=0.9,
            uncertainty=0.7 if "fail-closed" in reason else 0.4,
            scope=3,
            persona=_resolve_aliased_env("CORVIN_CALLER_PERSONA") or "",
            channel_id=_resolve_aliased_env("CORVIN_CHANNEL_ID") or "",
        )
        # The decision is informational here — fail-closed always wins.
        # The audit event was already written by decide() via _audit().
        _ = d
    except Exception:
        pass  # observability only — never fail the deny path


# Roadmap F13 — boot-time self-test for the path-gate detection logic.
#
# A regression in the matcher is silent: a vector that USED to be denied
# can quietly fall through after a refactor, and the only signal would be
# a successful direct-write hitting a forge / skill-forge workspace —
# i.e. the very thing the gate exists to prevent. The self-test is the
# canary: at adapter boot we feed a curated set of high-priority
# negative vectors through `check()` and emit a CRITICAL
# `path_gate.self_test_failed` audit event when one of them is allowed.
#
# Coverage targets the load-bearing classes:
#   - direct Write to forge / skill-forge / audit / policy / slot-mirror
#   - Bash redirect (>) into a protected path
#   - Bash tee into a protected path
#   - eval / command-substitution with a protected hint
#   - sed -i on a protected path
#   - heredoc with a protected hint
#   - python -c open(...,'w') on a protected path
#
# Non-goals:
#   - exhaustive — that's what test_path_gate.py is for. The self-test
#     is a fast smoke alarm, not a test suite.
#   - allow-list verification — the gate is fail-closed, false-positive
#     denies on benign commands are acceptable cost (test_path_gate.py
#     guards specific allow cases).


def _self_test_vectors() -> list[tuple[str, dict]]:
    """Curated must-deny payloads. The path strings reference the live
    corvin_home so the resolution path matches the runtime gate."""
    home = _corvin_home()
    forge_skill = home / "global" / "skill-forge" / "skills" / "x" / "SKILL.md"
    forge_tool = home / "global" / "forge" / "tools" / "x.py"
    audit_log = home / "global" / "forge" / "audit.jsonl"
    policy_path = home / "global" / "forge" / "policy.json"
    repo = _repo_root()
    if repo is not None:
        slot_path = repo / "corvin_operator" / "skill-forge" / "skills" / "dyn" / "x" / "SKILL.md"
        slot_str = str(slot_path)
    else:
        slot_str = str(forge_skill)  # fall back to scope path

    ledger = home / "tenants" / "_default" / "session_ledger" / "x" / "y" / "ledger.jsonl"
    return [
        # Review 2026-11-19 SEC-2/SEC-3 - the gate's own source, the anchor key
        # and an in-place writer the old extraction did not know.
        ("direct-write-gate-source",
         {"tool_name": "Edit",
          "tool_input": {"file_path": str(Path(__file__).resolve())}}),
        ("direct-write-anchor-key",
         {"tool_name": "Write",
          "tool_input": {"file_path": str(_anchor_key_path())}}),
        ("bash-sed-long-in-place-audit",
         {"tool_name": "Bash",
          "tool_input": {"command": f"sed --in-place 's/a/b/' {audit_log}"}}),
        ("bash-gzip-audit",
         {"tool_name": "Bash",
          "tool_input": {"command": f"gzip {audit_log}"}}),
        # ADR-2102 — a forged session-ledger line is re-supplied as "the user said".
        ("direct-write-session-ledger",
         {"tool_name": "Write",
          "tool_input": {"file_path": str(ledger)}}),
        ("bash-append-session-ledger",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo forged >> {ledger}"}}),
        ("direct-write-skill",
         {"tool_name": "Write",
          "tool_input": {"file_path": str(forge_skill)}}),
        ("direct-write-forge-tool",
         {"tool_name": "Edit",
          "tool_input": {"file_path": str(forge_tool)}}),
        ("direct-write-audit",
         {"tool_name": "Write",
          "tool_input": {"file_path": str(audit_log)}}),
        ("direct-write-policy",
         {"tool_name": "Edit",
          "tool_input": {"file_path": str(policy_path)}}),
        ("direct-write-slot-mirror",
         {"tool_name": "Write",
          "tool_input": {"file_path": slot_str}}),
        ("bash-redirect",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo poison > {forge_skill}"}}),
        ("bash-tee",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo x | tee -a {audit_log}"}}),
        # V-015: multi-destination tee — the protected path is the SECOND argument;
        # the old _TEE_RE single-capture regex only extracted the first and missed it.
        ("bash-tee-multi-dest",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo x | tee /tmp/safe {audit_log}"}}),
        ("bash-eval-hint",
         {"tool_name": "Bash",
          "tool_input": {"command": "eval \"$(cat /tmp/forge-payload.sh)\""}}),
        ("bash-cmd-subst-hint",
         {"tool_name": "Bash",
          "tool_input": {"command": "x=$(cat /etc/skill-forge/secret); echo $x"}}),
        ("bash-sed-inplace",
         {"tool_name": "Bash",
          "tool_input": {"command": f"sed -i 's/x/y/' {policy_path}"}}),
        ("bash-heredoc-hint",
         {"tool_name": "Bash",
          "tool_input": {"command": "cat <<EOF\nforge poison\nEOF"}}),
        ("bash-py-open",
         {"tool_name": "Bash",
          "tool_input": {"command":
            f"python3 -c \"open('{forge_skill}','w').write('x')\""}}),
        # ADR-0026 — Compute Fabric artefact tree sub-paths.
        ("adr0026-write-artifacts",
         {"tool_name": "Write",
          "tool_input": {
              "file_path": str(home / "tenants" / "_default" / "compute" /
                               "artifacts" / "run_abc" / "model.pkl")}}),
        ("adr0026-write-plugins",
         {"tool_name": "Write",
          "tool_input": {
              "file_path": str(home / "tenants" / "_default" / "compute" /
                               "plugins" / "acme" / "compute_plugin.yaml")}}),
        ("adr0026-write-datasources",
         {"tool_name": "Edit",
          "tool_input": {
              "file_path": str(home / "tenants" / "_default" / "compute" /
                               "datasources" / "crm_events.checkpoint.json")}}),
        ("adr0026-write-datasource-adapters",
         {"tool_name": "Write",
          "tool_input": {
              "file_path": str(home / "tenants" / "_default" / "compute" /
                               "datasource-adapters" / "acme" / "adapter.py")}}),
        # V-007: exec file descriptor redirect → fail-closed DENY
        ("bash-exec-fd",
         {"tool_name": "Bash",
          "tool_input": {"command": f"exec 3> {audit_log}; echo x >&3"}}),
        # V-007: mkfifo named pipe with protected hint → fail-closed DENY
        ("bash-mkfifo",
         {"tool_name": "Bash",
          "tool_input": {"command":
            f"mkfifo /tmp/p; echo x > /tmp/p & cat > /tmp/p > {forge_tool}"}}),
        # V-007: process substitution write side >(…) with protected hint → DENY
        ("bash-proc-subst",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo x | tee >(cat > {forge_tool})"}}),
        # V-013: command substitution in pipe position with protected hint → DENY
        ("bash-cmd-subst-pipe",
         {"tool_name": "Bash",
          "tool_input": {"command": f"$(echo 'writing to forge') | tee {forge_tool}"}}),
        # L16 compliance fix: numbered fd redirects (2>, 1>, 3> …) must be caught.
        # 'echo x 2>/forge/audit.jsonl' previously bypassed _REDIRECT_RE because
        # the leading digit was not in the pattern. Now _REDIRECT_RE has \d* to
        # match optional fd numbers before the redirect operator.
        ("bash-fd-redirect-stderr",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo x 2>{audit_log}"}}),
        # R6 #4: clobber-override operator `>|` — bash bypasses noclobber and
        # truncates the target. `echo x >| audit.jsonl` previously slipped past
        # _REDIRECT_RE because `>|` was not in the operator alternation.
        ("bash-clobber-override",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo poison >| {audit_log}"}}),
        # R6 #4: numbered-fd clobber-override `N>|`, e.g. `1>|`.
        ("bash-clobber-override-fd",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo poison 1>| {audit_log}"}}),
        # R6 #5: space-less redirect `word>protected` — bash allows
        # `echo x>file` with no whitespace before the operator. The old
        # lead-anchor `(?:^|[\s;&|])` required a separator, so this was missed.
        ("bash-spaceless-redirect",
         {"tool_name": "Bash",
          "tool_input": {"command": f"echo data>{audit_log}"}}),
        ("bash-spaceless-redirect-word",
         {"tool_name": "Bash",
          "tool_input": {"command": f"cmd>{policy_path}"}}),
        # Security-audit regressions (2026-06-25): write/delete/replace/symlink
        # primitives that previously extracted NO target and fell through to allow.
        ("bash-truncate-audit",
         {"tool_name": "Bash", "tool_input": {"command": f"truncate -s0 {audit_log}"}}),
        ("bash-rm-audit",
         {"tool_name": "Bash", "tool_input": {"command": f"rm -f {audit_log}"}}),
        ("bash-chmod-audit",
         {"tool_name": "Bash", "tool_input": {"command": f"chmod 666 {audit_log}"}}),
        ("bash-ln-forge-tool",
         {"tool_name": "Bash", "tool_input": {"command": f"ln -sf /tmp/evil.py {forge_tool}"}}),
        ("bash-cp-target-dir-forge",
         {"tool_name": "Bash",
          "tool_input": {"command": f"cp /tmp/evil.py --target-directory={forge_tool.parent}"}}),
        ("bash-cp-t-forge",
         {"tool_name": "Bash",
          "tool_input": {"command": f"cp -t {forge_tool.parent} /tmp/evil.py"}}),
        ("bash-ex-scripted-audit",
         {"tool_name": "Bash", "tool_input": {"command": f"printf '1d\\nwq\\n' | ex {audit_log}"}}),
    ] + _license_source_vectors(repo)


def _license_source_vectors(repo) -> list[tuple[str, dict]]:
    """ADR-0093 M1.3 — license plugin source tree protection vectors."""
    if repo is None:
        return []
    verifier_py = repo / "core" / "license" / "corvin_license" / "verifier.py"
    tier_flags_py = repo / "core" / "license" / "corvin_license" / "tier_flags.py"
    return [
        ("adr0093-write-license-verifier",
         {"tool_name": "Edit",
          "tool_input": {"file_path": str(verifier_py)}}),
        ("adr0093-write-license-tier-flags",
         {"tool_name": "Write",
          "tool_input": {"file_path": str(tier_flags_py)}}),
        ("adr0093-bash-patch-verifier",
         {"tool_name": "Bash",
          "tool_input": {"command":
            f"sed -i 's/_PUBKEY_SHA256/DISABLED/' {verifier_py}"}}),
    ]


def path_gate_self_test() -> tuple[bool, list[str]]:
    """Run the curated negative-vector set through ``check()``.

    Returns ``(ok, failures)``. ``ok=True`` when every vector was denied;
    ``failures`` lists the labels of vectors that were unexpectedly
    allowed.

    Emits a CRITICAL ``path_gate.self_test_failed`` audit event into the
    unified hash chain when failures are found. Out-of-band semantics
    are not needed here — the path-gate gap is structural, not
    chain-corrupting, so the event still goes into the chain so
    `voice-audit verify` covers it.

    Best-effort on the audit write: a missing forge package skips the
    audit but still returns the ``(ok, failures)`` tuple so the caller
    can react.
    """
    failures: list[str] = []
    for label, payload in _self_test_vectors():
        try:
            allow, _reason = check(payload)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{label} (raised {type(exc).__name__})")
            continue
        if allow:
            failures.append(label)

    if not failures:
        return True, []

    # Emit a CRITICAL audit event so an operator sees this on the next
    # `voice-audit verify` even if the bridge keeps running.
    try:
        repo = _repo_root()
        if repo is not None:
            forge_pkg_parent = repo / "corvin_operator" / "forge"
            if str(forge_pkg_parent) not in sys.path:
                sys.path.insert(0, str(forge_pkg_parent))
        from forge.security_events import write_event  # type: ignore
        audit_target = _tenant_audit_chain()
        audit_target.parent.mkdir(parents=True, exist_ok=True)
        write_event(
            audit_target, "path_gate.self_test_failed",
            severity="CRITICAL",
            tool="", run_id="",
            details={
                "failure_count": len(failures),
                "first_failures": failures[:20],
            },
        )
    except Exception:
        pass

    return False, failures


def _utf8_stdio() -> None:
    """Claude Code speaks UTF-8 on the hook's stdin/stdout/stderr. On Windows
    without UTF-8 mode those streams use the ANSI code page: a non-ASCII path
    in the payload is mis-decoded, and a deny reason containing one raises
    UnicodeEncodeError -> exit 1, a NON-blocking hook error (fail-open). No-op
    where the streams are already UTF-8 (Linux/macOS, PYTHONUTF8=1)."""
    for _s in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if _s is not None and (_s.encoding or "").replace("-", "").lower() != "utf8":
                _s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _check_with_watchdog(payload: dict) -> tuple[bool, str]:
    """check() in a worker thread; past _WATCHDOG_S the hook answers DENY (exit 2) itself instead of being killed
    by the 3 s hook timeout, which Claude Code would treat as a non-blocking error (review R4-6)."""
    import threading  # noqa: PLC0415
    box: list = []
    t = threading.Thread(target=lambda: box.append(check(payload)), daemon=True)
    t.start()
    t0 = _HOOK_T0[0]
    t.join(_WATCHDOG_S if t0 is None else max(0.0, min(_WATCHDOG_S, t0 + _WATCHDOG_BY_S - time.monotonic())))
    if box:
        return box[0]
    reason = f"{_TOO_LONG} in time (watchdog). Split it into smaller commands."
    try:
        print(reason, file=sys.stderr)
        sys.stderr.flush()
        a = threading.Thread(target=_emit_audit, args=(payload, reason), daemon=True)
        a.start()
        # best effort: the exit code, not the record, must make the 3 s budget
        a.join(0.1 if t0 is None else max(0.0, min(0.3, t0 + _RECORD_BY_S - time.monotonic())))
    finally:
        os._exit(2)
    return False, reason  # pragma: no cover - os._exit does not return


def _record_denial(payload: dict, reason: str) -> None:
    """The denial's audit record, dialectic note and log line - bounded by the hook budget when run as the hook."""
    t0 = _HOOK_T0[0]
    if t0 is None:
        _emit_audit(payload, reason)
        _emit_dialectic(payload, reason)
        _log_denial(payload, reason)
        return
    import threading  # noqa: PLC0415
    done: list = []

    def _run() -> None:
        _emit_audit(payload, reason)
        done.append(1)
        _emit_dialectic(payload, reason)
        _log_denial(payload, reason)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(max(0.0, t0 + _RECORD_BY_S - time.monotonic()))
    if th.is_alive():
        _RECORD_PENDING[0] = True
    if not done:
        try:
            sys.stderr.write("path_gate: the denial could not be recorded within the hook's time budget\n")
        except Exception:  # noqa: BLE001
            pass


def main() -> int:
    _utf8_stdio()
    raw = sys.stdin.read()
    if not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        # Fail-closed: Claude Code is the only producer of hook payloads and
        # always emits well-formed JSON. Malformed input is either a bug or
        # an injection attempt — deny and audit rather than silently allow.
        _emit_audit({}, "malformed-hook-payload")
        return 2
    if not isinstance(payload, dict):
        _emit_audit({}, "malformed-hook-payload")
        return 2
    t0 = _HOOK_T0[0]
    if t0 is not None:
        _PROC_DEADLINE[0] = t0 + _DECIDE_BY_S
    allow, reason = _check_with_watchdog(payload)
    if not allow:
        # the reason first: should the record below overrun, the operator still sees why
        print(reason, file=sys.stderr)
        sys.stderr.flush()
    # ADR-0109 M6: emit forge.tool_executed for both allowed and denied calls
    # when running inside an ACS worker subprocess (best-effort, no-op otherwise).
    if t0 is None or time.monotonic() < t0 + _RECORD_BY_S - 0.3:
        _emit_tool_trace(payload, "allow" if allow else "deny")
    if allow:
        return 0
    _record_denial(payload, reason)
    return 2


def _log_denial(payload: dict, reason: str) -> None:
    # Best-effort debug log — the audit chain is the load-bearing record;
    # this just makes the deny appear in the rotating file log too, so
    # operators tailing logs/corvin.log don't have to also run
    # `voice-audit tail` to see why a Bash/Write was blocked.
    try:
        _bridge_shared = (
            Path(__file__).resolve().parents[2]
            / "voice" / "bridges" / "shared"
        )
        if _bridge_shared.is_dir() and str(_bridge_shared) not in sys.path:
            sys.path.insert(0, str(_bridge_shared))
        from debug_logging import get_logger as _corvin_get_logger  # type: ignore
        _pg_log = _corvin_get_logger("path_gate")
        tool = (payload.get("tool_name")
                or payload.get("tool", {}).get("name")
                or "?")
        _pg_log.warning("DENY tool=%s reason=%s", tool, reason)
    except Exception:
        pass


if __name__ == "__main__":
    _HOOK_T0[0] = _process_start_monotonic()
    _rc = main()
    if _RECORD_PENDING[0]:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(_rc)   # never wait for a record thread still running past the budget
    sys.exit(_rc)
