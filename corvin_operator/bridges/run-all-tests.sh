#!/usr/bin/env bash
# run-all-tests.sh — every bridge test in one go.
#
# Setup requirements:
#   - python3 with the `openai` package
#   - node with the daemon dependencies (`npm install` in every
#     bridges/<channel>/ — test_daemon_boot.sh needs them to boot at all)

set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

GREEN='\033[1;32m'; RED='\033[1;31m'; CYAN='\033[1;36m'; NC='\033[0m'

# Suite isolation — the suite must never read or write the live install.
# Without this, suites that do not sandbox themselves resolved CORVIN_HOME to
# the checkout's live .corvin: they read the operator's feature flags (e.g.
# bridge_tde_execution → parity tests failed on a dev box and passed in CI),
# logged into .corvin/logs/corvin.log, wrote "chain REPLACED" markers into live
# chain files, and synthesised voice notes through the real OpenAI key from the
# operator's vault (observed 2026-09-26). A test that sets its own CORVIN_HOME
# still wins. VOICE_AUDIT_PATH is deliberately NOT set suite-wide: tests read
# back their own chain file, and one shared file would mix their records.
_SUITE_SANDBOX="$(mktemp -d -t corvin-bridge-suite.XXXXXX)"
trap 'rm -rf "$_SUITE_SANDBOX"' EXIT
export CORVIN_HOME="$_SUITE_SANDBOX/corvin_home"
mkdir -p "$CORVIN_HOME"
# No real provider credentials: XDG_CONFIG_HOME points into the sandbox, so the
# voice config dir (<XDG>/corvin-voice: vault, service.env, every TTS/LLM key)
# resolves there. XDG, not VOICE_CONFIG_DIR: VOICE_CONFIG_DIR outranks XDG and
# would override the per-test XDG_CONFIG_HOME isolation several suites use
# (profile/lang tests then leak state between cases). Tests that exercise a
# provider path stub it. CORVIN_TTS_LOCAL_ONLY is NOT used — it disables the
# OpenAI code path those stubbed tests cover. Unpinned synthesis without a key
# can still fall through to keyless edge-tts with fixture text.
export XDG_CONFIG_HOME="$_SUITE_SANDBOX/xdg_config"
mkdir -p "$XDG_CONFIG_HOME"
# The platform data directory holds the managed project workspace (ADR-2321, core/paths/user_dirs.py,
# <XDG_DATA_HOME>/corvin/projects); a plain-script suite that creates a project must never reach the real one.
# On Windows (Git Bash) the same holds for LOCALAPPDATA/APPDATA.
export XDG_DATA_HOME="$_SUITE_SANDBOX/xdg_data"
mkdir -p "$XDG_DATA_HOME"
case "$(uname -s 2>/dev/null)" in
  MINGW*|MSYS*|CYGWIN*)
    export LOCALAPPDATA="$_SUITE_SANDBOX/AppData/Local" APPDATA="$_SUITE_SANDBOX/AppData/Roaming"
    mkdir -p "$LOCALAPPDATA" "$APPDATA" ;;
esac
unset VOICE_CONFIG_DIR OPENAI_API_KEY CORVIN_TTS_OPENAI_KEY ELEVENLABS_API_KEY
# A run started from a bridge turn inherits the turn's messenger origin; the
# orchestration MCP suite asserts "no origin" (review 2026-11-05).
unset CORVIN_CHANNEL_ID CORVIN_ORIGIN_SENDER
# HOME and the audit anchor key are sandboxed too: the core audit writer keeps
# sidecars under $HOME/.config/corvin-voice and reads the anchor key from
# CORVIN_AUDIT_ANCHOR_KEY. Live suites (CLAUDE_LIVE_E2E=1) need the real HOME
# for the `claude` CLI login, so HOME is only replaced when they are not run.
export CORVIN_AUDIT_ANCHOR_KEY="$_SUITE_SANDBOX/audit_anchor.key"
# The forge registry root (and before 2026-09-27 the forge MCP server's audit
# chain) is FORGE_ROOT, else the scope of the cwd — for a cwd in this checkout
# `<checkout>/.corvin/forge`, whatever CORVIN_HOME says. core/delegate's live
# E2E spawned the real server from the repo and appended to that live file.
# Suites that boot the ADR-0232 tripwire run with FORGE_ROOT UNSET (see the L4 plugin suite below):
# the tripwire refuses any FORGE_ROOT that is not the resolver's own chain directory, and those tests
# move CORVIN_HOME themselves, so no fixed value can be right for them (review 2026-10-12, ACP2-4).
export FORGE_ROOT="$_SUITE_SANDBOX/forge_root"
mkdir -p "$FORGE_ROOT"
# The forge / skill-forge PROJECT scope is `<git toplevel>/.corvin/{forge,skill-forge}`
# unless CORVIN_PROJECT_ROOT names one — and it ignores CORVIN_HOME and FORGE_ROOT.
# Run from the main checkout that is the live install: the bridge adapter's
# auto-grade created `.corvin/skill-forge/{manifest,skills_registry}.json` there,
# and the forge multi-scope test's promote-to-project wrote a tool plus a
# `tool.created` record into `.corvin/forge/audit.jsonl` (measured 2026-11-05 on a
# clean worktree). A test that sets its own CORVIN_PROJECT_ROOT still wins.
export CORVIN_PROJECT_ROOT="$_SUITE_SANDBOX/project"
mkdir -p "$CORVIN_PROJECT_ROOT"
unset VOICE_AUDIT_PATH
_REAL_HOME="$HOME"
if [[ "${CLAUDE_LIVE_E2E:-}" != "1" ]]; then
  export HOME="$_SUITE_SANDBOX/home"
  mkdir -p "$HOME"
fi
# Import THIS checkout, never another tree on the caller's PYTHONPATH or the
# venv's editable .pth (whose repo-marker home may be a live install: a run
# that imported corvin_operator from the live checkout wrote 34 foreign-MAC
# records into the live tenant chain, 2026-09-27). Every suite below that sets
# its own PYTHONPATH keeps "$_REPO_ROOT" first for the same reason.
# `$_REPO_ROOT/corvin_operator` is deliberately NOT listed: it makes
# `corvin_operator/forge/` importable as a `forge` NAMESPACE package, which then
# shadows the real `forge` package for the rest of a pytest process.
export _REPO_ROOT="$(cd ../.. && pwd)"
export PYTHONPATH="$_REPO_ROOT:$_REPO_ROOT/core/console:$_REPO_ROOT/core/gateway:$_REPO_ROOT/core/plugins:$_REPO_ROOT/core/compliance:$_REPO_ROOT/core/compute:$_REPO_ROOT/core/delegate:$_REPO_ROOT/core/orchestration:$_REPO_ROOT/core/workflows:$_REPO_ROOT/core/observability:$_REPO_ROOT/core/awpkg:$_REPO_ROOT/corvin_operator/bridges/tests/runner_site${PYTHONPATH:+:$PYTHONPATH}"

# Protected-chain tripwire. Snapshot size + tail of every hash-chained audit
# file of the live installs this run could reach — this checkout's .corvin and
# the account's ~/.corvin — and fail the run if any record written while it ran
# carries an instance_id other than that install's own (read from its
# global/instance_id.json, as the root conftest does; the tail of its canonical
# tenant chain only when that file is missing). A live service appending with its
# own instance_id is fine; a test process appending is exactly the incident.
# Also protected: the checkout owning the python3 venv (its editable .pth is
# how a worktree run reached the live checkout's chain) and any extra homes in
# CORVIN_TEST_PROTECTED_HOMES (the root conftest honours the same variable).
_CHAIN_SNAPSHOT="$_SUITE_SANDBOX/protected_chains.json"
_VENV_CHECKOUT="$(dirname "$(python3 -I -c 'import sys; print(sys.prefix)')")"
IFS=':' read -r -a _EXTRA_PROTECTED <<< "${CORVIN_TEST_PROTECTED_HOMES:-}"
_protected_chains() {
  python3 -I - "$1" "$_CHAIN_SNAPSHOT" "$_REPO_ROOT/.corvin" "$_REAL_HOME/.corvin" \
    "$_VENV_CHECKOUT/.corvin" ${_EXTRA_PROTECTED[@]+"${_EXTRA_PROTECTED[@]}"} <<'PY'
import glob, json, os, sys
mode, snap, homes = sys.argv[1], sys.argv[2], sys.argv[3:]

def chains(home):
    pats = ("tenants/*/global/forge/audit.jsonl", "global/forge/audit.jsonl",
            "forge/audit.jsonl", "tenants/*/global/audit.jsonl",
            "tenants/*/forge/audit.jsonl", "tenants/*/audit.jsonl")
    return sorted({p for pat in pats for p in glob.glob(os.path.join(home, pat))})

def tail_id(path):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2); size = fh.tell(); fh.seek(max(0, size - 65536))
            for line in reversed(fh.read().splitlines()):
                try:
                    iid = json.loads(line).get("instance_id")
                except ValueError:
                    continue
                if iid:
                    return iid
    except OSError:
        pass
    return None

def own_id(home):
    try:
        with open(os.path.join(home, "global", "instance_id.json")) as fh:
            iid = json.load(fh).get("instance_id")
        return iid if isinstance(iid, str) and iid else None
    except (OSError, ValueError, AttributeError):
        return None

if mode == "before":
    out = {}
    for home in dict.fromkeys(os.path.realpath(h) for h in homes if h):
        if not os.path.isdir(home):
            continue
        # The install's own id is the one it persisted (as the root conftest
        # reads it). The chain tail is only a fallback: a foreign writer that
        # appended last (an earlier leaking run) would otherwise BECOME "live",
        # whitelisting further leaks and flagging the real service.
        live = own_id(home) or tail_id(
            os.path.join(home, "tenants", "_default", "global", "forge", "audit.jsonl"))
        out[home] = {"live": live,
                     "sizes": {p: os.path.getsize(p) for p in chains(home)}}
    json.dump(out, open(snap, "w"))
    sys.exit(0)

before, bad = json.load(open(snap)), []
for home, rec in before.items():
    for path in chains(home):
        start = rec["sizes"].get(path, 0)
        if os.path.getsize(path) <= start:
            continue
        with open(path, "rb") as fh:
            fh.seek(start)
            for line in fh.read().splitlines():
                try:
                    iid = json.loads(line).get("instance_id")
                except ValueError:
                    iid = "<unparseable>"
                if rec["live"] is None or iid != rec["live"]:
                    bad.append(f"{path}: instance_id={iid} (live={rec['live']})")
if bad:
    print("PROTECTED CHAIN WRITTEN BY THIS RUN — foreign records:", file=sys.stderr)
    for b in bad[:20]:
        print("  " + b, file=sys.stderr)
    print(f"  ({len(bad)} record(s))", file=sys.stderr)
    sys.exit(1)
print(f"protected chains untouched by foreign writers ({sum(len(r['sizes']) for r in before.values())} file(s))")
PY
}
_only_ran=0
if [[ -n "${CORVIN_SUITE_ONLY:-}" && "${GITHUB_ACTIONS:-}" == "true" ]]; then
  echo "CORVIN_SUITE_ONLY is for local work; a CI run is always complete" >&2
  exit 2
fi
_protected_chains before || { echo "protected-chain snapshot failed" >&2; exit 2; }

