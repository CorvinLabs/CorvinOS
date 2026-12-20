"""Standalone FastAPI application for native (non-Docker) deployments.

Usage
-----
Start directly::

    uvicorn corvin_console.standalone:create_app --factory \
        --host 127.0.0.1 --port 8000 --no-proxy-headers \
        --ws-ping-interval 20 --ws-ping-timeout 30

Or simply::

    python -m corvin_console.standalone

The ``--ws-ping-interval`` flag enables protocol-level WebSocket pings (RFC 6455
opcode 0x9) every 20 s. These keep connections alive through proxies that drop idle
sockets after 60 s, and work even during long tool calls when no data frames flow.

Or via ``corvin serve`` / ``corvin start`` (pip-install path).

The app exposes:
  /v1/console/...   Console REST API (all existing routes)
  /console/         React SPA (served from web-next/dist/)
  /local-stats      Local stats HTML dashboard
  /                 Redirect → /v1/console/auth/local-login

local-login creates a session automatically for localhost operators and
redirects to /console/, landing directly on the chat page. Engine key and
bridge-channel configuration live in Settings → Engines / Settings →
Bridges (no first-run wizard gates access to chat).

Bind address + proxy headers (adversarial review E-08, 2026-09-03)
------------------------------------------------------------------
The ONLY credential behind an owner session is the TCP peer address of
``/v1/console/auth/local-login`` (loopback → owner). Two deployment rules
follow, and both defaults here enforce them:

* **Bind ``127.0.0.1`` by default** (``__main__`` below and ``corvin serve``).
  Binding ``0.0.0.0`` exposes every unauthenticated surface to the LAN; do it
  only behind an authenticating reverse proxy that you control.
* **Never trust proxy headers.** uvicorn's default ``ProxyHeadersMiddleware``
  rewrites ``request.client`` from ``X-Forwarded-For`` whenever the peer is
  loopback — i.e. exactly when a same-host reverse proxy or tunnel sits in
  front of the console. A proxy that does not stamp the header would then
  mint an owner session for every remote visitor, and one that does lets the
  header value decide. ``__main__`` therefore runs uvicorn with
  ``proxy_headers=False`` / ``forwarded_allow_ips=None``; pass
  ``--no-proxy-headers`` when launching uvicorn by hand. local-login MUST NOT
  sit behind a proxy that forwards anonymous traffic.

Headless API-only mode (ADR-0241/0243, feature flag ``headless_api_mode``,
default off) removes every browser surface from THIS app: no /console/ mount,
no /local-stats, and / answers ``{"status": "ok", "ui": "headless"}`` instead of
redirecting into a login hop that ends at a SPA which is not there. The REST API
is untouched — the mode is API-only, not off.
"""
from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path


def _use_os_trust_store() -> None:
    """Anchor this process's outbound-TLS verification to the OPERATING-SYSTEM
    trust store instead of Python's bundled ``certifi`` CA list.

    A TLS-inspecting corporate proxy (e.g. [CORPORATE-PROXY], 2026-09-15 live finding)
    re-signs every outbound HTTPS connection with an internal root CA that lives
    in the Windows/macOS/Linux OS trust store but NOT in ``certifi/cacert.pem``.
    Every certifi-based client in the console process then fails with
    ``CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate`` — the
    marketplace index fetch, A2A pairing, custom-provider probes, GitHub/
    federation sync and local-stats calls (all ``httpx``/``requests``). Bedrock
    itself is reached through the ``claude`` CLI child process, which handles its
    own TLS, so this does not affect chat — it fixes the console's OWN egress.

    ``truststore`` reads the OS store (which HAS the corporate root), so
    verification stays fully ON — it is NOT disabled, only pointed at the store
    that actually contains the CA. Guarded: a missing ``truststore`` or any
    injection error leaves the default ``certifi`` behaviour exactly as before,
    so this only ever ADDS a working trust path. Mirrors
    ``corvin_operator/voice/scripts/say.py::_use_os_trust_store`` (the same fix for the
    voice subprocess). Runs at module import — before uvicorn imports the app or
    ``boot_platform`` runs — so it is in force before any socket opens.
    """
    try:
        import truststore  # type: ignore[import-not-found]
        truststore.inject_into_ssl()
    except Exception:  # noqa: BLE001 — trust-store setup must never break console boot
        pass


_use_os_trust_store()


from .body_cap import standalone_cap_for as _standalone_cap_for  # noqa: E402
from .body_cap import make_body_cap_middleware as _make_body_cap_middleware  # noqa: E402


def _tripwire_assert_all() -> None:
    """Run the ADR-0232/0233 boot tripwires from ``corvin_compliance_reports``.

    Same helper as ``corvin_gateway.app._tripwire_assert_all``: extend sys.path
    the way ``audit.py`` does, then REQUIRE the import — a missing checker is a
    boot failure, not a passed check (F-A2).
    """
    try:
        from corvin_compliance_reports.tripwire import assert_all
    except ImportError:
        compliance_root = Path(__file__).resolve().parents[3] / "core" / "compliance"
        if compliance_root.is_dir() and str(compliance_root) not in sys.path:
            sys.path.append(str(compliance_root))
        from corvin_compliance_reports.tripwire import assert_all
    assert_all()


# CRITICAL: Set CORVIN_HOME BEFORE any imports that call corvin_home().
# When the console runs as a service from within a repo checkout, _forge_paths.corvin_home()
# would detect repo context and return repo/.corvin, breaking session storage symmetry.
# This must run BEFORE `from .app import` which uses corvin_home() in app.py.
if not os.environ.get("CORVIN_HOME"):
    os.environ["CORVIN_HOME"] = str(Path.home() / ".corvin")

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .app import mount_static, router

