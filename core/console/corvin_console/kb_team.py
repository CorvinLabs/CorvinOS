"""Team members and attributed work on knowledge-base boards (ADR-2337, CONCEPT-0142 Part B).

The knowledge base is the one writer (ADR-2205): every member change, every assignment goes through
``kb member`` / ``kb assign`` of the board's knowledge base (the tenant's bound KB, or a registered
project's KB run by the bound engine - ``kb_projection._write_target``). This module adds no store of
its own except ONE tenant file, ``global/team_identity.json`` (mode 0600), that records which member
the operator of this console proved to be, per board scope - ids only, never a login.

Audit (core chain, audit-first): ``task_item.kb_assign`` and ``team.member_changed`` carry ids and
enums only - never a GitHub login, a display name or a token.

GitHub verification (ADR-2337 D4): the operator presents a GitHub token ONCE; the console asks
``GET https://api.github.com/user`` behind the tenant's L35 egress policy and compares the login.
The token is never stored, logged or audited. The tenant's GitHub connector cannot do this - it keeps
only a token hash and never calls the API.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from core.task_tracking import projection, service, store

from . import kb_projection as kp

_log = logging.getLogger(__name__)

MEMBER_ID_RE = re.compile(r"^M-\d{4}$")
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")
MEMBER_CHANGES = ("verify", "unverify", "deactivate", "activate", "erase")
MEMBER_KINDS = ("human", "agent")
_WEEK_RE = re.compile(r"^\d{4}-W\d{2}$")
GITHUB_API = "https://api.github.com"
_IDENTITY_FILE = "team_identity.json"


class TeamRefused(kp.KbTransitionRefused):
    """A team change the knowledge base or a guard refused (-> HTTP 409 with the reason)."""


_IDENTITY_LOCK = threading.Lock()


def _scope_key(tenant_id: str, scope: Optional[str]) -> str:
    """The identity is bound to the knowledge base it was proven against, not to a label: re-pointing the tenant's
    board (CORVIN_KB_REPO) or a project at another repository - whose M-0001 is someone else - starts unproven."""
    try:
        repo, _engine = kp._write_target(tenant_id, scope)
        where = str(Path(repo).resolve())
    except Exception:  # noqa: BLE001 - no resolvable KB: no identity applies
        where = "-"
    tag = hashlib.sha256(where.encode("utf-8")).hexdigest()[:16]
    return f"{'project:' + scope if scope else 'bound'}@{tag}"


# --- the operator's own member id (attribution, ADR-2337 D5) ---------------------------------

def _identity_path(tenant_id: str) -> Path:
    from core.paths import tenant_home  # validates the tenant id  # noqa: PLC0415

    return Path(tenant_home(tenant_id)) / "global" / _IDENTITY_FILE


def _load_identity(tenant_id: str) -> dict[str, str]:
    p = _identity_path(tenant_id)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)
            and MEMBER_ID_RE.fullmatch(str(v.get("member") or "")) and isinstance(v.get("login_sha256"), str)}


def _login_sha(login: str) -> str:
    return hashlib.sha256((login or "").strip().lower().encode("utf-8")).hexdigest()


def _still_proven(entry: dict, m: Optional[dict]) -> bool:
    """The member exists, is active, verified, not erased, AND still carries the login that was proven (a different
    repository at the same path, or a re-used register, can hold another person under the same id)."""
    return bool(m and not m.get("erased") and m.get("active") and m.get("verified")
                and _login_sha(str(m.get("github_login") or "")) == entry.get("login_sha256"))


def _save_identity(tenant_id: str, ident: dict[str, str]) -> None:
    p = _identity_path(tenant_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".team_identity-", dir=str(p.parent))   # 0600, unique: no shared temp name
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(ident, fh, indent=1, sort_keys=True)
        os.replace(tmp, p)
    except BaseException:
        with __import__("contextlib").suppress(OSError):
            os.unlink(tmp)
        raise


def _update_identity(tenant_id: str, fn) -> None:
    """Read-modify-write of the identity file under one lock (two verifications for two boards keep both)."""
    with _IDENTITY_LOCK:
        ident = _load_identity(tenant_id)
        fn(ident)
        _save_identity(tenant_id, ident)


def _stored_entry(tenant_id: str, scope: Optional[str]) -> Optional[dict]:
    return _load_identity(tenant_id).get(_scope_key(tenant_id, scope))


def _drop_identity(tenant_id: str, scope: Optional[str], ref: Optional[str] = None) -> None:
    key = _scope_key(tenant_id, scope)

    def drop(ident: dict) -> None:
        if ident.get(key) is not None and (ref is None or ident[key].get("member") == ref):
            ident.pop(key)
    _update_identity(tenant_id, drop)


def operator_member(tenant_id: str, scope: Optional[str]) -> Optional[str]:
    """The member id this console's operator proved for the board *scope*, or None. Re-checked against the board's
    register on every call: a member that was unverified, deactivated or erased since - here, by CLI or by another
    install sharing the knowledge base - attributes nothing any more, and the stale entry is dropped."""
    entry = _stored_entry(tenant_id, scope)
    if not entry:
        return None
    mid = entry["member"]
    try:
        res = _read(tenant_id, scope, "member", "list")
    except Exception:  # noqa: BLE001 - an unreadable register attributes nothing (never a guess)
        return None
    if res.get("error"):
        return None          # an invalid register (e.g. a merge conflict) attributes nothing, but the binding survives it
    m = {x.get("member_id"): x for x in (res.get("members") or [])}.get(mid)
    if not _still_proven(entry, m):
        _drop_identity(tenant_id, scope, mid)
        return None
    return mid


# --- engine calls ------------------------------------------------------------------------------

def _target(tenant_id: str, scope: Optional[str]) -> tuple[Path, Optional[Path]]:
    if kp.kb_repo(tenant_id) is None:
        raise service.TaskTrackingError("no knowledge base is bound to this tenant")
    return kp._write_target(tenant_id, scope)


_OLD_ENGINE = ("this knowledge base runs a kb engine without team members - update the Knowledge Graph plugin "
              "(1.4.0 or later), or pull Corvin-Knowledge, to use members, assignment, history and the week view")


def _refusal(res: dict[str, Any]) -> TeamRefused:
    """The engine's refusal, or - when the engine does not know the subcommand at all (argparse
    'invalid choice') - a sentence that says which update makes the control work (ADR-0855)."""
    text = str(res.get("error") or res.get("raw") or res)
    if "invalid choice" in text or "unrecognized arguments" in text:
        return TeamRefused(_OLD_ENGINE)
    return TeamRefused(text[:500])


def _read(tenant_id: str, scope: Optional[str], *args: str) -> dict[str, Any]:
    repo, engine = _target(tenant_id, scope)
    rc, res = kp._run(repo, *args, engine=engine)
    if rc != 0:
        raise _refusal(res)
    return res


def _write(tenant_id: str, scope: Optional[str], event: str, details: dict[str, Any], *args: str,
           actor: str) -> dict[str, Any]:
    """Audit-first ``kb`` write on the board's knowledge base, refused while it holds uncommitted edits."""
    repo, engine = _target(tenant_id, scope)
    details = {**details, "actor_kind": actor.split(":")[0], **({"scope": scope} if scope else {})}
    service._chain(tenant_id, event, {**details, "outcome": "requested"})
    with kp._tenant_lock(tenant_id):
        try:
            pending = kp._uncommitted_work(repo, guard=engine is not None)
        except (kp.KbIndexCorrupt, ValueError) as exc:
            service._chain(tenant_id, event, {**details, "outcome": "refused"})
            raise TeamRefused(f"knowledge-base writes are paused: {str(exc)[:200]}") from None
        if pending:
            service._chain(tenant_id, event, {**details, "outcome": "refused"})
            raise TeamRefused(f"knowledge-base writes are paused: uncommitted edits {pending[:5]}")
        try:
            rc, res = kp._run(repo, *args, f"--actor={actor}", actor=actor, engine=engine,
                              member=operator_member(tenant_id, scope))
        except Exception:
            service._chain(tenant_id, event, {**details, "outcome": "error"})
            raise
    if rc != 0:
        service._chain(tenant_id, event, {**details, "outcome": "refused"})
        raise _refusal(res)
    service._chain(tenant_id, event, {**details, "outcome": "applied"})
    return res


