"""Tenant backup & restore — console control for ADR-2362 (Corvin-Knowledge).

Backs the tenant's data up to an operator-configured git repo and restores
from it. Grew out of a 2026-12-18 incident: the live tenant got wiped and
reinstalled with no tested restore path — only a hand-maintained shell
script (``restore-tenant.sh`` in the backup repo) that Claude Code itself
could not run (the path-gate hook fail-closes on any write into the live
tenant tree, by design). This module is the backend for a Settings panel
so a restore does not depend on a human remembering/typing the right shell
commands under pressure.

Two distinct capabilities, two distinct risk levels:

* **Backup** (``POST .../backup``) is additive — it only ever pushes the
  live tenant's state further into the repo. Safe to automate, no re-auth.
* **Restore** (``POST .../restore``) overwrites live tenant data and is
  gated behind ``verify_reauth`` (ADR-0533-style possession proof) plus an
  explicit ``confirm: true`` body field. It is also deliberately split from
  **restart** (``POST .../restart-service``): restoring files and killing
  the process serving the request are two different blast radii, and this
  console *is* the process whose own child spawns a live Claude Code
  session — an automatic self-restart as a side effect of one API call is
  exactly the kind of thing that should never be implicit here.

Directory scope is intentionally the SAME list ``restore-tenant.sh`` in the
backup repo uses, so the CLI tool and this panel can never silently diverge
on "what counts as tenant data". ``global/audit.jsonl`` (the live hash
chain) and ``global/audit.jsonl.lock`` are excluded from every restore,
unconditionally, regardless of mode — rewriting the chain is an absolute
must-not (ADR-0232/0233).
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, status as http_status
from pydantic import BaseModel, Field

from .. import audit as console_audit
from ..deps import require_csrf, require_session, verify_reauth
from .. import auth as session_auth
from .. import _bootstrap

_forge_paths = _bootstrap.forge_paths

router = APIRouter(prefix="/tenant-backup")

# Only an exact https://github.com/<owner>/<repo>[.git] form is accepted.
# git treats its "URL" argument as a possible command (``ext::sh -c ...``,
# ``fd::N``, a leading ``-`` turning into an option); an operator-supplied
# string reaches a real `git clone`/`git remote set-url` subprocess call
# below, so this allowlist is the only thing standing between a config
# field and command execution. Widening it needs a second look, not a
# one-line relaxation.
_REPO_URL_RE = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+(?:\.git)?$")

# Kept identical to restore-tenant.sh's directory list (BACKUP-GUIDE.md,
# veegee82/tenant-shumway). Update both together.
_TENANT_DIRS = (
    "global", "voice", "cowork", "datasource_connections", "plugins",
    "sessions", "packages", "forge", "skill-forge", "session_ledger",
    "learning", "knowledge", "projects", "workflows", "skills", "compute",
    "office",  # documents, spreadsheets, presentations and files (core/office)
    "canvases",  # drawings (Paint, a chat's canvas), which the office storage lists
)

# The live hash chain is excluded via _excluded_relpaths() below (resolved
# through the canonical tenant_audit_chain(), not a hand-typed path).


def _tenant_root(tenant_id: str) -> Path:
    return _forge_paths.tenant_home(tenant_id)


def _state_dir(tenant_id: str) -> Path:
    """Root for this feature's OWN bookkeeping (config, git cache, pre-restore
    snapshots) — deliberately OUTSIDE ``tenant_home()``, i.e. outside every
    name in ``_TENANT_DIRS``. ``global/`` is itself one of the mirrored
    directories; a cache living under it would copy itself into itself on
    every backup (observed: infinitely nested
    ``global/tenant_backup/repo_cache/global/tenant_backup/repo_cache/...``
    until the path-length limit aborted the git command)."""
    return _forge_paths.corvin_home() / "tenant_backup_state" / tenant_id


def _config_path(tenant_id: str) -> Path:
    return _state_dir(tenant_id) / "config.json"


def _repo_cache_dir(tenant_id: str) -> Path:
    return _state_dir(tenant_id) / "repo_cache"


def _snapshot_dir(tenant_id: str) -> Path:
    return _state_dir(tenant_id) / "snapshots"


def _load_config(tenant_id: str) -> dict[str, Any]:
    p = _config_path(tenant_id)
    if not p.exists():
        return {"repo_url": None, "branch": "main", "last_backup": None, "last_restore": None}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"repo_url": None, "branch": "main", "last_backup": None, "last_restore": None}


def _save_config(tenant_id: str, cfg: dict[str, Any]) -> None:
    p = _config_path(tenant_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp.replace(p)


def _run_git(args: list[str], cwd: Path) -> str:
    """Run git with a fixed argv (never shell=True) and a short timeout —
    a hung clone/push must not wedge the thread pool indefinitely."""
    res = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True,
        timeout=120, check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {res.stderr.strip()[:500]}")
    return res.stdout.strip()


def _ensure_repo_cache(tenant_id: str, repo_url: str, branch: str) -> Path:
    cache = _repo_cache_dir(tenant_id)
    if not (cache / ".git").exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        if cache.exists():
            shutil.rmtree(cache)
        try:
            _run_git(["clone", "--branch", branch, repo_url, str(cache)], cwd=cache.parent)
        except RuntimeError:
            # First-ever backup to a brand-new/empty repo: the branch doesn't
            # exist yet, so a branch-pinned clone fails. Clone the (empty)
            # repo plainly and create the branch locally — the first commit
            # below is what gives it something to push.
            _run_git(["clone", repo_url, str(cache)], cwd=cache.parent)
            _run_git(["checkout", "-b", branch], cwd=cache)
        # Local-only identity so a commit never depends on the operating
        # system account having git user.name/user.email configured.
        _run_git(["config", "user.name", "Corvin Console"], cwd=cache)
        _run_git(["config", "user.email", "console@corvin.local"], cwd=cache)
    else:
        _run_git(["fetch", "origin", branch], cwd=cache)
        _run_git(["checkout", branch], cwd=cache)
        _run_git(["reset", "--hard", f"origin/{branch}"], cwd=cache)
    return cache


def _excluded_relpaths(tenant_id: str) -> set[Path]:
    """Paths (relative to the tenant root) that NEVER move in either
    direction, computed from the canonical resolver rather than a hand-typed
    "global/forge/audit.jsonl" — composing an audit-chain path by hand is
    itself a listed must-not. ``global/`` is one of ``_TENANT_DIRS`` and the
    live chain lives two levels under it; a shallow, top-level-only
    exclusion check never sees that deep (caught by
    ``test_every_mutation_is_audited_on_the_tenant_chain``: a *second*
    backup/restore cycle copied the growing live chain into the git cache
    and then a restore copied an OLDER cached chain back over the live one —
    a truncation the writer's own tail check flagged immediately)."""
    root = _tenant_root(tenant_id)
    chain = _forge_paths.tenant_audit_chain(tenant_id)
    rel = chain.relative_to(root)
    return {rel, rel.with_name(rel.name + ".lock")}


def _mirror_tree(src_root: Path, dst_root: Path, rel: Path, excluded: set[Path], *, delete: bool) -> None:
    """Copy ``src_root/rel`` -> ``dst_root/rel``, recursing so every
    ``excluded`` path (relative to ``src_root``/``dst_root``, checked at
    FULL depth, not just the top level) is skipped in both directions.
    ``delete=True`` removes dst entries absent from src (mirror);
    ``delete=False`` only adds/updates (merge)."""
    src = src_root / rel
    dst = dst_root / rel
    if not src.exists():
        if delete and dst.exists():
            shutil.rmtree(dst)
        return
    dst.mkdir(parents=True, exist_ok=True)
    src_names = {p.name for p in src.iterdir()}
    if delete and dst.is_dir():
        for existing in list(dst.iterdir()):
            if (rel / existing.name) in excluded:
                continue
            if existing.name not in src_names:
                if existing.is_dir():
                    shutil.rmtree(existing)
                else:
                    existing.unlink()
    for item in src.iterdir():
        item_rel = rel / item.name
        if item_rel in excluded:
            continue
        if item.is_dir():
            _mirror_tree(src_root, dst_root, item_rel, excluded, delete=delete)
        else:
            shutil.copy2(item, dst_root / item_rel)


def _do_backup(tenant_id: str, cfg: dict[str, Any]) -> dict[str, Any]:
    repo_url = cfg["repo_url"]
    branch = cfg.get("branch", "main")
    cache = _ensure_repo_cache(tenant_id, repo_url, branch)
    tenant_root = _tenant_root(tenant_id)
    excluded = _excluded_relpaths(tenant_id)

    for name in _TENANT_DIRS:
        _mirror_tree(tenant_root, cache, Path(name), excluded, delete=True)

    _run_git(["add", "-A"], cwd=cache)
    diff = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=str(cache), timeout=30,
    )
    if diff.returncode == 0:
        return {"changed": False, "commit": None}

    stat_out = _run_git(["diff", "--cached", "--stat"], cwd=cache)
    files_changed = max(0, len(stat_out.splitlines()) - 1) if stat_out else 0
    _run_git(["commit", "-m", f"[Corvin Console] tenant snapshot - {time.strftime('%Y-%m-%d %H:%M:%S')}"], cwd=cache)
    _run_git(["push", "origin", branch], cwd=cache)
    commit_sha = _run_git(["rev-parse", "HEAD"], cwd=cache)
    return {"changed": True, "commit": commit_sha, "files_changed": files_changed}


