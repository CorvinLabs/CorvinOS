"""One project, one repository - and the way a team shares it (ADR-2343).

Pure git, no service state. Three things live here:

* :func:`unify` joins a project whose ``docs/`` is a second, hidden repository (``docs_mode: nested``) into the project's own
  repository, with the whole history of both.
* :func:`fetch` / :func:`push` talk to the team's repository. They never run git with the project's own configuration: that file
  belongs to an adopted or cloned folder, and a transport obeys it (``url.*.insteadOf``, ``credential.helper``,
  ``core.sshCommand``, ``remote.*.uploadpack``). A throw-away git directory that only BORROWS the project's object store does the
  transport, so what applies is the operator's own global git configuration - their credentials - and nothing from the folder.
* :func:`parse_remote` is the one rule for an address a client may name.

Everything else runs under ``changes.neutral_git_args`` / ``neutral_git_env`` like every git call of the console.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import changes, manifest
from .fsutil import atomic_write, is_link, passes_link, read_text_any

TRANSPORT_TIMEOUT = 600
_LOCAL_TIMEOUT = 120
#: hosts refuse larger files; the sentence names the file instead of a failed upload
MAX_FILE_BYTES = 95 * 1024 * 1024
_OID = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_HOST = r"(?:[A-Za-z0-9](?:[A-Za-z0-9._-]{0,252}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])"
_URL = re.compile(r"^(https?|ssh)://(?:([A-Za-z0-9._-]{1,64})@)?(" + _HOST + r")(?::(\d{1,5}))?(/[^\s\x00-\x1f\\]*)$")
#: ``git@host:path``. The user is required: ``alias:path`` names a host only this computer's ssh configuration knows - a teammate cannot
#: use it, the network rules cannot judge it, and a token pasted without ``https://`` looks just like it
_SCP = re.compile(r"^([A-Za-z0-9._][A-Za-z0-9._-]{0,63})@(" + _HOST + r"):([^\s\x00-\x1f\\:-][^\s\x00-\x1f\\]*)$")
_BRANCH = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}$")


class RepositoryError(ValueError):
    """A refusal with its reason class; the message is a sentence for the operator."""

    def __init__(self, message: str, reason_class: str, **extra):
        super().__init__(message)
        self.reason_class = reason_class
        self.extra = extra


# ── the address ───────────────────────────────────────────────────────────────────────────────────────────────────────────

def parse_remote(raw: object) -> tuple[str, str]:
    """``(address, host)`` of a repository address a person typed or a project file carries, or a refusal. Only https, http and
    ssh (also ``git@host:path``); no local path, no ``ext::``, nothing that starts like an option, and no password in it."""
    s = raw.strip() if isinstance(raw, str) else ""
    if not s:
        raise RepositoryError("Enter the address of the repository, for example https://github.com/team/project.git.", "remote_invalid")
    s = re.sub(r"^(?:https?|ssh)://", lambda m: m.group(0).lower(), s, flags=re.I)
    if len(s) <= 500:
        if re.match(r"^(?:[a-z]+:/+)?[^/@\s]*:[^/@\s]*@", s) or re.match(r"^(?:ssh://)?(?:gh[a-z]_|github_pat_|gl(?:pat|dt|rt|ptt|cbt|ft|oas|agent|soat|imt|ffct)-)[^@/]*@", s):
            raise RepositoryError("The address contains a password or token. Remove it; git on this computer signs in with its own "
                                  "stored access.", "remote_password")
        m = _URL.match(s)
        if m and m.group(2) and m.group(1) != "ssh":          # https://name@host/... : a name is not needed, and it can be a token
            s = s.replace(m.group(2) + "@", "", 1)
            m = _URL.match(s)
        if m and ".." not in m.group(5).split("/") and len(m.group(5)) > 1 and (not m.group(4) or 0 < int(m.group(4)) < 65536):
            return s, m.group(3).strip("[]").lower()
        m = _SCP.match(s)
        if m and ".." not in m.group(3).split("/"):
            return s, m.group(2).strip("[]").lower()
    raise RepositoryError("This is not a repository address Corvin can use. It starts with https:// or looks like "
                          "git@host:team/project.git.", "remote_invalid")


def check_branch(raw: object) -> str:
    b = raw if isinstance(raw, str) else ""
    if not _BRANCH.match(b) or ".." in b or "//" in b or b.endswith(("/", ".", ".lock")) or "/." in b:
        raise RepositoryError("This is not a branch name.", "branch_invalid")
    return b


def same_remote(a: str, b: str) -> bool:
    """Whether two addresses name the same repository (https and ssh spelling, with or without ``.git``). Two web addresses with different
    ports are two servers."""
    def key(u: str) -> Optional[tuple[str, str, Optional[str]]]:
        m = _URL.match(u)
        if m:
            host, path = m.group(3), m.group(5)
            port = None if m.group(1) == "ssh" else (m.group(4) or "")
            port = "" if (m.group(1), port) in (("https", "443"), ("http", "80")) else port
        else:
            m = _SCP.match(u)
            if not m:
                return None
            host, path, port = m.group(2), m.group(3), None
        return host.lower(), re.sub(r"\.git$", "", path.strip("/")).lower(), port
    ka, kb = key(a), key(b)
    return ka is not None and kb is not None and ka[:2] == kb[:2] and (None in (ka[2], kb[2]) or ka[2] == kb[2])


def repo_name(url: str) -> str:
    return re.sub(r"\.git$", "", re.split(r"[/:]", url.rstrip("/"))[-1])


# ── git on the project's own repository ───────────────────────────────────────────────────────────────────────────────────

def _base_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_PAGER="cat", LC_ALL="C", GIT_EDITOR="true", GIT_MERGE_AUTOEDIT="no")
    return env


def identity() -> tuple[str, str]:
    """Who a save is by: the operator's own git identity when git knows one, so a team sees a person; else Corvin."""
    out = []
    for key in ("user.name", "user.email"):
        try:
            r = subprocess.run(["git", *changes.neutral_git_args(Path(os.curdir)), "config", "--global", "--get", key], capture_output=True, text=True, timeout=10, env=_base_env(),
                               encoding="utf-8", errors="replace")
            out.append(r.stdout.strip() if r.returncode == 0 else "")
        except (OSError, subprocess.TimeoutExpired):
            out.append("")
    return (out[0], out[1]) if all(out) else ("CorvinOS", "corvin@localhost")