def _resync(tenant_id: str, scope: Optional[str]) -> None:
    if scope:
        kp.sync_project(tenant_id, scope)
    else:
        kp.sync(tenant_id, force=True)


# --- members -------------------------------------------------------------------------------------

def members(tenant_id: str, scope: Optional[str] = None) -> dict[str, Any]:
    res = _read(tenant_id, scope, "member", "list")
    ms = res.get("members") or []
    entry = _stored_entry(tenant_id, scope)
    me = entry["member"] if entry else None
    if me and res.get("error"):
        me = None                                  # invalid register: nothing is attributed, the binding is kept
    elif me and not _still_proven(entry, next((m for m in ms if m.get("member_id") == me), None)):
        _drop_identity(tenant_id, scope, me)       # same rule as operator_member, without a second engine call
        me = None
    return {"members": ms, "error": res.get("error"), "me": me}


def member_add(tenant_id: str, scope: Optional[str], login: str, *, name: str = "", kind: str = "human",
               actor: str = "operator", sid_fingerprint: Optional[str] = None) -> dict[str, Any]:
    login = (login or "").strip().lstrip("@")
    if not GITHUB_LOGIN_RE.fullmatch(login):
        raise TeamRefused("not a GitHub login (letters, digits and single inner hyphens, at most 39)")
    if kind not in MEMBER_KINDS:
        raise TeamRefused(f"kind must be one of {MEMBER_KINDS}")
    args = ["member", "add", login, f"--kind={kind}"]
    if name:
        args.append(f"--name={name}")
    res = _write(tenant_id, scope, "team.member_changed",
                 {"change": "add", **({"sid_fingerprint": sid_fingerprint} if sid_fingerprint else {})},
                 *args, actor=actor)
    return {"member_id": res.get("member_id")}


