"""CLI entry — ``python -m corvin_compute serve ...`` (ADR-0013 Phase 13.4).

Two subcommands:

- ``serve``  — launch the worker daemon for one tenant.
- ``submit`` — round-trip a single ``compute_run`` against a running worker
  (operator-side debugging tool; not used by production paths).

The CLI is intentionally minimal — production traffic enters via the
MCP bridge (Phase 13.5) or directly through ``WorkerClient``.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path

from .client import WorkerClient
from .worker import WorkerServer


log = logging.getLogger("corvin_compute.cli")


def _default_socket_path(corvin_home: Path, tenant_id: str) -> Path:
    return Path(corvin_home) / "tenants" / tenant_id / "compute" / "worker.sock"


def _default_corvin_home() -> Path:
    env = os.environ.get("CORVIN_HOME")
    if env:
        return Path(env)
    return Path.home() / ".corvin"


# ADR-0127 — persona under which datasource-bound tool runs execute. It must
# be granted ``{"network":"allow","loopback":"allow"}`` in the forge
# policy.json persona_sandbox_overrides so the sandboxed tool can reach a
# (possibly loopback) database. Non-datasource runs pass no persona and keep
# the strict network-denied default.
COMPUTE_DATASOURCE_PERSONA = "compute-datasource"


# A DSI connection name is a single path segment - no traversal, no
# separators, no leading dot (shared with the chat tool ``datasource_query``).
from .fabric.datasources.connection_env import (  # noqa: E402
    DATASOURCE_NAME_RE as _DATASOURCE_NAME_RE,
    resolve_connection_env as _resolve_connection_env,
)


def _tenant_chain(home: Path, tenant_id: str) -> Path:
    """THE audit chain of *tenant_id* under *home*, via ``tenant_audit_chain()``.

    The resolver reads ``CORVIN_HOME``; the CLI's ``--corvin-home`` flag is the
    authority here, so the env is pinned to it for the call (``serve`` pins it
    for the whole process anyway). The hand-composed path is only the fallback
    for a stripped install where neither resolver module is importable — it is
    the same layout, and ``test_cli_audit_chain_e2e`` pins the two together.
    """
    prev = os.environ.get("CORVIN_HOME")
    os.environ["CORVIN_HOME"] = str(home)
    try:
        try:
            from forge.paths import tenant_audit_chain  # type: ignore[import]
        except ImportError:
            try:
                from core.paths.tenant import tenant_audit_chain  # type: ignore[import]
            except ImportError:
                return Path(home) / "tenants" / tenant_id / "global" / "forge" / "audit.jsonl"
        return Path(tenant_audit_chain(tenant_id))
    finally:
        if prev is None:
            os.environ.pop("CORVIN_HOME", None)
        else:
            os.environ["CORVIN_HOME"] = prev


def _build_audit_emit(home: Path, tenant_id: str):
    """The production ``audit_emit(event, **fields)`` for a compute worker.

    One emitter for the flat driver, the pipeline and the HAC coordinators and
    the worker itself. Metadata only, via the allow-list in ``audit.emit``.
    """
    from . import audit as _compute_audit
    chain = _tenant_chain(home, tenant_id)

    def _audit_emit(event: str, **fields) -> None:
        try:
            fields.setdefault("tenant_id", tenant_id)
            _compute_audit.emit(event, path=chain, **fields)
        except Exception:  # noqa: BLE001 — observability is best-effort
            log.warning("compute audit emit refused for %s", event, exc_info=True)

    return _audit_emit


def _adapter_licensed(adapter: str) -> bool:
    """The active licence's verdict for a datasource adapter (``license.validator``).

    The worker is its own process: it loads the licence from ``CORVIN_HOME`` on first
    read (``validator._verified_license``). ``corvin_operator/`` is APPENDED to
    ``sys.path`` — never inserted in front: ahead of ``corvin_operator/forge`` it turns
    ``import forge`` into a namespace package and the runner loses ``forge.*``.
    Fail-closed to the Free allowance when the licence module cannot be reached.
    """
    try:
        op = str(Path(__file__).resolve().parents[3] / "corvin_operator")
        if op not in sys.path:
            sys.path.append(op)
        from license.validator import datasource_adapter_allowed  # type: ignore[import]
        return bool(datasource_adapter_allowed(adapter))
    except Exception:  # noqa: BLE001 — no verdict means the Free allowance
        return adapter == "local_file"


def _datasource_problem(corvin_home, tenant_id: str, names: list[str]) -> str | None:
    """Why this run may not bind ``names`` (unresolvable, or adapter not licensed), else None."""
    from .fabric.datasources.connection_env import load_connection
    for name in names:
        try:
            raw = load_connection(corvin_home, tenant_id, name)
        except ValueError as exc:
            return str(exc)
        adapter = str(raw.get("adapter", ""))
        if not _adapter_licensed(adapter):
            return (f"datasource {name!r}: the {adapter!r} adapter requires a Member licence "
                    "(the Free tier binds local_file connections only)")
    return None


def _resolve_datasource_env(corvin_home, tenant_id: str,
                            names: list[str]) -> dict[str, str]:
    """Resolve DSI v1 connection manifests -> connection env for the tool.

    Reads ``<corvin_home>/tenants/<tid>/datasource_connections/<name>.json`` and
    maps the connection to standard driver env vars. Vault-declared ``secrets``
    (env-var NAMES) are resolved through the forge secret vault - the store the
    Databases form writes (``POST /data-sources/_secrets/{NAME}``).

    Fail-CLOSED: a *declared* datasource that cannot be resolved (bad name,
    missing/malformed file, missing secret) raises - the run must not silently
    execute under the network-permissive datasource persona with no binding.
    The implementation is shared with the chat tool ``datasource_query``
    (``fabric/datasources/connection_env.py``).

    The licence's adapter allowlist is enforced HERE too (execution time): this path
    reached every adapter with no licence check at all — ``datasource_query`` and the
    console routes refused a Free tenant's PostgreSQL connection, ``compute_run`` and a
    run resumed after a downgrade did not (adversarial review 2026-11-06).
    """
    problem = _datasource_problem(corvin_home, tenant_id, names)
    if problem is not None:
        raise PermissionError(problem)
    return _resolve_connection_env(corvin_home, tenant_id, names)


def _build_runner_fn(tenant_id: str = "_default", corvin_home_path: Path | None = None):
    """Resolve Forge's runner.run_tool() with a user-scope registry.

    The worker's per-iteration runner instantiates a long-lived Registry
    at the tenant's user-scope forge workspace (``<corvin_home>/tenants/<tid>/forge``)
    and routes every tool call through ``forge.runner.run_tool``. That
    invocation does the full bwrap-sandbox + budget-clamp + audit-emit
    cycle the LLM-driven path uses.

    Tools the LLM registers via mcp__forge__forge_tool (user scope) land
    in the same workspace and become visible here automatically. The
    `permission_mode="yes"` is the operator-trusted-daemon contract:
    the worker is a long-running process the operator started; per-call
    permission prompts would deadlock on it.

    Falls back to a refuse-every-call stub when the forge import fails
    (dev environments, MINIMAL bootstraps).
    """
    try:
        # Local import — keeps the dev path importable without forge.
        from forge import runner as forge_runner  # type: ignore[import]
        from forge.registry import Registry  # type: ignore[import]
        from forge.policy import Policy  # type: ignore[import]
        from forge.scope import corvin_home, scope_root  # type: ignore[import]
    except ImportError:
        log.warning("forge package not importable — worker will refuse tool calls")
        return None

    # Tenant-native user scope — the SAME root forge_tool() registers into. The worker used to read
    # <corvin_home>/global/forge, a path nothing writes to on a tenant-native install, so it saw
    # zero tools and every run failed with an unknown tool.
    user_root = scope_root("user", tenant_id=tenant_id)
    user_root.mkdir(parents=True, exist_ok=True)
    try:
        policy = Policy.load(user_root)
    except Exception:  # noqa: BLE001
        policy = Policy()
    registry = Registry(user_root, hash_chain=policy.audit_hash_chain)
    log.info("forge runner wired: registry root=%s tools=%d",
             user_root, len(registry.list()))

    ds_home = corvin_home() if corvin_home_path is None else Path(corvin_home_path)

    def adapter(tool_name: str, payload, datasources=None):
        # ADR-0127 — when the run declares datasources, resolve their
        # connection env and run the tool under the network-allowed
        # datasource persona. Without datasources the tool stays strictly
        # network-denied (the safe default).
        extra_env = None
        caller_persona = None
        if datasources:
            extra_env = _resolve_datasource_env(ds_home, tenant_id, list(datasources))
            caller_persona = COMPUTE_DATASOURCE_PERSONA
        result = forge_runner.run_tool(
            registry, tool_name, dict(payload),
            permission_mode="yes",   # daemon — auto-approve trusted tools
            policy=policy,
            caller_persona=caller_persona,
            extra_env=extra_env,
            tenant_id=tenant_id,  # the run is recorded on THIS tenant's chain
        )
        # Forge wraps non-envelope stdout into the standard AWP envelope:
        #   {"ok": true, "status": 200, "data": <tool_output>, "meta": {...}}
        # The driver's loss_metric is a dotted path over the OUTPUT (data),
        # so we unwrap here so callers don't have to use "data.loss".
        env = getattr(result, "envelope", None) or {}
        if not isinstance(env, dict):
            env = {}
        if (isinstance(env.get("data"), dict)
                and {"ok", "status", "data"}.issubset(env.keys())):
            out = dict(env["data"])
            # Preserve the envelope's meta (forge run-id, cache info, etc.)
            out["meta"] = dict(env.get("meta") or {})
        else:
            # Either a pre-wrapped envelope (data not dict) or empty —
            # pass it through verbatim so the caller can debug.
            out = dict(env)
            out.setdefault("meta", {})
        # Append the Forge RunResult's cache-hit flag so the driver's
        # cache_hit reading works.
        if isinstance(out.get("meta"), dict):
            out["meta"].setdefault("cache_hit",
                                    bool(getattr(result, "cache_hit", False)))
        return out

    def preflight(tool_name: str, param_keys: list[str]):
        """``None`` when a run can start, else ``(kind, message)``.

        Read by ``WorkerServer._preflight`` before a run is accepted. Checks
        the SAME registry ``adapter`` executes from, so a "yes" here means the
        first iteration will find the tool.
        """
        try:
            spec = registry.get(tool_name)
        except Exception:  # noqa: BLE001 — a broken registry is not a verdict
            return None
        if spec is None:
            return ("tool", (
                f"tool {tool_name!r} is not in the user-scope forge registry the "
                f"compute worker executes from ({user_root}). A tool forged in "
                f"task or session scope is invisible here: forge it with "
                f"scope='user' or call forge_promote(name={tool_name!r}, to='user') "
                f"before compute_run / compute_submit."))
        schema = spec.input_schema if isinstance(spec.input_schema, dict) else {}
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = [r for r in (schema.get("required") or []) if isinstance(r, str)]
        keys = list(param_keys)
        missing = [r for r in required if r not in keys]
        # jsonschema semantics, i.e. what run_tool enforces: extra keys are an
        # error only under additionalProperties: false (and no patternProperties).
        closed = schema.get("additionalProperties") is False and not schema.get("patternProperties")
        unknown = [k for k in keys if closed and k not in props]
        if missing or unknown:
            parts = []
            if missing:
                parts.append(f"required input(s) {missing} are not in param_grid")
            if unknown:
                parts.append(f"param_grid key(s) {unknown} are not inputs of the tool")
            return ("params", (
                f"param_grid does not match the input_schema of {tool_name!r}: "
                + "; ".join(parts)
                + f". The tool takes {sorted(props) or 'no declared properties'}"
                + (f", required {required}" if required else "")
                + ". Each param_grid key becomes one input field of every call."))
        return None

    def preflight_datasources(names: list[str]):
        """``None`` when every bound connection resolves and its adapter is licensed."""
        problem = _datasource_problem(ds_home, tenant_id, list(names))
        return None if problem is None else ("datasource", problem)

    adapter.preflight = preflight  # type: ignore[attr-defined]
    adapter.preflight_datasources = preflight_datasources  # type: ignore[attr-defined]
    return adapter


def _load_compute_engine_plugins(*, tenant_id: str, corvin_home: Path) -> list:
    """Load this tenant's ``compute_engine`` plugins into the worker's registry.

    Returns the registered engines, newest registry state, ready to hand to
    ``WorkerServer(extra_engines=...)``. Returns ``[]`` for every failure mode —
    no plugin package, no declarations, a broken plugin — because a compute
    worker that refuses to start over an optional extension would be a worse
    outcome than one that starts without it. Declared-but-broken is already
    audited per plugin by ``bootstrap_declared``'s ``on_error`` hook.

    The registry snapshot is taken AFTER the load rather than trusting the
    plugins' return value: what matters is what actually landed in the object
    the server will dispatch through, not what claimed to register. That is the
    same registration-is-not-invocation distinction the whole activation plan
    turns on, applied to its own fix.
    """
    try:
        from corvin_plugins.bootstrap import bootstrap_declared
    except ImportError:
        return []  # stripped install without the plugin package — quiet path

    from . import engine_registry as _reg

    registry = _reg.get_registry()
    before = set(registry.discover())
    try:
        bootstrap_declared(
            tenant_id=tenant_id,
            corvin_home=corvin_home,
            only_types=frozenset({"compute_engine"}),
            compute_registry=registry,
        )
    except Exception as exc:  # noqa: BLE001 — an extension must not stop the worker
        print(
            f"[corvin-compute] compute_engine plugin load failed "
            f"({type(exc).__name__}) — serving without plugin engines",
            file=sys.stderr,
        )
        return []
    added = [eid for eid in registry.discover() if eid not in before]
    return [registry.get(eid) for eid in added]


async def _cmd_serve(args: argparse.Namespace) -> int:
    home = Path(args.corvin_home)
    # Pin CORVIN_HOME to the resolved --corvin-home so every home-derived
    # resolver inside this process agrees with the flag — in particular the
    # background-completion queue (completion_notify resolves its
    # pending_notifications/ dir from CORVIN_HOME, taking no home argument). A
    # plain-CLI launch that passed only --corvin-home would otherwise write the
    # notify record under ~/.corvin while RunStore/socket used the flag's tree
    # → the record is orphaned where the bridge poller never reads it. The
    # bridge poller MUST share this same CORVIN_HOME for delivery to work.
    os.environ["CORVIN_HOME"] = str(home)
    socket_path = Path(args.socket) if args.socket \
        else _default_socket_path(home, args.tenant)
    runner_fn = _build_runner_fn(tenant_id=args.tenant, corvin_home_path=home)

    # Review FINDING 1: wire a REAL audit_emit so compute.* events reach the
    # unified hash chain (was a no-op default → all compute audit was lost in
    # production). Metadata-only via the compute allow-list in audit.emit().
    # R4: THE tenant chain, resolved through tenant_audit_chain() (never a
    # hand-composed path).
    _audit_emit = _build_audit_emit(home, args.tenant)

    # ADR-0029 — pipeline/HAC engines exist and are fully tested
    # (pipeline/engine.py, hac/engine.py) but were never constructed here, so
    # the production worker only ever served the flat grid/random/bayesian
    # engine; any engine="pipeline"/"hac" submit_run call failed with
    # "unknown engine" no matter how the request was submitted. The
    # module-level register_pipeline_engine()/register_hac_engine() factories
    # are not an alternative wiring — they populate engine_registry.py's
    # standalone registry, which WorkerServer never reads (it only consults
    # its own self._extra_engines, populated below).
    from .hac.engine import HACEngine
    from .pipeline.engine import PipelineEngine

    pipeline_engine = PipelineEngine(
        corvin_home=home, runner_fn=runner_fn, audit_emit=_audit_emit,
    )
    hac_engine = HACEngine(
        corvin_home=home, runner_fn=runner_fn, audit_emit=_audit_emit,
    )

    # ADR-0029/0245 — compute_engine PLUGINS, loaded in the process that
    # actually dispatches engines.
    #
    # Until 2026-07-27 this was the last dead extension surface, and the
    # activation plan's fix ("pass compute_registry into the gateway's
    # bootstrap") could not work: engine_registry is read by nobody, and
    # WorkerServer — the only thing that dispatches — lives HERE, in a separate
    # process from the gateway where plugins were being loaded. A plugin
    # registering into a gateway-side registry would have loaded, registered,
    # reported healthy, and never run a job.
    #
    # So the load happens in the worker instead, and `engine_registry` gets a
    # real reader: the template's `ctx.compute_registry.register(self)` lands in
    # this process's registry and the engines go straight into the server.
    #
    # only_types is load-bearing, not tidiness. Without it this would also load
    # the tenant's bridge supervisors and start messenger daemons from the
    # compute worker — a second set racing the real ones, which is the
    # duplicate-start failure ADR-0238 names.
    _plugin_engines = _load_compute_engine_plugins(
        tenant_id=args.tenant, corvin_home=home,
    )
    if _plugin_engines:
        print(
            f"[corvin-compute] {len(_plugin_engines)} plugin engine(s): "
            + ", ".join(sorted(e.engine_id for e in _plugin_engines))
        )

    server = WorkerServer(
        tenant_id=args.tenant,
        corvin_home=home,
        socket_path=socket_path,
        max_concurrent_runs=args.max_concurrent_runs,
        runner_fn=runner_fn,
        audit_emit=_audit_emit,
        extra_engines=[pipeline_engine, hac_engine, *_plugin_engines],
    )
    print(f"[corvin-compute] serving tenant={args.tenant!r} at {socket_path}")
    # systemd stops corvin-compute@.service with SIGTERM, whose default action
    # kills the process before the `finally` below runs — no in-flight abort,
    # no socket cleanup, no compute.worker_terminated record. Route it through
    # the same cancellation path Ctrl-C takes.
    import signal as _signal
    _task = asyncio.current_task()
    if _task is not None:
        try:
            asyncio.get_running_loop().add_signal_handler(_signal.SIGTERM, _task.cancel)
        except (NotImplementedError, RuntimeError):  # non-Unix loop
            pass
    try:
        await server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        await server.stop()
    return 0


def _cmd_submit(args: argparse.Namespace) -> int:
    # compute.run (ADR-0700 §2.1): this shipped subcommand submitted straight
    # to the worker socket and was never charged (review 2026-11-27 B4).
    # Charge the ONE installation pool; refuse when the licence module is
    # unavailable (fail-closed).
    try:
        try:  # checkout layout
            from corvin_operator.license.compute_quota import increment_and_check as _cq  # noqa: PLC0415
            from corvin_operator.forge.forge.paths import corvin_home as _ch  # noqa: PLC0415
        except ImportError:  # wheel layout (_vendor/corvin_operator on sys.path)
            from license.compute_quota import increment_and_check as _cq  # type: ignore  # noqa: PLC0415
            from forge.paths import corvin_home as _ch  # type: ignore  # noqa: PLC0415
        _cq(Path(_ch()), channel="cli-compute", chat_key=f"cli:{args.tenant}")
    except Exception as exc:  # noqa: BLE001
        print(f"compute quota refused the submit: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    home = Path(args.corvin_home)
    socket_path = Path(args.socket) if args.socket \
        else _default_socket_path(home, args.tenant)
    client = WorkerClient(socket_path)
    payload = {
        "tenant_id":   args.tenant,
        "tool_name":   args.tool_name,
        "param_grid":  json.loads(args.param_grid),
        "loss_metric": args.loss_metric,
        "strategy":    args.strategy,
        "budget": {
            "max_iterations":  args.max_iterations,
            "max_wall_clock_s": args.max_wall_clock_s,
        },
    }
    if args.seed is not None:
        payload["seed"] = args.seed
    result = client.submit_run(**payload)
    print(json.dumps(result, indent=2))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    socket_path = Path(args.socket) if args.socket \
        else _default_socket_path(Path(args.corvin_home), args.tenant)
    client = WorkerClient(socket_path)
    print(json.dumps(client.get_status(args.compute_handle), indent=2))
    return 0


def _cmd_result(args: argparse.Namespace) -> int:
    socket_path = Path(args.socket) if args.socket \
        else _default_socket_path(Path(args.corvin_home), args.tenant)
    client = WorkerClient(socket_path)
    print(json.dumps(client.get_result(args.compute_handle,
                                       wait_s=args.wait_s), indent=2))
    return 0


def _cmd_reap(args: argparse.Namespace) -> int:
    """Finalize orphaned non-terminal runs (operator maintenance).

    A run left non-terminal by a worker that is gone will never be picked up
    (the bridge must not auto-start the compute worker — L25), so it sits at
    ``running``/``queued`` forever and keeps counting against quota. This marks
    such stale orphans ``failed`` WITHOUT executing them — safe with no worker.
    """
    home = Path(args.corvin_home)
    older_than_s = max(0.0, float(args.older_than_hours) * 3600.0)
    from . import recovery as _recovery
    from . import state as _state

    if args.dry_run:
        import time as _time
        store = _state.RunStore(home, args.tenant)
        now = _time.time()
        candidates = []
        for run_id in _recovery.scan_orphaned(
                home, args.tenant, older_than_s=older_than_s, now=now):
            mtime = store.summary_mtime(run_id)
            try:
                state = store.read_summary(run_id).get("state")
            except (OSError, FileNotFoundError):
                state = None
            candidates.append({
                "run_id": run_id,
                "state": state,
                "stale_hours": round((now - mtime) / 3600.0, 1) if mtime else None,
            })
        print(json.dumps({"tenant": args.tenant, "dry_run": True,
                          "would_reap": candidates, "count": len(candidates)},
                         indent=2))
        return 0

    _audit_chain = _tenant_chain(home, args.tenant)  # R4: THE tenant chain
    reaped = _recovery.reap_orphaned(
        home, args.tenant,
        older_than_s=older_than_s,
        audit_path=_audit_chain,
    )
    print(json.dumps({"tenant": args.tenant, "reaped": reaped,
                      "count": len(reaped)}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="corvin_compute")
    p.add_argument("--corvin-home", default=str(_default_corvin_home()),
                   help="Path to <corvin_home> (default: $CORVIN_HOME or ~/.corvin)")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Launch the worker daemon")
    p_serve.add_argument("--tenant", required=True)
    p_serve.add_argument("--socket", default=None)
    p_serve.add_argument("--max-concurrent-runs", type=int, default=2)
    p_serve.set_defaults(func=lambda a: asyncio.run(_cmd_serve(a)))

    p_submit = sub.add_parser("submit", help="Submit a run (debug only)")
    p_submit.add_argument("--tenant", required=True)
    p_submit.add_argument("--socket", default=None)
    p_submit.add_argument("--tool-name", required=True)
    p_submit.add_argument("--param-grid", required=True,
                          help="JSON-encoded param_grid dict")
    p_submit.add_argument("--loss-metric", default="loss")
    p_submit.add_argument("--strategy", default="grid",
                          choices=["grid", "random", "bayesian"])
    p_submit.add_argument("--max-iterations", type=int, default=100)
    p_submit.add_argument("--max-wall-clock-s", type=int, default=600)
    p_submit.add_argument("--seed", type=int, default=None)
    p_submit.set_defaults(func=_cmd_submit)

    p_status = sub.add_parser("status", help="Poll a run's status")
    p_status.add_argument("--tenant", required=True)
    p_status.add_argument("--socket", default=None)
    p_status.add_argument("compute_handle")
    p_status.set_defaults(func=_cmd_status)

    p_result = sub.add_parser("result", help="Read a run's final result")
    p_result.add_argument("--tenant", required=True)
    p_result.add_argument("--socket", default=None)
    p_result.add_argument("--wait-s", type=float, default=0.0)
    p_result.add_argument("compute_handle")
    p_result.set_defaults(func=_cmd_result)

    p_reap = sub.add_parser(
        "reap",
        help="Finalize orphaned non-terminal runs as failed (operator "
             "maintenance; no worker required)")
    p_reap.add_argument("--tenant", required=True)
    p_reap.add_argument("--older-than-hours", type=float, default=24.0,
                        help="Only reap runs whose summary.json has been "
                             "untouched this long (default: 24h). Guards "
                             "against reaping a run a live worker is iterating.")
    p_reap.add_argument("--dry-run", action="store_true",
                        help="List orphan candidates without writing.")
    p_reap.set_defaults(func=_cmd_reap)

    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
