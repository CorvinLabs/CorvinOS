# Install chaos harness

Opt-in. Installs the LOCAL worktree in a fresh Ubuntu 24.04 + systemd container, then per scenario: break one thing, assert it is detected (`install.sh --check`, or `verify_install.py` in baseline mode), repair, assert recovery (verify_install.py exit 0, SPA served, units active+enabled), assert planted user data and the audit-chain prefix are byte-identical, run the installer once more and assert nothing changed (`fingerprint.sh` diff, rc lines, units, lock, console pid).

```bash
tests/e2e/fresh_system/chaos/chaos.sh up ci-core-a && chaos.sh sync ci-core-a
tests/e2e/fresh_system/chaos/chaos.sh ex ci-core-a 'cd ~/CorvinOS && ./install.sh'
CORVIN_CHAOS_E2E=1 pytest tests/e2e/fresh_system/chaos -q -p no:cacheprovider
```

Env: `CORVIN_CHAOS_CONTAINER` (a), `CORVIN_CHAOS_CONTAINER_B` (fresh box for interrupted/read-only scenarios), `CORVIN_CHAOS_MODE=auto|baseline|contract`, `CORVIN_CHAOS_SRC` (tree whose install.sh decides the mode), `CORVIN_CHAOS_ONLY=id,id`, `CORVIN_CHAOS_IDEMP=each|once`, `CORVIN_CHAOS_OUT`. Container names must start with `ci-core-`; downloads are cached in `/tmp/ci-cache-core`; the harness stops below 12 GB free. Results: `results-<mode>.jsonl`, per-stage logs under `logs/<mode>/`.
