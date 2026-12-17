"""Read-only anchor index per knowledge base for IDE navigation, and the tenant's repo map.

For every row of a knowledge base's ``kb/graph/entities.jsonl`` the builder reads that entity's
frontmatter with the SAME rules as the console's document reader
(``routes/plugins_corvin_knowledge_api.load_document``: the resolved path must lie inside the KB, be a
``.md`` file of at most ``_DOC_MAX_BYTES``, YAML without aliases) and keeps only the anchor fields: ``paths``,
``docs``, ``commits``, ``renumbered_from`` (as ``former_ids``), a task's ``done_evidence``, the parent and the
``implements``/``depends_on``/``supersedes`` link targets. Nothing else - no body, no assignee, no member id -
enters the index. It is a projection of the same files as ``kb/graph`` (ADR-2206), not a second graph.

The index is cached in the tenant (``<tenant_home>/global/ide_nav/<kb_key>/anchors.json``, ``0o600``) and is
rebuilt only when a request carries a different ETag than the cached one - never on a timer. The ETag is derived
from the graph files' size and mtime (``kb index`` rewrites both on every run) and the stored repo map, never from
frontmatter. Every function here blocks (file reads, possibly a project ``kb index``): call it off the event loop.

The repo map (``<tenant_home>/global/ide_nav/repos.json``) names which repository a knowledge base governs, so an
IDE can anchor repo-relative paths. It holds no machine path and no credential; a change is audit-FIRST.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

log = logging.getLogger("corvin.console.kb_nav_index")

#: bump when the payload shape or the derivation changes: it is part of every ETag
BUILDER_VERSION = "nav2"
#: a payload above this is served without its anchor lists (``truncated: true``); a body that is STILL above it after
#: that is refused with 413 (remembered in the cache, so it is not rebuilt per request)
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024
#: the cache file holds the payload plus its ETag wrapper; the read limit covers anything ``_store`` writes
_CACHE_OVERHEAD_BYTES = 4096
#: at most this many entries per frontmatter list (paths, docs, commits, former ids, each relation); the rest is
#: dropped and counted in ``kb.capped``. Bounds the work of a crafted 512 KB list (55 000 entries).
MAX_LIST_ITEMS = 1000
#: a single served string (a path, a commit, a link target) longer than this is dropped and counted in ``kb.capped``
MAX_STRING_CHARS = 2048
_MAX_ABS_NUMBER = 10 ** 18
#: the repo map is a small configuration file
MAX_REPO_MAP_BYTES = 64 * 1024
MAX_REPOS = 64
MAX_REMOTES = 16

KB_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,27}\Z")
#: ADR-2351: the repo name of ``repo:<Repo>/...``
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_REPO_PREFIX_RE = re.compile(r"^repo:([A-Za-z0-9][A-Za-z0-9._-]{0,99})/")
_EVIDENCE_KEYS = ("call_site", "e2e_test", "commit", "repo")
_REL_KEYS = ("implements", "depends_on", "supersedes")
#: the repository the operator's own knowledge base governs (seeded for the operator tenant only)
OPERATOR_REPO = "CorvinOS"
CORVIN_KB = "corvin"


class NavStorageRefused(OSError):
    """The tenant's ``ide_nav`` folder (or a KB's folder in it) is a link: nothing is read or written there."""


class RepoMapInvalid(ValueError):
    """A repo map body that is refused (HTTP 422). The message never repeats a remote."""


# ── glob semantics (scripts/adr_graph.py ``_glob_match_any`` + two extensions) ────────────────────────────


def _split_repo(value: str) -> Tuple[Optional[str], str]:
    m = _REPO_PREFIX_RE.match(value)
    return (m.group(1), value[m.end():]) if m else (None, value)


def glob_match_any(rel: str, patterns: Iterable[str], *, anchor_repo: Optional[str] = None) -> bool:
    """Whether *rel* matches any pattern, with ``scripts/adr_graph.py`` ``_glob_match_any`` semantics
    (``fnmatch.fnmatch``; ``*`` crosses ``/``) plus two extensions:

    * a pattern ending in ``/`` names a folder and matches everything under it;
    * ``repo:<Repo>/`` selects the repository: a qualified pattern matches only a path of the same repository,
      an unqualified one only an unqualified path (the KB's anchor repository). ``repo:<anchor_repo>/`` counts
      as unqualified.

    Without either extension in play the result equals ``_glob_match_any`` (pinned by
    ``tests/test_kb_nav_glob_parity.py``)."""
    rel = rel.replace("\\", "/")
    r_repo, r_rest = _split_repo(rel)
    if anchor_repo is not None and r_repo == anchor_repo:
        r_repo = None
    for pattern in patterns:
        if not isinstance(pattern, str) or not pattern:
            continue
        p_repo, p_rest = _split_repo(pattern.replace("\\", "/"))
        if anchor_repo is not None and p_repo == anchor_repo:
            p_repo = None
        if p_repo != r_repo:
            continue
        if p_rest.endswith("/"):
            if r_rest.startswith(p_rest):
                return True
            continue
        if fnmatch.fnmatch(r_rest, p_rest):
            return True
    return False


# ── tenant storage ────────────────────────────────────────────────────────────────────────────────────────


def _tenant_home(tenant_id: str) -> Path:
    from core.paths.tenant import tenant_home  # noqa: PLC0415 - honours CORVIN_HOME, validates the id

    return tenant_home(tenant_id)


def nav_dir(tenant_id: str, *, create: bool = False) -> Path:
    """``<tenant_home>/global/ide_nav`` - refused when it is a link."""
    d = _tenant_home(tenant_id) / "global" / "ide_nav"
    if d.is_symlink():
        raise NavStorageRefused("the tenant's ide_nav folder is a link")
    if create:
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        if d.is_symlink():
            raise NavStorageRefused("the tenant's ide_nav folder is a link")
    return d


def _kb_dir(tenant_id: str, kb_key: str, *, create: bool = False) -> Path:
    if not KB_KEY_RE.match(kb_key):
        raise ValueError("invalid knowledge base key")
    d = nav_dir(tenant_id, create=create) / kb_key
    if d.is_symlink():
        raise NavStorageRefused("a knowledge base folder under ide_nav is a link")
    if create:
        d.mkdir(exist_ok=True, mode=0o700)
        if d.is_symlink():
            raise NavStorageRefused("a knowledge base folder under ide_nav is a link")
    return d


def _read_nofollow(path: Path, limit: int) -> Optional[bytes]:
    """The file's bytes, or None when it is absent, a link, unreadable or larger than *limit*."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            data = fh.read(limit + 1)
    except OSError:
        return None
    return data if len(data) <= limit else None


def _write_atomic(folder: Path, name: str, data: bytes, *, before_replace=None) -> Path:
    """``mkstemp`` in *folder*, ``0o600``, then ``os.replace`` onto *name* (which never follows a link at the
    target). ``before_replace()`` runs between the complete temp file and the replace; if it raises, the temp file
    is removed and the old file stays untouched."""
    fd, tmp = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=str(folder))
    try:
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if before_replace is not None:
            before_replace()
        target = folder / name
        os.replace(tmp, target)
        return target
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cached(tenant_id: str, kb_key: str) -> Optional[Dict[str, Any]]:
    """``{"etag": ..., "payload": {...}}`` of the stored index, or None (absent, a link, unreadable)."""
    try:
        d = _kb_dir(tenant_id, kb_key)
    except (NavStorageRefused, ValueError):
        return None
    raw = _read_nofollow(d / "anchors.json", MAX_PAYLOAD_BYTES + _CACHE_OVERHEAD_BYTES)
    if raw is None:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("etag"), str):
        return None
    if doc.get("too_large") is True:
        return doc
    if not isinstance(doc.get("payload"), dict):
        return None
    return doc


