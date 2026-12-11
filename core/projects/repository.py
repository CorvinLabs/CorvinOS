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
_HOST = r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252}[A-Za-z0-9])?|\[[0-9A-Fa-f:.]+\])"
_URL = re.compile(r"^(https?|ssh)://(?:([A-Za-z0-9._-]{1,64})@)?(" + _HOST + r")(?::(\d{1,5}))?(/[^\s\x00-\x1f\\]*)$")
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
    if len(s) <= 500:
        if re.match(r"^[a-z]+://[^/@\s]*:[^/@\s]*@", s):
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
    """Whether two addresses name the same repository (https and ssh spelling, with or without ``.git``)."""
    def key(u: str) -> Optional[tuple[str, str]]:
        m = _URL.match(u)
        if m:
            host, path = m.group(3), m.group(5)
        else:
            m = _SCP.match(u)
            if not m:
                return None
            host, path = m.group(2), m.group(3)
        return host.lower(), re.sub(r"\.git$", "", path.strip("/")).lower()
    ka, kb = key(a), key(b)
    return ka is not None and ka == kb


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
    r = subprocess.run(["git", "-C", str(repo), "-c", "core.quotepath=false", "-c", f"user.name={name}", "-c", f"user.email={mail}",
                        *changes.neutral_git_args(repo), *args], input=stdin, capture_output=True, timeout=timeout, env=env)
    if check and r.returncode != 0:
        raise RepositoryError(f"git {args[0]} failed: {r.stderr.decode('utf-8', 'replace').strip()[:200]}", "git_failed")
    return r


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


def set_remote(root: Path, url: str) -> None:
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


def commit_all(root: Path, message: str, *, leave_out: list[str]) -> Optional[str]:
    """Commit everything except ``leave_out`` - also when the user had staged one of those. None when there is nothing to commit; a
    failure leaves the index as it was."""
    index = root / ".git" / "index"
    saved = index.read_bytes() if index.exists() else None
    try:
        run(root, "add", "-A", "--", ".", *[f":(top,exclude,literal){p.rstrip('/')}" for p in leave_out])
        staged = {x for x in run(root, "diff", "--cached", "--name-only", "--no-renames", "-z").stdout.decode("utf-8", "surrogateescape").split("\0") if x}
        out_staged = [p for p in leave_out if p.rstrip("/") in staged]
        if out_staged:
            spec = [f":(top,literal){p.rstrip('/')}" for p in out_staged]
            run(root, *(("reset", "-q", "--") if head(root) else ("rm", "-q", "-f", "--cached", "--")), *spec)
        if run(root, "diff", "--cached", "--quiet", check=False).returncode == 0:
            return None
        run(root, "commit", "-q", "--no-verify", "-m", message)
    except BaseException:
        if saved is not None:
            index.write_bytes(saved)
        raise
    return head(root)


def commit_paths(root: Path, paths: list[str], message: str) -> Optional[str]:
    """Commit exactly ``paths``; whatever the user has staged or changed elsewhere stays as it is."""
    changed = set(changed_paths(root))
    todo = [p for p in dict.fromkeys(paths) if p in changed]
    if not todo:
        return None
    spec = [f":(top,literal){p}" for p in todo]
    run(root, "add", "-A", "--", *spec)
    run(root, "commit", "-q", "--no-verify", "--only", "-m", message, "--", *spec)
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


def renumber_ours(root: Path, theirs: str) -> list[tuple[str, str]]:
    """Two people numbered new entries at the same time. Ours are not uploaded yet, so ours get the next free number - the file, its
    id and every mention of it in what we changed - BEFORE the merge. Afterwards nobody could tell whose ``epic: E-002`` is meant."""
    mine = head(root)
    base = out(root, "merge-base", mine, theirs, check=False) if mine else ""
    if not _OID.match(base):
        return []
    ours_new, theirs_new = _entries_added(root, base, mine), _entries_added(root, base, theirs)
    taken = {i: u for i, u in theirs_new.values()}
    clash = sorted((i, rel) for rel, (i, u) in ours_new.items() if taken.get(i, u) != u)
    if not clash:
        return []
    names = out(root, "ls-tree", "-r", "--name-only", "-z", mine, "--", "docs").split("\0") + out(root, "ls-tree", "-r", "--name-only", "-z", theirs, "--", "docs").split("\0")
    used: dict[str, int] = {}
    for word in [*(n.rsplit("/", 1)[-1] for n in names), *taken, *(i for i, _u in ours_new.values())]:
        m = re.match(r"([A-Z]+)-(\d+)", word)
        if m:
            used[m.group(1)] = max(used.get(m.group(1), 0), int(m.group(2)))
    new_id: dict[str, str] = {}
    for old, _rel in clash:
        kind, num = old.split("-")
        used[kind] += 1
        new_id[old] = f"{kind}-{used[kind]:0{len(num)}d}"
    word = re.compile(r"(?<![\w-])(" + "|".join(map(re.escape, new_id)) + r")(?!\w)")
    touched = run(root, "diff", "--name-only", "--no-renames", "--diff-filter=AM", "-z", base, mine, "--", "docs").stdout.decode("utf-8", "surrogateescape").split("\0")
    paths: list[str] = []
    for rel in (x for x in touched if x.endswith((".md", ".yaml", ".yml"))):
        p = root / rel
        if passes_link(root, p) or not p.is_file():
            continue
        text = p.read_bytes().decode("utf-8", "surrogateescape")
        fresh = word.sub(lambda m: new_id[m.group(1)], text)
        target = rel
        if rel in ours_new and ours_new[rel][0] in new_id:
            folder, _s, name = rel.rpartition("/")
            target = f"{folder}/{name.replace(ours_new[rel][0], new_id[ours_new[rel][0]], 1)}"
        if fresh != text or target != rel:
            atomic_write(root / target, fresh.encode("utf-8", "surrogateescape"), root=root)
            paths.append(target)
            if target != rel:
                p.unlink()
                paths.append(rel)
    commit_paths(root, paths, "project: new numbers for " + ", ".join(new_id) + " (a teammate used them first)")
    return sorted(new_id.items())


