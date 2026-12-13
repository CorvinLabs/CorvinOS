"""One project, one repository, shared with a team (ADR-2343) - the service layer over ``core.projects.repository``.

What a person does is two things: **Save** (everything of the project is committed into its one repository) and **Sync with team**
(save, take the team's changes in, upload ours). A teammate does one: **Join** with the project file or the repository's address.
After that the project is registered like any other, so the Tasks board, the Knowledge Graph and chats show it without a further step.

Nothing leaves the computer except through :func:`sync`, which a person starts, and the first time for an address only after they
confirmed it: whoever can read that repository can read the knowledge base and the tasks.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from core.projects import changes, manifest, registry, repository as R
from core.projects import fragments as F
from core.projects.fsutil import atomic_write, is_link, passes_link, read_text_any

from . import kb_projection, projects_service as svc

log = logging.getLogger(__name__)

PROJECT_FILE_VERSION = 1
_JOIN_PREFIX = ".join-"
_JOIN_DIR = re.compile(r"^\.join-[0-9a-f]{16}$")          # only what join() itself makes
_joining = threading.Lock()
Conflict = svc.Conflict


def _raise(exc: Exception) -> "None":
    if isinstance(exc, R.RepositoryError):
        raise Conflict(str(exc), exc.reason_class, **exc.extra) from None
    if isinstance(exc, changes.ChangesError):
        raise Conflict(str(exc), "git_unguarded") from None
    raise exc


@contextlib.contextmanager
def _explained():
    try:
        yield
    except (R.RepositoryError, changes.ChangesError) as exc:
        _raise(exc)
    except subprocess.TimeoutExpired:
        raise Conflict("git took too long and was stopped; try again.", "git_timeout") from None


@contextlib.contextmanager
def _recorded(tenant_id: str, event: str, base: dict[str, Any]):
    """Audit-first: ``requested``, then ``applied`` (with what *base* holds by then) or ``error`` with the reason class."""
    svc._audit(tenant_id, event, outcome="requested", **base)
    try:
        yield
    except BaseException as exc:
        with contextlib.suppress(Exception):
            svc._audit(tenant_id, event, outcome="error", reason_class=str(getattr(exc, "reason_class", None) or "error")[:40], **base)
        raise
    with contextlib.suppress(svc._tt.AuditUnavailable):
        svc._audit(tenant_id, event, outcome="applied", **base)


def _egress(tenant_id: str, host: str) -> None:
    """The L35 egress rule of this tenant: an explicit denial refuses, no gate configured allows."""
    shared = Path(__file__).resolve().parents[3] / "corvin_operator" / "bridges" / "shared"
    if str(shared) not in sys.path and shared.is_dir():
        sys.path.insert(0, str(shared))
    try:
        from egress_gate import load_egress_gate_for_tenant  # type: ignore[import]  # noqa: PLC0415
    except ImportError:
        return
    try:
        gate = load_egress_gate_for_tenant(tenant_id)
        if gate is not None:
            gate.validate_or_raise(host, engine_id="project_sync")
    except Exception:  # noqa: BLE001 - an explicit denial, or a policy that cannot be read: nothing is sent
        raise Conflict(f"The network rules of this Corvin do not allow {host}.", "egress_denied") from None


# ── state ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _shared_to(tenant_id: str, project_id: str) -> Optional[str]:
    v = (registry.get(tenant_id, project_id) or {}).get("shared_to")
    return v if isinstance(v, str) else None


def _stays_here(root: Path, rel: str) -> Optional[str]:
    """Why a changed path is never part of a save, without opening it (the card asks every few seconds)."""
    from core.projects import bundle_rules  # noqa: PLC0415
    if rel.endswith("/"):
        return "it is a git repository of its own, a teammate would get an empty folder"
    if passes_link(root, root / rel):
        return "it is a link, or lies behind one; on another computer it leads nowhere"
    # a source checkout can hold its own Corvin home (<checkout>/.corvin: audit chain, ledgers, tenant data). Git ignores it, and this
    # keeps it out even if the person's .gitignore is changed later: Corvin never commits anything below a .corvin folder
    if ".corvin" in rel.split("/"):
        return "it lies in a Corvin data folder (.corvin), which is never committed"
    return "its name says it holds a password or key" if bundle_rules.history_secret_path(rel) else None


def _link_or_self(root: Path, rel: str) -> str:
    """The link a path lies behind, named once - not every file the repository holds at its place."""
    return next((q for q in R.parents_and_self(rel) if is_link(root / q)), rel) if passes_link(root, root / rel) else rel


def state(tenant_id: str, project_id: str) -> dict[str, Any]:
    """What the Team card shows. Local only: no network call."""
    svc._refuse_builtin(project_id)
    root, man = svc._load_project(tenant_id, project_id)
    kb = bool((man.get("features") or {}).get("kb"))
    base = {"project_id": project_id, "one_repository": not R.is_nested(root), "kb": kb, "has_repository": False, "unsaved": 0, "stays_here": 0,
            "remote": None, "address_problem": None, "branch": None, "ahead": None, "confirmed": False, "note": None, "file_name": f"{project_id}.corvin.yaml"}
    if not (root / ".git").exists():
        return base
    why = changes.repo_problem(root)
    if why:
        return {**base, "note": why}
    with _explained():
        paths = [(root, p) for p in R.changed_paths(root)]
        if R.is_nested(root) and not changes.repo_problem(root / "docs"):
            paths += [(root / "docs", p) for p in R.changed_paths(root / "docs")]
        here = [(at, _link_or_self(at, p)) for at, p in paths if _stays_here(at, p)]
        base["stays_here"] = len(set(here))
        unsaved = len(paths) - len(here)
        url, br = R.remote_of(root), None
        with contextlib.suppress(R.RepositoryError):
            br = R.branch(root)
        if url is not None:
            try:
                url, _host = R.parse_remote(url)
            except R.RepositoryError as exc:                                    # everything but a sync still works
                return {**base, "has_repository": True, "unsaved": unsaved, "branch": br, "remote": R.shown(url), "address_problem": str(exc)}
        return {**base, "has_repository": True, "unsaved": unsaved, "remote": url, "branch": br,
                "ahead": R.ahead(root, br) if url and br else None, "confirmed": bool(url and br) and _shared_to(tenant_id, project_id) == url and R.ahead(root, br) is not None}


# ── save: everything in one repository ────────────────────────────────────────────────────────────────────────────────────

def _left_out(root: Path, paths: Optional[list[str]] = None) -> list[dict[str, str]]:
    """Changed files a save does not commit: something that looks like a password, or a file no host takes. ``paths`` limits the
    check to those files (the autosave only asks about the few it is about to commit); a file that cannot be read is skipped."""
    from core.bundle_common.secrets import scan_bytes, scan_stream  # noqa: PLC0415
    from core.projects import bundle  # noqa: PLC0415
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for rel in (R.changed_paths(root) if paths is None else paths):
        rel = _link_or_self(root, rel)
        if rel in seen:
            continue
        seen.add(rel)
        why = _stays_here(root, rel)
        if why:
            out.append({"path": rel, "reason": why})
            continue
        p = root / rel
        try:
            if not p.is_file():
                continue
            if p.stat().st_size > R.MAX_FILE_BYTES:
                out.append({"path": rel, "reason": "larger than 95 MB"})
                continue
            with p.open("rb") as fh:
                try:
                    # the same two rules the check before an upload has (bundle.scan_history): what a save takes, a sync can send
                    if p.stat().st_size <= bundle.LIMITS["max_history_blob_scan_bytes"]:
                        scan_bytes(fh.read(), rel)
                    elif bundle.is_text(fh.read(8192)):
                        fh.seek(0)
                        scan_stream(fh, rel)
                except bundle.BundleCheckError:
                    out.append({"path": rel, "reason": "it contains something that looks like a password or key"})
        except OSError:
            continue                # vanished or unreadable between the listing and the read: not this file's turn
    return out


def _edit_lines(root: Path, rel: str, change) -> bool:
    """Rewrite a small text file through *change* (text -> text); True when it changed. Never through a link."""
    p = root / rel
    if passes_link(root, p):
        return False
    old = read_text_any(p) if p.exists() else ""
    new = change(old)
    if new == old:
        return False
    atomic_write(p, new.encode("utf-8"), root=root)
    return True


def _stop_ignoring_docs(text: str) -> str:
    """Take ``docs/`` out of the block Corvin manages; the user's own lines are never touched."""
    span = F._marker_span(text, F.GI_BEGIN, F.GI_END) if text else None
    if span is None:
        return text
    a, b = span
    return text[:a] + "".join(ln for ln in text[a:b].splitlines(keepends=True) if ln.strip() != "docs/") + text[b:]