class PayloadTooLarge(ValueError):
    """Even without its anchor lists the index is above :data:`MAX_PAYLOAD_BYTES` (HTTP 413)."""


class GraphTooLargeForNav(ValueError):
    """``kb/graph/entities.jsonl`` is above the console's graph limit (HTTP 413; remembered for the ETag)."""


def _store(tenant_id: str, kb_key: str, etag_value: str, payload: Optional[Dict[str, Any]], *,
           too_large: Optional[str] = None) -> None:
    d = _kb_dir(tenant_id, kb_key, create=True)
    doc: Dict[str, Any] = ({"etag": etag_value, "too_large": True, "kind": too_large} if too_large
                           else {"etag": etag_value, "payload": payload})
    data = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_PAYLOAD_BYTES + _CACHE_OVERHEAD_BYTES:     # never write what cached() would refuse to read
        raise ValueError("anchor index larger than the cache read limit")
    _write_atomic(d, "anchors.json", data)


_LOCKS: Dict[Tuple[str, str], threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _build_lock(tenant_id: str, kb_key: str) -> threading.Lock:
    """One lock per (tenant, KB): concurrent requests build once."""
    with _LOCKS_GUARD:
        lock = _LOCKS.get((tenant_id, kb_key))
        if lock is None:
            lock = _LOCKS[(tenant_id, kb_key)] = threading.Lock()
        return lock


# ── repo map ──────────────────────────────────────────────────────────────────────────────────────────────


def _repo_map_bytes(tenant_id: str) -> bytes:
    """The stored repo map's raw bytes (b"" when none is stored or it cannot be read)."""
    try:
        d = nav_dir(tenant_id)
    except NavStorageRefused:
        return b""
    return _read_nofollow(d / "repos.json", MAX_REPO_MAP_BYTES) or b""


def _parse_stored_map(raw: bytes) -> Optional[List[Dict[str, Any]]]:
    if not raw:
        return None
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        log.warning("ide_nav repos.json is not readable JSON: ignored, the seeded map is served")
        return None
    repos = doc.get("repos") if isinstance(doc, dict) else None
    if not isinstance(repos, list):
        return None
    out = []
    dropped_remotes = 0
    for e in repos[:MAX_REPOS]:
        if not isinstance(e, dict) or not isinstance(e.get("name"), str) or not REPO_NAME_RE.match(e["name"]):
            continue
        remotes: List[str] = []
        raw_remotes = e.get("remotes") if isinstance(e.get("remotes"), list) else []
        for r in raw_remotes[:MAX_REMOTES]:
            try:
                n = normalise_remote(r)          # a hand-edited file is untrusted: credentials are never served
            except RepoMapInvalid:
                dropped_remotes += 1
                continue
            if n not in remotes:
                remotes.append(n)
        kb = e.get("kb") if isinstance(e.get("kb"), str) and KB_KEY_RE.match(e.get("kb")) else None
        out.append({"name": e["name"], "remotes": remotes, "kb": kb})
    if dropped_remotes:
        log.warning("ide_nav repos.json: %d stored remote(s) are not valid and were not served", dropped_remotes)
    return out


def _is_operator_tenant(tenant_id: str) -> bool:
    from . import kb_projection  # noqa: PLC0415

    return tenant_id == kb_projection.kb_tenant()


def _registered_projects(tenant_id: str) -> List[str]:
    from . import kb_projection  # noqa: PLC0415

    return [pid for pid, _docs in kb_projection.project_kbs(tenant_id)]


def _repo_prefixes(payload: Dict[str, Any]) -> List[str]:
    """Every ``repo:<Name>/`` named by a cached index (paths, docs, evidence), plus ``done_evidence.repo``."""
    seen: List[str] = []
    for ent in payload.get("entities") or []:
        if not isinstance(ent, dict):
            continue
        values: List[str] = list(ent.get("paths") or []) + list(ent.get("docs") or [])
        ev = ent.get("evidence")
        if isinstance(ev, dict):
            values.extend(v for v in (ev.get("call_site"), ev.get("e2e_test")) if isinstance(v, str))
            name = ev.get("repo")
            if isinstance(name, str) and REPO_NAME_RE.match(name) and name not in seen:
                seen.append(name)
        for v in values:
            if isinstance(v, str):
                r, _rest = _split_repo(v)
                if r and r not in seen:
                    seen.append(r)
    return seen


def repo_map(tenant_id: str) -> Dict[str, Any]:
    """The stored map (``stored: true``) or a default computed on the fly (``stored: false``; nothing is written and
    no index is built): ``CorvinOS -> corvin`` for the operator tenant, then every ``repo:<Name>/`` found in the
    anchor caches that already exist for this tenant, each mapped to the KB whose cache named it."""
    stored = _parse_stored_map(_repo_map_bytes(tenant_id))
    if stored is not None:
        return {"version": 1, "stored": True, "repos": stored}
    repos: List[Dict[str, Any]] = []
    names: set[str] = set()
    if _is_operator_tenant(tenant_id):
        repos.append({"name": OPERATOR_REPO, "remotes": [], "kb": CORVIN_KB})
        names.add(OPERATOR_REPO)
    keys = [CORVIN_KB] + sorted(_registered_projects(tenant_id))
    for key in keys:
        c = cached(tenant_id, key)
        if c is None or not isinstance(c.get("payload"), dict):
            continue
        for name in _repo_prefixes(c["payload"]):
            if name not in names and len(repos) < MAX_REPOS:
                repos.append({"name": name, "remotes": [], "kb": key})
                names.add(name)
    return {"version": 1, "stored": False, "repos": repos}


_SCHEME_RE = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*)://(?P<rest>.*)\Z", re.DOTALL)
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?\Z")
_SEG_RE = re.compile(r"^[A-Za-z0-9._~-]{1,100}\Z")


def normalise_remote(remote: str) -> str:
    """``host[:port]/owner/repo`` from a git remote: scheme and a trailing ``.git`` removed, host lower-cased. A remote
    with user information (``user@``, ``user:token@``, scp-style ``git@host:o/r``) is refused, never stored stripped."""
    if not isinstance(remote, str) or not remote or len(remote) > 300:
        raise RepoMapInvalid("a remote must be a non-empty text of at most 300 characters")
    if remote != remote.strip() or any(ord(c) < 0x20 or c == "\x7f" for c in remote):
        raise RepoMapInvalid("a remote must not carry surrounding whitespace or control characters")
    value = remote
    m = _SCHEME_RE.match(value)
    if m:
        if m.group("scheme").lower() not in ("https", "http", "ssh", "git"):
            raise RepoMapInvalid("a remote must use https, http, ssh or git, or be given as host/owner/repo")
        value = m.group("rest")
    if "@" in value:
        raise RepoMapInvalid("a remote must not carry user information or credentials; give it as host/owner/repo")
    if "?" in value or "#" in value:
        raise RepoMapInvalid("a remote must not carry a query or a fragment")
    value = value.rstrip("/")
    if value.endswith(".git"):
        value = value[:-4]
    parts = value.split("/")
    if len(parts) < 3:
        raise RepoMapInvalid("a remote must name a host, an owner and a repository")
    host, segs = parts[0].lower(), parts[1:]
    if not _HOST_RE.match(host) or not all(_SEG_RE.match(s) and s not in (".", "..") for s in segs):
        raise RepoMapInvalid("a remote must look like host[:port]/owner/repo")
    return "/".join([host] + segs)


