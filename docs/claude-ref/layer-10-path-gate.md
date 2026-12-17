# Layer 10 — Path-Gate (FS-write protection, fail-closed)

**Source:** `corvin_operator/voice/hooks/path_gate.py` · **Tests:** `corvin_operator/voice/hooks/test_path_gate.py`

The path-gate is a `PreToolUse` hook that inspects `Write`/`Edit`/`NotebookEdit`
and `Bash` tool calls and **denies writes** that would tamper with the corvin
runtime tree — most importantly the hash-chained GDPR `audit.jsonl`, the secret
vault, the license/consent state, and the Forge/SkillForge trees. It is
**fail-closed**: an unparseable or ambiguous command that references a protected
path is denied, not allowed.

## Scope — what it gates

- **It is a WRITE boundary.** It does NOT gate *reads*: `cat`/`less`/`grep` of a
  protected file extract no write target and are allowed. Read-side confinement
  of the vault belongs to the sandbox / tool-allowlist layer, not here.
- **Structured tools** (`Write`/`Edit`/`NotebookEdit`): the target path is
  matched directly against `is_protected_path()`.
- **Bash**: the command string is split into segments and each segment is parsed
  for write targets. Covered write vectors include redirects (`>`, `>>`, `cmd>f`),
  `tee`, `dd of=`, `sed -i`, scripted editors (`ex`/`ed`/`vi -es`), `truncate`,
  `ln`, `rm`/`rmdir`/`unlink`/`shred`, `chmod`/`chown`/`chgrp`/`chattr`,
  `mv`/`cp`/`install`/`rsync`, `find` mutating actions, `xargs`, and Python
  `open(..., 'w')` one-liners.
- **Learning state** (review 2026-11-05 DR-3): everything under
  `<corvin_home>/tenants/<tid>/learning/` (routing ledger, rollback judge
  state/pending, learned thresholds, event store) and
  `<corvin_home>/tenants/<tid>/skills/` (SkillAdapter learned configs such as
  `os_delegation_router_config.json`) is protected — a worker deleting
  `rollback_state.json` cleared a tripped L5 rollback without the audited
  operator reset, and appended ledger lines could pass the ADR-2092 readiness
  gate. The rule is anchored at the tenant root, so a project folder named
  `learning` inside a session workdir stays writable. Because it is anchored,
  the create/overwrite commands (`patch`, `xxd`, `split`, `touch`, `mkdir`, …),
  which are otherwise checked against the ledger stores only, check it too —
  `patch`/`xxd -r` rewrote the router config before (refutation 2026-11-05).
  Three learning-state files directly under `<corvin_home>/tenants/<tid>/global/`
  are covered by the same rule (LRN-10): `ce_stage_grades.json` (forged
  `operator` grades made a non-builtin CEL stage default-eligible),
  `usage_epoch.json` (resetting it reset the ADR-2259 Free-tier savings meter)
  and `model_confidence_stats.json` (L08), each with its `<name>.lock` and
  `.<name>.<x>.tmp` siblings; other files in `global/` keep their own rules.
  Not covered (gate-wide, every protected tree): `git -C <dir> init/clean`,
  a symlinked `CORVIN_HOME` or tenant directory (the target is resolved, the
  home is not), and case variants on a case-insensitive file system.

## Strict stores, gate sources and the hook's own registration (review 2026-11-19)

Three groups joined the protected set in the review of 2026-11-19 (rounds 1 and 2).
Tests: `tests/security/test_path_gate_review_20261119.py` (the real hook as a
subprocess, both directions).

**Strict stores** (`_is_strict_store_path`): the session ledger class and the audit
chain with its out-of-tree anchors — every `audit.jsonl` (and its rotation / lock
siblings) under the corvin home, the anchor key, the `audit_mac_active` sentinel and,
beside the key, `chain_ids/`, `chain_tails/`, `mac_active_chains/`, `chain_witness/`,
`chain_ids_retired/` and `chain_witness_retired/`. A command that NAMES one of them
must be a proven read, otherwise it fails closed. The key directory is wherever
`CORVIN_AUDIT_ANCHOR_KEY` points, not only `~/.config/corvin-voice`.

**What counts as a read (round 2, R2-SEC-5).** Round 1 decided "read" by a list of
command names, so `awk '{print $1}' audit.jsonl`, `sort`, `xxd | head`, `perl -ne`,
`tar czf /tmp/c.tgz audit.jsonl`, `gzip -c`, `python3 -m json.tool`, a `for` loop over
the file and `cp <gate source> /tmp/x` were all refused. `_is_reader_invocation()`
decides per INVOCATION, from its arguments:

| Command | Read when | Still a write (denied) |
|---|---|---|
| `cat`/`head`/`tail`/`grep`/`jq`/`wc`/`sha256sum`/`diff`/`tac`/… | always | a redirect into a protected path |
| `awk` | program text has no `print >`, `print \|`, `system(` | `-i inplace`, `-f <file>` (program not inspected) |
| `sort` | no output option, or `-o` / `--output` (spelled out) to a path outside every protected tree | `sort -o f f`, `sort -uo f`, `--out=f` / `--outp f` (abbreviations), `--compress-program`, `-T <dir>` |
| `uniq`, `xxd` | one file argument, or `INPUT OUTPUT` with OUTPUT outside every protected tree; no `xxd -r` | a second positional inside a protected tree |
| `sed` | every script (`-e` / `--expression` values, else the first positional) parses as a pure print / delete / transform program | `sed -i`, `--in-place` and its abbreviations (`--in-pl`, `--i`), `-f <file>`, any `w` / `W` / `e` command (`$w f`, `1,$w f`, `0~1w f`, `1e cmd`), `s///w f`, `s///e` |
| `perl` / `ruby` | inline `-e`/`-ne` (also glued `-e'…'`, every `-e` checked), text has no `open`/`unlink`/`>`/`system`/… outside a plain regex literal | `-i`, a script file, `-M`, any long option |
| `gzip` & co. | `-c` / `-l` / `-t` | in-place (also `-k`: it writes a sibling into the store), `--rm`, `zstd -o`, `lz4 IN OUT` |
| `tar` | create/list, archive outside every protected tree, only vetted options | extract, append, `--remove-files` / `--checkpoint-action` / `--to-command` and their abbreviations (`--rem`, `--checkpoint-ac`), `g` / `I` / `F` in a short cluster (`tar cfg`), archive inside the tree |
| `zip` | archive outside every protected tree, no `-m` | `-m` |
| `cp` | source is an audit chain FILE or a gate source FILE, destination outside every protected tree | a tree, a glob, the anchor key / marker trees / vault as source; any protected destination |
| `python3 -m json.tool <file>` | one positional | a second positional (the output file); every other `python …` |
| `for f in <store path>; do …` | every other segment is itself a proven read | `…; do rm "$f"` |