def _do_restore(tenant_id: str, cfg: dict[str, Any], *, mode: str, ref: str) -> dict[str, Any]:
    repo_url = cfg["repo_url"]
    branch = cfg.get("branch", "main")
    cache = _ensure_repo_cache(tenant_id, repo_url, branch)
    if ref not in ("HEAD", branch):
        _run_git(["checkout", ref], cwd=cache)

    tenant_root = _tenant_root(tenant_id)
    excluded = _excluded_relpaths(tenant_id)

    snap_dir = _snapshot_dir(tenant_id)
    snap_dir.mkdir(parents=True, exist_ok=True)
    snapshot_epoch = int(time.time())
    snapshot_path = snap_dir / f"pre-restore-{snapshot_epoch}.tar"
    with tarfile.open(snapshot_path, "w") as tf:
        for name in _TENANT_DIRS:
            d = tenant_root / name
            if d.exists():
                tf.add(d, arcname=name)

    dirs_restored: list[str] = []
    for name in _TENANT_DIRS:
        if not (cache / name).exists():
            continue  # a backup from before this directory was saved says nothing about it: keep what is here
        _mirror_tree(cache, tenant_root, Path(name), excluded, delete=(mode == "full"))
        dirs_restored.append(name)

    if ref not in ("HEAD", branch):
        _run_git(["checkout", branch], cwd=cache)

    return {
        "mode": mode,
        "ref": ref,
        "dirs_restored": dirs_restored,
        "snapshot_path": str(snapshot_path),
        "snapshot_epoch": snapshot_epoch,
    }