#: what a program or the desktop writes per computer: in a shared repository it only gets in a teammate's way
_GENERATED = ("__pycache__/", ".venv/", "venv/", "node_modules/", ".DS_Store", "Thumbs.db", "desktop.ini")


def _ignore_generated(root: Path) -> list[str]:
    """Give generated files a line in .gitignore. Returns the package folders newly left out, so the person is told."""
    changed, new = R.changed_paths(root), []
    for name in _GENERATED:
        part = name.rstrip("/")
        # a folder of that name, not a file or a link
        at = {q for p in changed for q in (R.parents_and_self(p)[:-1] if name.endswith("/") else R.parents_and_self(p)) if q.rpartition("/")[2] == part}
        if not at:
            continue
        lines = {name: name}
        if name.endswith("/") and name != "__pycache__/" and R.out(root, "ls-files", "--", f":(top,glob)**/{name}**"):
            # this project keeps one in the repository on purpose: leave out only the others
            lines = {"/" + re.sub(r"([\\*?\[\]!# ])", r"\\\1", q) + "/": q + "/" for q in sorted(at) if not R.out(root, "ls-files", "--", f":(top,literal){q}")}
        added = [x for x in lines if _edit_lines(root, ".gitignore", lambda t, n=x: t if n in t.splitlines() else t + ("" if not t or t.endswith("\n") else "\n") + n + "\n")]
        if name in (".venv/", "venv/", "node_modules/"):
            new += [lines[x] for x in added]
    return new