# Resolve pytest: prefer project .venv, then AWP venv, then system
PYTEST=$(command -v pytest 2>/dev/null \
  || ls ../../.venv/bin/pytest \
     $HOME/anaconda3/bin/pytest 2>/dev/null | head -1 \
  || echo "")
export PYTEST

run() {
  local name="$1"; shift
  # CORVIN_SUITE_ONLY=<regex>: only suites whose name matches, for working on a red one. The live-chain check always
  # runs, and the closing line calls the run partial.
  if [[ -n "${CORVIN_SUITE_ONLY:-}" && "$name" != "Protected chains:"* ]]; then
    [[ "$name" =~ $CORVIN_SUITE_ONLY ]] || return 0
    _only_ran=$((_only_ran+1))
  fi
  printf "${CYAN}== %s ==${NC}\n" "$name"
  if "$@"; then
    printf "${GREEN}OK${NC}\n\n"
    return 0
  else
    printf "${RED}FAIL${NC}\n\n"
    # Also emit to stderr so the suite name is visible even when stdout
    # is redirected to /dev/null at the call site (e.g. "run ... >/dev/null").
    printf "FAILED SUITE: %s\n" "$name" >&2
    return 1
  fi
}

fails=0

run "Python: adapter parallel"   python3 shared/test_adapter_parallel.py >/dev/null   || fails=$((fails+1))
run "Python: adapter in-flight dedup" python3 shared/test_adapter_in_flight.py >/dev/null || fails=$((fails+1))
run "Python: adapter profiles"   python3 shared/test_adapter_profiles.py >/dev/null   || fails=$((fails+1))
run "Python: adapter task operator flag" python3 shared/test_adapter_task_operator_flag.py >/dev/null || fails=$((fails+1))
run "Python: adapter turn task (pickup→close once)" python3 shared/test_adapter_turn_task.py >/dev/null || fails=$((fails+1))
run "Python: bridge settings SSOT (daemon file)" python3 shared/test_bridge_settings_ssot.py >/dev/null || fails=$((fails+1))
run "Python: adapter cowork"     python3 shared/test_adapter_cowork.py >/dev/null     || fails=$((fails+1))
run "Python: chat model pin"     python3 shared/test_model_pin.py >/dev/null           || fails=$((fails+1))
run "Python: adapter skill-inject" python3 shared/test_adapter_skill_inject.py >/dev/null || fails=$((fails+1))
run "Python: bridge turn names the shipped plugin-from-idea skill (ADR-0190 capability map)" python3 shared/test_adapter_capability_skill_hint.py >/dev/null || fails=$((fails+1))
run "Python: agent cards - plugin-declared loop owned by a SkillForge skill, host-recorded run lets a rating count (ADR-2341)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/learning/test_agent_card_learning_loop_e2e.py ../../tests/skills/test_corvin_plugin_from_idea_skill.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: plugin-from-idea review round 1 - consent code, own helper skill, lessons as preferences, one rating per run, own cards only, Quality switch, sender role, helpers in the capability map, honest failures" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/skills/test_corvin_plugin_from_idea_review_fixes.py ../../tests/security/test_bridge_sender_role_env.py ../../tests/projects/test_create_half_project_c2.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: plugin-from-idea script as a subprocess against a real uvicorn console (build, run, rate once, set, verify; sandboxed private source)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/sandbox/test_gap_plugin_from_idea.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: plugin-from-idea review round 2 - owner marker, helper list only for the owner, lessons by intent and only with a counted rating, --shown, try-out by id, parallel ratings, panel gate on a real turn" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/skills/test_corvin_plugin_from_idea_round2.py ../../core/console/tests/test_review_round2_console_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: the Console Quality page switches the plugin-from-idea skill (layer listed under quality, default on, PUT off hides it from the capability map, back on restores it, CSRF)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_quality_layer_plugin_from_idea_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: session ledger (unit)" python3 shared/test_session_ledger.py >/dev/null || fails=$((fails+1))
run "Python: session ledger E2E (compaction/reset/new)" python3 shared/test_session_ledger_e2e.py >/dev/null || fails=$((fails+1))
run "Python: app-bound channels - registry, plugin lifecycle, pre-push term scan (ADR-2333)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_channel_bindings.py ../../core/plugins/tests/test_bridge_channel_lifecycle.py ../../tests/scripts/test_pre_push_terms.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: app-bound channels - E2E through process_one (ADR-2333)" python3 shared/test_app_bound_channel_e2e.py >/dev/null 2>&1 || fails=$((fails+1))
run "Python: CEL anchor per-chat key E2E" python3 shared/test_cel_anchor_bridge_e2e.py >/dev/null || fails=$((fails+1))
run "Python: first audit write on fresh install" python3 shared/test_instance_key_first_audit_no_deadlock.py >/dev/null || fails=$((fails+1))
run "Python: ledger side turns pass L44" python3 -m pytest -q shared/test_ledger_side_turn_gate.py >/dev/null || fails=$((fails+1))
run "Python: ledger observer withhold (codex/opencode)" python3 -m pytest -q shared/test_ledger_engines_withhold.py >/dev/null || fails=$((fails+1))
run "Python: path-gate protects the session ledger" python3 -m pytest -q ../voice/hooks/test_path_gate_session_ledger.py >/dev/null || fails=$((fails+1))
run "Python: path-gate pinned tool exception (kb.py)" python3 -m pytest -q ../voice/hooks/test_path_gate_pinned_tools.py >/dev/null || fails=$((fails+1))
run "Python: path-gate pins build_plugin.py and inspects variable/quoted/versioned interpreter forms (review A1)" python3 -m pytest -q ../voice/hooks/test_path_gate_build_plugin_pin.py >/dev/null || fails=$((fails+1))
run "Python: path-gate inspects every interpreter call fail-closed and judges the pinned script's environment on command words only (review R2-2, R2-3, R2-B1)" python3 -m pytest -q ../voice/hooks/test_path_gate_review_round2.py >/dev/null || fails=$((fails+1))
run "Python: plugin-from-idea round 3 - project id <= 28, second ready-build, examples without zone, helper input, config_changed wording (review R3-B2, R3-B3, R3-B5, R3-B8, R3-5)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/skills/test_corvin_plugin_from_idea_round3.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: path-gate round 3 - everyday commands not refused, every measured bypass refused (review R3-1, R3-2, R3-B4)" python3 -m pytest -q ../voice/hooks/test_path_gate_review_round3.py >/dev/null || fails=$((fails+1))
run "Python: skill auto-grade"   python3 shared/test_skill_auto_grade.py >/dev/null     || fails=$((fails+1))
run "Python: skill outcome-grade" python3 shared/test_skill_outcome_grading.py >/dev/null || fails=$((fails+1))
run "Python: outcome-grade praise + negation (process_one)" python3 -m pytest -q shared/test_outcome_praise_e2e.py >/dev/null || fails=$((fails+1))
run "Python: helper_model lib (L29.5)" python3 shared/test_helper_model.py >/dev/null      || fails=$((fails+1))
run "Python: helper_model sites (L29.5)" python3 shared/test_helper_model_sites.py >/dev/null || fails=$((fails+1))
run "Python: OS-turn model (L29.5 Phase 2)" python3 shared/test_adapter_os_model.py >/dev/null || fails=$((fails+1))
run "Python: user-style learner"  python3 shared/test_user_style.py >/dev/null              || fails=$((fails+1))
run "Python: user-style adapter"  python3 shared/test_adapter_user_style.py >/dev/null      || fails=$((fails+1))
run "Python: user-style CLI"      python3 shared/test_user_style_cli.py >/dev/null          || fails=$((fails+1))
run "Python: personal-tools (L27)"      python3 shared/test_personal_tools.py >/dev/null         || fails=$((fails+1))
run "Python: personal-tools CLI (L27)"  python3 shared/test_personal_tools_cli.py >/dev/null     || fails=$((fails+1))
run "Python: personal-tools adapter"    python3 shared/test_adapter_personal_tools.py >/dev/null || fails=$((fails+1))
run "Node:   personal-tools dispatcher" node shared/js/test_personal_tools_dispatcher.js >/dev/null || fails=$((fails+1))
run "Python: memory tier-2 (topics)"   python3 shared/test_memory.py >/dev/null                || fails=$((fails+1))
run "Python: conversation recall (L28.1)" python3 shared/test_conversation_recall.py >/dev/null || fails=$((fails+1))
run "Python: user-model distill (L28.2)" python3 shared/test_user_model.py >/dev/null          || fails=$((fails+1))
run "Python: adapter recall + user-model wiring (L28)" python3 shared/test_adapter_recall.py >/dev/null || fails=$((fails+1))
run "Python: an SVG+PNG pair in outputs/ is sent as the PNG only (CONCEPT-0151, T-0653)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/tests/test_outputs_svg_png_pair.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: recall write failure is said in text + voice (PLAN-0969 WP-4)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_adapter_recall_degraded.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: engine trust (L30.1)" python3 shared/test_engine_trust.py >/dev/null || fails=$((fails+1))
run "Python: engine trust adapter (L30.1b)" python3 shared/test_engine_trust_adapter.py >/dev/null || fails=$((fails+1))
run "Python: engine canary (L30.2)" python3 ../voice/scripts/test_engine_canary.py >/dev/null || fails=$((fails+1))
run "Python: engine trust drift (L30.2c+f)" python3 shared/test_engine_trust_drift.py >/dev/null || fails=$((fails+1))
run "Python: output sentinel (L30.3)" python3 shared/test_output_sentinel.py >/dev/null || fails=$((fails+1))
run "Python: SBOM generation (L31.1)" python3 ../../core/gateway/tests/test_sbom.py >/dev/null || fails=$((fails+1))
run "Python: supply-chain verify (L31.3+31.4)" python3 ../voice/scripts/test_supply_chain_verify.py >/dev/null || fails=$((fails+1))
run "Python: path-gate supply-chain (L31)" python3 ../voice/hooks/test_path_gate_supply_chain.py >/dev/null || fails=$((fails+1))
run "Python: cap warn silence"   python3 shared/test_capability_warning.py >/dev/null     || fails=$((fails+1))
run "Python: bridge big-data delegation" python3 shared/test_adapter_big_data_delegation.py >/dev/null || fails=$((fails+1))
run "Python: cache-stable CEL relocation (ADR-0395)" python3 shared/test_adapter_cache_stable_cel.py >/dev/null || fails=$((fails+1))
run "Python: bridge worker-engine parity (ADR-0255)" python3 shared/test_bridge_worker_engine_parity.py >/dev/null || fails=$((fails+1))
run "Python: OS-model single source of truth" python3 shared/test_os_model_single_source_of_truth.py >/dev/null || fails=$((fails+1))
run "Python: channel list SSOT (one list, seven channels)" python3 shared/test_channel_list_ssot.py >/dev/null || fails=$((fails+1))
run "Node: operator-root resolution (runtime dir finds the Python CLIs)" node shared/js/test_operator_root_resolution.js >/dev/null || fails=$((fails+1))
run "Node: event-loop watchdog (kills a frozen loop, spares an idle one)" node shared/js/test_event_loop_watchdog.js >/dev/null || fails=$((fails+1))
run "Node: local-announce survives a missing announce program" node shared/js/test_local_announce.js >/dev/null || fails=$((fails+1))
run "Python: voice summarizer choice (VOICE-F9)" python3 shared/test_adapter_voice_summarizer_choice.py >/dev/null || fails=$((fails+1))
run "Python: voice quota"        python3 shared/test_voice_quota.py >/dev/null              || fails=$((fails+1))
run "Python: session reset"      python3 shared/test_session_reset.py >/dev/null      || fails=$((fails+1))
run "Python: ACS-X classifier (ADR-0155)" python3 shared/test_acs_classify.py >/dev/null || fails=$((fails+1))
run "Python: spawn gates (ADR-0158 M1)"  python3 shared/tests/test_spawn_gates.py >/dev/null || fails=$((fails+1))
run "Python: notification relay" python3 ../voice/hooks/test_notification_relay.py >/dev/null || fails=$((fails+1))
run "Python: path_gate hook"     python3 ../voice/hooks/test_path_gate.py >/dev/null         || fails=$((fails+1))
run "Python: phase 1 hardening"  python3 shared/test_adapter_phase1.py >/dev/null     || fails=$((fails+1))
run "Python: phase 4 cleanup"    python3 shared/test_adapter_phase4.py >/dev/null     || fails=$((fails+1))
run "Python: corvinos paths"   python3 shared/test_paths.py >/dev/null            || fails=$((fails+1))
run "Python: voice paths migration" python3 shared/test_voice_paths_migration.py >/dev/null || fails=$((fails+1))
run "Python: cowork resolver"    python3 ../cowork/test/test_resolver.py >/dev/null || fails=$((fails+1))
run "Python: forge inherit"      python3 ../cowork/test/test_resolver_forge_inheritance.py >/dev/null || fails=$((fails+1))
run "Python: adapter cancel"     python3 shared/test_adapter_cancel.py >/dev/null     || fails=$((fails+1))
run "Python: adapter btw"        python3 shared/test_adapter_btw.py >/dev/null        || fails=$((fails+1))
run "Python: stream idle wd"     python3 shared/test_adapter_stream_idle.py >/dev/null || fails=$((fails+1))
run "Python: result overwrite"   python3 shared/test_adapter_result_overwrite.py >/dev/null || fails=$((fails+1))
run "Python: tts hard cap"       python3 shared/test_adapter_tts_cap.py >/dev/null || fails=$((fails+1))
run "Python: voice audience"     python3 shared/test_adapter_voice_audience.py >/dev/null || fails=$((fails+1))
run "Python: voice override"     python3 shared/test_adapter_voice_override.py >/dev/null || fails=$((fails+1))
run "Python: voice output guard (adapter side, 2026-10-17)" python3 shared/test_adapter_voice_guard.py >/dev/null || fails=$((fails+1))
run "Python: voice output guard (summarize side, 2026-10-17)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../voice/scripts/test_voice_output_guard.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: engine-fallback voice text (2026-07-12)" python3 shared/test_adapter_engine_fallback_voice.py >/dev/null || fails=$((fails+1))
run "Python: no undefined names in adapter/session_reset/acs_validator (2026-09-27)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bridge_undefined_names.py shared/test_session_reset_dialectic_tenant.py shared/test_acs_validator.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: voice output-language escape hatch (2026-07-12)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_adapter_voice_lang_detect.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: profile display_language validation (2026-07-12)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../voice/scripts/test_profile_cli_lang.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: lang_cli malformed-profile guard (2026-07-13)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../voice/scripts/test_lang_cli.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: progress dedup"     python3 shared/test_adapter_progress.py >/dev/null   || fails=$((fails+1))
run "Python: completion notify (bg done→messenger)" python3 shared/test_completion_notify.py >/dev/null || fails=$((fails+1))
run "Python: completion E2E (done→outbox→daemon send)" python3 shared/test_completion_e2e.py >/dev/null || fails=$((fails+1))
run "Python: voice-on-completion (ADR-0554 Ph0, ship-dark)" python3 shared/test_voice_completion.py >/dev/null || fails=$((fails+1))
run "Python: /task producer (detached bg worker)"   python3 shared/test_bg_task.py >/dev/null || fails=$((fails+1))
run "Python: /plugin-builder bridge integration (ADR-0253)" python3 shared/test_adapter_plugin_builder.py >/dev/null || fails=$((fails+1))
run "Python: provenance marking (Art.50 §4 SSOT)"   python3 shared/test_provenance.py >/dev/null || fails=$((fails+1))
run "Python: scheduler (cron/workflow outbox)"      python3 shared/test_scheduler.py >/dev/null 2>&1 || fails=$((fails+1))
run "Python: bg_monitor (idle wakeup + delivery)"   bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_monitor.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: task progress (intermediate updates→outbox)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_task_progress.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: task supervisor (heal stopped runs)"         bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_task_supervisor.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: supervised bg worker (real subprocess E2E)"  bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_task_worker_supervised.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: security hardening" python3 shared/test_adapter_security_hardening.py >/dev/null || fails=$((fails+1))
run "Python: inbox hygiene (poison quarantine + retention, F-B3/F-B12)" python3 shared/test_adapter_inbox_hygiene.py >/dev/null || fails=$((fails+1))
run "Python: bg-task completion notification E2E (real worker)" python3 shared/test_bg_task_notification_e2e.py >/dev/null || fails=$((fails+1))
run "Python: bg-scope CLI stream contract (fixtures)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope_contract.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bg-scope watchdog repro (real fake-CLI subprocess)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope_watchdog_repro.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bg-scope tracker (real captured streams)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bg-scope adapter E2E (fake CLI -> tracker -> audit chain)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope_adapter_e2e.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bg-scope completion E2E (process_one: first answer, interim, one final, caps)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope_completion.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bg-scope /task worker E2E (real worker + real adapter + fake CLI)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope_task_worker_e2e.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bg-scope voice E2E (one closing summary, failed-child milestone, facts, gate)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope_voice_e2e.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bg-scope hardening (review round 1: no retry, kill != finish, closing line, sentinel, caps)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_bg_scope_hardening.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: completion_notify interim messages (direct, ordered)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_completion_notify_interim.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: LIVE LLM adapter E2E (CLAUDE_LIVE_E2E=1 only, skips otherwise)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_adapter_live_llm_e2e.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: HTTP-error reset (transient)"  python3 shared/test_adapter_http_reset.py >/dev/null || fails=$((fails+1))
run "Python: boot self-test"     python3 shared/test_self_test.py >/dev/null || fails=$((fails+1))
run "Python: artifacts lib (L33)"  env PYTHONPATH="$_REPO_ROOT:../forge" python3 ../forge/tests/test_artifacts.py >/dev/null || fails=$((fails+1))
run "Python: artifacts E2E (L33)"  env PYTHONPATH="$_REPO_ROOT:../forge:shared" python3 ../forge/tests/test_artifact_e2e.py >/dev/null || fails=$((fails+1))
run "Python: compute_submit/gate wiring (ADR-0190 M2)" env PYTHONPATH="$_REPO_ROOT:../forge:../../core/compute" python3 ../forge/tests/test_compute_engine_tools.py >/dev/null || fails=$((fails+1))
run "Python: datasource_connect GA tool (ADR-0190 M3)" env PYTHONPATH="$_REPO_ROOT:../forge:../../core/compute" python3 ../forge/tests/test_datasource_connect.py >/dev/null || fails=$((fails+1))
run "Python: artifact-register hook (L33)" python3 ../voice/hooks/test_artifact_register.py >/dev/null || fails=$((fails+1))
run "Python: consent gate (L17)" python3 shared/test_consent_gate.py >/dev/null || fails=$((fails+1))
run "Python: roles (L18)"        python3 shared/test_roles.py >/dev/null || fails=$((fails+1))
run "Python: disclosure (L19)"   python3 shared/test_disclosure.py >/dev/null || fails=$((fails+1))
run "Python: consent store hardening (ADR-0072 V-016)" python3 shared/test_consent.py >/dev/null || fails=$((fails+1))
run "Python: path-gate bash patterns (ADR-0072 V-007/V-013)" python3 shared/test_path_gate.py >/dev/null || fails=$((fails+1))
run "Python: observer injection guard (ADR-0072 V-005)" python3 shared/test_adapter_observer.py >/dev/null || fails=$((fails+1))
run "Python: quota+audit (L20)"  python3 shared/test_quota.py >/dev/null || fails=$((fails+1))
run "Python: proposal (L21)"     python3 shared/test_proposal.py >/dev/null || fails=$((fails+1))
run "Python: settings view (/settings)" python3 shared/test_settings_view.py >/dev/null || fails=$((fails+1))
run "Python: agents (L22)"       env CORVIN_AGENTS_SKIP_LIVE=1 CORVIN_INTEGRATION_TEST=1 python3 shared/agents/test_engines_e2e.py >/dev/null || fails=$((fails+1))
# ── Windows parity (ADR-0159, ADR-0265) ─────────────────────────────────
# 2026-08-01: none of these were referenced by this script before — they
# ran in NO CI pipeline at all (same audit that found the 7 A2A files
# above). Each guards a Windows-specific bug fixed this session or in
# ADR-0159 (platform-independence M1-M3): process-tree termination via
# CTRL_BREAK_EVENT/taskkill, npm-shim claude-CLI discovery under
# %APPDATA%, CORVIN_HOME %VAR%/~ expansion, ACS run-dir ':'-in-path
# sanitisation, and outbox/inbox UTF-8 decoding. Simulated via
# sys.platform mocks (see each file's docstring) — real Windows CI is a
# separate, larger addition tracked in ADR-0265.
run "Python: process-tree termination (ADR-0265)" python3 shared/agents/test_terminate_process_tree.py >/dev/null || fails=$((fails+1))
run "Python: claude-CLI bin resolution (ADR-0265)" python3 shared/agents/test_claude_bin_resolution.py >/dev/null || fails=$((fails+1))
run "Python: atomic outbox writes (ADR-0265)"     python3 shared/test_atomic_write_outbox.py >/dev/null || fails=$((fails+1))
run "Python: adapter UTF-8 decoding (ADR-0265)"   python3 shared/test_adapter_encoding.py >/dev/null || fails=$((fails+1))
run "Python: bridge_manager shutdown (ADR-0265)"  bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" test_bridge_manager_shutdown.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: bridge_manager windows autostart (2026-08-02)" python3 test_bridge_manager_windows_autostart.py >/dev/null || fails=$((fails+1))
run "Python: ACS run-dir Windows path (2026-07-13)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_acs_runtime_windows_path.py -q >/dev/null 2>&1' || fails=$((fails+1))
# ── Adversarial DAG E2E (2026-10-29): planner, runner, per-node model, manager/worker; no real LLM here (the live tier is opt-in, costs money) ──
run "Python: adversarial DAG F0 (runner properties, validator fuzz, caps, call sites, findings as xfail)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/workflows/tests/test_dag_adversarial_f0.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: adversarial DAG F1 (recording claude shim: hostile documents, lying manager, broken JSON contract, pin, caps, cancel, tenants, code jail, design time)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_dag_adversarial_f1_e2e.py ../../core/console/tests/test_dag_adversarial_f1b_e2e.py ../../core/console/tests/test_dag_adversarial_f1c_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: large workflows (28 + 122 nodes) discovered and run via console, CLI, MCP and scheduler" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_workflow_large_graph_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
# ── Web-chat delegation (ADR-0114, E-034): worker span pricing + delegated workflows over the chat WebSocket ──
run "Python: ACS worker end span carries attested model + 4-way tokens (ADR-0759)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_acs_worker_span_attestation.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: web-chat delegation E2E (single, fan-out/fan-in, DAG, failure, budget stop, cancel)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_web_delegation_workflows_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: CorvinTV website tour console route (ADR-2336: template, capture gates before any fetch, capture_started/finished, bundle download; plus the template list)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_video_producer_website_e2e.py ../../core/console/tests/test_video_producer_templates_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Daily Start plugin console routes (ADR-2339: 404 until enabled, CSRF, input refused before any record, idempotent request_id, examples, audit without entry text, the earlier Tagesstart store carried over once)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_daily_start_api_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Daily Start KB + chat mirrors with real throwaway knowledge bases (review round 1: no tenant-KB fallback, tasks changed only in their own KB, exact initiative/epic, one chat, tz without a database, carry-over hardening)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_daily_start_kb_mirror_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Daily Start review round 2 with real throwaway knowledge bases (status changes in the earlier project or detached, one task per entry after a timeout or crash, no blind create retry, no KB writes for a plugin before 1.2.0, examples in the browser zone)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_daily_start_round2_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Daily Start review round 3 with real throwaway knowledge bases (examples seeded without a zone float until the browser's zone fixes them and only then reach the KB, a slow video download is 502 not 422, a plugin without error kinds judged by its exact refusals)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_daily_start_round3_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: per-chat cost / token-efficiency metrics (ADR-2324: definitions, matched denominators, unknown-is-not-zero, HTTP route, tenant isolation)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_chat_efficiency_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: web-chat delegation artifacts (M2.1 registration, failed run, still-growing file)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_m2_1_artifact_registration_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Knowledge Graph config is per tenant, no arbitrary client path (ADR-2316, T-0345)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/test_kg_config_path_hole_e2e.py ../../core/console/tests/test_corvin_knowledge_graph_panel_e2e.py ../../core/console/tests/test_corvin_knowledge_doc_route_e2e.py ../../tests/e2e/test_kg_document_review_0066_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: personal knowledge base (ADR-2325/2326/2327): encrypted store, owner binding, capture, decoder, erasure, bridge commands, console routes" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/personal_kb ../../core/console/tests/test_personal_kb_e2e.py shared/test_personal_kb_adapter.py shared/agents/test_personal_block_no_argv.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Knowledge Graph New tab: read-only feed of added/changed entries from the checkout's git history (ADR-2328)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_knowledge_recent_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: project KBs project as their own scope; orphan pass stays in scope; bound engine only; scoped writes and reads (ADR-2316, T-0346..T-0349)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/test_projection_scope_e2e.py ../../tests/e2e/test_project_kb_projector_e2e.py ../../tests/e2e/test_project_kb_writes_e2e.py ../../tests/e2e/test_project_scope_api_e2e.py ../../tests/e2e/test_project_kb_plain_mode_e2e.py ../../tests/e2e/test_project_graph_scope_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: projects - registry, path rules, fragment engine, API, settings stream (ADR-2315, T-0351/T-0352/T-0355, T-0380)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/test_projects_registry_e2e.py ../../tests/e2e/test_projects_fragments_e2e.py ../../tests/e2e/test_projects_api_e2e.py ../../tests/e2e/test_project_templates_catalogue_e2e.py ../../tests/e2e/test_projects_videos_e2e.py ../../tests/e2e/test_projects_structure_e2e.py ../../tests/e2e/test_projects_ops_e2e.py ../../tests/e2e/test_projects_attach_e2e.py ../../tests/e2e/test_projects_roles_e2e.py ../../tests/e2e/test_projects_activity_e2e.py ../../tests/e2e/test_projects_builtin_e2e.py ../../tests/e2e/test_projects_release_review_e2e.py ../../tests/e2e/test_projects_root_e2e.py ../../tests/e2e/test_settings_stream_e2e.py ../../tests/e2e/test_projects_review_0066_0068_attach_e2e.py ../../tests/projects/test_fragment_targets_review_0066.py ../../tests/projects/test_fragment_targets_review_0069.py ../../tests/e2e/test_projects_acs_mcp_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: projects - managed workspace, location rule, storage/relocate routes, platform data dir, hint guard in the wheel layout (ADR-2321, PLAN-0972 phase 1, T-0383..T-0388, REVIEW-0064 #1)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/test_projects_location_e2e.py ../../tests/e2e/test_projects_wheel_e2e.py ../../tests/projects/test_user_dirs.py ../../tests/projects/test_location_review_0063.py ../../tests/e2e/test_projects_windows_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: projects - folder browser: listing, bounds, audit, verdict notes (ADR-2322, PLAN-0972 phase 2, T-0390, T-0391, T-0393)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/test_projects_browse_e2e.py ../../tests/projects/test_browse.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: projects - bundle core: shared validators, build, validation V1-V6, history scan, git import step (ADR-2323, PLAN-0972 phases 3-4, T-0395, T-0396, T-0398, T-0410, T-0411)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/projects/test_bundle_common.py ../../tests/projects/test_project_bundle.py ../../tests/projects/test_project_git_import.py ../../tests/projects/test_project_bundle_review_0063.py ../../tests/projects/test_history_gate_review_0065.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: projects - share over HTTP: export, import validate, apply, git history, pending state and crash recovery, duplicate (ADR-2323, PLAN-0972 phases 3-4, T-0397, T-0399, T-0400, T-0401, T-0411, T-0412)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/test_projects_share_e2e.py ../../tests/projects/test_staging_share_review_0063.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: projects - trash over HTTP: delete managed to trash, restore, permanent delete, 30-day sweep, own refused, erasure leaves it (ADR-2321 D12, PLAN-0972 phase 5, T-0404)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/test_projects_trash_e2e.py ../../tests/projects/test_trash_review_0063.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: security - data-dir test sandbox and the L-projects erasure layer, incl. real import stagings and export jobs (ADR-2321 Decisions 7, 13; ADR-2323; T-0383, T-0386, T-0403)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/security/test_conftest_data_dir_sandbox.py ../../tests/security/test_isolated_e2e_backend_env.py ../../tests/security/test_erasure_projects_handler_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: ACS workers get graded skills as text only; ungraded never; L34 before the skill block (T-0256)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_acs_worker_skills.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: ACS worker spawn path is claude -p, not a WorkerEngine (T-0237)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_acs_worker_spawn_path.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: platform independence (ADR-0159)"    python3 shared/test_adr0159_platform.py >/dev/null || fails=$((fails+1))
# Node: bridge_paths.js's CORVIN_HOME whitespace-guard/expandvars/tilde
# cases (this session's fix) ride the existing "Node: bridge_paths
# (ADR-0008 P8.1)" line further down — same file, no separate entry needed.
run "Python: delegation lib (L29)" python3 ../../core/delegate/tests/test_delegation.py >/dev/null || fails=$((fails+1))
run "Python: delegate MCP (L29)" python3 ../../core/delegate/tests/test_mcp_server.py >/dev/null || fails=$((fails+1))
run "Python: delegate resolver (L29)" python3 ../cowork/test/test_resolver_delegate.py >/dev/null || fails=$((fails+1))
run "Python: capability registry (ADR-0190)" python3 ../cowork/test/test_capability_registry.py >/dev/null || fails=$((fails+1))
run "Python: capability-registry-matches-reality (ADR-0190 CI gate)" python3 ../cowork/test/test_capability_registry_matches_reality.py >/dev/null || fails=$((fails+1))
run "Python: capability-awareness resolver injection (ADR-0190)" python3 ../cowork/test/test_resolver_capability_awareness.py >/dev/null || fails=$((fails+1))
run "Python: orchestration MCP server (ADR-0190 M4/M5/M6)" env PYTHONPATH="$_REPO_ROOT:../../core/orchestration:../../core/workflows:shared:../forge" python3 ../../core/orchestration/tests/test_mcp_server.py >/dev/null || fails=$((fails+1))
run "Python: orchestration resolver injection (ADR-0190 M4/M5/M6)" python3 ../cowork/test/test_resolver_orchestration.py >/dev/null || fails=$((fails+1))
run "Python: E2E fictional-task routing (ADR-0190)" python3 ../cowork/test/test_e2e_fictional_tasks.py >/dev/null || fails=$((fails+1))
run "Python: delegate output-judge (L29.3a)" python3 ../../core/delegate/tests/test_output_judge.py >/dev/null || fails=$((fails+1))
run "Python: delegate tenant-policy (L29.4a)" python3 ../../core/delegate/tests/test_tenant_policy.py >/dev/null || fails=$((fails+1))
run "Python: delegate sandbox (L29.5-bwrap)" python3 ../../core/delegate/tests/test_sandbox.py >/dev/null || fails=$((fails+1))
run "Python: delegate prompt-safety (L29.6)" python3 ../../core/delegate/tests/test_prompt_safety.py >/dev/null || fails=$((fails+1))
run "Python: delegate skill-context (L30.1)" python3 ../../core/delegate/tests/test_skill_context.py >/dev/null || fails=$((fails+1))
run "Python: delegate mcp-config-builder (L30.2/30.3)" python3 ../../core/delegate/tests/test_mcp_config_builder.py >/dev/null || fails=$((fails+1))
run "Python: delegate live E2E (L30 — forge MCP + codex/opencode config-parse)" python3 ../../core/delegate/tests/test_live_e2e.py >/dev/null || fails=$((fails+1))
run "Python: strict-anonymisation snapshot (ADR-0023 L32)" bash -c 'python3 ../forge/tests/test_corvin_data_strict_anonymizer.py >/dev/null' || fails=$((fails+1))
run "Python: engine_switch (/engine slash-command)" python3 shared/test_engine_switch.py >/dev/null || fails=$((fails+1))
run "Python: opencode engine (L22)" python3 shared/agents/test_opencode_cli.py >/dev/null || fails=$((fails+1))
run "Python: adapter engine-switch (L22)" python3 shared/test_adapter_engine_switch.py >/dev/null || fails=$((fails+1))
run "Python: attachment-cleanup orphan-fix" python3 shared/test_adapter_attachment_cleanup.py >/dev/null || fails=$((fails+1))
run "Node: WA outbox disabled-chat drop" node whatsapp/test_outbox_disabled_chat_drop.js >/dev/null || fails=$((fails+1))
run "Python: engine path (Phase 2.2)" python3 shared/test_adapter_engine_path.py >/dev/null || fails=$((fails+1))
run "Python: engine-binary stripped-PATH guard" python3 shared/test_engine_binary_resolution_guard.py >/dev/null || fails=$((fails+1))
run "Python: voice_summary judge" python3 shared/test_dialectic_voice_summary.py >/dev/null || fails=$((fails+1))
run "Python: STT provider chain (engine-agnostic)" python3 ../voice/scripts/test_stt.py >/dev/null || fails=$((fails+1))
run "Python: corvin-voice doctor (ADR-0185 M5)" python3 ../voice/scripts/test_voice_doctor.py >/dev/null || fails=$((fails+1))
run "Python: auth elevation"     python3 shared/test_auth_elevation.py >/dev/null         || fails=$((fails+1))
run "Python: bridge audit API"   python3 shared/test_audit.py >/dev/null              || fails=$((fails+1))
run "Python: adapter audit"      python3 shared/test_adapter_audit.py >/dev/null      || fails=$((fails+1))
# test_adapter_corvin_env.py removed — file no longer exists
run "Python: audit unified"      python3 shared/test_audit_unified.py >/dev/null      || fails=$((fails+1))
run "Python: forge scopes"      bash -c 'cd ../forge && python3 tests/test_scope_detection.py >/dev/null' || fails=$((fails+1))
run "Python: forge multi-scope" bash -c 'cd ../forge && python3 tests/test_multi_scope.py >/dev/null' || fails=$((fails+1))
run "Python: forge cleanup"     bash -c 'cd ../forge && python3 tests/test_cleanup.py >/dev/null' || fails=$((fails+1))
# A file without a __main__ block is a pytest file: started as a script it defines its tests, runs none and "passes".
run "Python: forge plugin"       bash -c 'cd ../forge && f=0; for t in tests/*.py; do [[ "$t" == "tests/test_cleanup.py" || "$t" == "tests/test_requirements.py" || "$t" == "tests/test_audit_detail_floor.py" || "$t" == "tests/test_xbind_guard.py" ]] && continue; [[ "$t" == "tests/conftest.py" ]] && continue; if grep -q "__main__" "$t"; then python3 "$t" >/dev/null || f=$((f+1)); elif [[ -n "${PYTEST:-}" ]]; then out=$(python3 -m pytest "$t" -q -p no:cacheprovider 2>&1); rc=$?; [[ $rc -eq 0 || ( $rc -eq 5 && "$out" == *" skipped"* ) ]] || { echo "$t failed" >&2; f=$((f+1)); }; else echo "(skip: pytest not found) $t" >&2; fi; done; exit $f' || fails=$((fails+1))
run "Python: paths compat (Phase 1)" bash -c 'cd ../forge && python3 tests/test_paths_compat.py >/dev/null' || fails=$((fails+1))
run "Python: scope compat (Phase 1)" bash -c 'cd ../forge && python3 tests/test_scope_compat.py >/dev/null' || fails=$((fails+1))
run "Python: tenants module (ADR-0007 Phase 1.1)" bash -c 'cd ../forge && python3 tests/test_tenants.py >/dev/null' || fails=$((fails+1))
run "Python: tenant-aware paths (ADR-0007 Phase 1.2)" bash -c 'cd ../forge && python3 tests/test_paths_tenant.py >/dev/null' || fails=$((fails+1))
run "Python: tenant-aware state stores (ADR-0007 Phase 1.3)" python3 shared/test_state_stores_tenant.py >/dev/null || fails=$((fails+1))
run "Python: tenant migration helper (ADR-0007 Phase 1.4)" bash -c 'cd ../forge && python3 tests/test_tenant_migrate.py >/dev/null' || fails=$((fails+1))
run "Python: tenant migration→state-store roundtrip (ADR-0007 Phase 1.3+1.4)" bash -c 'cd ../forge && python3 tests/test_tenant_migration_roundtrip.py >/dev/null' || fails=$((fails+1))
# The gateway venv is deliberately isolated (its own FastAPI stack), but
# corvin_gateway.dispatcher imports `spawn_gates` BARE at module scope, and
# corvin_gateway.app pulls in forge/console modules. Production supplies those via
# the systemd unit's PYTHONPATH; the isolated venv had no equivalent, so
# `import corvin_gateway.app` raised "No module named 'spawn_gates'" and four suites
# failed for a reason that does not exist in production. Mirror the unit's PYTHONPATH
# here so the harness tests the app the way it actually runs.
_REPO_ABS="$(cd ../.. && pwd)"
GW_PYTHONPATH="${_REPO_ABS}:${_REPO_ABS}/corvin_operator/bridges/shared:${_REPO_ABS}/corvin_operator/forge:${_REPO_ABS}/core/console:${_REPO_ABS}/core/gateway:${_REPO_ABS}/core/license:${_REPO_ABS}/core/compliance:${_REPO_ABS}/corvin_operator/skill-forge"
export GW_PYTHONPATH

