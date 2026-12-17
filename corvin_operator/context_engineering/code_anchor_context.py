"""Knowledge bound to the code a turn names (Corvin-Knowledge ADR-2355, T-0617).

When a task names a code location - ``core/console/corvin_console/kb_projection.py:120`` or ``CorvinOS:core/x.py`` - the entries the
derived line index binds to that file or line are handed to the brief: id, title, status, how the line is bound, a superseded entry flagged,
and the core of its Decision. The worker then starts from the recorded decision instead of rediscovering it.

Read-only and bounded: the index (``<KB>/kb/anchors/anchors.jsonl``, built by the KB's ``scripts/code_anchors.py``) is scanned once per
turn with a substring filter, at most ``MAX_LOCATIONS`` locations and ``MAX_ENTRIES`` entries each, every text capped. No code from the
knowledge base is imported or run. The knowledge base is the one the console binds to the turn's tenant (``kb_projection.kb_repo``); where
that module is not importable, only the operator tenant falls back to ``CORVIN_KB_REPO`` or the ``Corvin-Knowledge`` checkout next to
this repository - another tenant never reads the operator's knowledge base.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Optional

MAX_LOCATIONS = 3
MAX_ENTRIES = 4
MAX_DECISION_CHARS = 500
MAX_INDEX_BYTES = 128 * 1024 * 1024
KIND_RANK = {"declared": 0, "mention": 1, "blame": 2, "evidence": 3, "path": 4, "touched": 5}
KIND_WORDS = {"declared": "declared by the entry", "mention": "the id is written on the line",
              "blame": "introduced by a commit the entry is bound to", "evidence": "a task's done evidence",
              "path": "named in the entry's paths:", "touched": "a bound commit touched the file"}
#: a repo-relative path with at least one slash and an extension, optionally `Repo:` before and `:line` after
LOC_RE = re.compile(r"(?<![\w/.-])(?:(?P<repo>[A-Z][A-Za-z0-9._-]{1,99}):)?(?P<path>(?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]{1,8})"
                    r"(?::(?P<line>\d{1,7}))?(?![\w/])")
_TYPE_DIRS = {"ADR": ("decisions",), "CONCEPT": ("concepts",), "IDEA": ("ideas",), "PLAN": ("implementation-plans", "implementation"),
              "REVIEW": ("adversarial-reviews", "reviews"), "NOTE": ("notes",), "T": ("kb/tasks",), "E": ("kb/epics",),
              "I": ("kb/initiatives",)}
_ID_RE = re.compile(r"^(ADR|CONCEPT|IDEA|PLAN|REVIEW|NOTE|T|E|I)-\d{2,5}$")


def locations(task: str) -> list[tuple[Optional[str], str, int]]:
    """The code locations a task names, in order, without duplicates: (repo or None, path, line or 0)."""
    out: list[tuple[Optional[str], str, int]] = []
    for m in LOC_RE.finditer(task or ""):
        path = m.group("path")
        if path.startswith(("http", "www.")) or ".." in path.split("/"):
            continue
        loc = (m.group("repo"), path, int(m.group("line") or 0))
        if loc not in out:
            out.append(loc)
        if len(out) >= MAX_LOCATIONS:
            break
    return out


def kb_root(tenant: str) -> Optional[Path]:
    """The knowledge base bound to *tenant*, or None. Never the operator's for another tenant."""
    try:
        from corvin_console import kb_projection  # noqa: PLC0415 - the console's binding, when this process has it
        return kb_projection.kb_repo(tenant)
    except ImportError:
        pass
    if tenant != os.environ.get("CORVIN_KB_TENANT", "_default"):
        return None
    def is_kb(p: Path) -> bool:   # kb_projection._is_kb: the same two marker files
        return (p / "scripts" / "kb.py").is_file() and (p / "kb" / "_meta" / "sources.yaml").is_file()
    env = os.environ.get("CORVIN_KB_REPO")
    if env:
        return Path(env).expanduser() if is_kb(Path(env).expanduser()) else None
    sibling = Path(__file__).resolve().parents[2].parent / "Corvin-Knowledge"
    return sibling if is_kb(sibling) else None


def _rows(index: Path, locs: list[tuple[Optional[str], str, int]]) -> dict[tuple, list[dict]]:
    # the quoted path as a cheap pre-filter, whatever separators the writer used; the field itself is compared after parsing
    needles = {json.dumps(p, ensure_ascii=False): (r, p, ln) for r, p, ln in locs}
    found: dict[tuple, list[dict]] = {loc: [] for loc in locs}
    with open(index, encoding="utf-8") as fh:
        for line in fh:
            for needle, loc in needles.items():
                if needle not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                repo, path, ln = loc
                if row.get("p") != path or (repo and row.get("r") != repo):
                    continue
                s, n = int(row.get("s") or 0), int(row.get("n") or 0)
                if ln and s and not (s <= ln <= s + max(n, 1) - 1):
                    continue
                if row.get("k") == "touched":
                    continue
                found[loc].append(row)
    return found