# ── Pydantic request/response models ─────────────────────────────────────

class BackupConfigIn(BaseModel):
    repo_url: str = Field(..., max_length=300)
    branch: str = Field(default="main", max_length=100, pattern=r"^[\w.\-/]+$")


class RestoreIn(BaseModel):
    mode: str = Field(default="merge", pattern=r"^(merge|full)$")
    ref: str = Field(default="HEAD", max_length=100)
    confirm: bool = Field(default=False)
    re_auth_token: str = Field(default="")


class RestartIn(BaseModel):
    re_auth_token: str = Field(default="")


# ── Routes ────────────────────────────────────────────────────────────────

@router.get("/status")
async def get_status(
    rec: Annotated[session_auth.SessionRecord, Depends(require_session)],
) -> dict[str, Any]:
    cfg = _load_config(rec.tenant_id)
    cache_present = (_repo_cache_dir(rec.tenant_id) / ".git").exists()
    return {
        "configured": bool(cfg.get("repo_url")),
        "repo_url": cfg.get("repo_url"),
        "branch": cfg.get("branch", "main"),
        "last_backup": cfg.get("last_backup"),
        "last_restore": cfg.get("last_restore"),
        "repo_cache_present": cache_present,
        "directories": list(_TENANT_DIRS),
    }


@router.put("/config")
async def put_config(
    body: BackupConfigIn,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    if not _REPO_URL_RE.match(body.repo_url):
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST,
            detail="repo_url must be an exact https://github.com/<owner>/<repo>[.git] URL",
        )
    cfg = _load_config(rec.tenant_id)
    cfg["repo_url"] = body.repo_url
    cfg["branch"] = body.branch
    await asyncio.to_thread(_save_config, rec.tenant_id, cfg)
    console_audit.system_event(
        tenant_id=rec.tenant_id,
        event="tenant_backup.config_updated",
        details={"tenant_id": rec.tenant_id, "branch": body.branch},
        severity="INFO",
    )
    return {"ok": True, "repo_url": cfg["repo_url"], "branch": cfg["branch"]}