def validate_repo_map(tenant_id: str, body: Any) -> List[Dict[str, Any]]:
    """The normalised entries of a PUT body, or :class:`RepoMapInvalid`."""
    repos = body.get("repos") if isinstance(body, dict) else None
    if not isinstance(repos, list):
        raise RepoMapInvalid("the body must be {\"repos\": [...]}")
    if len(repos) > MAX_REPOS:
        raise RepoMapInvalid(f"at most {MAX_REPOS} repositories")
    allowed_kbs: Optional[set[str]] = None
    out: List[Dict[str, Any]] = []
    names: set[str] = set()
    for i, e in enumerate(repos, start=1):
        if not isinstance(e, dict) or set(e) - {"name", "remotes", "kb"}:
            raise RepoMapInvalid(f"entry {i}: only name, remotes and kb are accepted")
        name = e.get("name")
        if not isinstance(name, str) or not REPO_NAME_RE.match(name):
            raise RepoMapInvalid(f"entry {i}: the name must match {REPO_NAME_RE.pattern}")
        if name in names:
            raise RepoMapInvalid(f"entry {i}: the name {name} appears twice")
        names.add(name)
        remotes_in = e.get("remotes", [])
        if not isinstance(remotes_in, list) or len(remotes_in) > MAX_REMOTES:
            raise RepoMapInvalid(f"entry {i}: remotes must be a list of at most {MAX_REMOTES}")
        remotes: List[str] = []
        for j, r in enumerate(remotes_in, start=1):
            try:
                n = normalise_remote(r)
            except RepoMapInvalid as exc:
                raise RepoMapInvalid(f"entry {i}, remote {j}: {exc}") from None
            if n not in remotes:
                remotes.append(n)
        kb = e.get("kb")
        if kb is not None:
            if not isinstance(kb, str) or not KB_KEY_RE.match(kb):
                raise RepoMapInvalid(f"entry {i}: kb must be 'corvin' or a project id")
            if kb != CORVIN_KB:
                if allowed_kbs is None:
                    allowed_kbs = set(_registered_projects(tenant_id))
                if kb not in allowed_kbs:
                    raise RepoMapInvalid(f"entry {i}: kb is not a knowledge base of this tenant")
        out.append({"name": name, "remotes": remotes, "kb": kb})
    return out


