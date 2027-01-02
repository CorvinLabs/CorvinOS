"""Sandboxed execution for the `code` node type (ADR-0188 M1).

Reuses Forge's bwrap sandbox *primitives* (`corvin_operator/forge/forge/sandbox.py`)
directly — not the full `run_tool()` orchestration, which is coupled to
Forge's tool registry / artifact store / audit envelope and does not apply to
a workflow-local, unregistered code snippet. A `code` node is architecturally
an anonymous, workflow-scoped Forge-tool invocation: same isolation layers
(bwrap namespace jail when available, POSIX rlimits + stripped env always),
no MCP registration, no LLM in front of it — satisfying AWP-1.0 spec rule R33
("[RUNTIME] node is type:deterministic — runtime must ensure no LLM calls")
for the first time with a real executor instead of an unenforced annotation.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_FORGE_ROOT = Path(__file__).resolve().parents[3] / "corvin_operator" / "forge"

# Operator opt-in for running a `code` node WITHOUT the bwrap namespace jail.
# On hosts where bwrap is unavailable (macOS, Windows, no-bwrap Linux) a code
# node would otherwise fall back to a bare subprocess with only stripped-env +
# rlimits — i.e. arbitrary workflow-supplied Python running with full user
# privileges (can read .env, corrupt ~/.corvin/audit.jsonl, reach the network).
# That is exactly the "run Forge-tool Python in-process without operator review"
# case the repo forbids, so it is FAIL-CLOSED by default: the code node refuses
# to execute unless the operator has explicitly acknowledged the risk by setting
# this env var truthy. This is a deliberate operator gate, NOT a compliance-off
# switch — it does not weaken any existing gate; it only permits the already-
# reviewed operator to opt a specific host into the weaker rlimit-only sandbox.
_UNSANDBOXED_OPT_IN_ENV = "CORVIN_ALLOW_UNSANDBOXED_CODE"


def _unsandboxed_opt_in() -> bool:
    return os.environ.get(_UNSANDBOXED_OPT_IN_ENV, "").strip().lower() in {
        "1", "true", "yes", "on",
    }

def code_available() -> bool:
    """Can a ``code`` step run on this computer?"""
    if str(_FORGE_ROOT) not in sys.path:
        sys.path.insert(0, str(_FORGE_ROOT))
    from forge.sandbox import have_bwrap  # noqa: PLC0415

    return have_bwrap() or _unsandboxed_opt_in()


_RUNNER_PREAMBLE = "import json\nimport sys\n\n"
_RUNNER_EPILOGUE = """

if __name__ == "__main__":
    _args = json.loads(__ARGS_JSON__)  # the args live IN this file: argv is capped (~128 KiB)
    _result = main(**_args)
    if not isinstance(_result, dict):
        raise TypeError(f"code node main() must return a dict, got {type(_result).__name__}")
    sys.stdout.write(json.dumps(_result))