# Gateway suites: the guard below asks whether the venv WORKS, not whether it
# exists. `[ -x .venv/bin/python ]` was true for a half-built venv (an editable
# corvin_gateway install with none of its dependencies), so 16 suites reported
# "ModuleNotFoundError: No module named 'fastapi'" and FAILED instead of skipping.
# CLAUDE.md makes this script the mandatory gate before touching adapter.py /
# daemon.js / shared/js, and a gate that is permanently 17-suites-red is a gate
# everyone learns to ignore. Repair with: bash core/gateway/bootstrap.sh
run "Python: corvin-gateway auth (ADR-0007 Phase 2.1)" bash -c 'cd ../../core/gateway && python3 tests/test_auth.py >/dev/null' || fails=$((fails+1))
# Phase 2.2's TestClient suite needs FastAPI + pydantic v2 + httpx; the
# plugin ships a self-contained venv (bootstrap.sh). If the venv is
# absent we SKIP rather than FAIL — single-operator setups never run
# the Gateway and shouldn't be forced to install its dependencies.
run "Python: corvin-gateway app (ADR-0007 Phase 2.2)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_app.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway dispatcher (ADR-0007 Phase 2.3)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_dispatcher.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway webhooks (ADR-0007 Phase 2.4)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_webhooks.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway SSE (ADR-0007 Phase 2.5)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_sse.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway end-to-end smoke (ADR-0007 Phase 2.6)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_smoke.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway tenant-config (ADR-0007 Phase 3.1)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_tenant_config.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: tenant cross-plugin integration (ADR-0007 Phase 1+6)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_tenant_cross_plugin.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway engine-policy (ADR-0007 Phase 3.2)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_engine_policy.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway zone-policy (ADR-0007 Phase 3.3)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_zone_policy.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway OIDC/JWT (ADR-0007 Phase 3.4)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_oidc.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway SCIM 2.0 (ADR-0007 Phase 3.5)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_scim.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway Keycloak-shape smoke (ADR-0007 Phase 3.6)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_keycloak_smoke.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway container + Helm (ADR-0007 Phase 4)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_container.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway packaging (ADR-0007 Phase 5)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_packaging.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway durable-queue + rate-limit + gRPC (Phase 7)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_phase7.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: observability Grafana templates (ADR-0007 Phase 6.4)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_observability_dashboards.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: Phase 7 follow-up (gRPC server + SSE TTL eviction)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_phase7_followup.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway audit-metrics (ADR-0007 Phase 6.1)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_audit_metrics.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: corvin-gateway /metrics endpoint (ADR-0007 Phase 6.2)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python tests/test_metrics_endpoint.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: voice-audit metrics CLI (ADR-0007 Phase 6.3)" bash -c '
  cd ../../core/gateway
  if .venv/bin/python -c "import fastapi" 2>/dev/null; then
    export PYTHONPATH="${GW_PYTHONPATH}"
    .venv/bin/python ../../operator/voice/scripts/test_voice_audit_metrics.py >/dev/null
  else
    echo "(skip: run core/gateway/bootstrap.sh to enable)"
  fi