def store_repo_map(tenant_id: str, body: Any) -> Dict[str, Any]:
    """Validate, then write the map AUDIT-FIRST: the complete temp file exists, the ``kb.nav_repo_map_changed``
    record must commit (``strict=True``; otherwise :class:`audit.AuditWriteFailed`, HTTP 503), and only then the
    file is replaced. A refused record leaves the old file untouched."""
    repos = validate_repo_map(tenant_id, body)
    doc = {"version": 1, "repos": repos}
    data = json.dumps(doc, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    if len(data) > MAX_REPO_MAP_BYTES:          # GET reads at most this much: never store a map it would ignore
        raise RepoMapInvalid(f"the repo map is {len(data)} bytes; at most {MAX_REPO_MAP_BYTES} are accepted")
    d = nav_dir(tenant_id, create=True)

    def _record() -> None:
        from . import audit  # noqa: PLC0415

        audit.nav_repo_map_changed(tenant_id=tenant_id, entries=len(repos), outcome="replaced")

    _write_atomic(d, "repos.json", data, before_replace=_record)
    return {"version": 1, "stored": True, "repos": repos}


def _anchor_repo(tenant_id: str, kb_key: str, map_bytes: bytes) -> Optional[str]:
    """The repo-map name whose ``kb`` is this KB (the first such entry of the stored map), or null. Without a stored
    map only the seeded ``CorvinOS -> corvin`` of the operator tenant anchors: a name seeded from a ``repo:``
    prefix is a repository the KB REFERS to, never the one its unqualified paths are relative to."""
    stored = _parse_stored_map(map_bytes)
    if stored is not None:
        for e in stored:
            if e.get("kb") == kb_key:
                return e["name"]
        return None
    if kb_key == CORVIN_KB and _is_operator_tenant(tenant_id):
        return OPERATOR_REPO
    return None


# ── the index ─────────────────────────────────────────────────────────────────────────────────────────────


def etag(repo: Path, kb_key: str, repo_map_bytes: bytes) -> str:
    """``"<BUILDER_VERSION>-" + 16 hex`` (today ``"nav2-..."``) of sha256(builder version, kb key, size + mtime_ns of entities.jsonl and
    relations.jsonl, sha256 of the stored repo map). Never reads frontmatter."""
    h = hashlib.sha256()
    h.update(BUILDER_VERSION.encode())
    h.update(b"\0" + kb_key.encode())
    for name in ("entities.jsonl", "relations.jsonl"):
        try:
            st = (Path(repo) / "kb" / "graph" / name).stat()
            stamp = f"{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            stamp = "-"
        h.update(b"\0" + name.encode() + b"=" + stamp.encode())
    h.update(b"\0" + hashlib.sha256(repo_map_bytes or b"").hexdigest().encode())
    return f'"{BUILDER_VERSION}-{h.hexdigest()[:16]}"'


_ABS_RE = re.compile(r"^(?:[/\\~]|[A-Za-z]:[/\\])")
#: the rest after ``repo:<Repo>/`` must itself be a plain relative path: no leading ``/``, ``\``, ``~`` or drive, and no
#: NUL, ``:`` or ``\`` anywhere - otherwise an IDE turns ``repo:X///host/share/x`` or ``repo:X/C:/x`` into a UNC or
#: drive path
_BAD_REPO_REST_RE = re.compile(r"^(?:[/\\~]|[A-Za-z]:)|[\x00:\\]")


def _path_refused(s: str) -> bool:
    """Whether a served path value is refused: an absolute machine path, or a ``repo:<Repo>/`` value whose rest is
    not a plain relative path."""
    if _ABS_RE.match(s):
        return True
    m = _REPO_PREFIX_RE.match(s)
    if m is None:
        return s.lower().startswith("repo:")   # "repo:" without a valid <Repo>/ (e.g. repo:\\host\x): never served
    return bool(_BAD_REPO_REST_RE.search(s[m.end():]))


class _Capped:
    """Counts list entries dropped by :data:`MAX_LIST_ITEMS` during one build."""

    def __init__(self) -> None:
        self.dropped = 0


def _encodable(s: str) -> bool:
    """Whether *s* can be served: it encodes to UTF-8 (a lone surrogate such as a YAML/JSON ``\\ud800`` escape does
    not, and would make the JSON response itself fail)."""
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _scalar_text(v: Any) -> Optional[str]:
    """Frontmatter values are untrusted: only text, or a bounded finite number (an author's ``commits: [1234567]``),
    becomes a string. Booleans, null, dates, lists, maps and huge integers (``str()`` of a 4 000-digit int raises) are
    ignored - never converted, never an error."""
    if isinstance(v, str):
        return v if _encodable(v) else None
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return str(v) if -_MAX_ABS_NUMBER < v < _MAX_ABS_NUMBER else None
    if isinstance(v, float):
        return repr(v) if math.isfinite(v) and abs(v) < _MAX_ABS_NUMBER else None
    return None


def _strings(value: Any, *, keep_abs: bool = False, cap: Optional[_Capped] = None,
             into: Optional[Dict[str, None]] = None) -> List[str]:
    """A frontmatter list (or a single scalar) as unique strings, in order, at most :data:`MAX_LIST_ITEMS` (the rest
    counted in *cap*); an absolute machine path is never kept. Linear: a dict keeps order and membership. *into*
    extends an existing ordered set (one relation fed from two lists)."""
    out: Dict[str, None] = into if into is not None else {}
    if value is None:
        return list(out)
    items = value if isinstance(value, list) else [value]
    for v in items:
        s = _scalar_text(v)
        if s is None and isinstance(v, str) and cap is not None:
            cap.dropped += 1                   # text that cannot be served (a lone surrogate): counted, dropped
        if s is not None:
            s = s.strip()
            if not s or s in out:
                continue
            if not keep_abs and _path_refused(s):
                if cap is not None and s.lower().startswith("repo:"):
                    cap.dropped += 1           # a refused repo-qualified value: counted, never served
                continue
            if len(s) > MAX_STRING_CHARS:
                if cap is not None:
                    cap.dropped += 1
                continue
            if len(out) >= MAX_LIST_ITEMS:
                if cap is not None:
                    cap.dropped += 1
                continue
            out[s] = None
    return list(out)


def _evidence(meta: Dict[str, Any], cap: Optional[_Capped] = None) -> Optional[Dict[str, Optional[str]]]:
    """A task's ``done_evidence`` reduced to ``call_site``, ``e2e_test``, ``commit``, ``repo`` (each a string or
    null; the first one when the KB wrote a list), or null when none is present."""
    ev = meta.get("done_evidence")
    if isinstance(ev, str):
        try:
            ev = json.loads(ev)
        except ValueError:
            ev = None
    if not isinstance(ev, dict):
        return None
    out: Dict[str, Optional[str]] = {k: (_strings(ev.get(k), cap=cap) or [None])[0] for k in _EVIDENCE_KEYS}
    return out if any(out.values()) else None


def _rels(meta: Dict[str, Any], cap: Optional[_Capped] = None) -> Dict[str, List[str]]:
    rels: Dict[str, Dict[str, None]] = {k: {} for k in _REL_KEYS}
    links = meta.get("links")
    for link in links if isinstance(links, list) else []:
        rel = link.get("rel") if isinstance(link, dict) else None
        if isinstance(rel, str) and rel in rels and isinstance(link.get("to"), str):
            _strings(link["to"], cap=cap, into=rels[rel])
    for k in ("depends_on", "supersedes"):       # the ADR-0264 top-level lists
        _strings(meta.get(k), cap=cap, into=rels[k])
    return {k: list(v) for k, v in rels.items()}


#: why an entity row was skipped - a closed set, counted per build and served as ``kb.skipped_reasons``
SKIP_REASONS = ("no_path", "not_found", "outside_kb", "not_markdown", "too_large", "unreadable", "frontmatter",
                "duplicate")
#: a build stops (``graph_state: "error"``, ``error_reason: "budget_exceeded"``, recorded once, cached for its ETag) when
#: it has read more than this many bytes of entity files or run longer than this many seconds. The operator KB (2 153
#: entities) reads ~25 MB in ~1.2 s.
BUILD_BYTES_BUDGET = 256 * 1024 * 1024
BUILD_TIME_BUDGET_S = 30.0


class BuildBudgetExceeded(RuntimeError):
    """A build read more than :data:`BUILD_BYTES_BUDGET` bytes (``kind="bytes"``: a property of the files, cached for
    the ETag) or ran longer than :data:`BUILD_TIME_BUDGET_S` (``kind="time"``: a property of the host's load right now,
    never cached - the next request builds again)."""

    def __init__(self, kind: str) -> None:
        super().__init__(f"the anchor index build exceeded its {kind} budget")
        self.kind = kind


#: When the cache file cannot be written (read-only or full disk, a linked ide_nav), the built payload is kept here per
#: (tenant, kb key) for its ETag, so repeated requests neither rebuild nor record again. Bounded by entries and bytes.
_UNCACHED: "Dict[Tuple[str, str], Tuple[str, Optional[Dict[str, Any]], int, Optional[str]]]" = {}
_UNCACHED_MAX_ENTRIES = 16
_UNCACHED_MAX_BYTES = 64 * 1024 * 1024
_UNCACHED_LOCK = threading.Lock()
#: (tenant, kb key, ETag) whose build was recorded although its cache could not be written: one record per ETag
_STORE_FAILED: "Dict[Tuple[str, str, str], None]" = {}


def _remember_uncached(tenant_id: str, kb_key: str, etag_value: str, payload: Optional[Dict[str, Any]],
                       too_large: Optional[str] = None) -> None:
    """Keep a built payload - or the too-large verdict (``"graph"`` | ``"payload"``) - for its ETag."""
    size = _size(payload) if payload is not None else 0
    with _UNCACHED_LOCK:
        _UNCACHED.pop((tenant_id, kb_key), None)
        if size > _UNCACHED_MAX_BYTES:
            return
        _UNCACHED[(tenant_id, kb_key)] = (etag_value, payload, size, too_large)
        while (len(_UNCACHED) > _UNCACHED_MAX_ENTRIES
               or sum(v[2] for v in _UNCACHED.values()) > _UNCACHED_MAX_BYTES):
            _UNCACHED.pop(next(iter(_UNCACHED)))


def _uncached(tenant_id: str, kb_key: str, etag_value: str) -> Optional[Dict[str, Any]]:
    """The remembered payload for this ETag; raises the remembered too-large verdict; None when nothing matches."""
    with _UNCACHED_LOCK:
        hit = _UNCACHED.get((tenant_id, kb_key))
    if hit is None or hit[0] != etag_value:
        return None
    _raise_too_large(hit[3])
    return hit[1]


def _raise_too_large(kind: Optional[str]) -> None:
    if kind == "graph":
        raise GraphTooLargeForNav("the knowledge graph of this knowledge base is too large to read")
    if kind:
        raise PayloadTooLarge("the anchor index of this knowledge base is too large to serve")


def _record_once_per_etag(tenant_id: str, kb_key: str, etag_value: str) -> bool:
    """True the first time (tenant, KB, ETag) is seen here (bounded): the caller records, later calls do not."""
    key = (tenant_id, kb_key, etag_value)
    if key in _STORE_FAILED:
        return False
    _STORE_FAILED[key] = None
    while len(_STORE_FAILED) > _TIME_OVERRUNS_MAX:
        _STORE_FAILED.pop(next(iter(_STORE_FAILED)))
    return True


#: (tenant, kb key, ETag) whose time overrun was already recorded: at most one record per ETag (bounded memory)
_TIME_OVERRUNS: "Dict[Tuple[str, str, str], None]" = {}
_TIME_OVERRUNS_MAX = 256


class BuildInProgress(RuntimeError):
    """Another request is building this index and no earlier index is cached (HTTP 503, Retry-After)."""
#: at most this many trailing parts of a stored absolute path are tried against the served root
_MAX_SUFFIX_PARTS = 16
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]|^\\\\")