def _split_fm(text: str) -> tuple[dict, str]:
    m = re.match(r"---\r?\n(.*?)\r?\n---\r?\n", text, re.S)
    if not m:
        return {}, text
    try:
        import yaml  # noqa: PLC0415
        fm = yaml.safe_load(m.group(1))
    except Exception:  # noqa: BLE001 - a broken frontmatter is a missing title, not a failed turn
        fm = {}
    return (fm if isinstance(fm, dict) else {}), text[m.end():]


def _section(body: str, name: str) -> str:
    m = re.search(r"^#{2,3}\s+" + name + r"\b.*?\n(.*?)(?=^#{1,3}\s|\Z)", body, re.S | re.M | re.I)
    if not m:
        return ""
    text = re.sub(r"\n{2,}", "\n", m.group(1).strip())
    return text if len(text) <= MAX_DECISION_CHARS else text[:MAX_DECISION_CHARS - 1] + "…"


def _entry(kb: Path, ident: str) -> Optional[dict]:
    """The entry's file by its id (the live file wins over a superseded twin); title, status, supersedes and the core of its Decision."""
    if not _ID_RE.match(ident or ""):
        return None
    cands = []
    for d in _TYPE_DIRS.get(ident.split("-")[0], ()):
        folder = kb / d
        if folder.is_dir():
            cands += [f for f in folder.glob(f"{ident}-*.md") if f.is_file() and not f.is_symlink()]
    best = None
    for f in sorted(cands):
        try:
            if f.stat().st_size > 512 * 1024 or not f.resolve().is_relative_to(kb.resolve()):
                continue
            fm, body = _split_fm(f.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue
        e = {"id": ident, "title": str(fm.get("title") or ""), "status": str(fm.get("status") or ""),
             "supersedes": [str(x) for x in (fm.get("supersedes") or []) if isinstance(x, (str, int))][:5],
             "decision": _section(body, "Decision") or _section(body, "The Method") or _section(body, "Summary")}
        if best is None or (best["status"] == "superseded" and e["status"] != "superseded"):
            best = e
    return best


def bound_knowledge(task: str, tenant: str) -> list[dict]:
    """[{location, entries: [{id, title, status, how, decision, supersedes}]}] for the locations *task* names; [] when none is bound."""
    locs = locations(task)
    if not locs:
        return []
    kb = kb_root(tenant)
    if kb is None:
        return []
    index = kb / "kb" / "anchors" / "anchors.jsonl"
    try:
        if index.is_symlink() or not index.is_file() or index.stat().st_size > MAX_INDEX_BYTES:
            return []
    except OSError:
        return []
    out = []
    for (repo, path, ln), rows in _rows(index, locs).items():
        rows.sort(key=lambda r: (KIND_RANK.get(r.get("k"), 9), str(r.get("e"))))
        entries, seen = [], set()
        for r in rows:
            ident = str(r.get("e") or "")
            if ident in seen:
                continue
            seen.add(ident)
            e = _entry(kb, ident)
            if e is None:
                continue
            e["how"] = KIND_WORDS.get(r.get("k"), str(r.get("k")))
            if r.get("c"):
                e["commit"] = str(r["c"])[:9]
            entries.append(e)
            if len(entries) >= MAX_ENTRIES:
                break
        if entries:
            label = f"{repo + ':' if repo else ''}{path}{':' + str(ln) if ln else ''}"
            out.append({"location": label, "entries": entries})
    return out


def render_lines(items: Any) -> list[str]:
    """The brief's section for :func:`bound_knowledge` (empty in, nothing out)."""
    lines: list[str] = []
    for item in items or []:
        lines.append(f"Knowledge bound to {item['location']} (code line index - read these before changing it):")
        for e in item["entries"]:
            head = f"  - {e['id']} ({e['status'] or 'no status'}) {e['title']}".rstrip() + f" [{e['how']}"
            head += f", commit {e['commit']}]" if e.get("commit") else "]"
            if e["status"] == "superseded":
                head += " - SUPERSEDED: follow its successor before relying on it"
            lines.append(head)
            if e.get("decision"):
                lines.append("    Decides: " + e["decision"].replace("\n", "\n    "))
    return lines