' || fails=$((fails+1))
run "Python: spawn-env compat (Phase 1)" python3 shared/test_adapter_spawn_env_compat.py >/dev/null || fails=$((fails+1))
run "Python: secret-vault paths" bash -c 'cd ../forge && python3 tests/test_secret_vault_paths.py >/dev/null' || fails=$((fails+1))
run "Python: plugin-slot compat (Phase 1)" bash -c 'python3 ../skill-forge/tests/test_plugin_slot_compat.py >/dev/null' || fails=$((fails+1))
run "Python: session-timeout compat (Phase 1)" python3 ../voice/scripts/test_session_timeout_compat.py >/dev/null || fails=$((fails+1))
run "Python: skip-live compat (Phase 1)" python3 shared/agents/test_engines_skip_live_compat.py >/dev/null || fails=$((fails+1))
run "Python: corvin-migrate (Phase 4)" python3 shared/test_corvin_migrate.py >/dev/null || fails=$((fails+1))
run "Python: bridge_paths (ADR-0008 P8.1)" python3 shared/test_bridge_paths.py >/dev/null || fails=$((fails+1))
run "Node:   bridge_paths (ADR-0008 P8.1)" node shared/js/test_bridge_paths.js >/dev/null || fails=$((fails+1))
run "Python: bridges_migrate (ADR-0008 P8.2)" python3 shared/test_bridges_migrate.py >/dev/null || fails=$((fails+1))
run "Python: persona sandbox E2E" bash -c 'cd ../forge && python3 tests/test_persona_sandbox.py >/dev/null' || fails=$((fails+1))
run "Python: secret injection E2E" bash -c 'cd ../forge && python3 tests/test_secret_injection.py >/dev/null' || fails=$((fails+1))
run "Python: forge_list E2E"     bash -c 'cd ../forge && python3 tests/test_forge_list.py >/dev/null' || fails=$((fails+1))
run "Python: output streaming"   bash -c 'cd ../forge && python3 tests/test_output_streaming.py >/dev/null' || fails=$((fails+1))
run "Python: skill-forge linter"     bash -c 'python3 ../skill-forge/tests/test_linter.py >/dev/null'        || fails=$((fails+1))
run "Python: skill-forge registry"   bash -c 'python3 ../skill-forge/tests/test_registry.py >/dev/null'      || fails=$((fails+1))
run "Python: skill-forge multi-scope" bash -c 'python3 ../skill-forge/tests/test_multi_scope.py >/dev/null'  || fails=$((fails+1))
run "Python: skill-forge grading"    bash -c 'python3 ../skill-forge/tests/test_grading.py >/dev/null'       || fails=$((fails+1))
run "Python: skill-forge cleanup"    bash -c 'python3 ../skill-forge/tests/test_cleanup.py >/dev/null'       || fails=$((fails+1))
run "Python: skill-forge plugin slot" bash -c 'python3 ../skill-forge/tests/test_plugin_slot.py >/dev/null'  || fails=$((fails+1))
run "Python: skill-forge e2e demo"   bash -c 'python3 ../skill-forge/tests/test_e2e_demo_task.py >/dev/null' || fails=$((fails+1))
run "Python: skill-forge mcp notif"  bash -c 'python3 ../skill-forge/tests/test_mcp_notification.py >/dev/null' || fails=$((fails+1))
run "Python: extract last asst." python3 ../voice/scripts/test_extract_last_assistant.py >/dev/null || fails=$((fails+1))
run "Python: voice freshness"    python3 ../voice/scripts/test_voice_freshness.py >/dev/null      || fails=$((fails+1))
run "Python: summarize"          python3 ../voice/scripts/test_summarize.py >/dev/null      || fails=$((fails+1))
run "Bash: voice env lookup"     bash ../voice/scripts/test_voice_env_lookup.sh >/dev/null  || fails=$((fails+1))
run "Bash: persona voice resolver" bash ../voice/scripts/test_voice_persona_voice.sh >/dev/null || fails=$((fails+1))
run "Python: adapter persona voice" python3 shared/test_adapter_voice_persona.py >/dev/null || fails=$((fails+1))
run "Python: web trust gate (QDL)" python3 ../voice/hooks/test_web_trust_gate.py >/dev/null  || fails=$((fails+1))
# AWP-runtime suites removed by ADR-0005 (test_awp_integration.py +
# test_adapter_awp_dispatch.py + awp_runtime.py). AWP is now consumed
# only as a declarative standard (engine_policy schema + zone classifier).
run "Python: engine_registry (catalog standard)" python3 shared/test_engine_registry.py >/dev/null || fails=$((fails+1))
run "Python: engine_policy + zone classifier (declarative standard)" python3 shared/test_engine_policy.py >/dev/null || fails=$((fails+1))
run "Python: policy-based engine resolution helper" python3 shared/test_engine_policy_dispatch.py >/dev/null || fails=$((fails+1))
run "Python: AWP-DAG walker (Phase 6, standards-only)" python3 shared/test_awp_walker.py >/dev/null || fails=$((fails+1))
run "Python: extension registry (ADR-0142 layer ext)" python3 shared/test_extension_registry.py >/dev/null || fails=$((fails+1))
run "Python: LIP Tier 3 capability registry (ADR-0141)" python3 shared/test_security_capabilities.py >/dev/null || fails=$((fails+1))
run "Python: LIP Tier 1 layer manifest (ADR-0141)" python3 shared/test_layer_integrity.py >/dev/null || fails=$((fails+1))
run "Python: LIP Tier 2 A2A attestation (ADR-0141)" python3 shared/test_layer_integrity_a2a.py >/dev/null || fails=$((fails+1))
run "Python: LIP Tier 4 audit-head (ADR-0141)" python3 shared/test_a2a_audit_head.py >/dev/null || fails=$((fails+1))
run "Bash: say.py TTS helper"    bash ../voice/scripts/test_say.sh >/dev/null               || fails=$((fails+1))
run "Python: audit-verify notify" python3 ../voice/scripts/test_audit_verify_notify.py >/dev/null || fails=$((fails+1))
run "Node: shared/js/ modules"   node shared/js/test_modules.js >/dev/null            || fails=$((fails+1))
run "Node: status markers (export = Python vocabulary)" node shared/js/test_status_markers.js >/dev/null || fails=$((fails+1))
run "Node: net probe (outage detection)" node shared/js/test_net_probe.js >/dev/null  || fails=$((fails+1))
run "Node: outbox poller (preCheck+dedup+dead-letter+stall)" node shared/js/test_outbox_poller.js >/dev/null || fails=$((fails+1))
run "Node: discord outbox hardening (stall visibility + snowflake guard)" node discord/test_outbox_hardening.js >/dev/null || fails=$((fails+1))
run "Node: in-chat commands"     node shared/js/test_in_chat_commands.js >/dev/null   || fails=$((fails+1))
run "Node: discord slash-cmds"   node discord/test_slash_commands.js >/dev/null       || fails=$((fails+1))
run "Node: discord /task slash gate (F-B2)" node discord/test_slash_task_gate.js >/dev/null || fails=$((fails+1))
run "Node: discord execution-context embed" node discord/test_execution_context_embed.js >/dev/null || fails=$((fails+1))
run "Node: discord intent-preflight" node discord/test_intent_preflight.js >/dev/null || fails=$((fails+1))
run "Python: fresh-install paths (adapter env + detached)" python3 tests/test_fresh_install_paths.py >/dev/null 2>&1 || fails=$((fails+1))
run "Node: teams cards (unit)"   node teams/test_cards.js >/dev/null                   || fails=$((fails+1))
run "Node: teams handler (E2E)"  node teams/test_teams_e2e.js >/dev/null               || fails=$((fails+1))
run "Node: signal handler (E2E)" node signal/test_signal_daemon.js >/dev/null          || fails=$((fails+1))
run "Node: sticky-progress guard (shared, all channels)" node shared/js/test_sticky_progress.js >/dev/null || fails=$((fails+1))
run "Node: discord sticky-progress wiring"  node discord/test_sticky_progress_wiring.js >/dev/null  || fails=$((fails+1))
run "Node: telegram sticky-progress wiring" node telegram/test_sticky_progress_wiring.js >/dev/null || fails=$((fails+1))
run "Node: slack sticky-progress wiring"    node slack/test_sticky_progress_wiring.js >/dev/null    || fails=$((fails+1))
run "Node: WA sticky-progress wiring"       node whatsapp/test_sticky_progress_wiring.js >/dev/null || fails=$((fails+1))
run "Node: /ldd-* dispatch"      node shared/js/test_in_chat_commands_ldd.js >/dev/null || fails=$((fails+1))
run "Python: ldd library"        python3 shared/test_ldd_lib.py >/dev/null            || fails=$((fails+1))
run "Python: skill-inject + ldd" python3 shared/test_skill_inject_ldd.py >/dev/null   || fails=$((fails+1))
run "Python: core quality skills always-on (ADR-0259)" python3 shared/test_core_quality_skills.py >/dev/null || fails=$((fails+1))
run "Python: ldd ↔ dialectic"    python3 shared/test_ldd_dialectic_coupling.py >/dev/null || fails=$((fails+1))
run "Python: ldd dependencies"   python3 shared/test_ldd_dependencies.py >/dev/null   || fails=$((fails+1))
run "Python: persona ldd"        python3 ../cowork/test/test_persona_ldd_resolution.py >/dev/null || fails=$((fails+1))
run "Node: audit.js wrapper"     node shared/js/test_audit.js >/dev/null              || fails=$((fails+1))
run "Node: host guard (DNS rebinding, daemon HTTP)" node shared/js/test_host_guard.js >/dev/null || fails=$((fails+1))
run "Python: A2A GET routes gated (SRF-7)" python3 -m pytest -q shared/test_a2a_get_routes_gated.py >/dev/null || fails=$((fails+1))
run "Python: every daemon writes its inbox atomically (SRF-9)" python3 -m pytest -q shared/test_daemon_inbox_atomic.py >/dev/null || fails=$((fails+1))
run "Node: auth audit hooks"     node shared/js/test_auth_audit.js >/dev/null         || fails=$((fails+1))
run "Node: read-only gate"       node shared/js/test_auth_read_only.js >/dev/null     || fails=$((fails+1))
run "Node: observer visibility"  node shared/js/test_observer_visibility.js >/dev/null || fails=$((fails+1))
run "Node: consent dispatcher"   node shared/js/test_consent_dispatcher.js >/dev/null || fails=$((fails+1))
run "Node: roles dispatcher (L18)" node shared/js/test_roles_dispatcher.js >/dev/null || fails=$((fails+1))
run "Node: disclosure dispatcher (L19)" node shared/js/test_disclosure_dispatcher.js >/dev/null || fails=$((fails+1))
run "Node: quota dispatcher (L20)" node shared/js/test_quota_dispatcher.js >/dev/null || fails=$((fails+1))
run "Node: proposal dispatcher (L21)" node shared/js/test_proposal_dispatcher.js >/dev/null || fails=$((fails+1))
run "Node: /engine dispatcher (L29 companion)" node shared/js/test_engine_switch_dispatcher.js >/dev/null || fails=$((fails+1))
run "Node: WA chat_state (LID)"  node whatsapp/test_chat_state.js >/dev/null         || fails=$((fails+1))
run "Node: chat_toggle (T/D/S)"  node shared/js/test_chat_toggle.js >/dev/null       || fails=$((fails+1))
run "Python: i18n + summarize i18n + lang_cli" python3 shared/test_i18n.py >/dev/null || fails=$((fails+1))
run "Node: /lang dispatcher"     node shared/js/test_lang_dispatcher.js >/dev/null    || fails=$((fails+1))
run "Python: voice-audit emit"   python3 ../voice/scripts/test_voice_audit_emit.py >/dev/null || fails=$((fails+1))
# Email bridge (adversarial hardening 2026-09-07). These existed but were never
# registered here, so nothing ran them in a full pass — the inbound-auth suite
# is the ONLY coverage of the DMARC/DKIM gate that decides whether a `From`
# address may act as the owner.
run "Node: email inbound auth (DMARC/DKIM)" node email/test_inbound_auth.js >/dev/null || fails=$((fails+1))
run "Node: email IMAP processed-UID state" node email/test_imap_state.js >/dev/null || fails=$((fails+1))
run "Node: email disclosure ordering" node email/test_disclosure_ordering.js >/dev/null || fails=$((fails+1))
run "Python: adapter prompt-head sentinel (R2-E1/E2)" python3 shared/test_adapter_prompt_head.py >/dev/null || fails=$((fails+1))
run "Python: claude -p spawn guard (R4)" python3 shared/test_spawn_prompt_guard.py >/dev/null || fails=$((fails+1))
run "Python: adapter inbox hygiene" python3 shared/test_adapter_inbox_hygiene.py >/dev/null || fails=$((fails+1))
# corvin-compute (ADR-0013) — opt-in plugin; venv is bootstrapped lazily.
# Phase 13.1's skeleton tests are pure-stdlib and run under system python3,
# so the skip-gate only kicks in when the plugin DIR itself is absent
# (e.g. operators who deliberately removed it). Later phases that need
# sklearn/numpy depend on .venv and SKIP gracefully when it's missing.
run "Python: corvin-compute skeleton (ADR-0013 Phase 13.1)" bash -c '
  if [ -d ../../core/compute ]; then
    if [ -x ../../core/compute/.venv/bin/python ]; then
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_plugin_skeleton.py >/dev/null
    else
      python3 ../../core/compute/tests/test_plugin_skeleton.py >/dev/null
    fi
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute no silent empty runs (real worker socket + forge runner, 2026-11-06)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/compute/tests/test_compute_silent_failure_e2e.py ../../core/compute/tests/test_compute_engines_no_silent_success.py ../../core/compute/tests/test_trial_reservation.py ../../core/compute/tests/test_compute_resume_e2e.py ../../core/compute/tests/test_recovery.py ../../core/compute/tests/test_worker_restart_semantics.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: compute quota refund + compute_submit flat + datasource adapter licence (MCP stdio + real worker, 2026-11-06)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/license/test_compute_quota_refund_e2e.py ../../tests/license/test_compute_submit_flat_e2e.py ../../tests/license/test_compute_datasource_licence_e2e.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: data_register connection stays in its tenant (forge MCP stdio, 2026-11-06)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../forge/tests/test_data_register_connection_containment.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: corvin-compute driver+strategies (ADR-0013 Phase 13.2+3)" bash -c '
  if [ -d ../../core/compute ]; then
    if [ -x ../../core/compute/.venv/bin/python ]; then
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_driver.py >/dev/null && \
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_strategies.py >/dev/null
    else
      python3 ../../core/compute/tests/test_driver.py >/dev/null && \
      python3 ../../core/compute/tests/test_strategies.py >/dev/null
    fi
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute worker (ADR-0013 Phase 13.4)" bash -c '
  if [ -d ../../core/compute ]; then
    if [ -x ../../core/compute/.venv/bin/python ]; then
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_worker.py >/dev/null
    else
      python3 ../../core/compute/tests/test_worker.py >/dev/null
    fi
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute completion notify (L25→messenger)" bash -c '
  if [ -d ../../core/compute ]; then
    PY=python3; [ -x ../../core/compute/.venv/bin/python ] && PY=../../core/compute/.venv/bin/python
    "$PY" ../../core/compute/tests/test_compute_notify.py >/dev/null
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute audit+pathgate (ADR-0013 Phase 13.6)" bash -c '
  if [ -d ../../core/compute ]; then
    if [ -x ../../core/compute/.venv/bin/python ]; then
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_audit.py >/dev/null
    else
      python3 ../../core/compute/tests/test_audit.py >/dev/null
    fi
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute MCP bridge (ADR-0013 Phase 13.5)" bash -c '
  if [ -d ../../core/compute ]; then
    if [ -x ../../core/compute/.venv/bin/python ]; then
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_mcp_bridge.py >/dev/null
    else
      python3 ../../core/compute/tests/test_mcp_bridge.py >/dev/null
    fi
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute parallel+cache (ADR-0013 Phase 13.7)" bash -c '
  if [ -d ../../core/compute ]; then
    if [ -x ../../core/compute/.venv/bin/python ]; then
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_parallel.py >/dev/null
    else
      python3 ../../core/compute/tests/test_parallel.py >/dev/null
    fi
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute Bayesian (ADR-0013 Phase 13.8)" bash -c '
  if [ -x ../../core/compute/.venv/bin/python ]; then
    ../../core/compute/.venv/bin/python ../../core/compute/tests/test_bayesian.py >/dev/null
  else
    echo "(skip: sklearn not bootstrapped — run core/compute/bootstrap.sh)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute recovery (ADR-0013 Phase 13.9)" bash -c '
  if [ -d ../../core/compute ]; then
    if [ -x ../../core/compute/.venv/bin/python ]; then
      ../../core/compute/.venv/bin/python ../../core/compute/tests/test_recovery.py >/dev/null
    else
      python3 ../../core/compute/tests/test_recovery.py >/dev/null
    fi
  else
    echo "(skip: corvin-compute plugin not present)"
  fi