"""

_DEFAULT_TIMEOUT_S = 10


class CodeExecutionError(RuntimeError):
    """Raised when the sandboxed script fails, times out, or misbehaves."""


def _resolve_selector(selector: str, *, state: dict[str, Any], inputs: dict[str, Any]) -> Any:
    """Same selector grammar as `fan_out.items_from`, extended to arbitrary
    depth: `node.field.subfield...` walks `state[node][field][subfield]...`
    one dict level per dot (needed for e.g. a `merge` node's single-key
    output wrapper: `combined.context.alcohol_flag`). A bare name (no dot)
    checks workflow `inputs` first, then top-level `state`."""
    if "." in selector:
        parts = selector.split(".")
        value: Any = state.get(parts[0])
        for part in parts[1:]:
            if not isinstance(value, dict):
                return None
            if part == "output" and len(parts) == 2 and value and part not in value and "_terminal" not in value:
                # Older YAML selects `<step>.output`, whatever the model named its field: its only field, else all.
                return next(iter(value.values())) if len(value) == 1 else json.dumps(value, ensure_ascii=False, default=str)
            value = value.get(part)
        return value
    if selector in inputs:
        return inputs[selector]
    return state.get(selector)


def run_sandboxed_python(
    source: str,
    args: dict[str, Any],
    *,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Run `source` (must define `def main(**kwargs) -> dict`) in a sandbox.

    Uses bwrap when available (namespace jail: no network, read-only system,
    dedicated /tmp — see forge/sandbox.py::build_bwrap_cmd); always applies
    POSIX rlimits + a stripped env as the belt-and-suspenders second layer,
    matching Forge's own documented defense-in-depth strategy.
    """
    if str(_FORGE_ROOT) not in sys.path:
        sys.path.insert(0, str(_FORGE_ROOT))
    from forge.sandbox import Limits, apply_rlimits, build_bwrap_cmd, have_bwrap, stripped_env

    with tempfile.TemporaryDirectory(prefix="awp_code_") as tmpdir:
        impl_path = Path(tmpdir) / "impl.py"
        impl_path.write_text(
            _RUNNER_PREAMBLE + source
            + _RUNNER_EPILOGUE.replace("__ARGS_JSON__", repr(json.dumps(args))),
            encoding="utf-8",
        )
        # D-06: the args are a string literal INSIDE impl.py, not argv[1] - one argv string is
        # capped at 128 KiB (MAX_ARG_STRLEN), so a large input made the spawn fail with E2BIG.

        limits = Limits(cpu_seconds=timeout_s)
        env = stripped_env()

        if have_bwrap():
            # bwrap's namespace jail exposes only /usr, so an interpreter that
            # does not live under /usr must be bound in explicitly — otherwise
            # `bwrap: execvp .../bin/python: No such file or directory`.
            # On the normal uv-bootstrap install (and this repo's own .venv)
            # sys.executable is a venv `bin/python` whose symlink chain hops
            # through TWO uv-managed levels (cpython-3.11 -> cpython-3.11.15),
            # neither under /usr. Forge's runner.py only re-binds the venv root
            # (it assumed the venv points back into /usr) — insufficient here.
            # Instead resolve the interpreter to its real path and exec THAT
            # directly, binding only its install prefix. This sidesteps every
            # symlink level and gives the sandboxed snippet a clean stdlib-only
            # interpreter (no venv site-packages) — the stronger isolation a
            # deterministic code node wants anyway. (ADR-0188 code-node fix.)
            import os as _os

            real_exec = Path(_os.path.realpath(sys.executable))
            extra_ro: list[Path] = []
            real_prefix = real_exec.parent.parent  # <prefix>/bin/python -> <prefix>
            if real_exec.parent.name == "bin" and not str(real_prefix).startswith("/usr"):
                extra_ro.append(real_prefix)
            cmd = build_bwrap_cmd(
                [str(real_exec), str(impl_path)],
                impl_path,
                allow_network=False,
                extra_ro_binds=extra_ro or None,
            )
        else:
            # No bwrap namespace jail available on this host. Running arbitrary
            # workflow-supplied Python here has ONLY the rlimit + stripped-env
            # belt — no filesystem/network isolation. Fail closed unless the
            # operator has explicitly opted this host in (see module docstring).
            if not _unsandboxed_opt_in():
                raise CodeExecutionError(
                    "code node requires the bwrap sandbox, which is unavailable on "
                    "this host. Arbitrary code execution without the namespace jail "
                    "is disabled by default. An operator who has reviewed the risk "
                    f"may opt in by setting {_UNSANDBOXED_OPT_IN_ENV}=1 (runs with "
                    "rlimits + stripped env only — no filesystem/network isolation)."
                )
            cmd = [sys.executable, str(impl_path)]

        run_kwargs: dict[str, Any] = dict(
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
        if sys.platform != "win32":
            # preexec_fn is POSIX-only; subprocess raises on Windows if set.
            run_kwargs["preexec_fn"] = lambda: apply_rlimits(limits)

        try:
            proc = subprocess.run(cmd, **run_kwargs)
        except subprocess.TimeoutExpired as e:
            raise CodeExecutionError(f"code node timed out after {timeout_s}s") from e

        if proc.returncode != 0:
            raise CodeExecutionError(
                f"code node exited {proc.returncode}: {proc.stderr.strip()[-2000:]}"
            )
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as e:
            raise CodeExecutionError(
                f"code node stdout was not valid JSON: {proc.stdout[:500]!r}"
            ) from e