def run(repo: Path, *args: str, check: bool = True, stdin: Optional[bytes] = None, index: Optional[str] = None,
        timeout: int = _LOCAL_TIMEOUT) -> subprocess.CompletedProcess:
    env = changes.neutral_git_env(repo, _base_env())
    if index is not None:
        env["GIT_INDEX_FILE"] = index
    name, mail = identity()
    until = time.monotonic() + _LOCK_WAIT
    while True:
        r = subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=false", "-c", f"user.name={name}", "-c", f"user.email={mail}",
                            "-c", "advice.graftFileDeprecated=false", *changes.neutral_git_args(repo), *args], input=stdin, capture_output=True,
                           timeout=timeout, env=env)
        # the knowledge base commits into the same repository and holds git's lock for a moment; a git that met it has done nothing
        if r.returncode == 0 or not _locked(r) or ("merge" in args and "--abort" not in args and (repo / ".git" / "MERGE_HEAD").exists()):
            break
        if time.monotonic() > until:
            if check:
                raise _busy_error(r.stderr)
            break
        time.sleep(0.1)
    if check and r.returncode != 0:
        raise RepositoryError(f"git {args[0]} failed: {_said(r.stderr)}", "git_failed")
    return r


_LOCK_WAIT = 8.0


def _busy_error(stderr: bytes = b"") -> RepositoryError:
    m = re.search(r"Unable to create '(.+)': File exists", stderr.decode("utf-8", "replace"))
    return RepositoryError("Something is being written into this project's repository right now; try again in a moment."
                           + (f" If this message stays, a git that was interrupted left the file {m.group(1)} behind: delete it when no git is "
                              "running." if m else ""), "busy")


def _locked(r: subprocess.CompletedProcess) -> bool:
    return b".lock': File exists" in r.stderr or b"cannot lock ref 'HEAD'" in r.stderr


def _said(stderr: bytes) -> str:
    """git's reason in one line, without its advice."""
    lines = [ln.strip() for ln in stderr.decode("utf-8", "replace").splitlines() if ln.strip() and not ln.startswith("hint:")]
    return next((ln for ln in lines if ln.startswith(("fatal:", "error:"))), lines[-1] if lines else "no message")[:200]


def out(repo: Path, *args: str, **kw) -> str:
    return run(repo, *args, **kw).stdout.decode("utf-8", "surrogateescape").strip()


def head(repo: Path) -> Optional[str]:
    s = out(repo, "rev-parse", "--verify", "-q", "HEAD", check=False)
    return s if _OID.match(s) else None


def branch(repo: Path) -> str:
    b = out(repo, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    if not b:
        raise RepositoryError("The repository is not on a branch (a commit is checked out directly). Switch to a branch first.", "no_branch")
    return check_branch(b)


def busy(repo: Path) -> Optional[str]:
    """A git operation the user has not finished: nothing is saved or merged over it."""
    g = repo / ".git"
    for name, label in (("MERGE_HEAD", "merge"), ("rebase-merge", "rebase"), ("rebase-apply", "rebase"), ("CHERRY_PICK_HEAD", "cherry-pick"),
                        ("REVERT_HEAD", "revert"), ("BISECT_LOG", "bisect")):
        if (g / name).exists():
            return label
    return None


def is_nested(root: Path) -> bool:
    """``docs/`` is a repository of its own, so the project's repository does not hold the knowledge base."""
    d = root / "docs"
    return not passes_link(root, d) and (is_link(d / ".git") or (d / ".git").exists())


def remote_of(root: Path) -> Optional[str]:
    """The address of ``origin`` as the project's repository has it, or None. Shown and confirmed before it is used."""
    u = out(root, "config", "--local", "--get", "remote.origin.url", check=False)
    return u or None


def shown(url: str) -> str:
    """An address as it may be shown: never with the name or password a person put in front of the host."""
    return re.sub(r"^([a-z]+:/+)?[^/@]*@", lambda m: m.group(1) or "", url)


def set_remote(root: Path, url: str) -> None:
    old = remote_of(root)
    if old is not None and old != url:                        # what was uploaded there says nothing about the new place
        for ref in out(root, "for-each-ref", "--format=%(refname)", "refs/remotes/origin", check=False).split():
            run(root, "update-ref", "-d", ref)
    if remote_of(root) is None:
        run(root, "remote", "add", "origin", url)
    else:
        run(root, "config", "--local", "--replace-all", "remote.origin.url", url)


KB_LOG_RULE = "kb/audit.jsonl merge=union"


def keep_both_kb_logs(root: Path) -> None:
    """Two people add tasks at the same time: git keeps the lines both added to the knowledge base's log instead of a conflict."""
    p = root / "docs" / ".gitattributes"
    if not (root / "docs" / "kb" / "_meta").is_dir() or passes_link(root, p):
        return
    text = read_text_any(p) if p.exists() else ""
    if KB_LOG_RULE not in text:
        atomic_write(p, (text + ("" if not text or text.endswith("\n") else "\n") + KB_LOG_RULE + "\n").encode("utf-8"), root=root)


def changed_paths(root: Path) -> list[str]:
    """Every path a save would commit: new, modified, deleted or already staged."""
    raw = run(root, "status", "--porcelain", "-z", "-uall", "--ignore-submodules=all", "--no-renames").stdout.decode("utf-8", "surrogateescape")
    return sorted({e[3:] for e in raw.split("\0") if len(e) > 3})


def parents_and_self(rel: str) -> list[str]:
    parts = rel.rstrip("/").split("/")
    return ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]


def _paths_to(root: Path, args: tuple[str, ...], spec: list[str]) -> None:
    """``git <args>`` on many paths: through stdin, a command line has an end (32 767 characters on Windows)."""
    run(root, *args, "--pathspec-from-file=-", "--pathspec-file-nul", stdin="\0".join(spec).encode("utf-8", "surrogateescape"))