def _path_parts(raw: str) -> Tuple[bool, Tuple[str, ...]]:
    """``(absolute, parts without the anchor)`` of a stored path, POSIX or Windows (an index written on another OS)."""
    from pathlib import PurePosixPath, PureWindowsPath  # noqa: PLC0415

    if _WIN_ABS_RE.match(raw):
        pp = PureWindowsPath(raw)
        return True, tuple(pp.parts[1:])
    pp = PurePosixPath(raw.replace("\\", "/")) if "\\" in raw and not raw.startswith("/") else PurePosixPath(raw)
    return pp.is_absolute(), tuple(pp.parts[1:] if pp.is_absolute() else pp.parts)


#: what a filesystem call on a path built from row data may raise: one bad row is skipped, never fails the build
_FS_ERRORS = (OSError, RuntimeError, ValueError, TypeError)


def _safe_parts(parts: Tuple[str, ...]) -> bool:
    """Whether every part is a plain name on BOTH path flavours. A part carrying ``\\`` or ``:``, or one Windows reads
    as a drive or an anchor (``\\\\host\\share``, ``C:``), would make ``root.joinpath(*parts)`` on a Windows host jump
    out of the root - to an SMB host (NTLM leak) or another drive - before any containment check runs."""
    from pathlib import PureWindowsPath  # noqa: PLC0415

    for part in parts:
        if not part or "\\" in part or ":" in part or "\x00" in part:
            return False
        w = PureWindowsPath(part)
        if w.drive or w.anchor:
            return False
    return True


def _under(root: Any, cand: Any) -> bool:
    """Lexical containment of a candidate built from *root* (works for real and pure paths of either flavour)."""
    try:
        return cand.is_relative_to(root)
    except (TypeError, ValueError):
        return False


def _inside(parts: Tuple[str, ...]) -> bool:
    """Whether relative *parts* stay below their base when ``..`` is applied lexically."""
    depth = 0
    for part in parts:
        if part == "..":
            depth -= 1
            if depth < 0:
                return False
        elif part not in (".", ""):
            depth += 1
    return True


class _Locator:
    """Maps a row's ``path`` onto the KB root that is served.

    ``kb index`` stores ABSOLUTE paths of the folder it ran in. A copy, a moved checkout or a KB indexed under another
    mount point names a folder that is not (or no longer) the served one. The stored path is data, never trusted:

    * a relative path, or an absolute one under the served root, is used as is (DIRECT);
    * otherwise it is MAPPED: first by the index-time root inferred earlier in this build, then - when that misses -
      by the longest trailing part of the stored path that exists under the served root.

    A mapped candidate counts only when its frontmatter names the SAME entity as the row (uid, or id when the row has
    no uid; :func:`_read_meta`); otherwise the next, shorter suffix is tried. So a row whose file lies outside the KB
    (another source root, a crafted row) is never served with the content of an in-KB file that merely shares a file
    name. Every candidate also passes the containment rules of ``load_document`` (a symlink out is still refused)."""

    def __init__(self, repo: Path, root: Path, tick=None) -> None:
        self.repo, self.root = repo, root
        self.old_root: Optional[Tuple[str, ...]] = None
        self.tick = tick or (lambda: None)        # the build's deadline check, run per suffix candidate

    def lexical_reason(self, raw: str) -> str:
        """Why no file of this KB is the row's entity, decided from the stored STRING only - a path outside the served
        root is never stat'ed (no host-filesystem existence oracle; no UNC host contacted): ``not_found`` for a path
        inside the served root or under the verified index-time root, ``outside_kb`` for anything else."""
        absolute, parts = _path_parts(raw)
        if not _safe_parts(parts):
            return "outside_kb"
        if not absolute:
            return "not_found" if parts and _inside(parts) else "outside_kb"
        for base in (self.repo, self.root):
            bparts = _path_parts(str(base))[1]
            if parts[:len(bparts)] == bparts:
                return "not_found" if _inside(parts[len(bparts):]) else "outside_kb"
        if self.old_root is not None and parts[:len(self.old_root)] == self.old_root \
                and _inside(parts[len(self.old_root):]):
            return "not_found"
        return "outside_kb"

    def candidates(self, raw: str):
        """Yields ``(path, kind, old_root_if_accepted)``; kind = ``direct`` | ``old_root`` | ``suffix``. ``old_root``
        is only ever set from a row whose uid or frontmatter id matched (see :func:`_read_meta`)."""
        absolute, parts = _path_parts(raw)
        if not _safe_parts(parts):
            return                                         # never joined, never stat'ed: decided lexically (outside_kb)
        if not absolute:
            if parts and _inside(parts):                   # a relative path that climbs out: no filesystem call
                cand = self.repo.joinpath(*parts)
                if _under(self.repo, cand):
                    yield cand, "direct", None
            return
        for base in (self.repo, self.root):                # already under the served KB
            bparts = _path_parts(str(base))[1]
            if parts[:len(bparts)] == bparts:
                rest = parts[len(bparts):]
                if rest and _inside(rest):
                    cand = base.joinpath(*rest)
                    if _under(base, cand):
                        yield cand, "direct", None
                return
        tried: set = set()
        if self.old_root is not None and parts[:len(self.old_root)] == self.old_root:
            rest = parts[len(self.old_root):]
            if rest and ".." not in rest:
                tried.add(rest)
                cand = self.root.joinpath(*rest)
                if _under(self.root, cand):
                    yield cand, "old_root", None
        n = len(parts)
        for i in range(max(0, n - _MAX_SUFFIX_PARTS), n):  # longest suffix first; never the empty one
            rest = parts[i:]
            self.tick()
            if ".." in rest or rest in tried:
                continue
            cand = self.root.joinpath(*rest)
            if not _under(self.root, cand):
                continue
            try:
                exists = os.path.lexists(cand)
            except _FS_ERRORS:
                exists = False
            if exists:
                yield cand, "suffix", parts[:i]


_NAME_ID_PREFIX = {"decision": "ADR", "concept": "CONCEPT", "idea": "IDEA", "plan": "PLAN", "review": "REVIEW",
                   "note": "NOTE", "initiative": "I", "epic": "E", "task": "T"}
_ID_NUM_RE = re.compile(r"^([A-Z]+)-(\d+)\Z")


def _id_key(value: Any) -> Optional[Tuple[str, int]]:
    if not isinstance(value, str) or len(value) > 64:
        return None
    m = _ID_NUM_RE.match(value)
    return (m.group(1), int(m.group(2))) if m else None


def _id_from_name(name: str, type_: str) -> Optional[Tuple[str, int]]:
    """The engine's ``kb_model.id_from_name`` (``<PREFIX>-<n>...``; for a decision also the legacy ``0466-...`` and
    ``adr_0801_...`` names), as ``(prefix, number)`` - compared numerically, so the zero padding does not matter."""
    pre = _NAME_ID_PREFIX.get(type_)
    if not pre:
        return None
    m = re.match(rf"^{re.escape(pre)}-(\d+)", name)
    if not m and type_ == "decision":
        m = re.match(r"^(?:adr_)?(\d{3,4})[-_]", name)
    return (pre, int(m.group(1))) if m else None


