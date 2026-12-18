"""Line-level code anchors of one knowledge base, served read-only for IDE navigation (ADR-2355).

``kb/anchors/anchors.jsonl`` is a DERIVED index that ``Corvin-Knowledge/scripts/code_anchors.py build`` writes: one
row per (entity, repo, path, line range, kind, commit). This module only reads it. It never builds, never walks
the repository the rows point at, and never opens a path from a row - a row is data, and the path in it is handed
back to the IDE, which resolves it inside its own open folders.

* The KB folder comes from the caller (``routes.plugins_corvin_knowledge_api._scoped_config``: this tenant's registry,
  never the request, never an environment variable - ADR-0007).
* The parsed index is kept per KB in memory, keyed by the file's size and mtime; a rebuilt file replaces it. Parsing
  happens once per change, under a lock, off the event loop (the route awaits ``asyncio.to_thread``).
* A row whose repo, path or commit is not a plain relative value is dropped and counted: the index is data from a
  repository, not a trusted source.
* Reads are not audited (like ``/graph``, ``/doc`` and ``/anchors``): a hover-driven lookup would flood the chain.
"""
from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

#: the index file is derived and can be large (one row per bound line range); above this nothing is served
MAX_INDEX_BYTES = 128 * 1024 * 1024
#: at most this many rows answer one question; ``truncated`` says when more existed
MAX_ROWS = 2000
KINDS = ("declared", "mention", "blame", "evidence", "path", "touched")
_RANK = {k: i for i, k in enumerate(KINDS)}
#: within one (kind, line) group, a confident match before a weak one. code_anchors.py's
#: Index.resolve() deliberately keeps resolving a renumbered id's OLD number against the
#: entity that moved away from it (q="former") alongside whatever entity holds that number
#: NOW (q="", or "ambiguous" when two live entities collide on it) — the point being that a
#: stale comment must still find what it meant. It already orders its own return value
#: live-before-former; sorting the final rows by entity id afterward (below) silently threw
#: that ordering away, so a line naming two numbers that each carry renumbering history (a
#: real case: one line, two written ids, four resolved entities, all alphabetised together)
#: showed the CURRENT and the FORMER holder with equal visual weight. Nothing is hidden by
#: this — every row the index has is still returned — only which one a UI's lens title or
#: "+N" truncation shows FIRST changes.
_Q_RANK = {"": 0, "former": 1, "ambiguous": 2}
_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}\Z")
_STR_KEYS = ("e", "u", "t", "r", "p", "k", "c", "via", "q", "sym")

_LOCK = threading.Lock()
_CACHE: Dict[str, "_Index"] = {}
_CACHE_MAX = 8


class _Index:
    __slots__ = ("sig", "by_file", "by_entity", "meta", "rows", "dropped")

    def __init__(self, sig: Tuple[int, int, int, int]) -> None:
        self.sig = sig
        self.by_file: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        self.by_entity: Dict[str, List[Dict[str, Any]]] = {}
        self.meta: Dict[str, Any] = {}
        self.rows = 0
        self.dropped = 0


def _plain_rel(p: Any) -> bool:
    if not isinstance(p, str) or not p or len(p) > 1024 or "\x00" in p or "\\" in p:
        return False
    if p.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", p):
        return False
    return ".." not in p.split("/")


def _clean(raw: Any) -> Optional[Dict[str, Any]]:
    """A row as served, or None when it is not a well-formed anchor."""
    if not isinstance(raw, dict):
        return None
    out: Dict[str, Any] = {}
    for k in _STR_KEYS:
        v = raw.get(k)
        if v is None:
            continue
        if not isinstance(v, str) or len(v) > 1024:
            return None
        out[k] = v
    for k in ("s", "n"):
        v = raw.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0 or v > 10_000_000:
            return None
        out[k] = v
    if out.get("k") not in _RANK or not out.get("e") or not _REPO_RE.match(out.get("r", "")):
        return None
    if not _plain_rel(out.get("p")):
        return None
    if "c" in out and not _COMMIT_RE.match(out["c"]):
        return None
    return out


def _sig(path: Path) -> Optional[Tuple[int, int, int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    meta = path.with_name("meta.json")
    try:
        ms = os.stat(meta)
        return (st.st_size, st.st_mtime_ns, ms.st_size, ms.st_mtime_ns)
    except OSError:
        return (st.st_size, st.st_mtime_ns, 0, 0)


def _load(root: Path) -> Tuple[str, Optional[_Index]]:
    f = root / "kb" / "anchors" / "anchors.jsonl"
    if f.is_symlink():
        return "refused", None
    sig = _sig(f)
    if sig is None:
        return "missing", None
    if sig[0] > MAX_INDEX_BYTES:
        return "too_large", None
    key = str(root)
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and hit.sig == sig:
            return "ok", hit
        idx = _Index(sig)
        try:
            with open(f, "rb") as fh:
                for line in fh:
                    try:
                        row = _clean(json.loads(line))
                    except ValueError:
                        row = None
                    if row is None:
                        idx.dropped += 1
                        continue
                    idx.rows += 1
                    idx.by_file.setdefault((row["r"], row["p"]), []).append(row)
                    idx.by_entity.setdefault(row["e"], []).append(row)
                    if row.get("u"):
                        idx.by_entity.setdefault(row["u"], []).append(row)
            mp = f.with_name("meta.json")
            if mp.is_file() and not mp.is_symlink() and mp.stat().st_size < 4 * 1024 * 1024:
                m = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(m, dict):
                    idx.meta = {"heads": {k: v for k, v in (m.get("heads") or {}).items()
                                          if isinstance(k, str) and isinstance(v, str)},
                                "entities": m.get("entities") if isinstance(m.get("entities"), int) else None,
                                "kinds": {k: v for k, v in (m.get("kinds") or {}).items() if isinstance(v, int)},
                                "dangling_total": m.get("dangling_total") if isinstance(m.get("dangling_total"), int) else None}
        except (OSError, ValueError):
            return "error", None
        if len(_CACHE) >= _CACHE_MAX:
            _CACHE.pop(next(iter(_CACHE)))
        _CACHE[key] = idx
        return "ok", idx


def _pick(rows: List[Dict[str, Any]], line: int) -> List[Dict[str, Any]]:
    if not line:
        return list(rows)
    out = []
    for r in rows:
        if r["s"] == 0 or r["s"] <= line <= r["s"] + max(r["n"], 1) - 1:
            out.append(r)
    return out


def lookup(root: Path, project: str, *, repo: Optional[str] = None, path: Optional[str] = None,
           entity: Optional[str] = None, line: int = 0) -> Dict[str, Any]:
    """Rows for one file (``repo`` + ``path``, optionally one ``line``) or for one entity (id or uid).

    Blocking file read on the first call after a change: call it off the event loop."""
    state, idx = _load(root)
    body: Dict[str, Any] = {"kb": {"project": project, "state": state, "rows": 0, "dropped": 0,
                                   "heads": {}, "entities": None, "kinds": {}, "dangling_total": None},
                            "rows": [], "truncated": False}
    if idx is None:
        return body
    body["kb"].update(rows=idx.rows, dropped=idx.dropped, **idx.meta)
    if entity is not None:
        rows = list(idx.by_entity.get(entity, []))
    else:
        rows = _pick(idx.by_file.get((repo or "", path or ""), []), line)
    rows.sort(key=lambda r: (_RANK[r["k"]], r["r"], r["p"], r["s"], _Q_RANK.get(r.get("q", ""), 0), r["e"]))
    if len(rows) > MAX_ROWS:
        rows, body["truncated"] = rows[:MAX_ROWS], True
    body["rows"] = rows
    return body