def _ignore_machine_local(root: Path) -> None:
    """``.corvin/local/`` and ``.mcp.json`` carry this computer's paths; a project Corvin did not create may not leave them out yet."""
    need = [pat for pat, probe in ((".corvin/local/", ".corvin/local/x"), (".mcp.json", ".mcp.json"))
            if R.run(root, "check-ignore", "-q", "--no-index", probe, check=False).returncode == 1 and not R.out(root, "ls-files", "--", probe)]
    if not need:
        return

    def add(text: str) -> str:
        span = F._marker_span(text, F.GI_BEGIN, F.GI_END) if text else None
        if span is None:
            return text + ("" if not text or text.endswith("\n") else "\n") + "\n".join([F.GI_BEGIN, *need, F.GI_END]) + "\n"
        end = text.index(F.GI_END, span[0])
        return text[:end] + "".join(f"{x}\n" for x in need) + text[end:]
    _edit_lines(root, ".gitignore", add)


def _one_repository(tenant_id: str, root: Path, man: dict[str, Any]) -> int:
    """Bring a second ``docs/`` repository into the project's own and make the project's files say so. Returns the commits taken over."""
    joined = 0
    if R.is_nested(root):
        if (root / "docs" / ".git" / "index.lock").exists():
            raise Conflict("The knowledge base is being written right now; try again in a moment.", "busy")
        _edit_lines(root, ".gitignore", _stop_ignoring_docs)
        if (root / ".git").exists() and R.run(root, "check-ignore", "-q", "docs/kb/_meta/sources.yaml", check=False).returncode == 0:
            raise Conflict("Your own .gitignore leaves out docs/, so the knowledge base cannot be part of the repository. Remove that line "
                           "and save again.", "docs_ignored")
        joined = R.unify(root, root / ".corvin" / "local" / R.backup_name())["commits"]
        kb_projection.log.info("project docs repository joined into the project's repository (%d commits)", joined)
    elif not (root / ".git").exists():
        svc._git_init(root)
    _edit_lines(root, ".gitignore", _stop_ignoring_docs)
    _ignore_machine_local(root)
    if (root / "videos" / "INDEX.md").is_file():              # rows written before ADR-2343 name the folder with this computer's path
        _edit_lines(root, "videos/INDEX.md", lambda t: t.replace(f"`{root}{os.sep}", "`"))
    R.keep_both_kb_logs(root)
    new = {k: v for k, v in man.items() if k != "tenant"}
    new["docs_mode"] = "plain"
    if new != man:
        manifest.write(root, new)
    return joined


def _name_repository(root: Path, url: str, br: str, *, first: bool) -> None:
    """Say in the shared project.yaml where the team's repository is, once this computer really reached it. An entry that is there stays:
    two people may use two addresses of one repository, and would rewrite it in turns. ``first``: the first sync to this address - the
    team moves."""
    man = manifest.load(root)
    try:
        here = R.parse_remote((man.get("repository") or {}).get("url"))[0]
    except R.RepositoryError:
        here = None
    if here is None or (first and not R.same_remote(here, url)):
        manifest.write(root, {**man, "repository": {"url": url, "branch": br}})
        R.commit_paths(root, [manifest.FILE], "project: the team's repository")