**Options are compared as prefixes, programs are parsed (round 3, R3-SEC-1 / -9).**
Round 2 recognised exact spellings only, and a "reader" skips the strict-store check, so
every GNU abbreviation was a bypass: `sed --in-pl`, `sed --i`, `sort --out=`,
`tar … --rem`. Three rules close the class instead of the instances:

1. *Vetted long options only.* For `sed`, `sort`, `uniq`, `awk`, `tar`, `cp`, `zip` and the
   compressors, a long option that is not spelled exactly like one on the per-command
   list of harmless options (`_SED_READ_LONG`, `_SORT_READ_LONG`, `_TAR_READ_LONG`, …)
   makes the invocation a non-read. Every abbreviation and every option the gate has not
   looked at lands there. The write-TARGET extraction (`_inplace_write_candidates`,
   the output-flag scan, `_target_dir_flag`) matches the dangerous options as PREFIXES
   (`_long_opt_is`), so a protected file that is not a strict store is covered too.
2. *sed scripts are parsed* (`_sed_script_reads_only`), not grepped. Addresses
   (`N`, `$`, `/re/`, `a,b`, `first~step`, `!`) are consumed, then the command letter
   decides: `p P d D q Q n N l h H g G x = z F`, `s` / `y` without the `w` / `e` flags,
   labels, `a i c` text and `r` are reads; `w`, `W`, `e` and anything unknown are not.
   Text inside `/…/` is a pattern, so `sed -n '/write w something/p' CHAIN` is a read.
   For perl / ruby a plain regex literal in operand position (`if /open/`) is removed
   before the write scan; a `/` after an operand is division and is kept
   (`1 / unlink / 1` runs `unlink`).
3. *A non-read is searched for store paths inside its tokens* (`_embedded_path_pieces`):
   `sed -n 'w <chain>'`, `sed '1e unlink <ledger>'`, an awk string,
   `--checkpoint-action='exec=rm <ledger>'`. Absolute pieces for every command but
   `git` / `gh` (free text; they have their own write check), cwd- and `cd`-relative
   pieces for the script-carrying commands (`sed`, `awk`, `perl`, `ruby`).

`tree -o`, `rg --pre`, `less -o` and `zstdcat -o` are no longer unconditional reads.
Known limits, stated: the segment splitter is not quote-aware, so a script containing
`;`, `|` or a newline inside quotes is split and then refused when it names a store
(`sed -n '/a/{p;q}' <chain>`, `awk '/a|b/' <chain>`) - conservative, use `-e` twice or
`grep -E`. A bracket expression holding the delimiter (`s/[/]x/y/`) is also refused.

Shell keywords are peeled first (`do` / `then` / `else` / `if` / `while` / `until` /
`!`): the command a segment RUNS is what is classified. Before 2026-11-19 the segment
`do rm -rf ~/.corvin` was keyed on `do`, extracted no target and was allowed — as was
`if true; then rm <chain>; fi`. Consequence, stated: `mv` / `cp` inside a loop are now
judged like `mv` / `cp` outside one (including the pre-existing rule that denies them
for any argument inside the runtime tree, which covers a session workdir).

After a `cd` into a read-only store only reads may follow, and a destination must be
absolute (a relative name would land in the store). Anything the function cannot prove
stays a non-read: conservative on purpose, `awk '$3 > 5'` is refused because `>` in a
`print` position is a redirect. `python -c` / `node -e` naming a protected path stay
fail-closed (an inline interpreter is opaque). The deny text says so
(`_fail_closed_message`): it names the reason and the read forms that work, instead of
the former "Bash command unparseable … use the forge MCP tools", which was wrong for a
perfectly parseable `awk`.

**Gate sources** (`_is_gate_source_path`): `corvin_operator/voice/hooks/**` (this gate,
`with_python.sh`, `hooks.json`, the sibling gates), `forge/forge/security_events.py`,
the three `tenant_audit_chain` mirrors (`forge/forge/paths.py`,
`bridges/shared/paths.py`, `core/paths/{tenant,__init__}.py`) the boot tripwire
`core/compliance/corvin_compliance_reports/tripwire.py`, and (round 3, R3-SEC-10) the
pre-spawn gate dispatcher `bridges/shared/spawn_gates.py` and the house-rules policy
`corvin_operator/policy/house_rules.yaml` — in the checkout the hook
runs from AND the checkout that holds the live runtime root.

*Editing a gate source — the worktree workflow.* These files are no longer editable
in place from a gated session; that is the point (a worker that can rewrite the audit
writer does not need to touch the chain). A legitimate change goes through git:

```bash
git -C <checkout> worktree add /tmp/gate-fix -b gate-fix   # a second checkout
# edit /tmp/gate-fix/corvin_operator/forge/forge/security_events.py there
# (the hook of the MAIN checkout protects only its own roots), run the tests with
# PYTHONPATH pointing at the worktree first, commit in the worktree,
git -C <checkout> merge gate-fix                            # the operator merges
```