' || fails=$((fails+1))
run "Python: corvin-compute end-to-end (ADR-0013 Phase 13.10)" bash -c '
  if [ -x ../../core/compute/.venv/bin/python ]; then
    ../../core/compute/.venv/bin/python ../../core/compute/tests/test_e2e.py >/dev/null
  else
    echo "(skip: sklearn not bootstrapped — run core/compute/bootstrap.sh)"
  fi
' || fails=$((fails+1))
# ── Layer 38 — RemoteTriggerReceiver + A2A protocol (ADR-0048) ─────────
# Run with a sandboxed instance_id path so the test machine never sees a
# persistent /global/instance_id.json written into ~/.corvin/.
# Inside the suite sandbox: a second `trap … EXIT` here used to REPLACE the
# sandbox trap above, so the whole suite sandbox under /tmp was never deleted
# (review 2026-11-05).
_A2A_IID_DIR="$_SUITE_SANDBOX/a2a_iid"
mkdir -p "$_A2A_IID_DIR"
export CORVIN_INSTANCE_ID_PATH="$_A2A_IID_DIR/instance_id.json"

run "Python: L38 instance identity (ADR-0048)"         python3 shared/test_instance_identity.py >/dev/null            || fails=$((fails+1))
run "Python: L38 RemoteTriggerReceiver M1 (ADR-0048)"  python3 shared/test_remote_trigger_receiver.py >/dev/null      || fails=$((fails+1))
run "Python: L38 RemoteTriggerReceiver M2 (ADR-0048)"  python3 shared/test_remote_trigger_receiver_m2.py >/dev/null   || fails=$((fails+1))
run "Python: L38 RemoteTriggerSender (ADR-0048)"       python3 shared/test_remote_trigger_sender.py >/dev/null        || fails=$((fails+1))
run "Python: L38 a2a_worker + injection (ADR-0048)"    python3 shared/test_a2a_worker.py >/dev/null                   || fails=$((fails+1))
run "Python: L38 bidirectional E2E (ADR-0048)"         python3 shared/test_a2a_bidirectional.py >/dev/null            || fails=$((fails+1))
run "Python: L38 v3 attachments (ADR-0048)"            python3 shared/test_a2a_attachments.py >/dev/null              || fails=$((fails+1))
run "Python: L38 v3 LIVE compute E2E (ADR-0048)"       python3 shared/test_a2a_e2e_compute.py >/dev/null              || fails=$((fails+1))
run "Python: L38 dropped output files are reported (PLAN-0965 F-02)" python3 shared/test_a2a_attachments_dropped_e2e.py >/dev/null || fails=$((fails+1))
run "Python: L38 corvin-a2a diagnose CLI E2E (PLAN-0965 F-12)" python3 shared/test_a2a_diagnose_cli_e2e.py >/dev/null || fails=$((fails+1))
run "Python: L38 daily compute pool of the receiver, end to end" python3 -m pytest -q -p no:cacheprovider shared/test_a2a_quota_exhaustion_e2e.py >/dev/null || fails=$((fails+1))
run "Python: L38 inbound worker isolation contract (PLAN-0965 F-06)" python3 shared/test_a2a_worker_isolation_contract.py >/dev/null || fails=$((fails+1))
# ADR-2294: organisation + GDPR role of a paired endpoint; classified data needs a stated role.
run "Python: L38 endpoint GDPR role unit + only-operator-writes ratchet (ADR-2294)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_endpoint_gdpr_role.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 corvin-a2a set-role CLI E2E (ADR-2294)" python3 shared/test_a2a_set_role_cli_e2e.py >/dev/null || fails=$((fails+1))
run "Python: L38 GDPR-role outbound rule on every send path, two-instance E2E (ADR-2294)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/federation/test_endpoint_gdpr_role_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 console endpoint GDPR-role route, CSRF + audit (ADR-2294)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_a2a_endpoint_gdpr_role_route.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Art. 30 record shows organisation and GDPR role per peer (ADR-2294)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/compliance/tests/test_ropa_federation.py ../../core/workflows/tests/test_peer_gate.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
# 2026-08-01 audit: these 7 A2A test files existed but were referenced by
# NEITHER this script NOR coverage.yml (operator/bridges/shared/ is
# explicitly excluded there — see that workflow's "KNOWINGLY NOT RUN HERE"
# note) — so they ran in NO CI pipeline at all. Found while wiring
# Windows-parity tests into CI (ADR-0265 P1); added here rather than left
# silently uncovered, since several guard the crypto/replay/revocation
# invariants A2A's security model depends on.
run "Python: L38 manifest-required origin guard"       bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_manifest_required.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 instance revocation guard"            bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_instance_revocation.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: A2A signed usage block, both sides (ADR-2292, T-0305)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_usage_block_e2e.py ../../tests/federation/test_federation_usage_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 offline pairing, out-of-band fingerprint on two installations (ADR-2295, T-0311)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_offline_pair_oob_e2e.py shared/test_a2a_offline_pair_review_fixes.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 one inbound protocol, no Google A2A (ADR-2293)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_adr_2293_no_foreign_a2a.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 measured attachment limit per transport, direct + local relay (T-0301)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_attachment_limit_measured_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 object refs review findings: whole-object classification, evasions, quota, staging, erasure (T-0302)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_objects_review.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 gate review: closed usage model-id grammar, inline harvest swap, empty-host L35, erasure vs staging (ADR-2287, ADR-2292)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_usage_model_grammar.py shared/test_a2a_usage_token_grammar.py shared/test_a2a_round3_fixes.py shared/test_remote_trigger_sender_review_r2.py shared/test_a2a_gate_review_fixes.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 worker denylist on the real claude CLI (live, skipped unless CORVIN_LIVE_CLAUDE=1)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/e2e/live/test_a2a_worker_denylist_live.py -q -o addopts= -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 large objects by signed reference + signed object-pull, direct + local relay (ADR-2287, T-0302)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_large_object_reference_e2e.py shared/test_a2a_objects_review.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 relay hardening (ADR-0258)"           python3 shared/test_a2a_relay.py >/dev/null                    || fails=$((fails+1))
run "Python: L38 sender outbox: store, drain decisions, manager wiring, offline peer over a real relay (ADR-2300, T-0252)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_outbox.py ../../core/console/tests/test_a2a_outbox_routes.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 outbox review fixes: cancel/erase during a pass, text off disk, host tenant, stale-copy wait (ADR-2300)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_outbox_review.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 outbox round two: real-send-start stamps, first-attempt relay hold, loud text removal, route-dir hashing (ADR-2300)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_outbox_round2.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 console endpoint/origin mutations are host-tenant scoped (ADR-2300)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_a2a_endpoint_host_tenant.py ../../core/console/tests/test_a2a_pair_accept_public.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 relay deliver-by: a queued task is not run after its sender gave up (ADR-2300, T-0252)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_relay_deliver_by.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 transport review: unsigned response carries nothing, slot-wait deadline, revoked pairing (ADR-2292, ADR-2300)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_a2a_transport_review.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 transport review: member gate on ping/ack and every pairing writer, instance-pin reset (ADR-0702, ADR-2295)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_a2a_ping_ack_member_gate.py ../../core/console/tests/test_a2a_pairing_gate_and_pin_routes.py ../voice/scripts/test_corvin_a2a_pairing_gate.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L38 crypto+protocol E2E"                  python3 shared/test_a2a_crypto_e2e.py >/dev/null               || fails=$((fails+1))
run "Python: L38 friendship handshake"                 python3 shared/test_a2a_friendship_handshake.py >/dev/null    || fails=$((fails+1))
run "Python: L38 shallow-path import regression (2026-08-01)" python3 shared/test_a2a_shallow_path_import.py >/dev/null || fails=$((fails+1))
run "Python: L38 console route (ADR-0048)"             bash -c '
  if [ -x ../../core/console/.venv/bin/python ]; then
    ../../core/console/.venv/bin/python ../../core/console/tests/test_remote_trigger_log.py >/dev/null
  else
    python3 ../../core/console/tests/test_remote_trigger_log.py >/dev/null
  fi
