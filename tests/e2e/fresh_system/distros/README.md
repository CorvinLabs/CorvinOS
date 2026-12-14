# Linux distribution install matrix (opt-in, Docker)

`run_cell.sh IMAGE NAME` proves the README promise on one bare distribution image: install only
what that distro's users install by hand (git, curl, CA certificates), copy a clone of this worktree
in (with `.git`), run `./install.sh`, then `scripts/verify_install.py`, then `./install.sh` a second
time (idempotence). It never touches the host: everything runs inside a container named
`ci-distro-NAME`, with a shared download cache bind-mounted from `/tmp/ci-cache-distro`.

```bash
export CORVIN_DISTRO_E2E=1                       # opt-in: needs Docker and network, ~10-15 min per cell
tests/e2e/fresh_system/distros/run_cell.sh ubuntu:24.04 u2404
SHELL_CMD='sh install.sh' tests/e2e/fresh_system/distros/run_cell.sh debian:12-slim deb12    # dash
AS_USER=root tests/e2e/fresh_system/distros/run_cell.sh fedora:41 f41
```

Variants (environment knobs, see the header of `run_cell.sh`): `AS_USER`, `PRE` (root-side setup
such as removing a tool or mounting a tmpfs), `RUN_ENV` (proxy, CA bundle, TMPDIR, LANG ...),
`SHELL_CMD`, `DOCKER_ARGS`, `NO_PREREQ`, and `STOP_AFTER='regex'` for a variant that only concerns an
early phase (the run is stopped as soon as the install output matches). The result of each cell and
what is known not to work: `docs/claude-ref/install-platforms-linux.md`.

Disk: one finished install is 1.5-2 GB. The runner refuses to start below 12 GB free on `/`.
Logs: `/tmp/ci-distro-logs/NAME.log`. Remove images you pulled with `docker rmi` when done.

The fast, offline counterpart (no Docker) is `tests/test_install_preflight.py` and
`tests/test_installer_distro_robustness.py`.