def member_change(tenant_id: str, scope: Optional[str], ref: str, change: str, *, actor: str = "operator",
                  sid_fingerprint: Optional[str] = None) -> dict[str, Any]:
    if change not in MEMBER_CHANGES or change == "verify":
        raise TeamRefused("verify needs a GitHub token (POST .../verify)" if change == "verify"
                          else f"unknown change {change!r}")
    if not MEMBER_ID_RE.fullmatch(ref or ""):
        raise TeamRefused("a member is named by its id (M-NNNN)")
    try:
        res = _write(tenant_id, scope, "team.member_changed",
                     {"change": change, "member_id": ref, **({"sid_fingerprint": sid_fingerprint} if sid_fingerprint else {})},
                     "member", change, ref, actor=actor)
    except TeamRefused as exc:
        if change != "erase" or "is erased" not in str(exc):
            raise
        res = {"changed": False}      # a retry after a half-finished erase: the register is done, finish the board
    if change in ("erase", "unverify", "deactivate"):
        _drop_identity(tenant_id, scope, ref)          # no longer a proven, active member: attributes nothing
    resync_error = None
    try:
        _resync(tenant_id, scope)                     # board cards show "former member" at once
    except Exception as exc:  # noqa: BLE001 - reported below; the register change itself is committed
        resync_error = exc
    if change == "erase":
        kp.scrub_member(tenant_id, scope, ref)        # ...also when that re-sync was held, blocked or failed
    if resync_error is not None:
        raise TeamRefused(f"{ref}: {change} was written to the knowledge base, but the board could not be refreshed "
                          f"yet ({type(resync_error).__name__}) - it follows on the next projector pass") from None
    return {"member_id": ref, "changed": bool(res.get("changed"))}


def _github_api_base() -> str:
    """Production: api.github.com. A test may point it at a LOOPBACK stub only - a token is never sent to
    any other host because of an environment variable."""
    base = os.environ.get("CORVIN_GITHUB_API_BASE", "").strip().rstrip("/")
    if not base:
        return GITHUB_API
    u = urllib.parse.urlsplit(base)
    if u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost") and not u.path.strip("/"):
        return base
    raise TeamRefused("CORVIN_GITHUB_API_BASE may only name a loopback test server")