def commit_all(root: Path, message: str, *, leave_out: list[str]) -> Optional[str]:
    """Commit everything except ``leave_out`` (a folder or a link stands for all below it) - also when the user had staged it. None when there is nothing to commit; a
    failure leaves the index as it was."""
    index = root / ".git" / "index"

    def now() -> Optional[bytes]:
        return index.read_bytes() if index.exists() else None
    saved = ours = now()
    try:
        _paths_to(root, ("add", "-A"), [".", *(f":(top,exclude,literal){p.rstrip('/')}" for p in leave_out)])
        staged = {x for x in run(root, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout.decode("utf-8", "surrogateescape").split("\0") if x}
        above = {q for p in staged for q in parents_and_self(p)}
        out_staged = [p for p in leave_out if p.rstrip("/") in above]
        if out_staged:
            spec = [f":(top,literal){p.rstrip('/')}" for p in out_staged]
            _paths_to(root, ("reset", "-q") if head(root) else ("rm", "-q", "-r", "-f", "--cached"), spec)
        ours = now()
        if run(root, "diff", "--cached", "--quiet", check=False).returncode == 0:
            return None
        run(root, "commit", "-q", "--no-verify", "-m", message)
    except BaseException:
        if saved is not None:
            _put_index_back(index, ours, saved)
        raise
    return head(root)


def _put_index_back(index: Path, ours: Optional[bytes], saved: bytes) -> None:
    """Only under git's own lock, and only when the index is still the one we made: a knowledge-base write may have committed meanwhile, and
    an older index would show its files as deleted."""
    lock = index.with_name("index.lock")
    try:
        fd = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except OSError:
        return
    moved = False
    try:
        with os.fdopen(fd, "wb") as fh:
            same = index.read_bytes() == ours
            fh.write(saved)
        if same:
            os.replace(lock, index)
            moved = True
    finally:
        if not moved:                                         # afterwards a lock at this place is somebody else's
            lock.unlink(missing_ok=True)


def commit_paths(root: Path, paths: list[str], message: str) -> Optional[str]:
    """Commit exactly ``paths``; whatever the user has staged or changed elsewhere stays as it is."""
    changed = set(changed_paths(root))
    todo = [p for p in dict.fromkeys(paths) if p in changed]
    if not todo:
        return None
    spec = [f":(top,literal){p}" for p in todo]
    _paths_to(root, ("add", "-A"), spec)
    _paths_to(root, ("commit", "-q", "--no-verify", "--only", "-m", message), spec)
    return head(root)


# ── one repository ────────────────────────────────────────────────────────────────────────────────────────────────────────

def _docs_entries(docs: Path, commit: str) -> bytes:
    """``update-index --index-info`` records that put the tree of *commit* below ``docs/``."""
    rows = [b"0 " + b"0" * len(commit) + b"\tdocs\0"]                      # a gitlink `docs` (the old trap) gives way
    for rec in run(docs, "ls-tree", "-r", "-z", commit).stdout.split(b"\0"):
        if rec:
            meta, _tab, path = rec.partition(b"\t")
            mode, _kind, oid = meta.split(b" ")
            rows.append(mode + b" " + oid + b"\tdocs/" + path + b"\0")
    return b"".join(rows)


def _take_over_excludes(root: Path, docs: Path) -> None:
    """What the user hid with ``docs/.git/info/exclude`` stays hidden, with the same meaning one folder up."""
    src, dst = docs / ".git" / "info" / "exclude", root / ".git" / "info" / "exclude"
    if not src.is_file() or is_link(src) or is_link(dst):
        return
    rows = []
    for ln in read_text_any(src).splitlines():
        pat = ln.strip()
        if not pat or pat.startswith("#"):
            continue
        neg, pat = ("!", pat[1:]) if pat.startswith("!") else ("", pat)
        rows.append(neg + ("docs/" + pat.lstrip("/") if "/" in pat.rstrip("/") else "docs/**/" + pat))
    if rows:
        dst.parent.mkdir(exist_ok=True)
        old = read_text_any(dst) if dst.exists() else ""
        new = [r for r in rows if r not in old.splitlines()]
        if new:
            atomic_write(dst, (old + ("" if not old or old.endswith("\n") else "\n") + "\n".join(new) + "\n").encode("utf-8"), root=root)


def unify(root: Path, backup: Path) -> dict[str, int]:
    """Bring ``docs/`` (its own repository) into the project's repository, with its history, as one merge commit. No file in the
    working tree changes; what the user has staged stays staged. The old ``docs/.git`` is moved to *backup*, never deleted.

    Files the project's repository already tracks below ``docs/`` and the docs repository does not (a half-done hand merge) are kept."""
    docs = root / "docs"
    if not is_nested(root):
        return {"commits": 0, "files": 0}
    for p in (root, docs):
        changes.require_own_repo(p)
    if not (root / ".git").exists():
        run(root, "init", "-q")
        run(root, "symbolic-ref", "HEAD", "refs/heads/main")
        changes.forget_repo_cache()
    for p, label in ((root, "project"), (docs, "knowledge base")):
        op = busy(p)
        if op:
            raise RepositoryError(f"A git {op} is unfinished in the {label}'s repository. Finish or abort it first.", "git_busy")
        if (p / ".git" / "shallow").exists():
            raise RepositoryError(f"The {label}'s repository holds only a part of its history (a shallow clone). Run "
                                  f"`git -C {p} fetch --unshallow` first, so nothing is lost.", "shallow")
    branch(root)
    lock = docs / ".git" / "index.lock"
    try:
        os.close(os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))  # a running knowledge-base write refuses, and ours is refused
    except FileExistsError:
        raise RepositoryError("The knowledge base is being written right now; try again in a moment.", "busy") from None
    index = root / ".git" / "index"
    saved = index.read_bytes() if index.exists() else None
    moved = False
    try:
        d, h = head(docs), head(root)
        files = 0
        if d is not None:
            pack = run(docs, "pack-objects", "--revs", "--stdout", "-q", stdin=f"{d}\n".encode(), timeout=TRANSPORT_TIMEOUT).stdout
            run(root, "index-pack", "--stdin", stdin=pack, timeout=TRANSPORT_TIMEOUT)
            entries = _docs_entries(docs, d)
            files = entries.count(b"\0") - 1
            with tempfile.TemporaryDirectory(prefix="corvin-index-") as td:
                tmp = os.path.join(td, "index")
                run(root, "read-tree", *([h] if h else ["--empty"]), index=tmp)
                run(root, "update-index", "-z", "--index-info", stdin=entries, index=tmp)
                tree = out(root, "write-tree", index=tmp)
            parents = [x for p in (h, d) if p for x in ("-p", p)]
            new = out(root, "commit-tree", tree, *parents, "-m", "project: the knowledge base lives in this repository")
            run(root, "update-index", "-z", "--index-info", stdin=entries)
            run(root, "update-ref", "-m", "corvin: one repository", "HEAD", new, *([h] if h else []))
        _take_over_excludes(root, docs)
        backup.parent.mkdir(parents=True, exist_ok=True)
        os.rename(docs / ".git", backup)
        moved = True
        commits = int(out(root, "rev-list", "--count", d)) if d else 0
        return {"commits": commits, "files": files}
    except BaseException:
        if not moved and saved is not None:
            index.write_bytes(saved)
        raise
    finally:
        changes.forget_repo_cache()
        try:
            (backup / "index.lock" if moved else lock).unlink()
        except OSError:
            pass


# ── the team's repository ─────────────────────────────────────────────────────────────────────────────────────────────────

def _transport_env(objects: Optional[Path] = None) -> dict[str, str]:
    env = _base_env()
    env.update(GIT_ALLOW_PROTOCOL="https:http:ssh", GIT_LFS_SKIP_SMUDGE="1", GIT_ASKPASS="", SSH_ASKPASS="",
               GIT_SSH_COMMAND=os.environ.get("GIT_SSH_COMMAND") or "ssh -oBatchMode=yes -oStrictHostKeyChecking=accept-new")
    if objects is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(objects)
    return env


_TRANSPORT_ARGS = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
                   "-c", "submodule.recurse=false", "-c", "http.followRedirects=false")     # what was confirmed and checked is where it goes