def _merge_file(ours: bytes, base: bytes, theirs: bytes, how: str) -> Optional[bytes]:
    with tempfile.TemporaryDirectory(prefix="corvin-merge-") as td:
        names = []
        for n, data in (("ours", ours), ("base", base), ("theirs", theirs)):
            (Path(td) / n).write_bytes(data)
            names.append(str(Path(td) / n))
        r = subprocess.run(["git", *_TRANSPORT_ARGS, "merge-file", "-p", f"--{how}", *names], capture_output=True, timeout=_LOCAL_TIMEOUT,
                           env=_base_env(), cwd=td)
        return r.stdout if 0 <= r.returncode < 128 else None


def _merge_keys(base: Any, ours: Any, theirs: Any, rank: Callable[[str], int], key: str = "") -> Any:
    """Three-way merge of a mapping by key. Both changed the same value: the stricter data class, otherwise the team's."""
    if ours == theirs or theirs == base:
        return ours
    if ours == base:
        return theirs
    if isinstance(ours, dict) and isinstance(theirs, dict):
        b = base if isinstance(base, dict) else {}
        merged = {}
        for k in dict.fromkeys([*theirs, *ours]):
            v = _merge_keys(b.get(k), ours.get(k), theirs.get(k), rank, str(k))
            if v is not None:
                merged[k] = v
        return merged
    if key == "classification":
        return max((x for x in (ours, theirs) if isinstance(x, str)), key=rank, default=theirs)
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


def merge(root: Path, theirs: str, *, project_id: str, prefer: Optional[str] = None) -> dict[str, Any]:
    """Take *theirs* in: ``{changed, regenerate, manifest_kept}``. What two people change in the same place is settled by rule where
    there is one (``project.yaml`` by key, Corvin's own files by keeping both); for the rest ``prefer`` (``mine`` | ``team``) decides
    the places in conflict. Without it the project is left exactly as it was and the files are named."""
    res: dict[str, Any] = {"changed": False, "regenerate": False, "manifest_kept": False}
    mine = head(root)
    if mine is not None and is_ancestor(root, theirs, mine):
        return res
    ours_yaml = _blob(root, f"HEAD:{manifest.FILE}") if mine else None
    theirs_man = _usable_manifest(_blob(root, f"{theirs}:{manifest.FILE}"), project_id)
    res["changed"] = True
    if theirs_man is not None and (mine is None or is_ancestor(root, mine, theirs)):
        r = run(root, "merge", "-q", "--ff-only", "--no-verify", theirs, check=False, timeout=TRANSPORT_TIMEOUT)
    else:
        r = run(root, "merge", "-q", "--no-ff", "--no-commit", "--no-verify", theirs, check=False, timeout=TRANSPORT_TIMEOUT)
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
        raise RepositoryError(f"The team's changes could not be merged: {err.strip()[:200]}", "git_failed")
    try:
        open_: list[str] = []
        rows: dict[str, dict[int, tuple[str, str]]] = {}
        for rec in run(root, "ls-files", "-u", "-z").stdout.decode("utf-8", "surrogateescape").split("\0"):
            if rec:
                meta, _t, rel = rec.partition("\t")
                mode, oid, stage = meta.split(" ")
                rows.setdefault(rel, {})[int(stage)] = (mode, oid)
        for rel, st in rows.items():
            side = {n: _blob(root, oid) for n, (_m, oid) in st.items()}
            plain = all(m in ("100644", "100755") for m, _o in st.values()) and not passes_link(root, root / rel)
            done: Optional[bytes] = None
            remove = False
            if not plain:
                pass
            elif rel == manifest.FILE:
                b, o = _usable_manifest(side.get(1), project_id), _usable_manifest(side.get(2), project_id)
                if o is not None and theirs_man is not None:
                    done = manifest.encoded(_merge_keys(b or {}, o, theirs_man, manifest.CLASSES.index))
                    res["regenerate"] = True
                else:
                    done = side.get(2)
            elif rel in _KEEP_BOTH and 2 in side and 3 in side:
                done = _merge_file(side[2], side.get(1) or b"", side[3], "union")
                res["regenerate"] = True
            elif prefer in ("mine", "team"):
                want = 2 if prefer == "mine" else 3
                if 2 in side and 3 in side:
                    done = _merge_file(side[2], side.get(1) or b"", side[3], "ours" if prefer == "mine" else "theirs")
                    done = side[want] if done is None else done             # a binary file: the whole file of that side
                elif want in side:
                    done = side[want]
                else:
                    remove = True
            if done is not None:
                atomic_write(root / rel, done, root=root, mode=0o755 if st.get(2, st.get(3, ("", "")))[0] == "100755" else 0o644)
                run(root, "add", "--", f":(top,literal){rel}")
            elif remove:
                run(root, "rm", "-q", "-f", "--", f":(top,literal){rel}")
            else:
                open_.append(rel)
        if open_:
            raise RepositoryError("You and a teammate changed the same place in: " + ", ".join(sorted(open_)[:5]) + (" ..." if len(open_) > 5 else "")
                                  + ". Nothing was changed here. Choose whose version of these places counts; the other one stays in the history.",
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


def backup_name() -> str:
    return "docs-git-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