Reading stays free in the main checkout (`cat`, `grep`, `git diff`, `cp <file>
/tmp/copy.py`). The hook protects the checkout it runs from and the one holding the
live runtime root; a session whose hook runs from the worktree itself (cwd inside it,
or a plugin cache built from it) cannot edit the worktree's copies either — start
that session from outside the worktree. `git checkout/restore/rm/mv -- <gate source>`
in a protected checkout is a write and is denied; a merge is not path-gated (it lands
COMMITTED content the operator reviewed).

**The hook's own registration (round 2, R2-SEC-3).** Protected against Write/Edit and
every Bash write form:

- `settings*.json` in `~/.claude` (or `CLAUDE_CONFIG_DIR`) AND in any `.claude/`
  directory at, below or above the worker's cwd and below the checkout root. Project
  and local settings are merged over the user file, so `{"disableAllHooks": true}` in
  `<cwd>/.claude/settings.local.json` removed the gate while only the user file was
  protected. Consequence, stated: in a gated session Claude Code's own "edit the
  project settings" flows (permission allowlists, the `update-config` skill) are
  denied for those files — the operator edits them in an editor.
- `~/.claude/plugins/**` — the plugin cache holds the hook copy an installed `voice`
  plugin actually runs, plus `installed_plugins.json` / `known_marketplaces.json`.
- **Guard roots** (`_guard_roots`, equal-or-ancestor only): `rm -rf` / `mv` / `chmod`
  / mutating `find` of `~/.claude`, a project `.claude/`, the anchor-key directory or
  any ancestor of one of them fails closed although no protected leaf is named. A
  path UNDER a guard root is decided by `is_protected_path` alone, so a session's own
  files below `~/.claude/projects/` or next to a non-default key stay writable.

## Protected-tree semantics (`_touches_corvin_tree`)

A **destructive** operation (recursive/glob/root `rm`/`mv`/`chmod`/... , a
mutating `find`, or archive extraction) fails closed when its target **is**, is
**under**, or is an **ancestor of** the corvin home. This closes the class where
`is_protected_path()` (which only flags specific leaf names / subdir tokens)
returned `False` for the home root, an intermediate dir, or a glob pattern:

- `rm -rf ~/.corvin`, `rm -rf ~/.corvin/tenants`, `rm ~/.corvin/*.jsonl` (glob),
  `chmod -R ~/.corvin/global`, `mv ~/.corvin/tenants /tmp/x` (source checked, not
  just dest), `find ~ -name '*.jsonl' -delete`, `find ~ … | xargs rm`.

**The session working directory (review R5-B3, 2026-12-07).** A console chat or bridge worker runs IN the runtime
tree - its cwd is `<home>/tenants/<tid>/sessions/<chat...>` - so every relative name it removed, moved or copied was
"under the home" and refused: `rm -rf build`, `mv a.txt b.txt`, and also `cd ~/devproj; rm -rf dist` (the target was
resolved against the hook's cwd only). Now (`_session_workdir`, `_touches_corvin_tree`, `_dir_at_or_under_corvin_home`):
- a path strictly INSIDE that session directory is the worker's own file - decided by `is_protected_path`, the guard
  roots (`.claude/`) and, for a glob, by every path the glob matches now (shell rules for a leading dot); `..` out of
  it, the directory itself, a symlink that resolves elsewhere and anything else under the home stay refused;
- a relative `rm`/`mv`/`cp`/`chmod`/... target is resolved against the hook's cwd AND every literal `cd` target of
  the command; the cwd stops being a candidate only when the command starts with `cd <literal>` and either that
  directory exists and is enterable now (the cd succeeds; `;`, `&&` and newlines up to the target) or every separator
  up to the target is `&&` (or `;`/newline after `set -e`); a `|`, `||` or `&` in between keeps the cwd - so
  `cd ~/devproj; find . -name '*.pyc' -delete` is allowed, `cd <missing>; find . -delete` and `cd x || true; rm -rf
  ./*` still refuse, because a failed `cd` would run them in the session directory (`_cwd_left_behind`);
- a `$NAME` the same command assigns a literal value is expanded first (`X=/tmp/idx.1; rm -f "$X"`,
  `X=<home>; rm -rf "$X"` refused); a value from `$( )` stays unknown and is judged as a relative name.
Measured with `test_path_gate_review_round5.py` (`EVERYDAY_SESSION`, worker cwd in a session directory): origin/main
4adecb7ef allowed 4 of 31, `integrate/review-round4` 2 of 31, this round 31 of 31; `BYPASS_SESSION` 30 of 30 refused
before and after.

## Hardening classes (2026-07 adversarial review, rounds 3–5)

1. **Exec-wrapper peeling (`_strip_cmd_wrappers`).** `env`, `command`, `busybox`,
   `nice`, `timeout`, `sudo`, `doas`, `setsid`, `nohup`, `stdbuf`, `ionice`,
   `time`, `unbuffer` are unwrapped (with their own arg grammar) so the gate keys
   on the REAL command, not the wrapper. Closes `env rm -rf ~/.corvin`,
   `busybox truncate -s0 …/audit.jsonl`, etc.
2. **Archive extraction (`_ARCHIVE_CMDS`).** `tar`/`unzip`/`cpio`/`7z` extraction
   whose destination (`-C`/`-d`/`-D`/`-o`) touches the tree fails closed
   (overwrite of `audit.jsonl`). Reading the tree *into* an archive is a read and
   stays allowed.
3. **chdir-into-tree backstop (`_seg_chdirs_into_tree`).** The hook runs in its
   own subprocess and cannot observe a `cd`; `cd ~/.corvin && rm -rf tenants`
   resolved the relative target against the hook's cwd. If any segment chdir's
   **into (at/under)** the tree — via `cd`, `pushd`, or a wrapper chdir flag
   (`env -C/--chdir`, `sudo -D/--chdir`, `doas -C`) — and any segment runs a
   destructive command, the whole command fails closed. The chdir test uses
   *at-or-under* (not ancestor) semantics, so ordinary `cd ~ && rm -rf
   Downloads/x` or `cd <repo> && rm -rf dist` (which descend AWAY from the tree)
   are NOT over-blocked.
4. **MCP-server self-start (`_MCP_SERVER_SELF_START_RE`, refutation 2026-11-05 RL-5).**
   A Bash command in which an interpreter (`python*`, `pypy*`, `py`, `uv`, `uvx`) is
   followed, in the same segment, by `-m skill_forge.mcp_server`,
   `…skill_forge/mcp_server.py`, `forge.py mcp` or `-m forge mcp` is denied (quotes and
   backslashes removed first): such a server takes its caller persona from the env the
   WORKER gives it (`CORVIN_CALLER_PERSONA=skill-forge python3 -m skill_forge.mcp_server`).
   Reading or testing the file (`grep`, `cat`, `pytest …/skill-forge/tests`) stays
   allowed. A naive-start guard only: the skill-forge server itself honours the
   operator's wildcard solely for a resolver-recorded launch
   (`skill_forge/launch_record.py`), and both are ATTRIBUTION, not isolation — a worker
   that writes and runs its own launcher is the residual below. Proof:
   `corvin_operator/voice/hooks/test_path_gate_mcp_self_start.py` (the real hook
   process) and `test_path_gate.py` § 3c.

## Known residual (by design)

Arbitrary-code interpreters (`python -c "os.remove(...)"`, `perl -e 'unlink ...'`,
`node -e`, write-a-script-then-run) are **out of a shell-pattern gate's reach** —
no regex can model them. The compensating controls are the **sandbox / tool
boundary** (the real perimeter), the **hash-chained audit log** (tamper-evident:
`voice-audit verify` fails non-zero on any break), and **audit-at-rest
encryption** (L37). The path-gate blocks the common and moderate-effort shell
destructive forms; the interpreter class is the sandbox's responsibility.

## Pinned trusted tool: the one exception to the Python AST gate

_Re-pinned 2026-12-17: `kb.py` carries ADR-2356 (`kb task … --retroactive`); the plugin's vendored engine (Knowledge Graph 1.4.6) and `_KB_ENGINE_PIN` hold the same bytes._

The AST gate (Gate 1, `_python_ast_check`) refuses any `python3 <file>.py` whose file imports `subprocess`, `socket`,
`importlib`, ... . Corvin-Knowledge's CLI `scripts/kb.py` imports `subprocess` for git, so every agent session was
locked out of `kb new` / `kb task` / `kb check`. `_PINNED_PYTHON_TOOLS` in `path_gate.py` is the **single** exception:

- the script must appear in the command as **exactly** `<projects>/Corvin-Knowledge/scripts/kb.py` (plain string
  comparison - no normalisation, no wildcard, no relative form, no `..`, no quoting, no symlink); the root is derived
  from the hook's own location (CorvinOS' sibling repo), so on an install without that sibling the table matches nothing;