def _save(tenant_id: str, project_id: str, root: Path, man: dict[str, Any], message: Optional[str]) -> dict[str, Any]:
    if (root / ".git").is_dir():
        R.undo_interrupted_merge(root)
    op = R.busy(root) if (root / ".git").is_dir() else None
    if op:
        raise Conflict(f"A git {op} is unfinished in this project. Finish or abort it first; nothing was saved.", "git_busy")
    for p in (root, root / "docs"):
        changes.require_own_repo(p)
    if (root / ".git").is_dir():
        R.branch(root)                      # a commit made on no branch would disappear from the folder at the next switch
    joined = _one_repository(tenant_id, root, man)
    generated = _ignore_generated(root)
    left = _left_out(root)
    names = {x["path"].rstrip("/") for x in left}
    n = len([p for p in R.changed_paths(root) if not names & set(R.parents_and_self(p))])
    text = manifest.one_line(message or "", 200) or "project: save"
    sha = R.commit_all(root, text, leave_out=[x["path"] for x in left])
    left += [{"path": x, "reason": "installed packages; it now has a line in .gitignore"} for x in generated]
    return {"saved": sha, "files": n if sha else 0, "left_out": left, "joined_commits": joined}


@svc._project_locked
def save(tenant_id: str, project_id: str, message: Optional[str] = None) -> dict[str, Any]:
    """Commit everything of the project into its one repository (joining a separate ``docs/`` repository first)."""
    svc._refuse_builtin(project_id)
    svc._need_git()
    root, man = svc._load_project(tenant_id, project_id)
    base: dict[str, Any] = {"project_id": project_id}
    with _explained(), _recorded(tenant_id, "project.saved", base):
        res = _save(tenant_id, project_id, root, man, message)
        base["files"] = res["files"]
    return {**state(tenant_id, project_id), **res}


# ── sync ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

@svc._project_locked
def set_remote(tenant_id: str, project_id: str, url: str) -> dict[str, Any]:
    """Name the team's repository (``origin``). Nothing is sent."""
    svc._refuse_builtin(project_id)
    svc._need_git()
    root, _man = svc._load_project(tenant_id, project_id)
    with _explained():
        url, _host = R.parse_remote(url)
        if not (root / ".git").exists():
            svc._git_init(root)
        changes.require_own_repo(root)
        svc._audit(tenant_id, "project.saved", project_id=project_id, outcome="remote_set")
        R.set_remote(root, url)
    return state(tenant_id, project_id)


def _gate_upload(tenant_id: str, project_id: str, man: dict[str, Any], url: str, confirm: Optional[str]) -> None:
    """``confirm`` is the address the person agreed to: an address changed between the question and the click is asked about again."""
    cls = svc._protection_of(tenant_id, project_id, man)["classification"]
    if cls == "secret":
        raise Conflict("This project is marked secret, so it is not uploaded anywhere. Change the data class in Settings first.", "classification")
    if _shared_to(tenant_id, project_id) != url and confirm != url:
        what = "the knowledge base, the tasks and all files" if (man.get("features") or {}).get("kb") else "all files"
        raise Conflict(f"This uploads {what} of the project, with their history, to {url}. Everyone who can read that repository can read "
                       "them - if it is public, everyone."
                       + (" The project is marked confidential." if cls == "confidential" else ""), "confirm_required", url=url)


def _scan_upload(root: Path, mine: str, theirs: Optional[str]) -> None:
    from core.projects import bundle  # noqa: PLC0415
    try:
        hits = bundle.scan_history(root, limit=3, revs=[mine], known=[theirs] if theirs else [])
    except bundle.BundleRefused as r:
        raise Conflict(f"The commits could not be checked for passwords ({r.message}); nothing was uploaded.", "unreadable") from None
    if hits:
        raise Conflict("Nothing was uploaded: the commits hold something that looks like a password or key in " + ", ".join(hits)
                       + ". Deleting the file now is not enough, it stays in the history; remove it from the history, or upload in your "
                         "own terminal if it is harmless.", "secret_in_history", files=hits)