' || fails=$((fails+1))
run "Python: L25 compute awpkg export+import (ADR-0090)" bash -c '
  _CONSOLE_PY="$(
    [ -x ../../core/console/.venv/bin/python ] && echo ../../core/console/.venv/bin/python || \
    command -v python3 2>/dev/null || true
  )"
  if [[ -z "$_CONSOLE_PY" ]]; then echo "(skip: no python3 found)"; exit 0; fi
  _PYTEST_C="$(
    [ -x ../../core/console/.venv/bin/pytest ] && echo ../../core/console/.venv/bin/pytest || \
    command -v pytest 2>/dev/null || true
  )"
  if [[ -z "$_PYTEST_C" ]]; then echo "(skip: pytest not found)"; exit 0; fi
  cd ../../core/console
  "$_PYTEST_C" tests/test_compute_awp_export.py -q --override-ini="addopts=" >/dev/null
' || fails=$((fails+1))
run "Python: L25 compute security+E2E (2026-06-04 review)" bash -c '
  _CONSOLE_PY="$(
    [ -x ../../core/console/.venv/bin/python ] && echo ../../core/console/.venv/bin/python || \
    command -v python3 2>/dev/null || true
  )"
  if [[ -z "$_CONSOLE_PY" ]]; then echo "(skip: no python3 found)"; exit 0; fi
  _PYTEST_C="$(
    [ -x ../../core/console/.venv/bin/pytest ] && echo ../../core/console/.venv/bin/pytest || \
    command -v pytest 2>/dev/null || true
  )"
  if [[ -z "$_PYTEST_C" ]]; then echo "(skip: pytest not found)"; exit 0; fi
  cd ../../core/console
  "$_PYTEST_C" tests/test_compute_security_e2e.py -q --override-ini="addopts=" >/dev/null