- the whole bundle - `kb.py`, `kb_lib.py`, `kb_model.py` (what `kb.py` imports from its own directory, which Python
  puts first on `sys.path`) - must be regular files whose SHA-256, computed **fresh from the bytes on every call**,
  equals the value pinned in the source. Missing file, symlink, unreadable file or mismatch = **deny** (fail closed);
- refused even with a matching hash: `--reviewer-cmd` / `--drafter-cmd` (kb runs those commands by design) and
  `PYTHON*=`, `LD_*=`, `BASH_ENV=`, `sitecustomize` in the command (they re-route interpreter start-up). Exception:
  `PYTHONIOENCODING=`, `PYTHONUNBUFFERED=`, `PYTHONUTF8=`, `PYTHONDONTWRITEBYTECODE=` only change encoding / buffering /
  bytecode caching and load no code, so they pass (`_PIN_HARMLESS_PYTHON_ENV`);
- a command that names `kb.py` in any other form (`python3 scripts/kb.py` after a `cd`, `./scripts/kb.py`, `~`, `$HOME`)
  is still not exempted, but its denial now spells out the exact absolute command (`_pin_hint`) instead of the generic
  "use forge_exec" text, which sent sessions looking for a sandbox instead of fixing the path;
- nothing else is relaxed: write-target detection, protected paths and every other Python snippet of the same command
  are still checked. Audit: `code.exec_attempt` with `outcome=allowed_pinned`, or `code.exec_blocked` with the reason.