def _identity(meta: Dict[str, Any], row: Dict[str, Any], target: Path) -> Optional[str]:
    """How the mapped file *target* is known to be the row's entity: ``"strong"`` (the uid, or - for a row without
    uid - the frontmatter id), ``"name"`` (a legacy file without an id: only the id its file name gives, which every
    file of that name shares), or None (another entity)."""
    if row.get("uid"):
        uid = meta.get("uid")
        return "strong" if isinstance(uid, str) and uid == row["uid"] else None
    want = _id_key(row.get("id"))
    if want is None:
        return None
    if meta.get("id"):
        return "strong" if _id_key(meta.get("id")) == want else None
    return "name" if _id_from_name(target.name, str(row.get("type") or "")) == want else None


class _Build:
    """State of one build: the locator, a parse memo (each resolved file is read and parsed at most once), the files
    already given to an entity (one entity per file) and the work budget."""

    def __init__(self, repo: Path, root: Path) -> None:
        self.root = root
        self.loc = _Locator(repo, root, tick=self.tick)
        self.memo: Dict[Path, Tuple[Optional[Dict[str, Any]], Optional[str]]] = {}
        self.used: set = set()
        self.bytes_left = BUILD_BYTES_BUDGET
        self.deadline = time.monotonic() + BUILD_TIME_BUDGET_S

    def tick(self) -> None:
        """The cheap deadline check: per row and per suffix candidate, so rows that match no file cannot outrun it."""
        if time.monotonic() > self.deadline:
            raise BuildBudgetExceeded("time")

    def charge(self, n: int) -> None:
        self.bytes_left -= n
        if self.bytes_left < 0:
            raise BuildBudgetExceeded("bytes")
        if time.monotonic() > self.deadline:
            raise BuildBudgetExceeded("time")


def _read_file(ctx: "_Build", target: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[Path]]:
    """``(frontmatter, None, resolved)`` of *target* under ``load_document``'s rules, or ``(None, reason, resolved)``.
    A resolved file is parsed at most once per build (memo)."""
    try:
        resolved = target.resolve(strict=True)
    except _FS_ERRORS:                  # ValueError: an embedded NUL; TypeError: never from data, kept for safety
        return None, "not_found", None
    if resolved in ctx.memo:
        meta, why = ctx.memo[resolved]
        return meta, why, resolved
    try:
        out = _read_resolved(ctx, resolved)
    except BuildBudgetExceeded:          # a RuntimeError too: the budget stop must reach the build, never a skip
        raise
    except _FS_ERRORS:
        out = (None, "unreadable")
    ctx.memo[resolved] = out
    return out[0], out[1], resolved


def _read_resolved(ctx: "_Build", resolved: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    from .routes import plugins_corvin_knowledge_api as kg  # noqa: PLC0415 - shared reader rules

    if not resolved.is_relative_to(ctx.root):
        out: Tuple[Optional[Dict[str, Any]], Optional[str]] = (None, "outside_kb")
    elif resolved.suffix != ".md" or not resolved.is_file():
        out = (None, "not_markdown")
    else:
        try:
            size = resolved.stat().st_size
            if size > kg._DOC_MAX_BYTES:
                out = (None, "too_large")
            else:
                ctx.charge(size)
                text = resolved.read_text(encoding="utf-8")
                meta, _body, err = kg._split_frontmatter(text)
                out = (None, "frontmatter") if err else (meta, None)
        except (OSError, UnicodeDecodeError):
            out = (None, "unreadable")
    return out


#: _read_meta's answer for a legacy row (no uid, no frontmatter id) found only by the free suffix search: it is retried
#: after the other rows, through the index-time root that a uid/id-verified row fixed - or counted ``outside_kb``
_DEFER = "defer"


def _read_meta(ctx: "_Build", row: Dict[str, Any], *, retry: bool = False
               ) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[Path]]:
    """``(frontmatter, None, file)`` of the row's entity file, or ``(None, reason, None)`` (skipped / deferred)."""
    raw_path = row.get("path")
    if not raw_path or not isinstance(raw_path, str):
        return None, "no_path", None
    loc = ctx.loc
    reason: Optional[str] = None
    deferred = False
    for target, kind, inferred_root in loc.candidates(raw_path):
        if retry and kind == "suffix":
            continue                                   # a retry may only use the verified index-time root
        if kind == "direct":
            try:
                res = target.resolve(strict=True)
            except _FS_ERRORS:
                res = None
            if res is not None and res in ctx.used:
                return None, "duplicate", None         # one entity per file: never parsed again
            meta, why, resolved = _read_file(ctx, target)
            return (meta, None, resolved) if meta is not None else (None, why, None)
        meta, why, resolved = _read_file(ctx, target)
        if meta is None:
            reason = reason or why
            continue
        if resolved in ctx.used:
            continue
        ident = _identity(meta, row, target)
        if ident is None:
            continue                                   # same file name, another entity: never served as this row
        if ident == "name" and kind != "old_root":
            deferred = True                            # a name alone proves nothing outside the verified root
            continue
        if ident == "strong" and inferred_root is not None and loc.old_root is None:
            loc.old_root = inferred_root
        return meta, None, resolved
    if deferred and not retry:
        return None, _DEFER, None
    # nothing under the served root is this entity - decided lexically, the stored path itself is never touched
    lexical = loc.lexical_reason(raw_path)
    if lexical == "outside_kb":
        return None, "outside_kb", None
    return None, reason if reason in ("too_large", "unreadable", "frontmatter", "not_markdown") else "not_found", None


def _read_graph_rows(path: Path) -> List[Dict[str, Any]]:
    """The graph rows for the anchor index. Unlike the panel's cached ``_read_jsonl`` this does NOT turn an
    ``OSError`` into ``[]``: an unreadable file (EACCES, EIO) must never be indexed - and cached - as an empty KB.
    Only an absent file is empty. Raises ``GraphTooLarge`` above the size limit and ``OSError`` otherwise."""
    from .routes import plugins_corvin_knowledge_api as kg  # noqa: PLC0415

    try:
        st = path.stat()
    except FileNotFoundError:
        return []
    if st.st_size > kg._GRAPH_MAX_BYTES:
        raise kg.GraphTooLarge(f"{path.name} is too large to read ({st.st_size} bytes, the limit is {kg._GRAPH_MAX_BYTES})")
    return kg._parse_jsonl(path)                       # opens once; an OSError propagates


def _read_meta_guarded(ctx: "_Build", row: Dict[str, Any], *, retry: bool = False
                       ) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[Path]]:
    """:func:`_read_meta` for a row of untrusted shape: a key that is not text skips the row, and an error of any
    path or parse call on its data skips the row (``unreadable``) - one bad row never fails the build."""
    for k in ("uid", "id"):
        v = row.get(k)
        if v is not None and (not isinstance(v, str) or not _encodable(v)):
            return None, "unreadable", None
    try:
        return _read_meta(ctx, row, retry=retry)
    except BuildBudgetExceeded:
        raise
    except Exception as exc:  # noqa: BLE001 - one row's data must never fail the whole index
        log.warning("anchor index: a graph row was skipped (%s)", type(exc).__name__)
        return None, "unreadable", None


