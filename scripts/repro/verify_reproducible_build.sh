#!/usr/bin/env bash
# Builds the console and the Python wheel twice from the same commit, in two
# separate clones at different paths, and compares the results byte for byte.
#
# Usage: scripts/repro/verify_reproducible_build.sh [output.json]
# Needs: git, uv, Node.js with npm. Exit: 0 identical, 1 different, 2 build failed.
set -uo pipefail
ROOT="$(git rev-parse --show-toplevel)" || exit 2
OUT="${1:-$ROOT/reproducibility.json}"
COMMIT="$(git -C "$ROOT" rev-parse HEAD)"
SOURCE_DATE_EPOCH="$(git -C "$ROOT" log -1 --format=%ct)"; export SOURCE_DATE_EPOCH
export TZ=UTC LC_ALL=C.UTF-8 PYTHONHASHSEED=0
WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT

build() {  # build DIR
    git clone -q --no-hardlinks "$ROOT" "$1" && git -C "$1" checkout -q "$COMMIT" || return 1
    ( cd "$1/core/console/corvin_console/web-next" && npm ci --no-audit --no-fund && npm run build ) || return 1
    ( cd "$1" && uv lock --check && uv build --wheel --out-dir "$1/.repro-wheel" ) || return 1
}
hashes() {  # hashes DIR -> "sha256  relative/path", sorted
    ( cd "$1" && find core/console/corvin_console/web-next/dist .repro-wheel -type f ! -name .gitignore -print0 \
        | sort -z | xargs -0 sha256sum )
}
for n in first/a second/deeper/path/b; do
    mkdir -p "$WORK/$(dirname "$n")"
    if ! build "$WORK/$n" >"$WORK/log" 2>&1; then tail -40 "$WORK/log" >&2; exit 2; fi
done
hashes "$WORK/first/a" >"$WORK/1"; hashes "$WORK/second/deeper/path/b" >"$WORK/2"
python3 - "$WORK/1" "$WORK/2" "$OUT" "$COMMIT" "$(node -v)" "$(uv --version | cut -d' ' -f2)" <<'PY'
import datetime, hashlib, json, platform, sys
def load(p):
    return {l.split("  ", 1)[1]: l.split("  ", 1)[0] for l in open(p).read().splitlines()}
a, b = load(sys.argv[1]), load(sys.argv[2])
diff = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
def part(prefix):
    names = [k for k in a if k.startswith(prefix)]
    return {"files": len(names), "identical": not any(d.startswith(prefix) for d in diff),
            "tree_sha256": hashlib.sha256("".join(f"{a[k]}  {k}\n" for k in sorted(names)).encode()).hexdigest()}
res = {"commit": sys.argv[4], "date": datetime.date.today().isoformat(),
       "platform": f"{platform.system()} {platform.machine()}", "python": platform.python_version(),
       "node": sys.argv[5], "uv": sys.argv[6], "identical": bool(a) and not diff,
       "console": part("core/"), "wheel": part(".repro-wheel/"),
       "wheel_sha256": {k.split("/")[-1]: v for k, v in a.items() if k.endswith(".whl")}, "different_files": diff}
json.dump(res, open(sys.argv[3], "w"), indent=2)
print(json.dumps(res, indent=2)); sys.exit(0 if res["identical"] else 1)
PY