' || fails=$((fails+1))
run "Python: L38 M4 invite-token (ADR-0063)"           python3 shared/test_a2a_invite.py >/dev/null                  || fails=$((fails+1))
run "Python: L29 worker memory bridge (ADR-0051)"      python3 shared/test_memory_bridge.py >/dev/null                || fails=$((fails+1))

# CORVIN_INSTANCE_ID_PATH was scoped to the L38 block above.  Clear it so
# the L39 federation E2E (which spawns two nodes with distinct temp dirs)
# does not inherit the shared path and end up with duplicate instance_ids.
unset CORVIN_INSTANCE_ID_PATH

# ADR-0052 — security hardening (F1–F10); suites use pytest fixtures (tmp_path).
# Discover pytest via PATH or known conda/venv locations; skip gracefully if absent.
_PYTEST_BIN=$(command -v pytest 2>/dev/null || \
  find $HOME/pytest_env/bin $HOME/anaconda3/bin \
       $HOME/.awp/venv/bin $HOME/.local/bin /usr/local/bin \
       -maxdepth 1 -name pytest 2>/dev/null | head -1 || true)
if [[ -n "${_PYTEST_BIN:-}" ]]; then
  run "Python: ADR-0052 CAL + compliance (F1)"              "$_PYTEST_BIN" shared/test_compliance_assertion.py -q       >/dev/null || fails=$((fails+1))
  run "Python: ADR-0052 worker memory confinement (F5)"     "$_PYTEST_BIN" shared/test_worker_memory_confinement.py -q  >/dev/null || fails=$((fails+1))
  run "Python: ADR-0052 security hardening (F2-F4,F6-F10)"  "$_PYTEST_BIN" shared/test_adr0052_security.py -q          >/dev/null || fails=$((fails+1))
  run "Python: forge requirements (pytest)"                  "$_PYTEST_BIN" ../forge/tests/test_requirements.py -q       >/dev/null || fails=$((fails+1))
  run "Python: forge audit detail floor (pytest)"            "$_PYTEST_BIN" ../forge/tests/test_audit_detail_floor.py -q >/dev/null || fails=$((fails+1))
  run "Python: forge x-bind guard (pytest, R3-6)"            "$_PYTEST_BIN" ../forge/tests/test_xbind_guard.py -q        >/dev/null || fails=$((fails+1))