def _refresh_after_pull(tenant_id: str, project_id: str, root: Path, *, regenerate: bool = False) -> list[str]:
    """What another person's changes need on THIS computer: equal task numbers told apart, machine-local files, the board."""
    warnings: list[str] = []
    man = manifest.load(root)
    docs = root / "docs"
    if (man.get("features") or {}).get("kb") and (docs / "kb" / "_meta").is_dir():
        try:
            rc, res = svc._project_kb_run(docs, "heal", actor="operator", engine=svc.bound_engine(tenant_id), guard_git=True)
            if rc != 0:
                warnings.append(f"The knowledge base needs a look: {str(res.get('error') or res)[:160]}")
        except Exception as exc:  # noqa: BLE001 - the files are here; the doctor says what is wrong
            warnings.append(f"The knowledge base could not be checked ({type(exc).__name__}); see the project's checks.")
    prot = registry.protection(tenant_id, project_id)
    theirs = manifest.classification_of(man)
    if prot and manifest.CLASSES.index(theirs) > manifest.CLASSES.index(prot["classification"]):
        # the team may make a project stricter for everyone; nobody can make it less strict for someone else
        registry.set_protection(tenant_id, project_id, theirs, prot["assistant_access"])
        warnings.append(f"The project is now marked {theirs} for you too.")
    with contextlib.suppress(Exception):
        if regenerate:
            svc.repair(tenant_id, project_id)            # both changed what Corvin generates: written anew from the merged features
        else:
            _write_local_files(tenant_id, project_id, root, man)
    return warnings


def _project_now(tenant_id: str, project_id: str) -> None:
    """Put the project's tasks on the board now instead of at the projector's next round."""
    with contextlib.suppress(Exception):
        kb_projection.sync_project(tenant_id, project_id)


def _write_local_files(tenant_id: str, project_id: str, root: Path, man: dict[str, Any]) -> None:
    """The git-ignored files that carry this computer's paths (``.corvin/local``, ``.mcp.json``). No shared file is written."""
    active = manifest.active_features(man)
    cat = svc.catalogue(tenant_id)
    plan = F.build_plan(cat, root, active, svc._context(tenant_id, project_id, man.get("title", project_id), root), docs_mode="plain", mode="repair")
    plan.ops = [o for o in plan.ops if o.kind == "write" and o.file_kind == "local"]
    F.apply_plan(plan, root, {})
    svc._sync_mcp(tenant_id, project_id, root, active)


@svc._project_locked
def sync(tenant_id: str, project_id: str, *, confirm: Optional[str] = None, prefer: Optional[str] = None) -> dict[str, Any]:
    """Save, take in what the team uploaded, upload ours. Never forced. ``confirm``: the address the person agreed to upload to;
    ``prefer`` (``mine`` | ``team``): whose version counts where both changed the same place - without it that is a 409."""
    svc._refuse_builtin(project_id)
    svc._need_git()
    root, man = svc._load_project(tenant_id, project_id)
    with _explained():
        for p in (root, root / "docs"):
            changes.require_own_repo(p)
        url = R.remote_of(root) if (root / ".git").exists() else None
        if url is None:
            raise Conflict("This project has no team repository yet. Create an empty one (for example on GitHub) and enter its address.", "no_remote")
        url, host = R.parse_remote(url)
        _gate_upload(tenant_id, project_id, man, url, confirm)
        _egress(tenant_id, host)
        registry.set_shared(tenant_id, project_id, url)          # agreed: a question that follows (a conflict) does not ask this one again
        base: dict[str, Any] = {"project_id": project_id}
        with _recorded(tenant_id, "project.synced", base):
            res = _save(tenant_id, project_id, root, man, None)
            if R.out(root, "ls-files", "--", ":(attr:filter=lfs)"):
                raise Conflict("This project stores files with Git LFS, which Corvin does not upload. Sync it in your own terminal.", "git_filter")
            br = R.branch(root)
            received, uploaded, warnings = False, 0, []
            first = R.ahead(root, br) is None
            for attempt in range(3):
                try:
                    theirs = R.fetch(root, url, br)
                except R.RepositoryError as exc:
                    if exc.reason_class != "remote_moved" or attempt == 2:
                        raise
                    continue
                if theirs is not None:
                    R.refuse_other_project(root, theirs, project_id)
                    renamed = R.renumber_ours(root, theirs)
                    if renamed:
                        warnings.append("A teammate used the same numbers first: " + ", ".join(f"your {a} is now {b}" for a, b in renamed) + ".")
                    try:
                        m = R.merge(root, theirs, project_id=project_id, prefer=prefer)
                    except R.RepositoryError as exc:
                        raise R.RepositoryError(" ".join([str(exc), *warnings]), exc.reason_class, **exc.extra) from None
                    if m["changed"]:
                        received = True
                        warnings += _refresh_after_pull(tenant_id, project_id, root, regenerate=m["regenerate"])
                    if m["team_wins"]:
                        warnings.append("You and a teammate changed the same project setting; the team's counts: " + ", ".join(m["team_wins"]) + ".")
                    if m["manifest_kept"]:
                        warnings.append("A teammate's project.yaml could not be used; yours was kept.")
                _name_repository(root, url, br, first=first)
                mine = R.head(root)
                if mine == theirs:
                    break
                _scan_upload(root, mine, theirs)
                uploaded = int(R.out(root, "rev-list", "--count", mine, *([f"^{theirs}"] if theirs else [])))
                try:
                    R.push(root, url, br, mine)
                    break
                except R.RepositoryError as exc:
                    if exc.reason_class != "remote_moved" or attempt == 2:
                        raise R.RepositoryError(" ".join([str(exc), *warnings]), exc.reason_class, **exc.extra) from None
            R.note_synced(root, br, R.head(root))
            base["files"] = res["files"]
    _project_now(tenant_id, project_id)
    return {**state(tenant_id, project_id), **res, "received": received, "uploaded": uploaded, "warnings": warnings}