_LOCAL_STATS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
 <meta charset="UTF-8">
 <meta name="viewport" content="width=device-width,initial-scale=1">
 <title>CorvinOS — Lokale Stats</title>
 <style>
  *, *::before, *::after { box-sizing: border-box; }
  :root { --bg:#f9f7f4; --bg-card:#fff; --border:#e5e0d8; --text:#2a2420; --muted:#7a7066;
          --amber:#e8a83a; --green:#22c55e; --green-dim:rgba(34,197,94,.08); }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
         background:var(--bg); color:var(--text); }
  .hero { max-width:900px; margin:0 auto; padding:3rem 1.5rem 1.5rem; }
  .hero h1 { font-size:clamp(1.6rem,3vw,2.4rem); margin:0 0 .5rem;
              font-family:Georgia,serif; display:flex; align-items:center; gap:.5rem; }
  .hero p  { color:var(--muted); margin:0; }
  .dot { width:10px; height:10px; border-radius:50%; background:var(--green);
         display:inline-block; animation:pulse 2s ease-in-out infinite; }
  @keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr));
          gap:1rem; max-width:900px; margin:1.5rem auto; padding:0 1.5rem; }
  .card { background:var(--bg-card); border:1px solid var(--border); border-radius:10px;
          padding:1.25rem 1rem; text-align:center; }
  .card.green { border-color:rgba(34,197,94,.3); background:var(--green-dim); }
  .val { font-size:2rem; font-weight:800; color:var(--amber); line-height:1;
         margin-bottom:.3rem; font-variant-numeric:tabular-nums; }
  .card.green .val { color:var(--green); }
  .lbl { font-size:.82rem; color:var(--muted); font-weight:600; }
  .sub { font-size:.72rem; color:var(--muted); margin-top:.2rem; opacity:.75; }
  .info { max-width:900px; margin:0 auto 2rem; padding:0 1.5rem;
          display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:.75rem; }
  .row  { background:var(--bg-card); border:1px solid var(--border); border-radius:8px;
          padding:.75rem 1rem; display:flex; justify-content:space-between; align-items:center; }
  .row-k { font-size:.82rem; color:var(--muted); }
  .row-v { font-size:.82rem; font-weight:600; color:var(--text); font-family:monospace; }
  .badge { display:inline-block; padding:.15em .5em; border-radius:4px; font-size:.72rem;
           font-weight:700; }
  .badge.on  { background:rgba(34,197,94,.15); color:#15803d; }
  .badge.off { background:rgba(239,68,68,.1);  color:#b91c1c; }
  .ts { text-align:right; font-size:.72rem; color:var(--muted); padding:0 1.5rem .5rem; max-width:900px; margin:0 auto; }
  .err { background:#fef2f2; border:1px solid #fecaca; border-radius:8px;
         padding:.65rem 1rem; font-size:.82rem; color:#991b1b;
         max-width:900px; margin:1rem auto; padding-left:1.5rem; display:none; }
  @media(max-width:500px){.val{font-size:1.6rem}}
 </style>
</head>
<body>
 <div class="hero">
  <h1><span class="dot"></span>CorvinOS — Lokale Stats</h1>
  <p>Diese Instanz live, aus lokalen Daten — kein externes API nötig.</p>
 </div>
 <div class="err" id="err">Fehler beim Laden — Console läuft?</div>
 <div class="grid" id="tiles">
  <div class="card green"><div class="val" id="t-uptime">—</div><div class="lbl">Uptime</div></div>
  <div class="card"><div class="val" id="t-version">—</div><div class="lbl">Version</div></div>
  <div class="card"><div class="val" id="t-engine">—</div><div class="lbl">Engine</div></div>
  <div class="card"><div class="val" id="t-sessions">—</div><div class="lbl">Aktive Sessions</div><div class="sub">letzte 5 Min</div></div>
 </div>
 <div class="info" id="info">
  <div class="row"><span class="row-k">Plattform</span><span class="row-v" id="i-platform">—</span></div>
  <div class="row"><span class="row-k">Python</span><span class="row-v" id="i-python">—</span></div>
  <div class="row"><span class="row-k">Instance ID</span><span class="row-v" id="i-iid">—</span></div>
  <div class="row"><span class="row-k">Ping (Telemetrie)</span><span id="i-ping">—</span></div>
  <div class="row"><span class="row-k">Heartbeat-Thread</span><span id="i-hb">—</span></div>
 </div>
 <div class="ts" id="ts"></div>

 <script>
 (function(){
  function load(){
   fetch('/v1/console/local-stats',{credentials:'include'})
    .then(function(r){if(!r.ok)throw new Error(r.status);return r.json();})
    .then(function(d){
     document.getElementById('err').style.display='none';
     document.getElementById('t-uptime').textContent  = d.uptime_label||'—';
     document.getElementById('t-version').textContent = d.version||'—';
     document.getElementById('t-engine').textContent  = (d.engine||'—').replace('_',' ');
     var s=d.active_sessions; document.getElementById('t-sessions').textContent=s>=0?s:'?';
     document.getElementById('i-platform').textContent = d.platform||'—';
     document.getElementById('i-python').textContent   = d.python||'—';
     document.getElementById('i-iid').textContent      = d.instance_id||'—';
     function badge(v,y,n){return '<span class="badge '+(v?'on':'off')+'">'+(v?y:n)+'</span>';}
     document.getElementById('i-ping').innerHTML = badge(d.ping_enabled,'Aktiv','Deaktiviert');
     document.getElementById('i-hb').innerHTML   = badge(d.heartbeat_alive,'Läuft','Gestoppt');
     document.getElementById('ts').textContent   = 'Aktualisiert: '+d.sampled_at;
    })
    .catch(function(){document.getElementById('err').style.display='block';});
  }
  load();
  setInterval(load,30000);
 })();
 </script>
</body>
</html>"""

log = logging.getLogger(__name__)

# ── Persistent logging (2026-07-30) ────────────────────────────────────────
#
# `corvin-serve` runs this app via `uvicorn corvin_console.standalone:
# create_app --factory` (ops/launcher/corvin/serve_backend.py::start()) — a
# path that NEVER reaches this module's `if __name__ == "__main__":` block
# (that only fires for `python -m corvin_console.standalone`, which nothing
# in production actually invokes), so the `logging.basicConfig()` call
# there never runs for a real install. Worse, the Windows autostart path
# (install.ps1's hidden Scheduled Task supervisor, `-NoNewWindow`) gives the
# process no attached console at all — so every `log.warning(...)` /
# `log.error(...)` anywhere in the console (bridges.py's Discord/Telegram
# token-validation failures, plugin load errors, ...) went to a stderr that
# nothing was reading. A real bug (a 500 on Discord bot-token validation)
# was reported live with no way to see WHY short of stopping the background
# service and re-running in a visible terminal — a real but heavy ask every
# single time. This makes a durable log file exist unconditionally.
def _configure_persistent_logging() -> None:
    """Attach a rotating file handler to the root logger, once, regardless
    of how this process was launched. Idempotent (checks for an existing
    handler first) and fully best-effort: any failure here must never
    block console startup — logging infrastructure is not allowed to be a
    single point of failure for the thing it exists to help debug."""
    try:
        import logging.handlers as _lh

        import forge.paths as _fp  # type: ignore[import]

        log_dir = _fp.corvin_home() / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "console.log"

        root = logging.getLogger()
        for h in root.handlers:
            if getattr(h, "_corvin_console_log", False):
                return  # already configured — e.g. a uvicorn --reload re-import

        handler = _lh.RotatingFileHandler(
            str(log_path), maxBytes=10 * 1024 * 1024, backupCount=3, encoding="utf-8",
        )
        handler._corvin_console_log = True  # type: ignore[attr-defined]
        handler.setFormatter(logging.Formatter(
            "%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
        ))
        handler.setLevel(logging.INFO)
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        log.info("persistent console log: %s", log_path)
    except Exception:  # noqa: BLE001 — logging setup must never block startup
        pass


# ── App factory ──────────────────────────────────────────────────────────────


def create_app_headless() -> FastAPI:
    """App factory for headless launch (ADR-0352 P2.3b, `corvinos run`). Forces this
    process into headless mode BEFORE building the app — no browser UI is mounted, /
    answers ``{"status":"ok","ui":"headless"}`` — while boot, bridges, A2A and the
    API run exactly as in serve mode. This is the per-process mechanism the
    headless_enabled docstring called for; not an env-var kill-flag."""
    from .app import set_headless_override
    set_headless_override(True)
    return create_app()


def create_app() -> FastAPI:
    """Build and return the standalone CorvinOS console application.

    Callable as a uvicorn ``--factory`` target:
    ``corvin_console.standalone:create_app``
    """
    # Ensure CORVIN_HOME is set to ~/.corvin for service mode. This prevents
    # path divergence when the console runs as a service from within a repo
    # checkout — _forge_paths.corvin_home() would detect repo context and
    # return repo/.corvin, breaking session storage reader/writer symmetry
    # (ADR-0154/sessions written to ~/.corvin must be readable from repo-based
    # processes). When CORVIN_HOME is explicitly set (e.g. in tests or dev
    # mode), respect it; otherwise, default to user home.
    if not os.environ.get("CORVIN_HOME"):
        os.environ["CORVIN_HOME"] = str(Path.home() / ".corvin")

    _configure_persistent_logging()

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _lifespan(application: FastAPI):  # noqa: ARG001
        # Loop health FIRST (2026-11-06, thread-start stall): on a saturated host a
        # thread start costs 0.2-24 s and anyio started a new worker ON the event loop for
        # nearly every threadpool call. Long-lived pre-warmed workers, ABOVE_NORMAL
        # priority, and a loop-lag watchdog (logs/loop-stall.log). Best-effort, never
        # raises, performance only — see corvin_console/loop_health.py.
        from . import loop_health as _loop_health
        _loop_health.install_early()
        # Activate the installed license in THIS process. The adapter loads it
        # at boot (adapter.py), but the standalone console process did not — so
        # a valid <corvin_home>/global/license.key (or CORVIN_LICENSE_KEY) was
        # ignored and the console reported `free` regardless of the customer's
        # tier (paid features stayed gated). load_license_from_env() is
        # idempotent + best-effort (absence simply leaves the free-tier fallback).
        try:
            from license.validator import load_license_from_env as _lic_load
            _lic_load()
        except Exception:
            pass

        # ── ADR-0232/0233 — compliance tripwires + plugins (FAIL-CLOSED) ─────
        # Deliberately NOT wrapped in `except: pass` like the best-effort blocks
        # around it. This app is what `corvinos-serve` runs and what install.sh
        # launches, and until this call existed it was the one shipped entry
        # point that served requests without ever asking whether the GDPR
        # Art. 30/32 audit chain verifies. The sequence is shared with
        # corvin_gateway.app so the two hosts cannot drift; see
        # corvin_plugins.bootstrap.boot_platform.
        #
        # F-A2 (2026-09-07): the tripwire runs FIRST and UNCONDITIONALLY from
        # the compliance package, BEFORE the plugin import; a shipped host
        # without ``corvin_plugins`` has no boot sequence and must not serve.
        # There is no override, by design — and the error advice below never
        # suggests deleting the audit chain (that is the evidence).
        _plugins_loaded: list[str] = []
        _tripwire_assert_all()  # raises TripwireError -> boot aborts
        from corvin_plugins.bootstrap import boot_platform as _boot_platform  # absent -> boot aborts
        try:
            _plugins_loaded = _boot_platform()  # raises -> boot aborts
        except Exception as e:
            log.error(
                "Platform bootstrap failed: %s (%s). The audit chain / anchor "
                "key / tenant config must be repaired — never delete "
                "audit.jsonl (see docs/claude-ref/compliance-baseline.md).",
                e, type(e).__name__
            )
            raise

        # ADR-0703 §1.5 — Start the license refresh daemon (after boot_platform).
        # This wires the permit/CRL/ASRL refresh cycles into the console process.
        # Only starts if a credential file exists; safe to call multiple times.
        try:
            from license.session_refresh import boot_refresh as _lic_boot_refresh
            _lic_boot_refresh()
        except Exception:
            pass  # best-effort — license daemon failure does not block console startup

        # Data Hub learning loop (PLAN-0948): the daemon's supervised host. Idempotent per tenant.
        try:
            import os as _os_lh
            from core.background import learning_host as _lh
            _lh.start(_os_lh.environ.get("CORVIN_TENANT_ID") or "_default")
        except Exception as exc:  # noqa: BLE001
            log.warning("learning host not started: %s", exc)

        # Standard plugins (default_plugins.yaml): what a fresh install gets. Background
        # thread, once per tenant, never blocks startup.
        try:
            from corvin_console import default_plugins as _default_plugins
            _default_plugins.start()
        except Exception as exc:  # noqa: BLE001
            log.warning("default plugins not started: %s", exc)

        # ADR-2205/ADR-2265 — knowledge-base projector of this process tenant: creates its own
        # knowledge base once the Knowledge Graph plugin is enabled (default_plugins above) and
        # keeps the task board equal to it. Same call as corvin_gateway.app / corvin_console.app;
        # until 2026-11-03 this host (every Windows install, `corvinos-serve`) never started it,
        # so no tenant KB was ever created and the board stayed empty.
        try:
            from corvin_console import kb_projection as _kbp
            _kbp.start_process_tenant()
        except Exception as exc:  # noqa: BLE001
            log.warning("kb projection not started: %s", exc)

        # ACO boot healer (PLAN-0969 WP-1): scan + repair sessions, engine/voice readiness,
        # integrity scan, every 5 min. corvin_gateway.app starts the same task; until
        # 2026-11-02 only the gateway did, so a console-only install (every Windows
        # install) never healed. Non-blocking; cancelled after `yield`.
        _healer_task = None
        try:
            from corvin_core.aco.boot_healer import start_boot_healer as _start_healer
            _healer_task = _start_healer()
        except Exception as exc:  # noqa: BLE001
            log.error("ACO boot healer not started: %s (%s)", exc, type(exc).__name__)

        # Video Producer (ADR-2247 R2b): close and audit every job a killed console left running,
        # at boot, on a background thread. corvin_gateway.app does the same.
        try:
            from corvin_console.routes import video_producer_api as _vpa
            _vpa.start_boot_audit()
        except Exception as exc:  # noqa: BLE001
            log.warning("video producer boot audit not started: %s", exc)

        # ── Phase 1a: Voice config migration (best-effort — never blocks startup) ─
        # Auto-migrate voice configuration from legacy ~/.config/corvin-voice/
        # to tenant-scoped <corvin_home>/tenants/<tenant_id>/voice/ on first access.
        # This is idempotent and transparent.
        try:
            from .voice_config import get_voice_config_manager
            mgr = get_voice_config_manager()
            if mgr.needs_migration():
                result = mgr.migrate_from_legacy()
                if result.success and result.migrated_items > 0:
                    log.info(
                        f"Voice config migrated: {result.migrated_items} items "
                        f"from {mgr.legacy_voice_config_dir()} to {mgr.voice_home()}"
                    )
                elif not result.success:
                    log.warning(
                        f"Voice migration had errors: {'; '.join(result.errors)}"
                    )
        except Exception as e:
            log.debug(f"Voice config initialization (non-blocking): {e}")

        # ── ADR-0300/0301 — Dual-Gate Pipeline Bootstrap (FAIL-CLOSED) ───────
        # CRITICAL-2 + CRITICAL-3: Instantiate DualGatePipeline + Boot Tripwire.
        # This runs BEFORE accepting any requests. Any failure aborts the app boot.
        # Audit chain integrity is verified (GDPR Art. 30, 32) before pipeline
        # instantiation (CRITICAL-3), ensuring fail-closed semantics.
        try:
            from core.pipeline.bootstrap import bootstrap_pipeline
            bootstrap_pipeline(application.state, tenant_id="_default")
        except Exception as e:
            log.critical(
                f"DualGatePipeline bootstrap failed: {e}. "
                "This is a GDPR Art. 30, 32 compliance failure. Aborting boot."
            )
            raise

        # ADR-0407 Phase 1 — Deployment State Registration (drift prevention)
        # Register this instance with the deployment state manager.
        # Enables multi-instance drift detection (code version, config, plugins).
        # Best-effort: if deployment system unavailable, console still starts.
        try:
            from core.deployment.state_sync import get_deployment_manager

            manager = get_deployment_manager()
            # CORVIN_* only (project identity hard cut): a bare TENANT_ID /
            # INSTANCE_ID is not a Corvin variable.
            instance_id = os.environ.get("CORVIN_INSTANCE_ID", "console-local")
            tenant_id = os.environ.get("CORVIN_TENANT_ID", "_default")

            manager.register_instance(instance_id=instance_id, tenant_id=tenant_id)
            log.info(
                f"Deployment state registered: {instance_id} (tenant={tenant_id})"
            )
        except Exception as exc:  # noqa: BLE001
            log.warning(
                f"Failed to register deployment state (drift detection disabled): {exc}"
            )

        # ── ADR-0365 — Token Metrics Measurement Hook (best-effort) ─────────
        # Initialize the global token measurement hook. This hook records token
        # usage (input/output) for every turn, enabling the Vibe Engineering
        # dashboard and cost-savings analysis. Best-effort: if initialization
        # fails, token metrics simply won't be recorded (graceful degradation).
        try:
            from core.learning.event_emitter import EventEmitter
            from core.learning.event_store import TenantEventStores
            from core.learning.token_metrics_db import TokenMetricsDB
            from core.learning.token_metrics_store import TokenMetricsStore
            from core.learning.token_measurement_hook import initialize_token_hook

            # EventEmitter(event_store, queue_size) over ONE BOUND learning store
            # per tenant: the _default store used to take every tenant's events
            # (review 2026-11-05, LRN-2).
            _emitter = EventEmitter(TenantEventStores())
            _db = TokenMetricsDB()  # per tenant: <tenant_home>/learning/token_metrics.db
            _store = TokenMetricsStore(_emitter, db=_db)
            _hook = initialize_token_hook(_store, _emitter)
            log.info("✓ Token measurement hook initialized")
        except Exception as e:
            log.warning(f"Token measurement hook initialization skipped: {e}")

        # Built-in MCP tools (corvin-browser, corvin-ide, ...): the gateway seeds them, but a console started alone
        # (corvinos-serve) has no gateway, so its chat would never offer them. Idempotent and best-effort.
        try:
            import mcp_manager.seed_builtin as _seed_builtin  # type: ignore[import]
            for _fn in ("ensure_imagegen_zero_config", "ensure_corvin_browser", "ensure_corvin_ide", "ensure_explain_visual"):
                try:
                    getattr(_seed_builtin, _fn)("_default")
                except Exception:  # noqa: BLE001 - one failing seeder must not skip the rest
                    pass
        except Exception:  # noqa: BLE001
            pass

        # Start presence heartbeat (best-effort — never blocks startup).
        try:
            import forge.paths as _fp  # type: ignore[import]

            from .aco.heartbeat import start_heartbeat_thread as _start_hb
            _start_hb(_fp.corvin_home())
        except Exception:
            pass

        # Ensure the bridge adapter (adapter.py) is running (best-effort —
        # never blocks startup). adapter.py is the ONLY thing that reads the
        # shared inbox and writes replies to the shared outbox; the Node
        # bridge daemons (discord/whatsapp/...) only relay messages in and
        # out of those directories. Nothing in this boot path started it —
        # historically the sole trigger was a console button click
        # (routes/setup.py's "Start WhatsApp bridge") or a bridge-settings
        # save (routes/bridges.py::_apply_runtime_change, win32 branch,
        # 0.10.82) — so if the adapter process ever died (crash, this same
        # self-updater's relaunch replacing corvin-serve's process tree,
        # manual kill, machine sleep/wake) nothing ever brought it back:
        # inbound messages kept arriving (the daemon needs no Python) while
        # every reply silently never got written to the outbox, until a user
        # happened to touch a bridge setting again. Live-reported as
        # "Discord receives messages but never replies" with a stale
        # adapter.pid and no adapter.py process at all. ensure_adapter_detached
        # is itself idempotent (cmdline-verified pidfile probe) so this is a
        # true no-op on the common case where the adapter is already alive.
        try:
            import sys as _sys
            _repo = Path(__file__).resolve().parents[3]
            for _cand in (_repo / "corvin_operator" / "bridges",
                          Path(__file__).resolve().parent / "_vendor" / "corvin_operator" / "bridges"):
                if (_cand / "bridge_manager.py").is_file():
                    if str(_cand) not in _sys.path:
                        _sys.path.insert(0, str(_cand))
                    break
            import bridge_manager as _bm  # type: ignore[import-not-found]
            _adapter_status = _bm.ensure_adapter_detached()
            if _adapter_status.get("ok"):
                if not _adapter_status.get("already_running"):
                    log.info("bridge adapter started: pid=%s", _adapter_status.get("pid"))
            else:
                log.warning("bridge adapter could not be ensured at boot: %s",
                            _adapter_status.get("error"))

            # 2026-08-03, reported live: a package upgrade that fixed a bug
            # in bridge.ps1's own Scheduled-Task Action (the wscript.exe-
            # wrapper console-flash fix) never took effect for an install
            # whose bridge daemon was already running from BEFORE the
            # upgrade -- ensure_windows_autostart() is only ever called
            # from start_channel_detached()'s "start a fresh daemon" path,
            # which an already-alive daemon never reaches, so the OLD
            # Task (still pointing at the pre-fix Action) kept firing at
            # every logon forever with no code path that ever refreshed
            # it short of the operator manually stopping the bridge
            # first. Register-ScheduledTask's own Unregister-then-Register
            # is idempotent (~1-2s per channel), so refreshing every
            # CONFIGURED channel's registration here, at every console
            # boot -- exactly like ensure_adapter_detached() above --
            # makes a package upgrade self-heal an already-running
            # bridge's autostart registration on its very next restart,
            # with no operator action needed. Windows-only; a true no-op
            # everywhere else (ensure_windows_autostart's own platform
            # check).
            for _ch in _bm._CHANNELS:
                try:
                    if _bm.channel_configured(_ch):
                        _bm.ensure_windows_autostart(_ch)
                except Exception:
                    log.debug("windows autostart refresh skipped for %s", _ch, exc_info=True)
        except Exception:
            log.debug("bridge adapter ensure-at-boot skipped", exc_info=True)

        # A2A connectivity manager (ADR-2059, wired 2026-09-25) — owns the
        # ingress, the advertised URL, the relay listener (runtime start/stop
        # when pairing enables the relay) and the per-connection upkeep. See
        # corvin_gateway.app for why the old boot-only listener block was not
        # enough. `_a2a_receiver`/`_a2a_available` are assigned later in
        # create_app(); this closure only runs after create_app() returned.
        _a2a_manager_started = False
        try:
            if _a2a_available and _a2a_receiver is not None:
                import a2a_connectivity as _a2a_conn  # type: ignore[import-not-found]

                from .routes.a2a_pair import (
                    _endpoints_dir as _conn_endpoints_dir,
                )
                from .routes.a2a_pair import (
                    _origins_dir as _conn_origins_dir,
                )
                from .routes.a2a_pair import (
                    _pending_friendships_dir as _conn_pending_dir,
                )
                await _a2a_conn.start_manager(
                    receiver=_a2a_receiver, origins_dir=_conn_origins_dir(),
                    endpoints_dir=_conn_endpoints_dir(), pending_dir=_conn_pending_dir(),
                )
                _a2a_manager_started = True
        except Exception:
            log.exception("A2A connectivity manager failed to start (non-fatal)")

        # Personal knowledge base (ADR-2326 item 9): finish erasures a crash interrupted, off the event loop.
        def _pkb_resume() -> None:
            try:
                from core.personal_kb import erasure as _pkb_erasure
                _pkb_erasure.resume_all_tenants()
            except Exception:  # noqa: BLE001 - also re-run by every store open and unlock
                pass
        import threading as _pkb_threading
        _pkb_threading.Thread(target=_pkb_resume, name="personal-kb-resume", daemon=True).start()
        await _loop_health.install_serving(application.state)
        try:
            yield
        finally:
            _loop_health.stop_watchdog()
            _lh_task = getattr(application.state, "loop_health_task", None)
            if _lh_task is not None:
                _lh_task.cancel()
        if _healer_task is not None:
            _healer_task.cancel()
        # Stop the kb projector threads (a tick in flight finishes first; best-effort).
        try:
            from corvin_console import kb_projection as _kbp2
            for _t in list(_kbp2._started):
                _kbp2.stop(_t, join_s=5.0)
        except Exception:
            pass
        # Persist the learning daemon's state and stop its thread (best-effort).
        try:
            import os as _os_lh2
            from core.background import learning_host as _lh2
            _lh2.stop(_os_lh2.environ.get("CORVIN_TENANT_ID") or "_default")
        except Exception:
            pass
        # Detach provider slots so a draining request cannot be routed into a
        # half-torn-down plugin. Best-effort: shutdown must not raise.
        if _plugins_loaded:
            try:
                from corvin_plugins.bootstrap import shutdown as _plugin_shutdown
                _plugin_shutdown(_plugins_loaded)
            except Exception:
                pass
        if _a2a_manager_started:
            try:
                import a2a_connectivity as _a2a_conn  # type: ignore[import-not-found]
                await _a2a_conn.stop_manager()
            except Exception:
                pass

    app = FastAPI(
        title="CorvinOS Console",
        version="1.0",
        docs_url=None,   # disable Swagger UI in production
        redoc_url=None,
        # …and the SCHEMA the disabled UIs render. Leaving openapi_url at its
        # default kept an anonymous ``GET /openapi.json`` answering 200 with
        # all 496 paths and every request/response model — the full attack map
        # of an install, past every session gate. It is invisible to the
        # route-table guard too: FastAPI registers it with ``add_route``, so it
        # is a bare ``starlette.routing.Route`` with no dependant tree. The
        # gateway already ships ``openapi_url=None`` (corvin_gateway/app.py);
        # nothing in the repo or the SPA consumes the schema.
        openapi_url=None,
        lifespan=_lifespan,
    )
    # Review 2026-11-05 (SRF-1): the Host/Origin guard on the whole standalone
    # host, not only the console router — the SPA shell and the non-router
    # routes (the /local-stats page) are reachable by a DNS-rebound site too.
    from . import host_guard as _host_guard  # noqa: PLC0415
    _host_guard.install(app, surface="standalone")

    # Any exception a route handler doesn't catch itself used to reach the
    # client as a bare "500 Internal Server Error" with zero detail, AND
    # (before _configure_persistent_logging above) went to a stderr nothing
    # was reading — so a real reported bug (Discord bot-token validation
    # 500) was undiagnosable without stopping the background service and
    # re-running in a foreground terminal.
    #
    # The exception TEXT goes to the persistent log only (adversarial review
    # E-11, 2026-09-03): the app is not guaranteed loopback-only (E-08), and an
    # exception string can carry file paths, config values or a third-party
    # API's error body. The client gets a correlation id that is printed in
    # the same log line, so the operator can still find the traceback in one
    # grep — ``grep <id> ~/.corvin/logs/console.log``.
    @app.exception_handler(Exception)
    async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        correlation_id = uuid.uuid4().hex[:16]
        log.exception(
            "Unhandled exception on %s %s [error_id=%s]",
            request.method, request.url.path, correlation_id,
        )
        return JSONResponse(
            status_code=500,
            content={
                "detail": "internal server error",
                "error_id": correlation_id,
            },
        )

    # Reject an oversized body on its Content-Length, BEFORE Starlette parses
    # it. /voice/transcribe declares a 25 MiB cap but enforced it with
    # `if len(await audio.read()) > _MAX_AUDIO_BYTES` — after the entire body
    # was spooled to disk AND materialised in RAM, so a 2 GB POST cost 2 GB of
    # each before the 413 fired. The console is single-process, so that stalls
    # every SSE chat stream with it.
    #
    # Adversarial review E-12 (2026-09-03): the cap is now GLOBAL — every route
    # that is not listed below gets ``_BODY_CAP_DEFAULT`` (2 MiB, far above any
    # JSON body the SPA sends) — with per-route overrides for the upload
    # surfaces that legitimately take large bodies. Before this, every
    # ``await request.json()`` / pydantic body outside /voice/transcribe was
    # unbounded, which together with E-02/E-03 was a pre-auth memory DoS.
    # A request with no Content-Length (chunked) is capped by
    # ``_LimitedBodyReceive`` below on the same budget.
    app.middleware("http")(_make_body_cap_middleware(_standalone_cap_for))

    # Allow the same-origin SPA to call the API in development.
    # In production (serving SPA from the same origin) this is a no-op.
    # (Registered FIRST for LIFO execution order)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── Layer 3 — Dual-Gate Pipeline Middleware (ADR-0300/0301) ──────────────
    # Apply dual-gate protection (capability gate + validation + audit) to all
    # non-skipped routes. Executed fail-closed: any gate failure denies access.
    # (Registered SECOND for LIFO execution order: Dual-Gate runs first)
    from core.pipeline.wiring import create_dual_gate_middleware

    # Create middleware once (not on every request)
    # skip_paths come from the SAME public-route allowlist the route-table
    # guard test enforces (deps.PUBLIC_PATH_PREFIXES) — so the middleware can
    # never pass an anonymous caller to a path the guard would not allow, and
    # never block one it would. (The old inline list named a login path that
    # does not exist, and NOT the real '/auth/local-login'.)
    from .deps import PUBLIC_PATH_PREFIXES as _PUBLIC_PATH_PREFIXES

    dual_gate_middleware_fn = create_dual_gate_middleware(
        skip_paths=list(_PUBLIC_PATH_PREFIXES)
    )

    @app.middleware("http")
    async def dual_gate_middleware_wrapper(request: Request, call_next):
        return await dual_gate_middleware_fn(request, call_next)

    # Mount all console API routes at /v1/console
    # (includes packages router already registered in app.py)
    app.include_router(router, prefix="/v1/console")

    # ── Layer 38 — A2A inbound receive + ping (ADR-0048 / ADR-0199) ─────────
    # `corvin_console.standalone` is what `corvinos-serve` runs (see the module
    # docstring) — the DEFAULT process on every install.ps1/install.sh autostart
    # path. Until this wiring existed, this app had NO listener for incoming A2A
    # calls at all: `corvin_gateway.app` already wires these same two routes, but
    # nothing starts the gateway by default — so two paired `corvinos-serve`
    # instances could never reach each other inbound, no matter how correct the
    # pairing/token exchange was (found 2026-07-29 debugging a "friendship shows
    # connected but is unreachable" report). Mirrors corvin_gateway.app's
    # /v1/a2a/receive and /v1/a2a/ping wiring EXACTLY — same shared receiver
    # module, same CORVIN_A2A_ENGINE selector, same process_ping_request core —
    # so the two hosts cannot drift. Mounted at the app ROOT (not under
    # /v1/console) and outside require_session/require_csrf: the caller is a
    # remote peer instance authenticated via its own HMAC pairing keys, not a
    # logged-in browser session — matching the wire path RemoteEndpointRegistry
    # stores (".../v1/a2a/receive").
    try:
        from remote_trigger_receiver import (  # type: ignore[import-not-found]
            RemoteTriggerReceiver as _RemoteTriggerReceiver,
        )

        _a2a_engine_name = os.environ.get("CORVIN_A2A_ENGINE", "claude").strip().lower()
        _a2a_engine_factory = None
        if _a2a_engine_name == "compute":
            from a2a_compute_engine import (  # type: ignore[import-not-found]
                DeterministicComputeEngine as _DCE,
            )
            _a2a_engine_factory = lambda: _DCE()  # noqa: E731

        # ADR-2218 Phase 3.5: group-aware inbound routing. Lazily imported
        # (not at module top) so a console build without chat_groups wiring
        # still boots A2A — matches the try/except around the receiver itself.
        try:
            from .routes.chat_groups import handle_inbound_group_message as _group_handler
        except Exception:
            log.exception("group_message_handler unavailable — inbound group messages will error, not route")
            _group_handler = None

        _a2a_receiver = _RemoteTriggerReceiver(
            engine_factory=_a2a_engine_factory,
            group_message_handler=_group_handler,
        )
        _a2a_available = True
    except Exception:
        log.exception("A2A receiver unavailable — /v1/a2a/receive and /v1/a2a/ping will 503")
        _a2a_available = False
        _a2a_receiver = None

    @app.post("/v1/a2a/receive", include_in_schema=False)
    async def _a2a_receive(request: Request) -> JSONResponse:
        """Layer 38 — A2A inbound receive.

        HMAC-authenticated (no bearer token, no session cookie). Validates the
        signed TaskEnvelope, anchors the exchange in the L16 audit chain, and
        returns a signed ResponseEnvelope. ADR-0048.
        """
        if not _a2a_available or _a2a_receiver is None:
            raise HTTPException(status_code=503, detail={"reason": "a2a_not_configured"})
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail={"reason": "invalid_json"})
        # receive() is SYNC and can run a worker for up to ttl_s: off the event
        # loop, or one inbound task freezes the whole host (every console route,
        # every other peer, the relay keepalive). Same idiom as friendship-ack.
        import asyncio as _a2a_asyncio
        import remote_trigger_receiver as _a2a_rtr  # type: ignore[import-not-found]
        # Own executor (not the default pool pings use): a few concurrent
        # worker runs must never starve liveness pings (2026-09-25).
        response = await _a2a_rtr.run_a2a_work(_a2a_receiver.receive, body)
        return JSONResponse(content=response.to_dict())

    @app.post("/v1/a2a/ping", include_in_schema=False)
    async def _a2a_ping(request: Request) -> JSONResponse:
        """ADR-0199 — lightweight peer-liveness check (receiver side).

        HMAC-authenticated signed probe; responds with a recv_key-signed body
        echoing task_id=ping_id. Delegates to the SAME shared core as the
        stdlib server (a2a_http_server.process_ping_request) so the backends
        cannot drift.
        """
        if not _a2a_available or _a2a_receiver is None:
            raise HTTPException(status_code=503, detail={"reason": "a2a_not_configured"})
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail={"reason": "invalid_json"})
        from a2a_http_server import process_ping_request  # type: ignore[import-not-found]
        import asyncio as _a2a_asyncio
        status_code, payload = await _a2a_asyncio.to_thread(
            process_ping_request, body, _a2a_receiver,
            client_addr=(request.client.host if request.client else None))
        return JSONResponse(content=payload, status_code=status_code)

    @app.post("/v1/a2a/friendship-ack", include_in_schema=False)
    async def _a2a_friendship_ack(request: Request) -> JSONResponse:
        """Reciprocal friendship handshake (2026-07-29) — the redeemer's
        callback after importing a token, so the issuer completes a
        BIDIRECTIONAL pairing in one round trip instead of requiring a
        second, independent token exchange in reverse. HMAC-authenticated
        against the pending record saved at token-creation time (see
        a2a_friendship.save_pending_friendship /
        process_friendship_ack_request) — no session cookie, no bearer
        token."""
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail={"reason": "invalid_json"})
        # A5 (2026-07-30 relay redesign): process_friendship_ack_request is
        # fully SYNC and blocks on fcntl.flock, socket.getaddrinfo (no timeout,
        # on a peer-supplied hostname) and a 5 s urllib ping. Called directly in
        # this async handler it froze the ENTIRE console event loop — including
        # the relay-listener background task — for ≥5 s per ack. Run it off the
        # loop (the RelayListener already uses this exact idiom).
        import asyncio as _asyncio

        from a2a_friendship import process_friendship_ack_request  # type: ignore[import-not-found]

        # Reuse the SAME dir resolvers the pairing routes already use (env-var
        # override else repo-relative default) rather than re-deriving the
        # path here — a second, independently-computed default would silently
        # diverge from where friendship_create/friendship_import actually
        # read and write on a wheel install.
        from .routes.a2a_pair import (
            _endpoints_dir as _a2a_endpoints_dir,
        )
        from .routes.a2a_pair import (
            _origins_dir as _a2a_origins_dir,
        )
        from .routes.a2a_pair import (
            _pending_friendships_dir as _a2a_pending_friendships_dir,
        )
        status_code, payload = await _asyncio.to_thread(
            process_friendship_ack_request,
            body,
            pending_dir=_a2a_pending_friendships_dir(),
            origins_dir=_a2a_origins_dir(),
            endpoints_dir=_a2a_endpoints_dir(),
        )
        return JSONResponse(content=payload, status_code=status_code)

    # Mount the pre-built React SPA at /console
    mount_static(app, url_prefix="/console")

    # ADR-0241/0243 — headless API-only mode. This factory, not the gateway, is
    # what `corvin serve` runs (ops/launcher/corvin/serve_backend.py pins
    # `corvin_console.standalone:create_app`), so gating the browser surfaces in
    # the gateway alone left every pip-install serving them. mount_static()
    # already declines /console; /local-stats and / are the OTHER two browser
    # surfaces on this app and have to make the same decision.
    #
    # Defensive: any failure to answer the question means "serve the UI", i.e.
    # exactly the behaviour that existed before the flag.
    headless = False
    try:
        from .app import headless_enabled

        headless = bool(headless_enabled())
    except Exception:  # noqa: BLE001 — unreadable flag means "serve as usual"
        headless = False

    if not headless:
        # Local stats page — no Railway, no remote API, reads only local state.
        # Served at /local-stats (outside the SPA prefix /console so it's a bare page).
        @app.get("/local-stats", include_in_schema=False)
        def _local_stats_page() -> HTMLResponse:
            return HTMLResponse(content=_LOCAL_STATS_HTML)

        # Root redirect → local-login → session cookie → /console/
        @app.get("/", include_in_schema=False)
        def _root() -> RedirectResponse:
            return RedirectResponse("/v1/console/auth/local-login", status_code=302)
    else:
        # The login hop this used to redirect to ends at /console/, which is not
        # mounted here — so the redirect would hand every visitor a 302 into a
        # 404. Answer the liveness shape instead, like the gateway root does.
        @app.get("/", include_in_schema=False)
        def _root_headless() -> JSONResponse:
            return JSONResponse({"status": "ok", "ui": "headless"})

    log.info(
        "CorvinOS standalone app ready — headless=%s, local-login enabled by default",
        headless,
    )
    return app


if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    uvicorn.run(
        create_app(),
        host="127.0.0.1",
        port=8000,
        ws_ping_interval=20,
        ws_ping_timeout=30,
        # E-08: never let X-Forwarded-For rewrite request.client — the peer
        # address IS the local-login credential (see module docstring).
        proxy_headers=False,
        forwarded_allow_ips=None,
    )