The pin lives in the hook's source on purpose - changing it is a reviewed commit to the hook, not an edit of a data
file next to the tool. **Re-pin** after a reviewed change of the tool: `sha256sum kb.py kb_lib.py kb_model.py` in
`scripts/`, update the three values in the same commit. Stated residual risk: the hash is checked when the hook runs,
not when python opens the file (an attacker who can already write that directory could swap a file in between).
**Second pinned tool: `build_plugin.py` (review A1, 2026-12-06).** The corvin-plugin-from-idea skill's script
(`<checkout>/.claude/skills/corvin-plugin-from-idea/scripts/build_plugin.py`, stdlib, talks to the console over
`urllib`) is pinned the same way (`_BUILD_PLUGIN_PIN`, one-file bundle, key derived from this hook's checkout). The
skill had dodged the gate with a variable interpreter (`"$PY" script`), which `_PY_FILE_RE` did not recognise as a
Python call at all - so ANY generated file run that way was never inspected. `_PY_FILE_RE` now also matches a
variable in command position (`"$PY"`, `${PY}`, `$PY`, after `;`/`&&`/`|`/`(`/`then`/`do`), `python3.11` and
`python.exe`; `_extract_python_snippets` strips quotes from the script path before reading it (a quoted path was
looked up with its quote and skipped). A pinned run of `build_plugin.py` is refused when the command changes the
environment the script decides with - `CORVIN_SENDER_ROLE`, `CORVIN_CHANNEL_ID`, `CORVIN_PLUGIN_SOURCE`, `CORVIN_DIR`,
`CORVIN_URL`, `CORVIN_HOME`, `CORVIN_TENANT_ID`, `BUILD_PLUGIN_*` - by an assignment (also `+=`), a declaring builtin
(`export`, `declare`/`typeset +x`, `unset`, `readonly`, `local`, `read`, `printf -v`, `eval`, `source`), `env -i/-u/-S`
or `exec -c` (`_env_tamper`, review R2-3). Judged on COMMAND words only (shlex, every simple command, through `bash -c`):
the arguments of the script itself are the user's data - round 1 searched the whole text for "export"/"unset" and
refused every call whose `--text` or `--lesson` carried such a word (R2-B1). Re-pin with
`sha256sum .claude/skills/corvin-plugin-from-idea/scripts/build_plugin.py` in the same commit as the change.
Where the pinned file is: the checkout this hook sits in, and - because Claude Code may run the hook from its plugin
cache (`~/.claude/plugins/cache/...`), where the hook's parents are not the checkout - the checkout behind
CORVIN_HOME (`<checkout>/.corvin`, proven by `.corvin_repo`; `_session_build_plugin_pins`). Measured on a fresh
install: the cached hook copy refused the script (rc 2) until this second location was pinned.
Tests: `corvin_operator/voice/hooks/test_path_gate_build_plugin_pin.py` (every allowed form has a refused control).

**The pinned tool's directory (review R5-1, 2026-12-07).** The pin covered the BYTES of the pinned files, but Python
runs more than those: it puts the script's directory first on `sys.path` (kb.py also inserts it itself), ahead of
the standard library, and it loads a timestamp `__pycache__/<module>.<tag>.pyc` whose header carries the source's
mtime and size INSTEAD of the source, without reading the source. Measured: a `json.py` beside `build_plugin.py` ran
under the exemption (marker `SHADOW_RAN_UNCHECKED`), and so did a forged `__pycache__/kb_lib.<tag>.pyc` (`PYC_RAN`).
Now (`_pin_dir_hazard`, after the hashes verified):
- `build_plugin.py`: nothing may sit beside it but the pinned file and a `__pycache__/` with only
  `build_plugin.*.pyc` (a script run as `__main__` is never loaded from its own cache) - anything else refuses, naming
  the file to remove;
- `kb.py`: no entry whose import name is a standard-library module (`sys.stdlib_module_names`), a module the pinned
  engine imports (`yaml`; `_KB_ENGINE_EXTRA_IMPORTS`, checked against the pinned bytes by a test),
  `sitecustomize`/`usercustomize`, or one of the pinned modules in another form (`kb_lib.so`, `kb_lib/`,
  `kb_lib.pyc`). The other scripts in `scripts/` stay;
- `__pycache__/<pinned module>.*.pyc` that Python would accept is kept only when it is byte for byte what the hook's
  interpreter compiles from the VERIFIED source; any other one (forged, another Python version, hash-based) is
  DELETED - a cache file, Python rebuilds it - and a deletion that fails refuses. Only the 16-byte header of such a
  file is read; it is never unmarshalled in the hook.
- Writes to those names are protected paths (`_is_pinned_tool_dir_path`): anything in `build_plugin.py`'s directory;
  beside kb.py the shadowing names above and `__pycache__/<pinned module>.*.pyc` (the cache directory itself stays
  removable: `rm -rf scripts/__pycache__`).
Why not `python3 -P` / `PYTHONSAFEPATH`: kb.py inserts its own directory into `sys.path` (it must, to import
`kb_lib`), so safe-path mode would not remove the hazard, and it does nothing about `__pycache__`; forcing a call form
would also break every existing session's kb command. Residual risk (unchanged in kind): checked when the hook runs,
not when Python opens the files; installed packages, user site-packages and `.pth` files are outside this check (see
"Known evasion classes").

**Interpreter calls the walker recognises (review R2-2, 2026-12-06).** Round 1 recognised one more spelling; round 2
measured sixteen forms that still ran an uninspected file importing `subprocess` (`cd /x && python3 evil.py`,
`python3 -X dev f.py`, `-W ignore`, `--`, a script without `.py`, `if`/`{ }`/`!`/backticks/`bash -c`/`xargs`,
`"$PY" -c "$CODE"`, `"$PY" - <<EOF`, a pipe into `"$PY"`, `pypy3`, `uv run`) and that a missing or unreadable script
was skipped ("do not block on absence"). `_python_calls_unresolved` (Bash only; PowerShell keeps the regexes) splits
the command like the shell (shlex; every simple command; through subshells, groups, negation, `$( )`, backticks,
`bash -c`, `eval`, `xargs`, `find -exec` and the wrappers `exec`/`env`/`sudo`/`nice`/`timeout`/`stdbuf`/`time`/
`nohup`/`command`) and treats as an interpreter `python*`/`pypy*` (any path, version, `.exe`), `uv run`, and a
variable in command position that is unset or names one (`$EDITOR` set to vim is not Python). It parses the
interpreter's own options (`-X`/`-W` take an argument, `-c`, `-m`, `--`, `-`) and then: `-m` is not inspected (allowed,
as before - see the `-m` limitation below); `-c CODE` is AST-checked, refused when the code comes from a shell expansion; code on stdin is
checked when it is a quoted heredoc, a here-string, `< file`, `cat file |` or `echo/printf '...' |`, refused when it is
an unquoted heredoc with expansions, any other command's output, or xargs input; a script is read and AST-checked
(any name, not only `*.py`), refused when it is missing, unreadable, over 256 KiB, named through an unset variable, or
relative after a `cd`/`pushd` (a relative path is otherwise resolved against the payload's `cwd`, not the hook's).
Unsplittable commands (unbalanced quotes) that start an interpreter are refused. The pinned tools are exempt as
before. Boundary: this is still a syntactic reading - `source` of a file, a function defined earlier, an alias, or a
program that starts Python itself are not followed (same-user evasion, see the boundary above).
A `>` inside quotes is no redirect (`_mask_quoted_text`): measured on the round-2 fresh install, a helper result in
`--text` ("cache never expires -> memory grows") was read as `> memory`, which under a session cwd in the tenant is a
protected path, and the card was not written. The redirect operator is found on the command with quoted text masked
(single quotes always; double quotes unless they hold `$( )` or backticks, which the shell runs), the target is read
from the original. Note that relative write targets still resolve against the hook's process cwd.
Round 5 (observation): the same masking now decides where a command is SPLIT (`_split_segments`). The naive split cut
`--text "Call Anna; don't forget"` into `don't forget"`, which shlex could not read and which "looked protected"
because the hint `forge` matched inside `forget`. A separator inside quoted data no longer splits, and a hint that is
a plain word (`forge`, `compute`, `packages`, ...) counts only as a word of its own (`_WORD_HINTS_RE`; "computer",
"subpackages", "forget" are not hints). A quoted string that holds a separator AND names a protected path still
refuses - outside `echo`/`printf`/`grep` with no pipe - because the command it is handed to may run it
(`flock f -c "...; rm <chain>"`, `su -c`), which is what the naive split refused by accident before.
Tests: `corvin_operator/voice/hooks/test_path_gate_review_round2.py` (29 refused forms, 21 allowed ones, the payload
cwd, the guarded environment both ways, a quoted arrow vs four real redirects).