# ── the project file ──────────────────────────────────────────────────────────────────────────────────────────────────────

def project_file(tenant_id: str, project_id: str) -> tuple[str, str]:
    """``(file name, text)``: the small file a teammate opens in their Corvin. It names the repository; it holds no content and no access."""
    svc._refuse_builtin(project_id)
    root, man = svc._load_project(tenant_id, project_id)
    with _explained():
        url = R.remote_of(root) if (root / ".git").exists() else None
        if url is None:
            raise Conflict("Enter the address of the team's repository first; the project file tells your teammates where it is.", "no_remote")
        url, _host = R.parse_remote(url)
        if _shared_to(tenant_id, project_id) != url or R.ahead(root, R.branch(root)) is None:
            raise Conflict("Sync the project once first, so your teammates find it in the repository.", "not_shared")
        with contextlib.suppress(R.RepositoryError):          # the team's spelling of the address - when it is the same repository (not a copy's origin)
            named, _host = R.parse_remote((man.get("repository") or {}).get("url"))
            url = named if R.same_remote(named, url) else url
        data = {"corvin_project": PROJECT_FILE_VERSION, "id": project_id, "title": man.get("title") or project_id,
                "repository": {"url": url, "branch": R.branch(root)}}
    head = ("# Corvin project file. To get this project: open Corvin > Projects > Join a project and choose this file.\n"
            "# It only says where the project is; you need access to that repository.\n")
    return f"{project_id}.corvin.yaml", head + manifest.dumps(data)


def read_project_file(text: str) -> tuple[str, Optional[str]]:
    """``(url, branch)`` from a project file, or from a shared project's own ``project.yaml``."""
    from core.projects import safe_yaml  # noqa: PLC0415
    if len(text) > 64 * 1024:
        raise Conflict("This file is too large to be a Corvin project file.", "project_file_invalid")
    try:
        data = safe_yaml.load(text)
    except Exception:  # noqa: BLE001 - whatever the parser says, it is not our file
        data = None
    repo = data.get("repository") if isinstance(data, dict) else None
    if not isinstance(repo, dict) or not isinstance(repo.get("url"), str):
        raise Conflict("This is not a Corvin project file. Ask for the file named <project>.corvin.yaml, or enter the repository's address.",
                       "project_file_invalid")
    v = data.get("corvin_project", PROJECT_FILE_VERSION)
    if v != PROJECT_FILE_VERSION:
        raise Conflict("This project file was made by a newer Corvin. Update Corvin, then try again.", "project_file_newer")
    br = repo.get("branch")
    return repo["url"], br if isinstance(br, str) and br else None


# ── join ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────

def _already_here(tenant_id: str, url: str) -> Optional[str]:
    for e in registry.entries(tenant_id):
        if registry.is_trashed(e) or e.get("pending"):
            continue
        root = Path(str(e.get("path")))
        with contextlib.suppress(Exception):
            here = R.remote_of(root) if (root / ".git").is_dir() else None
            if here and R.same_remote(here, url):
                return str(e["id"])
    return None