else
  printf "${CYAN}== ADR-0052 tests ==${NC}\n"
  printf "(skip: pytest not found in PATH — install pytest or activate a venv)\n\n"
fi

# ── Layer 39 — CorvinFed social federation (ADR-0053) ───────────────
# Sandbox: fresh CORVIN_HOME per suite via tempdir inside each test file.
run "Python: L39 PostEnvelope sign/verify (ADR-0053)"       python3 shared/test_social_envelope.py >/dev/null          || fails=$((fails+1))
run "Python: L39 content sanitizer NFKC-first (ADR-0053)"   python3 shared/test_social_sanitizer.py >/dev/null         || fails=$((fails+1))
run "Python: L39 participation consent flow (ADR-0053)"      python3 shared/test_social_consent.py >/dev/null           || fails=$((fails+1))
run "Python: L39 social feed + posts.db (ADR-0053)"          python3 shared/test_social_feed.py >/dev/null              || fails=$((fails+1))
run "Python: L39 SocialOriginRegistry (ADR-0053)"            python3 shared/test_social_registry.py >/dev/null          || fails=$((fails+1))
run "Python: L39 social HTTP server (ADR-0053)"              python3 shared/test_social_http_server.py >/dev/null       || fails=$((fails+1))
run "Python: L39 federation E2E two-node (ADR-0053)"         python3 shared/test_social_federation_e2e.py >/dev/null    || fails=$((fails+1))
run "Python: L41 social capability grants (ADR-0054)"  python3 shared/test_social_capability.py >/dev/null  || fails=$((fails+1))

run "Python: content marking Art.50§4 (ADR-0057 M1)"  python3 shared/test_content_marking.py >/dev/null   || fails=$((fails+1))
run "Python: incident tracker L40 (ADR-0057 M6)"       bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; PYTHONPATH="$_REPO_ROOT:shared" "$PYTEST" shared/test_incident_tracker.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: operator decl. gate (ADR-0057 M7)"        bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; PYTHONPATH="$_REPO_ROOT:shared" "$PYTEST" shared/test_operator_declaration.py -q >/dev/null 2>&1' || fails=$((fails+1))
run "Python: annex IV generator (ADR-0057 M8)"         python3 ../voice/scripts/test_corvin_annex_iv.py >/dev/null || fails=$((fails+1))
run "Python: Prometheus label PII linter (ADR-0073 G-017)" python3 shared/check_prometheus_labels.py --root ../.. >/dev/null || fails=$((fails+1))
run "Python: compliance gaps G-006/G-008/G-009/G-010 (ADR-0073)" python3 shared/test_compliance_g006_g008_g009_g010.py >/dev/null || fails=$((fails+1))

# ── ADR-0089 RAG Integration System (Phases 1-8) ────────────────
# NOTE: RAG tests can be run locally with:
#   cd operator/rag-integration && PYTHONPATH=../.. python3 tests/test_rag_basic.py
# Skipping from run-all-tests.sh for now as other test failures are unrelated to RAG code.

# ── L34 data classification (ADR-0042, ADR-0072, ADR-2268): guard, relabel pins, boot report ──
run "Python: L34 data classification + L34/L35 integration" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_data_classification.py shared/test_l34_l35_integration.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L34 SECRET floor for a tenant without a policy (ADR-2299, T-0254)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/security/test_t0254_secret_floor_no_policy.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: provider_compliance parser + validate_provider + provider-aware L35 (ADR-2268, T-0228)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_provider_compliance_parser.py shared/test_provider_flow_validation.py shared/test_sensitive_route.py shared/test_sensitive_detector.py shared/test_l34_reroute_decision.py shared/test_classify_task_detector.py ../../core/console/tests/test_sensitive_route_api.py ../../core/console/tests/test_detector_call_sites_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: L34 relabel pin for every bundled US-cloud engine (T-0226)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_l34_pinned_engine_relabel.py ../../core/plugins/tests/test_l34_relabel_boot_report.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: sensitive-data reroute: resolver, strict env, bridge + console E2E (ADR-2268, T-0219/T-0221/T-0229)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_l34_route_resolver.py shared/test_provider_env_strict.py shared/test_bridge_sensitive_reroute_e2e.py shared/test_bridge_reroute_session_isolation_e2e.py shared/test_sensitive_route_adversarial.py ../../core/console/tests/test_console_sensitive_reroute_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: claude_code spawn env agrees with the L35 host; one home resolver (T-0230)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" shared/test_claude_code_route_agreement.py shared/test_adapter_openrouter_routing.py ../../core/console/tests/test_console_provider_route_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))

# ── Learning systems (ADR-2281): register well-formedness + reachability ratchet ──
run "Python: learning-system register (ADR-2281)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/learning/test_learning_systems_register.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: learning register relocation follows the cited line" python3 -m pytest -q -p no:cacheprovider ../../tests/learning/test_learning_register_relocate.py >/dev/null || fails=$((fails+1))
run "Python: learning reachability ratchet (ADR-2281)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/learning/test_learning_reachability_ratchet.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: Data Hub self-clean (D6): host tick prunes orphan mirrors, dead and duplicate skills; slot isolation in conftest" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_datahub_prune_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
# Adapter turns: own systemd scope when available (the adapter's unit sweep must never see the runner's cgroup).
run "Python: learning call-site pins L06/L10/L14 (ADR-2281)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; S=(); systemd-run --user --scope --quiet true >/dev/null 2>&1 && S=(systemd-run --user --scope --quiet); "${S[@]}" "$PYTEST" ../../tests/learning/test_learning_call_site_pins.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))

# ── Learning repairs and gaps (ADR-2282/2283/2284): retirement guard, approval gate, flow-guard route, DoD weights, anomalies ──
run "Python: learning retirement guard + supersession audit (ADR-2282)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/learning/test_adr_2282_retired_modules.py ../../tests/learning/test_adr_2282_supersession_audit.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: learning repairs and gaps (ADR-2283/2284)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/learning/test_adr_2283_approval_gate_audit_e2e.py ../../tests/learning/test_adr_2283_flow_guard_feedback_e2e.py ../../tests/learning/test_adr_2283_dod_weights_tenant_path.py ../../tests/learning/test_adr_2284_dod_weight_loop_e2e.py ../../tests/learning/test_adr_2284_anomaly_conditions.py ../../tests/learning/test_adr_0906_plugin_loop_declaration_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))

# ── Learning brake, causality label, feedback gate, follow-up grading, grade audit-first, L5 routing loop (review c120) ──
run "Python: learning brake + unverified-causality label (ADR-2304/2305)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/learning/test_adr_2304_learning_brake_e2e.py ../../tests/learning/test_adr_2304_brake_review_fixes_e2e.py ../../tests/learning/test_adr_2305_unverified_causality_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: feedback gate ledger order, void records, short writes (review c120)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../tests/learning/test_feedback_gate_c120_e2e.py ../../tests/learning/test_feedback_gate_c120_r2_e2e.py ../../tests/learning/test_feedback_gate_c120_r3_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
run "Python: follow-up grading over the console WebSocket + grade audit-first (review c120)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; "$PYTEST" ../../core/console/tests/test_followup_grading_ws_e2e.py ../skill-forge/tests/test_grade_audit_first.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))
# The bridge routing E2E drives adapter.process_one: own systemd scope when available.
# FORGE_ROOT unset (like the L4 plugin suite): the console E2E reads its records back from
# tenant_audit_chain(), which a suite-wide FORGE_ROOT redirects to the sibling sandbox.
run "Python: L5 routing loop: ledger, soak, rollback trip/reset, console + bridge (ADR-2092)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; S=(); systemd-run --user --scope --quiet true >/dev/null 2>&1 && S=(systemd-run --user --scope --quiet); "${S[@]}" env -u FORGE_ROOT "$PYTEST" ../../tests/skills/test_l5_routing_loop.py ../../core/console/tests/test_l5_routing_loop_console_e2e.py ../../tests/e2e/test_l5_routing_loop_bridge_e2e.py ../../tests/learning/test_l5_rollback_reset_route_e2e.py -q -p no:cacheprovider >/dev/null 2>&1' || fails=$((fails+1))

run "Python: plugin system (L4, ADR-0233/0345)" bash -c 'PYTEST="${PYTEST:-}"; [[ -z "$PYTEST" ]] && { echo "(skip: pytest not found)"; exit 0; }; env -u FORGE_ROOT "$PYTEST" ../../core/plugins/tests -q --import-mode=importlib >/dev/null 2>&1' || fails=$((fails+1))

run "daemon boot smoke-test"     bash test_daemon_boot.sh >/dev/null                  || fails=$((fails+1))

run "Protected chains: no foreign-instance record appended by this run" _protected_chains after || fails=$((fails+1))

total=$(grep -c '^run ' "$(basename "${BASH_SOURCE[0]}")")
if [[ -n "${CORVIN_SUITE_ONLY:-}" ]]; then
  printf "PARTIAL RUN (CORVIN_SUITE_ONLY): %d of %d suites ran, %d failed - this is no gate result\n" "$_only_ran" "$total" "$fails"
  [[ $_only_ran -gt 0 && $fails -eq 0 ]] && exit 0
  exit 1
fi
if [[ $fails -eq 0 ]]; then
  printf "${GREEN}all %d test suites passed${NC}\n" "$total"
  exit 0
else
  printf "${RED}%d / %d suite(s) failed${NC}\n" "$fails" "$total"
  exit 1
fi