Tests: `corvin_operator/voice/hooks/test_path_gate_pinned_tools.py` (31, each "allowed" case has an unpinned control;
five deliberate breakages of the mechanism were each caught).

Closed by review R2-2 (above): a relative script path is resolved against the payload's `cwd`, and an unfound or
unreadable script is refused instead of skipped. Round 3 (below) replaced the "relative after `cd` is refused" rule.

**Round 3 (review R3-1, R3-2, R3-B4, R3-3, 2026-12-06).** Measured: the round-2 walker let through a heredoc operator
inside quotes or a comment (`echo '<<EOF'` swallowed the next lines as an uninspected "body" - also past the pinned
script's environment guard), `python3 <(cat evil.py)`, `env -S 'python3 evil'`, `py -3 evil`, `uvx python evil` and
`PYTHONSTARTUP=`/`PYTHONPATH=`/`PYTHONHOME=` before an inspected call; and it newly refused 7 of 40 everyday commands
(`cd <abs> && python3 scripts/x.py`, `for f in scripts/*.py; do python3 "$f"; done`, an unquoted heredoc with
`$HOME`, `python3 -c '...$x...'` in single quotes). Now:
- Heredoc operators are found by a quote-, comment- and arithmetic-aware scan (`_split_heredocs`), also inside `$( )`;
  comments are dropped before shlex (a quote in a comment used to swallow the next line).
- `<( )`/`>( )` bodies are walked as commands; an interpreter whose script or stdin IS a process substitution is
  refused (`_cut_procsubs`). `env -S`/`--split-string` is a nested command. `py`/`pyw` (Windows launcher), `uvx` and
  `uv tool run` are interpreters.
- A PYTHON* assignment (prefix, standalone, `export`/`declare`, `env NAME=`) other than PYTHONIOENCODING,
  PYTHONUNBUFFERED, PYTHONUTF8, PYTHONDONTWRITEBYTECODE refuses an inspected call (`-c`, a script, stdin) - the rule
  the kb.py pin already had. `python -m` and console scripts keep PYTHONPATH (`PYTHONPATH=. python3 -m pytest` is the
  documented worktree pattern; they load uninspected cwd code anyway, see below).
- Only expansions the SHELL performs count (R3-2): `$`/backticks in single quotes, after a backslash or in a quoted
  heredoc are text (`_mark_literal_expansions`, `_Word.raw`). A live `$NAME`/`${NAME}` that the command or the
  environment sets is expanded and the resulting code checked (`python3 - <<EOF ... '$HOME' ... EOF` runs); `$( )`,
  backticks, `${x:-y}`, `$1` and unset names refuse.
- `cd`/`pushd` to a literal directory is followed (R3-B4): a relative script is read in EVERY directory the command
  may be in (its cwd and each cd target, since a cd in `( )` or a pipe does not outlive it) and each existing copy is
  checked. A cd target the hook cannot know (`cd "$(mktemp -d)"`, a relative cd with CDPATH set) refuses a later
  relative script, with that reason. `for f in <words>; do python3 "$f"` globs the words and checks every script.
- Loops: a value read once may differ on a later round (`while :; do python3 -c "$X"; X=...; done`), so the walk runs
  twice - the second pass starts from what the whole command does (every cd target, every loop's words, every PYTHON*
  export) and refuses a variable used before it is written again, a loop variable also set elsewhere, and any variable
  read after `source`/`.` (which may set anything).
- A missing script is refused saying it does not exist (where it was looked for), not "unresolved".
Deliberate refusals that origin/main allowed (each also in `JUSTIFIED` of the round-3 test): a missing script (an
earlier part of the command may write it), `PYTHONPATH=src python3 scripts/x.py` (the kb.py rule above; drop it or use
`python3 -m`), a relative script after a cd to an unknown directory. Measured with
`test_path_gate_review_round3.py`'s tables (86 everyday commands, 82 bypasses) against origin/main 4adecb7ef: no other
everyday command was refused and every bypass IN THAT TABLE was refused. That is a statement about the measured
forms only - round 4 (below) measured 69 more that ran uninspected code (56 of them still ran before its fixes).
**Limitation (R3-3): `python -m <module>` and pytest run uninspected code from the working directory.** Python puts
the cwd first on `sys.path` for `-m`, so `python3 -m x` runs `./x.py` when there is one; pytest imports every
`conftest.py` it collects. The gate does not inspect them - refusing would break every test run. A syntactic guard,
not a sandbox (same-user evasion, see the boundary above); hostile code needs OS-level isolation.

**Round 4 (review R4-1..R4-6, 2026-12-07).** Lead decision for this round: the goal is not "zero evasions" - path_gate
is a syntactic guard, and a worker running as the same OS user can always run code it wrote by a form the hook does
not evaluate (CLAUDE.md, session-ledger boundary; only OS isolation of the worker closes that). The goals were: the
pin exception runs no unchecked code, an overrun is a refusal, the cheap and frequent forms are closed, and no
everyday command is newly refused. What the walker now recognises in addition:
- `-i` (also in a cluster like `-ic`/`-iu`, and `PYTHONINSPECT` set in the command or inherited): after the script,
  `-c` code or `-m` module the interpreter reads stdin as Python, also after `SystemExit` (measured: it runs). stdin
  is then inspected exactly like a bare `python3 < f` (R4-1). A pinned tool (kb.py, build_plugin.py) run with `-i` /
  `PYTHONINSPECT` is always refused - its exemption covers the pinned bytes, not what stdin holds.
- stdin counts as "nothing" only with no input redirect, no pipe and no earlier `exec <`/`exec 0<` in the command;
  `<&N`, `<>` and any other input redirect before an interpreter that reads stdin is refused (R4-2).
- The command word may be a variable chain (`A=python3; B=$A; $B f`), the positional parameters after `set --`
  (`"$@"`), a brace list (`{python3,f.py}`) or an absolute glob (`/usr/bin/pytho? f`): each is resolved like the
  shell does it and the call inspected. A command word the hook cannot resolve (`$(echo python3)`, a backtick,
  `${PY:-python3}`, `$'\x70ython3'`, `PY="$(command -v python3)"; "$PY"`) may be Python: every existing file handed
  to it that parses as Python (a `.py` file or not) and a `-c` value that parses are AST-checked; files that are not
  Python and unknown arguments stay allowed, so `${EDITOR:-vi} notes.md` and `${SHELL:-bash} -c 'ls'` keep working
  (R4-3). Unquoted `$( )` is now one word (`$__CORVIN_CMDSUB_<n>__`) that never resolves, instead of falling apart.
- Wrappers by basename (`/usr/bin/time`, `/usr/bin/nohup`) and their options (`ionice -c 3`, `nice --adjustment 5`,
  `sudo --user u`, `time -o f`); a chdir wrapper (`env -C d`/`--chdir=d`, `sudo -D d`/`--chdir=d`, `uv run
  --directory d`, `uv --directory d run`) makes a relative script resolve in `d`, like a `cd` (R4-4). Before,
  `env --chdir=d python3 x.py` was even a false refusal (it looked for `x.py` in the cwd).
- `python -m runpy|cProfile|profile|trace|pdb <file>` inspects `<file>`; `python -m timeit` checks its statements and
  `-s` setup as code (R4-5). The AST blocklist adds the modules `runpy`, `code`, `pdb`, `pydoc`, `cProfile`,
  `profile`, `trace` and the calls `posix_spawn(p)`, `spawn*`, `execv`/`execl`, `startfile`,
  `create_subprocess_exec/_shell`, `run_path`, `run_module`, `runsource`, `runcode`, `pipepager`. A project module
  named like one of these (`trace.py`, `profile.py`) is refused when imported by an inspected script.
- A file run directly (`./tool`, `scripts/x.py`, `/abs/tool`) whose `#!` line names Python is AST-checked like
  `python3 <file>` (found while fixing round 4; before, direct execution was not inspected at all). Files found via
  `PATH` are not followed.
- Time and size (R4-6): `hooks.json` gives the hook 3 s and Claude Code treats a killed hook as a NON-blocking error,
  so the call ran. Measured: 20 KB of `cp a b; ` took 5 s, `> a ` 3.3 s, `cd /tmp; ` grew quadratically. Now a
  command over 32 KiB is refused unread ("too long to check" - long content belongs in the Write tool), `check()`
  carries a 2 s cooperative deadline (the segment, target and simple-command loops tick it; overrun = deny), repeated
  identical write targets are decided once, the `cd`-into-store check runs once instead of per `cd`, and `main()`
  runs the check in a thread and answers exit 2 itself (watchdog).
  **Round 5 (R5-2):** that budget counted from `check()`, not from the process start, so interpreter start,
  compiling this 5 800-line module (run as `__main__`, never from a cache) and the denial's audit write came on top -
  measured under 64 busy loops on 16 cores: 3.3-4.5 s for `integrate/review-round4`, i.e. killed, i.e. the command
  ran. And `cd d0; ...; cd d7; ls` doubled the candidate directories per relative `cd` (256 directories, 2.8 s, a
  false "too long to check"). Now the candidate list stops at 16 (beyond it the directory counts as unknown: only a
  later relative SCRIPT is refused, with that reason) and, when run as the hook, the budget is anchored at the
  process start (`_process_start_monotonic`: `/proc` start time of the `with_python.sh` launcher, else the first line
  of the module): decide by +1.5 s (cooperative deadline), watchdog answer by +1.7 s, denial record until +1.95 s,
  then exit 2 even when the record is not written yet (the exit code is the guarantee; the record is best effort).
  Measured (`scripts/load.sh` in the round-5 evidence, wall clock incl. `sh` start): 24 busy loops max 2.07 s,
  64 busy loops max 2.04 s; 3 of 4 denials under 64 busy loops were recorded, the chain verified afterwards.
  **What happens beyond that:** on a host so saturated that starting Python alone takes 3 s, no hook can answer in
  time; Claude Code then reports a hook error and RUNS the command. That is a stated limit, not something this hook
  can close - it needs the worker's OS isolation (or a hook runtime that is already running).
Measured with `test_path_gate_review_round4.py` (round-3 tables + 39 everyday and 69 bypass rows) against
`integrate/review-round3` 333783bd0: everyday 120 of 121 allowed before (the `env --chdir=` false refusal), 121 of
121 after; bypasses 95 of 151 refused before, 151 of 151 after - again only the measured forms.

### Known evasion classes (documented boundary)

Measured in round 4 and deliberately NOT closed. Each is pinned as allowed in `KNOWN_OPEN` of
`test_path_gate_review_round4.py`, so closing one later is a deliberate change of that list and this one.
- **Shell script files run as files** (`bash run.sh`, `sh run.sh`): the hook walks `bash -c '...'`, not the contents
  of a script file. Reading script files as shell would refuse everyday `bash scripts/build.sh` (their `$1`/`$0` are
  unknown to the hook).
- **Other interpreters starting Python or running code** (`perl -e 'exec "python3", ...'`, `node -e`, `ruby -e`,
  `make`, git aliases with `!`): only Python code is inspected.
- **AST obfuscation**: object-graph walks (`().__class__.__base__.__subclasses__()`), string-built names, `marshal`-
  free decoding tricks. A blocklist over a Turing-complete language cannot be complete (stated since R3).
- **A pipe into an unresolvable command word** (`cat evil.py | $(echo python3)`): refusing every `cmd | $(...)` or
  `cmd | ${X:-y}` would refuse everyday pipes. Files and `-c` code handed to such a word as arguments are inspected.
- **`python -m <tool>` that imports a named file or the cwd** (`-m unittest f`, `-m doctest`, `-m pytest`, any
  `./<module>.py` shadowing an installed one): unchanged round-3 boundary (R3-3).
- **Shell evaluation the hook does not do**: functions defined earlier with arguments, aliases, `source` of a file,
  `read`/`printf -v` chains it cannot see the value of (most of these refuse because the name is unknown, not
  because they are understood), commands found through `PATH`.
- **Time-of-check / time-of-use**: the hook reads files when it runs; a command (or a concurrent process) may change
  them before the interpreter opens them. The pinned-tool hash has the same residual (above).
- **Code on the interpreter's own import path** (round 5): user site-packages, `.pth` files and `sitecustomize`
  installed there run at the start of EVERY Python call, the pinned tools included. The hook checks the pinned tool's
  own directory (above), not the installed packages.
- **Checkout code is writable by the worker** (round 5, stated): `adapter.py`, `chat_runtime.py`,
  `capability_map.py`, `build_plugin.py` (in a checkout other than the one this hook protects) and every other file
  of the CorvinOS checkout are ordinary files to a worker running as the same OS user - only the gate sources,
  the compliance files in `_PROTECTED_REPO_FILES` and the pinned tool's directory are protected paths.
  `capability_map._helper_text_rule` runs `build_plugin.py` code IN-PROCESS (it imports the script to build the
  helper-text rule), so a worker that rewrites that script in an unprotected checkout changes code the console or
  bridge runs. Same class as any other checkout file: it needs OS isolation of the worker (ADR-0241/0238), not
  another gate rule.

## Enabling the hook (operator action — the platform cannot do this for you)

`corvin_operator/voice/hooks/hooks.json` registers `path_gate.py` on
`PreToolUse` (`Write|Edit|MultiEdit|NotebookEdit|Bash|WebFetch`) — but only when
Claude Code loads the `voice` plugin. The boot tripwire
`l10_hook_registered` (reporting-only, F-A8) checks `~/.claude/settings.json`,
`<project>/.claude/settings.json` and `settings.local.json` and logs a
CRITICAL compliance finding on every boot while the hook is missing. Enable it
either way:

```text
# in Claude Code (the repo's marketplace is corvin-voice-local, .claude-plugin/marketplace.json):
/plugin marketplace add <CorvinOS checkout>
/plugin install voice@corvin-voice-local
```

or register the hook directly in `~/.claude/settings.json`:

```json
{"hooks": {"PreToolUse": [{"matcher": "Write|Edit|MultiEdit|NotebookEdit|Bash|WebFetch",
  "hooks": [{"type": "command", "timeout": 3,
             "command": "python3 /ABSOLUTE/PATH/CorvinOS/corvin_operator/voice/hooks/path_gate.py"}]}]}}
```

`check()` is fail-CLOSED (F-A8): any internal exception is a deny (exit 2),
never a non-blocking hook error.

**No interpreter is a deny too (review 2026-11-05, SEC-2).** `hooks.json` runs every
hook through `hooks/with_python.sh` (python3 → `CORVIN_PYTHON` → the corvinos tool
venv → `python`). The three PreToolUse gates — `path_gate.py`,
`auth_elevation_gate.py`, `web_trust_gate.py` — are invoked as
`with_python.sh --fail-closed <gate>.py`: when no Python 3 resolves, the launcher
exits **2** (the only blocking exit code) and names the gate as denied. Before, it
exited 1 for every hook — a non-blocking error, so on a host without an interpreter
every gated tool call ran ungated. Under `--fail-closed` the launcher does not `exec`
the interpreter: it runs the gate and passes through only 0 (allow) and 2 (deny); any
other status - a Python that resolves but cannot start (stale `PYTHONHOME`, a broken
venv stdlib, a stub that exits 1), a traceback, 126/127, a signal - becomes 2 (RS-2).
The best-effort hooks (`artifact_register`,
`notification_relay`, `ldd_auto_optin`) keep exit 1. A hand-registered hook in
`~/.claude/settings.json` that calls the gate through the launcher must pass
`--fail-closed` as well. Test: `tests/security/test_review_20261105_sec_e2e.py`
(`test_sec2_*`, `test_rs2_*`, the manifest's own command line through `/bin/sh -c`).

## Must NOT do

- Don't fail-open the gate (an unparseable protected-path command must deny —
  and so must an exception inside `check()`, and so must a missing interpreter:
  never drop `--fail-closed` from a PreToolUse gate's `hooks.json` command).
- Don't add an env kill-switch or "path-gate off" mode.
- Don't put a command NAME on the read list because one invocation of it reads:
  extend `_is_reader_invocation()` with the argument test that proves it, and add
  the vector in both directions (reader allowed, in-place writer denied).
- Don't edit a gate source in place "just this once" by weakening
  `_PROTECTED_REPO_FILES`; use the worktree workflow above.
- Don't add a second entry to `_PINNED_PYTHON_TOOLS` without pinning every sibling module the tool imports, and don't
  make the exception match on a basename, a prefix, a pattern or a normalised path.
- Don't narrow `_touches_corvin_tree` for *direct* targets (ancestor protection
  on `rm -rf ~` is load-bearing); the at-or-under narrowing applies ONLY to the
  chdir context.