def _explain(stderr: bytes, host: str) -> RepositoryError:
    t = stderr.decode("utf-8", "replace").lower()
    if any(x in t for x in ("could not resolve host", "could not resolve hostname", "connection refused", "timed out", "unable to connect",
                            "failed to connect", "network is unreachable")):
        return RepositoryError(f"{host} cannot be reached from this computer.", "remote_unreachable")
    if any(x in t for x in ("cannot lock ref", "failed to update ref", "incorrect old value")):       # two uploads at the same moment
        return RepositoryError("Someone else saved at the same moment.", "remote_moved")
    if "[remote rejected]" in t:                              # the host's own rule (a protected branch, a size limit): its words say what to do
        said = " ".join(ln.strip()[7:].strip() for ln in stderr.decode("utf-8", "replace").splitlines() if ln.strip().startswith("remote:"))
        return RepositoryError(f"{host} refused the upload" + (f": {manifest.one_line(said, 400)}" if said.strip() else " and gave no reason.")
                               + " Your work is saved on this computer.", "remote_refused")
    if any(x in t for x in ("[rejected]", "non-fast-forward", "fetch first", "stale info")):
        return RepositoryError("Someone else saved at the same moment.", "remote_moved")
    if any(x in t for x in ("authentication failed", "could not read username", "could not read password", "permission denied", "403", "401",
                            "terminal prompts disabled", "access denied", "permission to")):
        return RepositoryError(f"This computer has no access to that repository on {host}. Sign in with git once (for GitHub: "
                               "`gh auth login`) and make sure you were invited to the repository, then try again.", "remote_access")
    if re.search(r"returned error: 30\d", t):
        return RepositoryError(f"The repository on {host} has moved. Enter its new address.", "remote_moved_away")
    if "not found" in t or "does not exist" in t or "does not appear to be a git repository" in t:
        return RepositoryError(f"There is no such repository on {host}, or this computer may not see it. Check the address, and that you "
                               "were invited; sign in with git once if it is private (for GitHub: `gh auth login`).", "remote_not_found")
    return RepositoryError(f"The repository on {host} did not answer as expected: "
                           f"{stderr.decode('utf-8', 'replace').strip().splitlines()[-1][:160] if stderr.strip() else 'no message'}", "remote_failed")


def _transport(root: Path, host: str, *args: str, have: tuple[Optional[str], ...] = ()) -> bytes:
    """Run ``git <args>`` in a throw-away git directory that borrows the project's object store (module docstring). ``have``: commits
    this computer already holds; without them every fetch would download - and store - the whole history again."""
    with tempfile.TemporaryDirectory(prefix="corvin-sync-") as td:
        subprocess.run(["git", *_TRANSPORT_ARGS, "init", "-q", "--bare", "--template=", td], capture_output=True, timeout=_LOCAL_TIMEOUT, env=_base_env(), check=True)
        for n, sha in enumerate(dict.fromkeys(h for h in have if h)):
            subprocess.run(["git", "--git-dir", td, *_TRANSPORT_ARGS, "update-ref", f"refs/have/{n}", sha], capture_output=True,
                           timeout=_LOCAL_TIMEOUT, env=_transport_env(root / ".git" / "objects"))
        try:
            r = subprocess.run(["git", "--git-dir", td, *_TRANSPORT_ARGS, *args], capture_output=True, timeout=TRANSPORT_TIMEOUT,
                               env=_transport_env(root / ".git" / "objects"), cwd=td)
        except subprocess.TimeoutExpired:
            raise RepositoryError(f"{host} did not finish in time; try again.", "remote_unreachable") from None
        if r.returncode != 0:
            raise _explain(r.stderr, host)
        return r.stdout


