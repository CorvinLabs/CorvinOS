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
from typing import Optional

from . import changes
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
    """Commit everything except ``leave_out``; None when there is nothing to commit."""
    run(root, "add", "-A", "--", ".", *[f":(top,exclude,literal){p}" for p in leave_out])
    if run(root, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return None
    run(root, "commit", "-q", "--no-verify", "-m", message)
    return head(root)


def commit_paths(root: Path, paths: list[str], message: str) -> Optional[str]:
    """Commit exactly ``paths``; whatever the user has staged or changed elsewhere stays as it is."""
    todo = [p for p in dict.fromkeys(paths) if p in set(changed_paths(root))]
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
                   "-c", "submodule.recurse=false", "-c", "http.followRedirects=initial")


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
    if "not found" in t or "does not exist" in t or "does not appear to be a git repository" in t:
        return RepositoryError(f"There is no such repository on {host}, or this computer may not see it. Check the address, and that you "
                               "were invited; sign in with git once if it is private (for GitHub: `gh auth login`).", "remote_not_found")
    return RepositoryError(f"The repository on {host} did not answer as expected: "
                           f"{stderr.decode('utf-8', 'replace').strip().splitlines()[-1][:160] if stderr.strip() else 'no message'}", "remote_failed")


def _transport(root: Path, host: str, *args: str) -> bytes:
    """Run ``git <args>`` in a throw-away git directory that borrows the project's object store (module docstring)."""
    with tempfile.TemporaryDirectory(prefix="corvin-sync-") as td:
        subprocess.run(["git", *_TRANSPORT_ARGS, "init", "-q", "--bare", "--template=", td], capture_output=True, timeout=_LOCAL_TIMEOUT, env=_base_env(), check=True)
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
    _transport(root, host, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--", url, f"+refs/heads/{br}:refs/heads/in")
    if not _OID.match(rows[0]):
        raise RepositoryError(f"The repository on {host} did not answer as expected.", "remote_failed")
    return rows[0]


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


def merge(root: Path, theirs: str) -> bool:
    """Take *theirs* in. True when something changed. A conflict leaves the project exactly as it was and names the files."""
    mine = head(root)
    if mine is not None and is_ancestor(root, theirs, mine):
        return False
    r = run(root, "merge", "-q", "--no-verify", "--no-edit", "-m", "project: merge the team's changes", theirs, check=False, timeout=TRANSPORT_TIMEOUT)
    if r.returncode == 0:
        return True
    files = [x for x in out(root, "diff", "--name-only", "--diff-filter=U", "-z", check=False).split("\0") if x]
    started = (root / ".git" / "MERGE_HEAD").exists()
    if started:
        run(root, "merge", "--abort", check=False)
    if files:
        raise RepositoryError("You and a teammate changed the same lines in: " + ", ".join(files[:5]) + (" ..." if len(files) > 5 else "")
                              + ". Nothing was changed here. Ask the assistant in a chat with this project to merge origin, or merge it in "
                              "your terminal.", "merge_conflict", files=files[:50])
    if b"unrelated histories" in r.stderr:
        raise RepositoryError("That repository already holds a different project. Use an empty repository, or join that project instead.",
                              "other_project")
    raise RepositoryError(f"The team's changes could not be merged: {r.stderr.decode('utf-8', 'replace').strip()[:200]}", "git_failed")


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