def _entry(row: Dict[str, Any], meta: Dict[str, Any], cap: "_Capped") -> Dict[str, Any]:
    """The served entry of one entity: only anchor fields, every frontmatter value type-checked."""
    ev = _evidence(meta, cap)
    ent = {
        "key": row.get("uid") or row.get("id"),
        "id": row.get("id") or None,
        "type": _text(row.get("type"), cap),
        "status": _text(row.get("status"), cap),
        "title": _text(row.get("title"), cap),
        "realization": _text(row.get("realization"), cap) or None,
        "former_ids": _strings(meta.get("renumbered_from"), cap=cap),
        "paths": _strings(meta.get("paths"), cap=cap),
        "docs": _strings(meta.get("docs"), cap=cap),
        "commits": _strings(meta.get("commits"), cap=cap),
        "evidence": ev,
        "parent": (_strings(meta.get("epic")) or _strings(meta.get("initiative")) or [None])[0],
        "rels": _rels(meta, cap),
    }
    return ent


def _text(value: Any, cap: Optional["_Capped"] = None) -> str:
    """A row field as servable text: anything that is not text, or text that cannot be encoded (counted), is ""."""
    if not isinstance(value, str):
        return ""
    if not _encodable(value):
        if cap is not None:
            cap.dropped += 1
        return ""
    return value