@router.post("/backup")
async def post_backup(
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    cfg = _load_config(rec.tenant_id)
    if not cfg.get("repo_url"):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, detail="no backup repo configured")

    console_audit.system_event(
        tenant_id=rec.tenant_id,
        event="tenant_backup.backup_started",
        details={"tenant_id": rec.tenant_id, "branch": cfg.get("branch", "main")},
        severity="INFO",
    )
    try:
        result = await asyncio.to_thread(_do_backup, rec.tenant_id, cfg)
    except Exception as exc:
        console_audit.system_event(
            tenant_id=rec.tenant_id,
            event="tenant_backup.backup_failed",
            details={"tenant_id": rec.tenant_id, "reason": type(exc).__name__},
            severity="WARNING",
        )
        raise HTTPException(http_status.HTTP_502_BAD_GATEWAY, detail=f"backup failed: {exc}") from exc

    if result["changed"]:
        cfg["last_backup"] = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "commit": result["commit"],
            "files_changed": result.get("files_changed", 0),
        }
        await asyncio.to_thread(_save_config, rec.tenant_id, cfg)

    console_audit.system_event(
        tenant_id=rec.tenant_id,
        event="tenant_backup.backup_completed",
        details={
            "tenant_id": rec.tenant_id,
            "changed": result["changed"],
            "commit": result.get("commit") or "",
        },
        severity="INFO",
    )
    return {"ok": True, **result}


@router.post("/restore")
async def post_restore(
    body: RestoreIn,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    if not verify_reauth(rec, body.re_auth_token):
        console_audit.system_event(
            tenant_id=rec.tenant_id,
            event="tenant_backup.restore_failed",
            details={"tenant_id": rec.tenant_id, "reason": "reauth-failed"},
            severity="WARNING",
        )
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, detail="re-authentication required")
    if not body.confirm:
        raise HTTPException(
            http_status.HTTP_400_BAD_REQUEST,
            detail="restore requires confirm=true — this overwrites live tenant data",
        )
    cfg = _load_config(rec.tenant_id)
    if not cfg.get("repo_url"):
        raise HTTPException(http_status.HTTP_400_BAD_REQUEST, detail="no backup repo configured")

    console_audit.system_event(
        tenant_id=rec.tenant_id,
        event="tenant_backup.restore_started",
        details={"tenant_id": rec.tenant_id, "mode": body.mode, "ref": body.ref},
        severity="WARNING",
    )
    try:
        result = await asyncio.to_thread(_do_restore, rec.tenant_id, cfg, mode=body.mode, ref=body.ref)
    except Exception as exc:
        console_audit.system_event(
            tenant_id=rec.tenant_id,
            event="tenant_backup.restore_failed",
            details={"tenant_id": rec.tenant_id, "reason": type(exc).__name__},
            severity="ERROR",
        )
        raise HTTPException(http_status.HTTP_502_BAD_GATEWAY, detail=f"restore failed: {exc}") from exc

    console_audit.system_event(
        tenant_id=rec.tenant_id,
        event="tenant_backup.restore_snapshot_created",
        details={"tenant_id": rec.tenant_id, "snapshot_epoch": result["snapshot_epoch"]},
        severity="INFO",
    )

    cfg["last_restore"] = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": body.mode,
        "ref": body.ref,
        "snapshot_path": result["snapshot_path"],
    }
    await asyncio.to_thread(_save_config, rec.tenant_id, cfg)

    console_audit.system_event(
        tenant_id=rec.tenant_id,
        event="tenant_backup.restore_completed",
        details={"tenant_id": rec.tenant_id, "mode": body.mode, "dirs_restored": len(result["dirs_restored"])},
        severity="WARNING",
    )
    return {
        "ok": True,
        **result,
        "restart_required": True,
        "restart_hint": "Call POST /v1/console/tenant-backup/restart-service when ready — "
                         "restoring files does not restart the process for you.",
    }


@router.post("/restart-service")
async def post_restart_service(
    body: RestartIn,
    rec: Annotated[session_auth.SessionRecord, Depends(require_csrf)],
) -> dict[str, Any]:
    """Deliberately separate from /restore. This console IS the process
    serving this request, and a child of this same service is what runs
    the Claude Code session that may have just prepared the restore — an
    implicit self-kill as a side effect of a *different* button is exactly
    the failure mode this split exists to avoid."""
    if not verify_reauth(rec, body.re_auth_token):
        raise HTTPException(http_status.HTTP_403_FORBIDDEN, detail="re-authentication required")
    console_audit.system_event(
        tenant_id=rec.tenant_id,
        event="tenant_backup.restart_requested",
        details={"tenant_id": rec.tenant_id},
        severity="WARNING",
    )

    async def _delayed_restart() -> None:
        await asyncio.sleep(1.5)
        await asyncio.to_thread(
            subprocess.run,
            ["systemctl", "--user", "restart", "corvin-webui"],
            check=False, timeout=30,
        )

    asyncio.create_task(_delayed_restart())
    return {"ok": True, "restarting_in_s": 1.5}