def fetch(root: Path, url: str, br: str) -> Optional[str]:
    """Download *br*; its commit, or None when the repository has no such branch yet (a new, empty repository)."""
    url, host = parse_remote(url)
    rows = _transport(root, host, "ls-remote", "--heads", "--", url, f"refs/heads/{check_branch(br)}").decode("ascii", "replace").split()
    if not rows:
        return None
    if not _OID.match(rows[0]):
        raise RepositoryError(f"The repository on {host} did not answer as expected.", "remote_failed")
    last = out(root, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{br}", check=False)
    mine = head(root)
    if rows[0] not in (last, mine):
        _transport(root, host, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, f"+refs/heads/{br}:refs/heads/in",
                   have=(mine, last if _OID.match(last) else None))
    got = rows[0]
    if run(root, "cat-file", "-e", got + "^{commit}", check=False).returncode != 0:      # the branch moved between the two calls
        raise RepositoryError("Someone else saved at the same moment.", "remote_moved")
    run(root, "update-ref", f"refs/remotes/origin/{br}", got)                            # `git merge origin/<branch>` in a terminal finds it
    return got


def push(root: Path, url: str, br: str, commit: str) -> None:
    """Upload *commit* as *br*. Never forced: a branch that moved meanwhile is ``remote_moved``."""
    url, host = parse_remote(url)
    if not _OID.match(commit):
        raise RepositoryError("nothing to upload", "git_failed")
    _transport(root, host, "push", "-q", "--no-verify", "--", url, f"{commit}:refs/heads/{check_branch(br)}")


def note_synced(root: Path, br: str, commit: str) -> None:
    """Keep the project's own view of the remote current, so the user's terminal git and the ahead count agree."""
    run(root, "update-ref", f"refs/remotes/origin/{br}", commit)
    run(root, "config", "--local", f"branch.{br}.remote", "origin")
    run(root, "config", "--local", f"branch.{br}.merge", f"refs/heads/{br}")


def ahead(root: Path, br: str) -> Optional[int]:
    """Commits not uploaded yet, or None when this branch was never synced."""
    r = run(root, "rev-list", "--count", f"refs/remotes/origin/{br}..HEAD", check=False)
    return int(r.stdout) if r.returncode == 0 else None


def is_ancestor(root: Path, a: str, b: str) -> bool:
    return run(root, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


# ── taking the team's changes in ──────────────────────────────────────────────────────────────────────────────────────────

_KB_ID = re.compile(r"^(ADR|CONCEPT|IDEA|PLAN|REVIEW|NOTE|I|E|T)-(\d+)$")
#: files Corvin generates or only ever appends to: both sides' lines are kept, then Corvin writes its own part anew
_KEEP_BOTH = frozenset({".gitignore", "CLAUDE.md", "docs/.gitignore", "docs/.gitattributes", "docs/kb/audit.jsonl", "videos/INDEX.md"})


def _blob(root: Path, spec: str) -> Optional[bytes]:
    r = run(root, "cat-file", "blob", spec, check=False)
    return r.stdout if r.returncode == 0 else None


def _entries_added(root: Path, base: str, commit: str) -> dict[str, tuple[str, str]]:
    """``path -> (id, uid)`` of the knowledge-base files *commit* added since *base*."""
    raw = run(root, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", base, commit, "--", "docs").stdout.decode("utf-8", "surrogateescape")
    found: dict[str, tuple[str, str]] = {}
    for rel in (x for x in raw.split("\0") if x.endswith(".md")):
        head_ = (_blob(root, f"{commit}:{rel}") or b"")[:4096].decode("utf-8", "replace")
        if not head_.startswith("---"):
            continue
        fm = head_.split("\n---", 1)[0]
        i, u = re.search(r"(?m)^id: *['\"]?([A-Z]+-\d+)", fm), re.search(r"(?m)^uid: *['\"]?(\w+)", fm)
        if i and u and _KB_ID.match(i.group(1)):
            found[rel] = (i.group(1), u.group(1))
    return found


_MEMBERS = "docs/kb/_meta/members.yaml"
_KB_LOG = "docs/kb/audit.jsonl"


def _members(data: Optional[bytes]) -> dict[str, dict[str, Any]]:
    """``member_id -> row`` of a knowledge base's team register (written by ``kb member`` only); {} when it cannot be read."""
    from . import safe_yaml  # noqa: PLC0415
    try:
        doc = safe_yaml.load((data or b"").decode("utf-8")) or {}
        return {str(r["member_id"]): dict(r) for r in doc.get("members") or [] if isinstance(r, dict) and r.get("member_id")}
    except Exception:  # noqa: BLE001 - not our register: the merge treats it like any other file
        return {}


def _merge_members(base: Optional[bytes], ours: bytes, theirs: bytes) -> Optional[bytes]:
    """Both sides' team members. A person erased on one side is erased (GDPR Art. 17)."""
    b, o, t = _members(base), _members(ours), _members(theirs)
    if not o or not t:
        return None
    rows = []
    for mid in sorted({*o, *t}):
        if mid not in o or mid not in t:
            rows.append(o.get(mid) or t[mid])
            continue
        gone = next((x for x in (o[mid], t[mid]) if x.get("erased")), None)
        row = gone or _merge_keys(b.get(mid) or {}, o[mid], t[mid], lambda _c: 0)
        if not gone and mid not in b and False in (o[mid].get("active", True), t[mid].get("active", True)):
            row["active"] = False
        rows.append(row)
    head_ = "".join(ln for ln in theirs.decode("utf-8").splitlines(keepends=True) if ln.startswith("#"))
    return (head_ + manifest.yaml.safe_dump({"members": rows}, sort_keys=False, allow_unicode=True, width=100)).encode("utf-8")


def renumber_ours(root: Path, theirs: str) -> list[tuple[str, str]]:
    """Two people numbered new entries - or team members - at the same time. Ours are not uploaded yet, so ours get the next free number:
    the file, its id, its lines in the knowledge base's log and every mention below ``docs/`` in what we changed. BEFORE the merge:
    afterwards nobody could tell whose ``epic: E-002`` or ``assignee: M-0001`` is meant."""
    mine = head(root)
    base = out(root, "merge-base", mine, theirs, check=False) if mine else ""
    if not _OID.match(base):
        return []
    ours_new, theirs_new = _entries_added(root, base, mine), _entries_added(root, base, theirs)
    taken = {i: u for i, u in theirs_new.values()}
    used: dict[str, int] = {}

    def see(word: str) -> None:
        m = re.match(r"([A-Z]+)-(\d+)", word)
        if m:
            used[m.group(1)] = max(used.get(m.group(1), 0), int(m.group(2)))
    # the entries of both sides by their id line, not by file name: E-2026-invoice.md is nobody's epic
    ids = r"^id: *['\"]?(ADR|CONCEPT|IDEA|PLAN|REVIEW|NOTE|I|E|T)-[0-9]+"
    for ln in run(root, "grep", "-h", "-E", "-e", ids, mine, theirs, "--", ":(top,glob)docs/**/*.md", check=False).stdout.decode("utf-8", "replace").splitlines():
        see(ln[3:].strip().strip("'\""))
    unsaved = set(changed_paths(root))
    for rel in (x for x in unsaved if x.startswith("docs/") and x.endswith(".md") and not passes_link(root, root / x) and (root / x).is_file()):
        with (root / rel).open("rb") as fh:                   # a file a save left out has its number too
            i = re.search(rb"(?m)" + ids.encode(), fh.read(4096))
        if i:
            see(i.group(0)[3:].decode().strip().strip("'\""))
    for word in [*taken, *(i for i, _u in ours_new.values())]:
        see(word)

    def following(old: str) -> str:
        kind, num = old.split("-")
        used[kind] = used.get(kind, 0) + 1
        return f"{kind}-{used[kind]:0{len(num)}d}"
    new_id: dict[str, str] = {}
    for old in sorted({i for i, u in ours_new.values() if taken.get(i, u) != u}):
        new_id[old] = following(old)
    b, o, t = (_members(_blob(root, f"{c}:{_MEMBERS}")) for c in (base, mine, theirs))
    for mid in (*o, *t):
        see(mid)
    login = {str(r.get("github_login") or "").lower(): mid for mid, r in t.items() if r.get("github_login")}
    for mid, row in o.items():
        if mid in b:
            continue
        same = login.get(str(row.get("github_login") or "").lower())
        if same and same != mid:
            new_id[mid] = same                                # the teammate added this very person already
        elif not same and mid in t:
            new_id[mid] = following(mid)
    if not new_id:
        return []
    word = re.compile(r"(?<![\w-])(" + "|".join(map(re.escape, sorted(new_id, key=len, reverse=True))) + r")(?!\w)")
    touched = run(root, "diff", "--name-only", "--no-renames", "--diff-filter=AM", "-z", base, mine, "--", "docs").stdout.decode("utf-8", "surrogateescape").split("\0")
    todo: list[tuple[str, str, bytes]] = []
    for rel in (x for x in touched if x.endswith((".md", ".yaml", ".yml")) or x == _KB_LOG):
        data = _blob(root, f"{mine}:{rel}")                  # what is committed - never what a save left out of the repository
        if data is None:
            continue
        text = data.decode("utf-8", "surrogateescape")
        keep = ""
        if rel == _KB_LOG:                                    # only the lines we added
            old = (_blob(root, f"{base}:{rel}") or b"").decode("utf-8", "surrogateescape")
            if not text.startswith(old):
                continue
            keep, text = old, text[len(old):]
        fresh = keep + word.sub(lambda m: new_id[m.group(1)], text)
        target = rel
        if rel in ours_new and ours_new[rel][0] in new_id:
            folder, _s, name = rel.rpartition("/")
            target = f"{folder}/{name.replace(ours_new[rel][0], new_id[ours_new[rel][0]], 1)}"
        if fresh != keep + text or target != rel:
            if rel == _KB_LOG and rel in unsaved:
                raise _busy_error()
            if rel in unsaved or passes_link(root, root / rel) or passes_link(root, root / target):
                raise RepositoryError(f"{rel} needs a new number, because a teammate used the same one first, but it holds changes that were "
                                      "not saved (a save leaves out what looks like a password). Take that out of the file, then sync again.",
                                      "file_in_the_way", files=[rel])
            if target != rel and os.path.lexists(root / target):
                raise RepositoryError(f"{rel} needs a new number, because a teammate used the same one first, but there is a file {target} "
                                      "already that is not in the repository. Rename or move that one, then sync again.", "file_in_the_way", files=[target])
            todo.append((rel, target, fresh.encode("utf-8", "surrogateescape")))
    for rel, target, data in todo:
        atomic_write(root / target, data, root=root)
        if target != rel:
            (root / rel).unlink()
    commit_paths(root, [p for rel, target, _d in todo for p in (rel, target)],
                 "project: new numbers for " + ", ".join(new_id) + " (a teammate used them first)")
    return sorted(new_id.items())


def in_the_way(root: Path, theirs: str) -> list[str]:
    """Files on this computer git does not track here (ignored, or left out of a save) at a place where the team has one. git treats an
    ignored file as expendable and would overwrite it, and an aborted merge would then delete it."""
    mine = head(root)
    if mine is None:
        return []
    tracked = set(run(root, "ls-files", "-z").stdout.decode("utf-8", "surrogateescape").split("\0"))
    added = run(root, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z", mine, theirs).stdout.decode("utf-8", "surrogateescape").split("\0")
    base = out(root, "merge-base", mine, theirs, check=False)
    if _OID.match(base):                                      # we stopped tracking it on purpose and they left it alone: the merge writes nothing
        same = set(added) - set(run(root, "diff", "--name-only", "--no-renames", "-z", base, theirs).stdout.decode("utf-8", "surrogateescape").split("\0"))
        added = [x for x in added if x not in same]
    found: list[str] = []
    folders: dict[str, bool] = {}                             # a folder of theirs -> a file of ours stands there
    for rel in (x for x in added if x and x not in tracked):
        p = root / rel
        up = ""
        for part in rel.split("/")[:-1]:
            up = f"{up}/{part}" if up else part
            if up not in folders:
                folders[up] = up not in tracked and (is_link(root / up) or (os.path.lexists(root / up) and not (root / up).is_dir()))
            if folders[up]:
                found.append(up)
                break
        else:
            if not os.path.lexists(p):
                continue
            if not is_link(p) and p.is_dir():                 # our folder where they have a file: only what git does not hold is in danger
                for at, dirs, names in os.walk(p):
                    sub = Path(at).relative_to(root).as_posix()
                    found += [x for x in (f"{sub}/{n}" for n in (*names, *(d for d in dirs if is_link(Path(at) / d)))) if x not in tracked][:50]
                    dirs[:] = [d for d in dirs if not is_link(Path(at) / d)]
            elif is_link(p) or p.stat().st_size > MAX_FILE_BYTES or p.read_bytes() != _blob(root, f"{theirs}:{rel}"):
                found.append(rel)
    return sorted(set(found))


def _merge_file(ours: bytes, base: bytes, theirs: bytes, how: str) -> Optional[bytes]:
    with tempfile.TemporaryDirectory(prefix="corvin-merge-") as td:
        names = []
        for n, data in (("ours", ours), ("base", base), ("theirs", theirs)):
            (Path(td) / n).write_bytes(data)
            names.append(str(Path(td) / n))
        r = subprocess.run(["git", *_TRANSPORT_ARGS, "merge-file", "-p", f"--{how}", *names], capture_output=True, timeout=_LOCAL_TIMEOUT,
                           env=_base_env(), cwd=td)
        return r.stdout if 0 <= r.returncode < 128 else None


def _merge_keys(base: Any, ours: Any, theirs: Any, rank: Callable[[str], int], key: str = "", lost: Optional[list[str]] = None) -> Any:
    """Three-way merge of a mapping by key. Both changed the same value: the stricter data class, otherwise the team's - and the key is
    named in *lost*, so the person is told."""
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    if isinstance(ours, dict) and isinstance(theirs, dict):
        b = base if isinstance(base, dict) else {}
        merged = {}
        for k in dict.fromkeys([*theirs, *ours]):
            v = _merge_keys(b.get(k), ours.get(k), theirs.get(k), rank, str(k), lost)
            if v is not None:
                merged[k] = v
        return merged
    if key == "classification":
        return max((x for x in (ours, theirs) if isinstance(x, str)), key=rank, default=theirs)
    if lost is not None:
        lost.append(key)
    return theirs


def _usable_manifest(data: Optional[bytes], project_id: str) -> Optional[dict[str, Any]]:
    """A ``project.yaml`` of a teammate this computer can go on working with: valid, this project. A tenant name is dropped."""
    if data is None:
        return None
    try:
        man = manifest.parse(data.decode("utf-8-sig"))
    except (manifest.ManifestError, UnicodeError):
        return None
    return {k: v for k, v in man.items() if k != "tenant"} if man.get("id") == project_id else None


def _other_id(data: bytes, project_id: str) -> Optional[str]:
    try:
        pid = manifest.parse(data.decode("utf-8-sig"))["id"]
    except (manifest.ManifestError, UnicodeError):
        return None
    return pid if pid != project_id else None


def refuse_other_project(root: Path, theirs: str, project_id: str) -> None:
    """Two people added the same existing repository separately, so it is two projects. Said before anything is written here. (When the
    common ancestor already was this project, a teammate changed the id by mistake: the merge keeps ours.)"""
    mine, data = head(root), _blob(root, f"{theirs}:{manifest.FILE}")
    other = _other_id(data, project_id) if data is not None and mine is not None else None
    if not other:
        return
    base = out(root, "merge-base", mine, theirs, check=False)
    if not _OID.match(base) or _usable_manifest(_blob(root, f"{base}:{manifest.FILE}"), project_id) is None:
        raise RepositoryError(f"Your team's project in that repository is called '{other}', this one here was set up separately as "
                              f"'{project_id}'. Remove '{project_id}' from your list (its files stay) and use 'Join a project' with the same "
                              "address.", "other_id", other_id=other)


def _refuse_behind_links(root: Path, names: bytes) -> None:
    links = sorted(q for q in {q for p in names.decode("utf-8", "surrogateescape").split("\0") if p for q in parents_and_self(p)[:-1]} if is_link(root / q)
                   and not out(root, "ls-tree", "HEAD", "--", f":(top,literal){q}", check=False).startswith("120000"))      # a link of the repository's own: git knows it
    if links:
        raise RepositoryError("The repository holds files in " + ", ".join(links[:5]) + ", but on this computer a link stands there, so the team's "
                              "changes cannot be taken in. Put the folder back in its place, then sync again.", "linked_changes", files=links[:50])


def _settle(data: bytes, theirs: str, prefer: Optional[str]) -> Optional[bytes]:
    """After a rename git's "one side" of a conflict can itself be a half-merged file, with ``<<<<<<<< HEAD:old.md`` in it. Settle those
    places - known by the commit named in them, a document about git may quote markers - and keep everything around them."""
    end = rb"(?m)^(>{7,}) " + theirs.encode()
    for n in {len(m.group(1)) for m in re.finditer(end, data)}:
        block = rb"(?ms)^<{%d} HEAD[^\n]*\n(.*?)^={%d}\r?\n(.*?)^>{%d} " % (n, n, n) + theirs.encode() + rb"[^\n]*(?:\n|\Z)"
        if any(re.search(rb"(?m)^={%d}\r?$" % n, m.group(2)) for m in re.finditer(block, data)):
            return None                                       # a heading underlined just like git's separator: no guess
        data = re.sub(block, lambda m: m.group(1 if prefer == "mine" else 2), data)
    return None if re.search(end, data) else data


def merge(root: Path, theirs: str, *, project_id: str, prefer: Optional[str] = None) -> dict[str, Any]:
    """Take *theirs* in: ``{changed, regenerate, manifest_kept}``. What two people change in the same place is settled by rule where
    there is one (``project.yaml`` by key, Corvin's own files by keeping both); for the rest ``prefer`` (``mine`` | ``team``) decides
    the places in conflict. Without it the project is left exactly as it was and the files are named."""
    res: dict[str, Any] = {"changed": False, "regenerate": False, "manifest_kept": False, "team_wins": []}
    mine = head(root)
    if mine is not None and is_ancestor(root, theirs, mine):
        return res
    ours_yaml = _blob(root, f"HEAD:{manifest.FILE}") if mine else None
    theirs_man = _usable_manifest(_blob(root, f"{theirs}:{manifest.FILE}"), project_id)
    if mine is not None:
        # git would put a real folder with only the changed files in the link's place, and the next save would delete the others for everyone
        _refuse_behind_links(root, run(root, "diff", "--name-only", "--no-renames", "-z", mine, theirs).stdout)
    blocked = in_the_way(root, theirs)
    if blocked:
        raise RepositoryError("The team has a file where you have one of your own that is not in the repository: " + ", ".join(blocked[:5])
                              + (" ..." if len(blocked) > 5 else "") + ". Yours was not touched. Rename or move it, then sync again.",
                              "file_in_the_way", files=blocked[:50])
    res["changed"] = True
    note = root / ".git" / _OWN_MERGE
    note.write_text(theirs + "\n", encoding="ascii")
    try:
        return _merge(root, mine, theirs, theirs_man, ours_yaml, project_id, prefer, res)
    finally:
        if not (root / ".git" / "MERGE_HEAD").exists():
            note.unlink(missing_ok=True)


#: names the commit Corvin is merging right now: a merge the console could not finish (a restart) is Corvin's to undo, not the user's
_OWN_MERGE = "corvin-merge"


def undo_interrupted_merge(root: Path) -> None:
    """Undo a merge of ours that was cut off - unless somebody has worked on it since: then it is theirs to finish."""
    note, g = root / ".git" / _OWN_MERGE, root / ".git"
    if not note.exists():
        return
    if (g / "MERGE_HEAD").exists():
        if note.read_text(encoding="ascii", errors="replace").strip() != (g / "MERGE_HEAD").read_text(encoding="ascii", errors="replace").strip():
            return
        # git writes MERGE_HEAD after the files, _merge touches the note after everything it writes. Only what the merge touched, and what
        # somebody staged since, would be lost; other files git leaves alone
        last = max(note.stat().st_mtime, (g / "MERGE_HEAD").stat().st_mtime) + 2.0
        theirs = (g / "MERGE_HEAD").read_text(encoding="ascii", errors="replace").strip()
        names = [run(root, "diff", *a, "--name-only", "--no-renames", "-z", check=False).stdout.decode("utf-8", "surrogateescape").split("\0")
                 for a in ((f"HEAD...{theirs}",), ("--cached", "HEAD"))]
        there = set(run(root, "ls-tree", "-r", "--name-only", "-z", theirs, check=False).stdout.decode("utf-8", "surrogateescape").split("\0"))
        for rel in {x for part in names for x in part if x}:
            p = root / rel
            if not os.path.lexists(p):                        # gone although the team has it: somebody settled it by deleting it
                if rel not in there or not p.parent.is_dir():
                    continue
                p = p.parent
            if max(p.lstat().st_mtime, p.lstat().st_ctime) > last:
                return
        run(root, "merge", "--abort", check=False)
    if not (g / "MERGE_HEAD").exists():
        note.unlink(missing_ok=True)


def _merge(root: Path, mine: Optional[str], theirs: str, theirs_man: Optional[dict[str, Any]], ours_yaml: Optional[bytes], project_id: str,
           prefer: Optional[str], res: dict[str, Any]) -> dict[str, Any]:
    if theirs_man is not None and (mine is None or is_ancestor(root, mine, theirs)):
        r = run(root, "merge", "-q", "--ff-only", "--no-verify", theirs, check=False, timeout=TRANSPORT_TIMEOUT)
    else:
        # a file stays in the folder it was put in, also when the other side renamed that folder: git's guess would be a "conflict" in a place
        # neither of the two ever saw
        r = run(root, "-c", "merge.directoryRenames=false", "-c", "merge.conflictStyle=merge", "merge", "-q", "--no-ff", "--no-commit", "--no-verify", theirs, check=False, timeout=TRANSPORT_TIMEOUT)
    if not (root / ".git" / "MERGE_HEAD").exists():
        if r.returncode == 0:
            return res
        err = r.stderr.decode("utf-8", "replace")
        if "unrelated histories" in err:
            raise RepositoryError("That repository already holds a different project. Use an empty repository, or join that project instead.",
                                  "other_project")
        if "would be overwritten" in err:
            names = [ln.strip() for ln in err.splitlines() if ln.startswith("\t")]
            raise RepositoryError("A file here is in the way of a teammate's and is not saved: " + ", ".join(names[:5]) + ". Move it away or "
                                  "save it under another name, then sync again.", "file_in_the_way", files=names[:50])
        if _locked(r):
            raise _busy_error(r.stderr)
        if "stash failed" in err:                             # git cannot look behind a link that stands where it holds files
            _refuse_behind_links(root, run(root, "ls-files", "-z").stdout)
            raise _busy_error()
        raise RepositoryError(f"The team's changes could not be merged: {_said(r.stderr)}", "git_failed")
    note = root / ".git" / _OWN_MERGE
    try:
        os.utime(note)
        open_: list[str] = []
        rows: dict[str, dict[int, tuple[str, str]]] = {}
        for rec in run(root, "ls-files", "-u", "-z").stdout.decode("utf-8", "surrogateescape").split("\0"):
            if rec:
                meta, _t, rel = rec.partition("\t")
                mode, oid, stage = meta.split(" ")
                rows.setdefault(rel, {})[int(stage)] = (mode, oid)
        both = [rel.rpartition("~")[0] for rel in rows if rel.rpartition("~")[2] in ("HEAD", theirs)
                and not any(_blob(root, f"{c}:{rel}") is not None for c in (mine, theirs))]
        if both:                                              # git's name for the file of one side where the other has a folder
            raise RepositoryError("One of you has a folder and the other a file with the same name: " + ", ".join(sorted(both)[:5])
                                  + ". Your files are as they were. Rename yours, then sync again.", "file_in_the_way", files=sorted(both)[:50])
        for rel, st in rows.items():
            side = {n: _blob(root, oid) for n, (_m, oid) in st.items()}
            for n, commit in ((2, mine), (3, theirs)):
                if side.get(n) is not None:
                    # renamed to two names: each name keeps the words of the one who chose it
                    whole = _settle(side[n], theirs, prefer if 2 in side and 3 in side else "mine" if n == 2 else "team")
                    side[n] = whole if whole is not None else _blob(root, f"{commit}:{rel}") or side[n]
            plain = all(m in ("100644", "100755") for m, _o in st.values()) and not passes_link(root, root / rel)
            done: Optional[bytes] = None
            remove = False
            if not plain:
                if prefer in ("mine", "team") and not passes_link(root, (root / rel).parent):      # a link or a submodule: one side's, whole
                    mode, oid = st.get(2 if prefer == "mine" else 3, ("", ""))
                    run(root, "rm", "-q", "-f", "--cached", "--", f":(top,literal){rel}")
                    if is_link(root / rel) or (root / rel).is_file():
                        (root / rel).unlink()
                    if oid:
                        run(root, "update-index", "--add", "--cacheinfo", mode, oid, rel)
                        if mode != "160000":
                            run(root, "checkout-index", "-f", "--", rel)
                    continue
            elif rel == manifest.FILE:
                b, o = _usable_manifest(side.get(1), project_id), _usable_manifest(side.get(2), project_id)
                if o is not None and theirs_man is not None:
                    done = manifest.encoded(_merge_keys(b or {}, o, theirs_man, manifest.CLASSES.index, lost=res["team_wins"]))
                    res["regenerate"] = True
                else:
                    done = side.get(2)
            elif rel == _MEMBERS and 2 in side and 3 in side and _merge_members(side.get(1), side[2], side[3]) is not None:
                done = _merge_members(side.get(1), side[2], side[3])
            elif rel in _KEEP_BOTH and 2 in side and 3 in side:
                done = _merge_file(side[2], side.get(1) or b"", side[3], "union")
                res["regenerate"] = True
            elif prefer in ("mine", "team"):
                want = 2 if prefer == "mine" else 3
                if 2 in side and 3 in side:
                    done = _merge_file(side[2], side.get(1) or b"", side[3], "ours" if prefer == "mine" else "theirs")
                    done = side[want] if done is None else done             # a binary file: the whole file of that side
                elif want in side or 1 not in side:            # no common version: nobody deleted it, so it is never removed
                    done = side.get(want, next(iter(side.values())))
                else:
                    remove = True
            if done is not None:
                atomic_write(root / rel, done, root=root, mode=0o755 if st.get(2, st.get(3, ("", "")))[0] == "100755" else 0o644)
                run(root, "add", "--", f":(top,literal){rel}")
                os.utime(note)
            elif remove:
                run(root, "rm", "-q", "-f", "--", f":(top,literal){rel}")
            else:
                open_.append(rel)
        if open_:
            raise RepositoryError("You and a teammate changed the same place in: " + ", ".join(sorted(open_)[:5]) + (" ..." if len(open_) > 5 else "")
                                  + ". Your files are as they were. Choose whose version of these places counts; the other one stays in the history.",
                                  "merge_conflict", files=sorted(open_)[:50])
        if theirs_man is None and ours_yaml is not None:
            atomic_write(root / manifest.FILE, ours_yaml, root=root)
            run(root, "add", "--", manifest.FILE)
            res["manifest_kept"] = True
        run(root, "commit", "-q", "--no-verify", "--allow-empty", "-m", "project: merge the team's changes")
        return res
    except BaseException:
        run(root, "merge", "--abort", check=False)
        raise


def clone(url: str, br: Optional[str], dest: Path) -> None:
    """Clone into *dest* (absent). No submodules, no hooks, no LFS download; a failed clone leaves nothing."""
    url, host = parse_remote(url)
    args = ["git", *_TRANSPORT_ARGS, "clone", "-q", "--no-recurse-submodules", "--template=", *(["--branch", check_branch(br)] if br else []),
            "--", url, str(dest)]
    try:
        r = subprocess.run(args, capture_output=True, timeout=TRANSPORT_TIMEOUT, env=_transport_env(), cwd=str(dest.parent))
    except subprocess.TimeoutExpired:
        shutil.rmtree(dest, ignore_errors=True)
        raise RepositoryError(f"{host} did not finish in time; try again.", "remote_unreachable") from None
    if r.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        if br and b"remote branch" in r.stderr.lower():
            raise RepositoryError(f"The repository has no branch '{br}'.", "branch_invalid")
        raise _explain(r.stderr, host)
    changes.forget_repo_cache()
    try:
        _pick_branch(dest, asked=br is not None)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise


def _pick_branch(dest: Path, *, asked: bool) -> None:
    """The server's default branch can be empty or not the one the project is on (``main`` there, ``master`` here): take the branch with the
    project. An empty repository is a refusal - a project made from it would be a different one than the owner's."""
    heads = [x for x in out(dest, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/remotes/origin", check=False).split() if x != "HEAD"]
    if not heads:
        raise RepositoryError("The repository is still empty. Ask the person who shared it to click 'Sync with team' once, then join.", "remote_empty")
    if asked or (head(dest) and _blob(dest, f"HEAD:{manifest.FILE}") is not None):
        return
    having = [b for b in heads if _blob(dest, f"refs/remotes/origin/{b}:{manifest.FILE}") is not None]
    pick = having if len(having) == 1 else heads if len(heads) == 1 else []
    if pick:
        if out(dest, "symbolic-ref", "-q", "--short", "HEAD", check=False) != pick[0] or not head(dest):
            run(dest, "checkout", "-q", "-B", check_branch(pick[0]), f"refs/remotes/origin/{pick[0]}")
    elif having or not head(dest):
        raise RepositoryError("The project could be on one of several branches: " + ", ".join((having or heads)[:5]) + ". Ask for the project "
                              "file; it names the right one.", "branch_invalid")


def backup_name() -> str:
    return "docs-git-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