def _sweep_joins(parent: Path) -> None:
    for d in parent.glob(_JOIN_PREFIX + "*"):
        with contextlib.suppress(OSError):
            if _JOIN_DIR.match(d.name) and d.is_dir() and not is_link(d) and time.time() - d.stat().st_mtime > 86400:
                shutil.rmtree(d, ignore_errors=True)


def join(tenant_id: str, *, url: Optional[str] = None, project_file_text: Optional[str] = None) -> dict[str, Any]:
    """Get a team's project: clone, register, show it on the Tasks board and in the Knowledge Graph. One call, no further step."""
    if not _joining.acquire(blocking=False):
        raise Conflict("A project is being fetched right now; it appears in the list when it is done.", "busy")
    try:
        return _join(tenant_id, url=url, project_file_text=project_file_text)
    finally:
        _joining.release()


def _join(tenant_id: str, *, url: Optional[str], project_file_text: Optional[str]) -> dict[str, Any]:
    svc._need_git()
    br: Optional[str] = None
    if project_file_text is not None:
        url, br = read_project_file(project_file_text)
    with _explained():
        url, host = R.parse_remote(url)
        if br is not None:
            br = R.check_branch(br)
        have = _already_here(tenant_id, url)
        if have:
            raise Conflict("This project is already in your list.", "already_joined", project_id=have)
        if len(registry.entries(tenant_id)) >= registry.MAX_PROJECTS:
            raise Conflict(f"at most {registry.MAX_PROJECTS} projects per tenant", "limit")
        _egress(tenant_id, host)
        base: dict[str, Any] = {}
        with _recorded(tenant_id, "project.joined", base):
            probe, _storage = registry.default_location(tenant_id, "project", audit=svc._bind_audit(tenant_id))
            parent = probe.parent
            parent.mkdir(parents=True, exist_ok=True)
            _sweep_joins(parent)
            tmp = parent / (_JOIN_PREFIX + secrets.token_hex(8))
            loc: Optional[Path] = None
            try:
                R.clone(url, br, tmp)
                mf = tmp / manifest.FILE
                man: Optional[dict[str, Any]] = None
                if os.path.lexists(mf):
                    man = manifest.load(tmp)
                    pid = man["id"]
                    if registry.is_trashed(registry.get(tenant_id, pid)):
                        raise Conflict("This project is in your trash. Restore it there, or delete it for good; then join again.", "in_trash", project_id=pid)
                    if registry.get(tenant_id, pid) is not None:
                        raise Conflict(f"You already have another project with the id '{pid}'. Remove it from the list first (its files stay).",
                                       "id_taken", project_id=pid)
                else:
                    pid = svc._unique_id(tenant_id, svc.slug(R.repo_name(url)))
                base["project_id"] = pid
                loc = svc._target(tenant_id, pid, None)
                if man is not None and "tenant" in man:              # made by an older Corvin: the workspace is each computer's own
                    manifest.write(tmp, {k: v for k, v in man.items() if k != "tenant"})
                svc._place_tree(tmp, loc)
            except BaseException as exc:
                shutil.rmtree(tmp, ignore_errors=True)
                if type(exc).__name__ == "ImportFailed" or getattr(exc, "reason_class", "") == "not_empty":
                    raise Conflict(f"The folder {svc._display(tenant_id, parent / base.get('project_id', ''))} already exists and is not empty. "
                                   "If it is this project, use 'Add existing folder'; otherwise move it away.", "folder_not_empty") from None
                raise
            try:
                svc.adopt_project(tenant_id, str(loc), project_id=None if man is not None else pid)
            except BaseException:
                shutil.rmtree(loc, ignore_errors=True)              # cloned a moment ago by this call; nobody has worked in it
                raise
            registry.set_shared(tenant_id, pid, url)
    man = manifest.load(loc)
    warnings = _refresh_after_pull(tenant_id, pid, loc)
    if (man.get("features") or {}).get("kb") and not (loc / "docs" / "kb" / "_meta").is_dir():
        warnings.append("The repository does not contain the knowledge base and the tasks yet. Ask the person who shared it to update Corvin "
                        "and click 'Sync with team' once; then sync here.")
    _project_now(tenant_id, pid)
    return {"project": svc.get_project(tenant_id, pid), "warnings": warnings}