def _l35_admits(tenant_id: str, host: str) -> bool:
    if host in ("127.0.0.1", "localhost"):
        return True
    try:
        from egress_gate import load_egress_gate_for_tenant  # type: ignore[import]  # noqa: PLC0415

        from . import _bootstrap  # noqa: PLC0415

        gate = load_egress_gate_for_tenant(tenant_id, corvin_home=_bootstrap.forge_paths.corvin_home())
        if gate is None:
            return True
        return bool(gate.validate(host, channel="web").allowed)
    except Exception:  # noqa: BLE001 - a gate that cannot answer denies
        _log.warning("L35 gate unavailable for the GitHub identity check; refusing")
        return False


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """urllib keeps the Authorization header across a redirect, also to another host: never follow one."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102, PLR0913
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


_NO_REDIRECT = urllib.request.build_opener(_RefuseRedirect)


def github_login_of(tenant_id: str, token: str) -> str:
    """The login the token belongs to (``GET /user``). The token is used for this one request only."""
    token = (token or "").strip()
    if not token or len(token) > 512 or any(c.isspace() for c in token):
        raise TeamRefused("a GitHub token is required (a personal access token of the member)")
    base = _github_api_base()
    host = urllib.parse.urlsplit(base).hostname or ""
    if not _l35_admits(tenant_id, host):
        raise TeamRefused(f"this tenant's egress policy does not allow {host}")
    req = urllib.request.Request(f"{base}/user", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "corvin-console"})
    try:
        with _NO_REDIRECT.open(req, timeout=10) as r:   # https or a loopback stub, see above
            data = json.loads(r.read(65536).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        raise TeamRefused("GitHub rejected the token" if exc.code in (401, 403)
                          else "GitHub answered with a redirect, which is not followed" if 300 <= exc.code < 400
                          else f"GitHub answered HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise TeamRefused("GitHub could not be reached") from None
    login = str(data.get("login") or "") if isinstance(data, dict) else ""
    if not GITHUB_LOGIN_RE.fullmatch(login):
        raise TeamRefused("GitHub did not name a login for this token")
    return login


def verify_member(tenant_id: str, scope: Optional[str], ref: str, token: str, *, actor: str = "operator",
                  sid_fingerprint: Optional[str] = None) -> dict[str, Any]:
    """Prove that the operator holding *token* IS member *ref*: GitHub names the token's login, it must
    equal the member's login. Then the member is verified in the KB and becomes this console's identity
    for the board (its writes carry KB_MEMBER)."""
    if not MEMBER_ID_RE.fullmatch(ref or ""):
        raise TeamRefused("a member is named by its id (M-NNNN)")
    listed = {m.get("member_id"): m for m in members(tenant_id, scope)["members"]}
    m = listed.get(ref)
    if m is None or m.get("erased") or not m.get("active"):
        raise TeamRefused(f"{ref} is not an active member of this board's knowledge base")
    details = {"change": "verify", "member_id": ref, **({"sid_fingerprint": sid_fingerprint} if sid_fingerprint else {})}
    login = github_login_of(tenant_id, token)
    if login.lower() != str(m.get("github_login") or "").lower():
        service._chain(tenant_id, "team.member_changed", {**details, "actor_kind": actor.split(":")[0],
                                                          "outcome": "refused", "reason_class": "login_mismatch",
                                                          **({"scope": scope} if scope else {})})
        raise TeamRefused("the token belongs to a different GitHub account than this member")
    _write(tenant_id, scope, "team.member_changed", details, "member", "verify", ref, actor=actor)
    key = _scope_key(tenant_id, scope)
    _update_identity(tenant_id, lambda ident: ident.__setitem__(key, {"member": ref, "login_sha256": _login_sha(login)}))
    return {"member_id": ref, "verified": True, "me": ref}


# --- assignment, history, week --------------------------------------------------------------

def _card(tenant_id: str, item_id: str) -> tuple[dict[str, Any], str, Optional[str]]:
    with store.connect(tenant_id) as conn:
        cur = service._fetch(conn, tenant_id, item_id)
    ref = str(cur.get("external_ref") or "")
    if not ref.startswith(service.KB_REF_PREFIX):
        raise service.TaskTrackingError("not a knowledge-base item - its assignee is a board field")
    return cur, projection.kb_uid(ref), kp._scope_of_item(cur)


def assign(tenant_id: str, item_id: str, who: Optional[str], *, collaborators: Optional[list[str]] = None,
           actor: str = "operator", sid_fingerprint: Optional[str] = None) -> dict[str, Any]:
    """Set (``who`` = member id or login), clear (``""``/``-``) or keep (``None``) the assignee of a KB card,
    optionally replacing its collaborators - through ``kb assign``; the card follows by re-projection."""
    cur, uid, scope = _card(tenant_id, item_id)
    if who is None and collaborators is None:
        raise TeamRefused("name an assignee (empty clears it) or collaborators")
    args = ["assign", uid]
    if who is not None:
        w = who.strip().lstrip("@") or "-"
        if w != "-" and not (MEMBER_ID_RE.fullmatch(w) or GITHUB_LOGIN_RE.fullmatch(w)):
            raise TeamRefused("an assignee is a member id (M-NNNN) or a GitHub login")
        args.append(w)
    if collaborators is not None:
        if len(collaborators) > 20:
            raise TeamRefused("at most 20 collaborators")
        for c in collaborators:
            c = str(c).strip().lstrip("@")
            if not (MEMBER_ID_RE.fullmatch(c) or GITHUB_LOGIN_RE.fullmatch(c)):
                raise TeamRefused("a collaborator is a member id (M-NNNN) or a GitHub login")
            args.append(f"--collaborator={c}")
        if not collaborators:
            args.append("--no-collaborators")
    args.append("--via=console")
    res = _write(tenant_id, scope, "task_item.kb_assign",
                 {"item_id": item_id, "kind": cur["kind"], **({"sid_fingerprint": sid_fingerprint} if sid_fingerprint else {})},
                 *args, actor=actor)
    if res.get("changed"):
        _resync(tenant_id, scope)
    with store.connect(tenant_id) as conn:
        item = service._fetch(conn, tenant_id, item_id)
    return {**item, "assignee_id": res.get("assignee"), "collaborator_ids": res.get("collaborators") or []}


_BODY_CAP = 256 * 1024


def body(tenant_id: str, item_id: str) -> dict[str, Any]:
    """The full description of a KB card: the Markdown body of its entity file (``kb export`` carries no body, so the board card
    has none). Read-only; the file is the one ``kb show`` names, resolved inside the knowledge base, never a symlink."""
    _cur, uid, scope = _card(tenant_id, item_id)
    shown = _read(tenant_id, scope, "show", uid)
    repo, _engine = _target(tenant_id, scope)
    rel = str(shown.get("path") or "")
    root = repo.resolve()
    f = (root / rel)
    if not rel or f.is_symlink() or not f.is_file() or root not in f.resolve().parents:
        raise TeamRefused("the knowledge-base file of this item cannot be read")
    with f.open("rb") as fh:
        raw = fh.read(_BODY_CAP + 1)
    text = raw[:_BODY_CAP].decode("utf-8", "replace")
    if text.startswith("---\n") and "\n---\n" in text[4:]:
        text = text.split("\n---\n", 1)[1]            # drop the frontmatter: the card already shows those fields
    text = text.strip("\n")
    return {"id": shown.get("id"), "type": shown.get("type"), "title": shown.get("title"), "status": shown.get("status"),
            "path": rel, "body": text, "truncated": len(raw) > _BODY_CAP,
            "links": shown.get("links") or [], "backlinks": shown.get("backlinks") or [], "children": shown.get("children") or []}


def history(tenant_id: str, item_id: str) -> dict[str, Any]:
    _cur, uid, scope = _card(tenant_id, item_id)
    return _read(tenant_id, scope, "history", uid)


def week(tenant_id: str, week_s: Optional[str] = None, scope: Optional[str] = None) -> dict[str, Any]:
    if week_s and not _WEEK_RE.fullmatch(week_s):
        raise TeamRefused("week is YYYY-Www, e.g. 2026-W49")
    return _read(tenant_id, scope, "week", *([f"--week={week_s}"] if week_s else []))