def _payload(repo: Path, kb_key: str, anchor_repo: Optional[str], graph_state: str,
             etag_value: str) -> Tuple[Dict[str, Any], Dict[str, int]]:
    from .routes import plugins_corvin_knowledge_api as kg  # noqa: PLC0415

    graph_unreadable = False
    bad_lines = 0
    try:
        raw_rows = _read_graph_rows(repo / "kb" / "graph" / "entities.jsonl")
        bad_lines = int(getattr(raw_rows, "bad_lines", 0) or 0)
        rows = [r for r in raw_rows if (r.get("uid") or r.get("id"))]
    except kg.GraphTooLarge as exc:
        raise GraphTooLargeForNav(str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - backstop: a graph file no reader can parse is an error state, not a 500
        log.warning("anchor index: entities.jsonl could not be read (%s)", type(exc).__name__)
        rows, graph_unreadable = [], True
    root = repo.resolve(strict=True)
    ctx = _Build(repo, root)
    entities: List[Dict[str, Any]] = []
    skipped = 0
    reasons = {k: 0 for k in SKIP_REASONS}
    reasons["unreadable"] += bad_lines             # graph lines that were not UTF-8 / JSON objects
    skipped += bad_lines
    cap = _Capped()
    budget_exceeded: Optional[str] = None
    found: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    deferred: List[Dict[str, Any]] = []
    try:
        for row in rows:
            ctx.tick()
            meta, why, resolved = _read_meta_guarded(ctx, row)
            if why == _DEFER:
                deferred.append(row)
                continue
            if meta is None:
                skipped += 1
                reasons[why or "unreadable"] += 1
                continue
            ctx.used.add(resolved)
            found.append((row, meta))
        for row in deferred:
            ctx.tick()
            meta, why, resolved = _read_meta_guarded(ctx, row, retry=True)
            if meta is None:
                skipped += 1
                reasons[why or "outside_kb"] += 1
                continue
            ctx.used.add(resolved)
            found.append((row, meta))
    except BuildBudgetExceeded as exc:
        budget_exceeded = exc.kind
        found = []
    for row, meta in found:
        try:
            entities.append(_entry(row, meta, cap))
        except BuildBudgetExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - one entity's frontmatter must never fail the whole index
            log.warning("anchor index: an entity was skipped while building its entry (%s)", type(exc).__name__)
            skipped += 1
            reasons["unreadable"] += 1
    error_reason: Optional[str] = None
    if graph_unreadable:
        state, error_reason = "error", "graph_unreadable"
    elif budget_exceeded:
        state, error_reason = "error", "budget_exceeded"
    elif graph_state != "ok":
        state = graph_state
    elif entities:
        state = "ok"
    elif rows or bad_lines:
        # rows (or lines) exist but not one entity could be read: never an innocent-looking empty index
        state, error_reason = "error", "all_skipped"
    else:
        state = "empty"
    payload: Dict[str, Any] = {
        "kb": {"project": kb_key, "anchor_repo": anchor_repo, "graph_state": state,
               "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
               "entities": len(entities), "anchors": _served_anchors(entities), "skipped": skipped,
               "skipped_reasons": reasons, "capped": cap.dropped, "error_reason": error_reason},
        "etag": etag_value,
        "truncated": False,
        "entities": entities,
    }
    if _size(payload) > MAX_PAYLOAD_BYTES:
        payload["truncated"] = True
        for ent in entities:
            ent["paths"], ent["docs"], ent["commits"], ent["evidence"] = [], [], [], None
            ent["former_ids"] = []
            ent["rels"] = {k: [] for k in _REL_KEYS}
        payload["kb"]["anchors"] = _served_anchors(entities)         # what is served: 0 once the lists are dropped
        if _size(payload) > MAX_PAYLOAD_BYTES:
            raise PayloadTooLarge(f"the anchor index stays above {MAX_PAYLOAD_BYTES} bytes without its anchor lists")
    return payload, {"entities": len(entities), "anchors": payload["kb"]["anchors"], "skipped": skipped,
                     "all_skipped": error_reason is not None, "budget": budget_exceeded,
                     "transient": graph_unreadable}


def _served_anchors(entities: List[Dict[str, Any]]) -> int:
    """paths + docs + commits + the evidence call site, e2e test and commit that are SERVED."""
    n = 0
    for ent in entities:
        n += len(ent["paths"]) + len(ent["docs"]) + len(ent["commits"])
        ev = ent.get("evidence")
        if ev:
            n += sum(1 for k in ("call_site", "e2e_test", "commit") if ev.get(k))
    return n


def _size(payload: Dict[str, Any]) -> int:
    return len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _resolve(tenant_id: str, project: str) -> Tuple[Path, str]:
    """``(repo, graph_state)`` of THIS tenant's KB named *project*. The path comes from the tenant's registry
    (``_scoped_config``: 404 ``no such project`` for anything else), never from the request. A project KB is
    indexed first under its graph lock when missing or stale, exactly like ``/graph``."""
    from . import kb_projection  # noqa: PLC0415
    from .routes import plugins_corvin_knowledge_api as kg  # noqa: PLC0415

    if not isinstance(project, str) or not KB_KEY_RE.match(project):
        raise ValueError("invalid project id")
    config = kg._scoped_config(tenant_id, project)
    repo = Path(config["repo_path"]).expanduser()
    if project != CORVIN_KB:
        with kb_projection.graph_lock(repo):
            res = kb_projection.ensure_project_graph(tenant_id, repo)
        state = "error" if res.get("state") == "error" else "ok"
        return repo, state
    return repo, ("ok" if (repo / "kb" / "graph" / "entities.jsonl").is_file() else "missing")


def _record_build(tenant_id: str, kb_key: str, counts: Dict[str, int], duration_ms: int, outcome: str) -> None:
    from . import audit  # noqa: PLC0415

    try:
        audit.nav_index_built(tenant_id=tenant_id, kb_key=kb_key, entities=counts.get("entities", 0),
                              anchors=counts.get("anchors", 0), skipped=counts.get("skipped", 0),
                              duration_ms=duration_ms, outcome=outcome)
    except Exception:  # noqa: BLE001 - best-effort: the index is derived (ADR-2352 decision 6)
        log.exception("kb.nav_index_built could not be recorded")


def _build_and_store(tenant_id: str, kb_key: str, repo: Path, graph_state: str, etag_value: str,
                     map_bytes: bytes) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        payload, counts = _payload(repo, kb_key, _anchor_repo(tenant_id, kb_key, map_bytes), graph_state, etag_value)
    except (PayloadTooLarge, GraphTooLargeForNav) as exc:
        kind = "graph" if isinstance(exc, GraphTooLargeForNav) else "payload"
        record = True
        try:                       # remembered for this ETag: the next request answers 413 without a rebuild or a record
            _store(tenant_id, kb_key, etag_value, None, too_large=kind)
        except (OSError, ValueError) as store_exc:
            log.warning("anchor index of %s/%s: too-large marker not cached: %s", tenant_id, kb_key,
                        type(store_exc).__name__)
            _remember_uncached(tenant_id, kb_key, etag_value, None, too_large=kind)
            record = _record_once_per_etag(tenant_id, kb_key, etag_value)
        if record:
            _record_build(tenant_id, kb_key, {}, int((time.monotonic() - started) * 1000), "error")
        raise
    except Exception as exc:  # noqa: BLE001 - ANY unexpected failure: a defined state, never a bare 500
        # No stack trace and no path in the answer or the record; logged by type only. Not cached (it may be
        # transient), so the next request builds again - but recorded at most once per (tenant, KB, ETag).
        log.error("anchor index of %s/%s: build failed (%s)", tenant_id, kb_key, type(exc).__name__)
        if _record_once_per_etag(tenant_id, kb_key, "failed:" + etag_value):
            _record_build(tenant_id, kb_key, {}, int((time.monotonic() - started) * 1000), "error")
        return _build_failed(kb_key)
    duration_ms = int((time.monotonic() - started) * 1000)
    if counts.get("budget") == "time" or counts.get("transient"):
        # host-dependent (a time overrun) or an unreadable graph file (permissions, I/O): never cached - fixing the
        # file does not move its mtime, so a cached verdict would outlive the fix - and recorded at most once per ETag
        key = (tenant_id, kb_key, etag_value)
        if key not in _TIME_OVERRUNS:
            _TIME_OVERRUNS[key] = None
            while len(_TIME_OVERRUNS) > _TIME_OVERRUNS_MAX:
                _TIME_OVERRUNS.pop(next(iter(_TIME_OVERRUNS)))
            _record_build(tenant_id, kb_key, counts, duration_ms, "error")
        payload["etag"] = None             # no validator: a client must not revalidate a transient error
        return payload
    outcome = "error" if counts.get("all_skipped") else ("truncated" if payload["truncated"] else "ok")
    try:
        _store(tenant_id, kb_key, etag_value, payload)
    except (OSError, ValueError) as exc:   # the cache is derived: serve the build anyway, from memory next time
        log.warning("anchor index of %s/%s not cached: %s", tenant_id, kb_key, type(exc).__name__)
        _remember_uncached(tenant_id, kb_key, etag_value, payload)
        if not _record_once_per_etag(tenant_id, kb_key, etag_value):
            return payload                 # rebuilt after the memory entry was evicted: recorded already
    _record_build(tenant_id, kb_key, counts, duration_ms, outcome)
    return payload


def build(tenant_id: str, project: str) -> Dict[str, Any]:
    """Build (always) the anchor index of this tenant's KB *project*, cache it and record ``kb.nav_index_built``.
    Returns the payload; a KB without a usable graph gives ``entities: []`` and its ``graph_state``."""
    repo, state = _resolve(tenant_id, project)
    if state != "ok":
        return _empty(project, state)
    map_bytes = _repo_map_bytes(tenant_id)
    tag = etag(repo, project, map_bytes)
    with _build_lock(tenant_id, project):
        return _build_and_store(tenant_id, project, repo, state, tag, map_bytes)


def _build_failed(kb_key: str) -> Dict[str, Any]:
    """The answer for a build that failed unexpectedly: ``graph_state: "error"``, ``error_reason: "build_failed"``,
    no entities and no ETag (a client must not revalidate it)."""
    payload = _empty(kb_key, "error")
    payload["kb"]["error_reason"] = "build_failed"
    return payload


def _empty(kb_key: str, state: str) -> Dict[str, Any]:
    return {"kb": {"project": kb_key, "anchor_repo": None, "graph_state": state, "built_at": None,
                   "entities": 0, "anchors": 0, "skipped": 0, "skipped_reasons": {k: 0 for k in SKIP_REASONS},
                   "capped": 0, "error_reason": None},
            "etag": None, "truncated": False, "entities": []}


def _etag_matches(header: Optional[str], value: str) -> bool:
    if not header:
        return False
    for tok in header.split(","):
        tok = tok.strip()
        if tok.startswith("W/"):
            tok = tok[2:]
        if tok == value or tok == "*":
            return True
    return False


def serve(tenant_id: str, project: str, if_none_match: Optional[str] = None) -> Tuple[int, Optional[str], Optional[Dict[str, Any]]]:
    """What ``GET anchors`` answers: ``(status, etag, payload)``. 304 (no payload) when *if_none_match* names the
    current ETag; the cached index when its ETag is current; otherwise one build under the (tenant, KB) lock. Raises
    ``HTTPException`` 404 for a project this tenant does not have and :class:`GraphTooLarge` above the graph limit."""
    repo, state = _resolve(tenant_id, project)
    if state != "ok":
        return 200, None, _empty(project, state)
    map_bytes = _repo_map_bytes(tenant_id)
    tag = etag(repo, project, map_bytes)
    if _etag_matches(if_none_match, tag):
        return 304, tag, None
    lock = _build_lock(tenant_id, project)
    if not lock.acquire(blocking=False):
        # another request is building: never park a worker thread on the lock - serve the earlier index (its own
        # ETag, so the client revalidates later) or ask the client to retry
        c = cached(tenant_id, project)
        if c is not None and c.get("too_large") and c["etag"] == tag:
            _raise_too_large(c.get("kind") or "payload")
        if (c is not None and isinstance(c.get("payload"), dict)
                and c["etag"].startswith(f'"{BUILDER_VERSION}-')):    # never an older builder's shape
            return 200, c["etag"], c["payload"]
        # the cache folder may be unwritable: the in-memory fallback holds the same answer
        with _UNCACHED_LOCK:
            hit = _UNCACHED.get((tenant_id, project))
        if hit is not None:
            mem_tag, mem_payload, _size_b, too_large = hit
            if too_large and mem_tag == tag:
                _raise_too_large(too_large)
            if isinstance(mem_payload, dict) and mem_tag.startswith(f'"{BUILDER_VERSION}-'):
                return 200, mem_tag, mem_payload
        raise BuildInProgress("the anchor index of this knowledge base is being built")
    try:
        c = cached(tenant_id, project)
        if c is not None and c["etag"] == tag:
            if c.get("too_large"):
                if c.get("kind") == "graph":
                    raise GraphTooLargeForNav("the knowledge graph of this knowledge base is too large to read")
                raise PayloadTooLarge("the anchor index of this knowledge base is too large to serve")
            return 200, tag, c["payload"]
        mem = _uncached(tenant_id, project, tag)
        if mem is not None:
            return 200, tag, mem
        payload = _build_and_store(tenant_id, project, repo, state, tag, map_bytes)
        return 200, payload.get("etag"), payload
    finally:
        lock.release()
