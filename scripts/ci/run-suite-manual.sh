#!/usr/bin/env bash
# run-suite-manual.sh — replay .gitea/workflows/ci.yml on a scratch clone on
# the runner host, while the repo's Actions unit is kept off by policy.
#
# It is the pre-push gate for the dark-CI era: bundle the ref, ship it to the
# runner, clone with real .git (the CLI suite needs it), build the cached
# venv exactly like the workflow, run every suite under a timeout, and write
# one junit XML + log per suite. Failures listed in
# scripts/ci/manual-ci-known-red.txt are tolerated; anything red that is NOT
# on that list fails the run.
#
# Usage:
#   scripts/ci/run-suite-manual.sh [--ref REF] [--host HOST] [--timeout SECS]
#                                  [--out-dir DIR] [--with-contracts]
#                                  [--keep-scratch] [-h|--help]
#
#   --ref REF           commit-ish to test (default: HEAD of the invoking
#                       checkout — run this from your candidate worktree)
#   --host HOST         ssh host to run on (default: gitea-runner;
#                       AITBC_CI_HOST overrides). Live validators are refused.
#   --timeout SECS      per-suite timeout (default: 1500; hardhat: 900)
#   --out-dir DIR       junit + logs destination (default: ./ci-manual-out)
#   --with-contracts    also run npm ci + npx hardhat test (off by default:
#                       the task list is the python suites; forge is never
#                       attempted — no forge on the runner)
#   --keep-scratch      keep the remote scratch dir for debugging
#
# Exit codes: 0 = green modulo tolerated known-red; 1 = at least one new red;
#             2 = usage or infrastructure error.
#
# Never run this on a live validator. The five fleet hosts are refused
# outright; do not widen the allowlist without the operator.

set -euo pipefail

HOST="${AITBC_CI_HOST:-gitea-runner}"
REF="HEAD"
TIMEOUT=1500
OUT_DIR=""
WITH_CONTRACTS=0
KEEP_SCRATCH=0

usage() { sed -n '2,32p' "$0"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ref) REF="$2"; shift 2 ;;
    --host) HOST="$2"; shift 2 ;;
    --timeout) TIMEOUT="$2"; shift 2 ;;
    --out-dir) OUT_DIR="$2"; shift 2 ;;
    --with-contracts) WITH_CONTRACTS=1; shift ;;
    --keep-scratch) KEEP_SCRATCH=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown arg: $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "$HOST" in
  hub|hub1|node0|node1|node2|hub.aitbc|hub1.aitbc|*.aitbc."bubuit".net|localhost|127.0.0.1|"")
    echo "refusing to run on live validator / local host: '$HOST'" >&2
    echo "default host is gitea-runner; override with --host or AITBC_CI_HOST" >&2
    exit 2 ;;
esac

SRC="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "not inside a git checkout" >&2; exit 2; }
SHA="$(git -C "$SRC" rev-parse "$REF")" || { echo "cannot resolve ref: $REF" >&2; exit 2; }
KNOWN_RED="${KNOWN_RED:-$SRC/scripts/ci/manual-ci-known-red.txt}"
[ -f "$KNOWN_RED" ] || { echo "known-red list missing: $KNOWN_RED" >&2; exit 2; }
OUT_DIR="${OUT_DIR:-$PWD/ci-manual-out}"
mkdir -p "$OUT_DIR"

BUNDLE_LOCAL="$(mktemp /tmp/aitbc-ci-XXXXXX.bundle)"
TMP_REF="refs/manual-ci/$(date +%s)-$$"
cleanup_local() { rm -f "$BUNDLE_LOCAL"; git -C "$SRC" update-ref -d "$TMP_REF" 2>/dev/null || true; }
trap cleanup_local EXIT

git -C "$SRC" update-ref "$TMP_REF" "$SHA"
git -C "$SRC" bundle create -q "$BUNDLE_LOCAL" "$TMP_REF"

# Remote bundle path must be unpredictable too: a fixed /tmp name let another
# user on the runner host pre-create the path (or swap the bundle between
# scp and clone) (#3205). mktemp on the remote gives a unique 0600 file that
# scp then overwrites; the remote driver rm -f's it as before.
BUNDLE_REMOTE="$(ssh "$HOST" 'mktemp /tmp/aitbc-ci-XXXXXXXX.bundle')"
SCRATCH_NAME="aitbc-ci-$(date +%s)-$$"
OUT_REMOTE="/tmp/$SCRATCH_NAME-out"

echo "host=$HOST ref=$REF sha=$SHA scratch=/tmp/$SCRATCH_NAME"
scp -q "$BUNDLE_LOCAL" "$HOST:$BUNDLE_REMOTE"

# ---------------------------------------------------------------------------
# Remote driver: clone the bundle into scratch, build the cached venv the way
# the workflow does, then run every suite/check under `timeout` and emit one
# junit XML + one log per suite into the remote out dir.
# ---------------------------------------------------------------------------
rc_remote=0
ssh "$HOST" bash -s -- "$SHA" "$BUNDLE_REMOTE" "$SCRATCH_NAME" "$TIMEOUT" "$WITH_CONTRACTS" "$TMP_REF" <<'REMOTE' || rc_remote=$?
set -euo pipefail
SHA="$1"; BUNDLE="$2"; SCRATCH_NAME="$3"; TIMEOUT="$4"; WITH_CONTRACTS="$5"; BUNDLE_REF="$6"
SCRATCH="/tmp/$SCRATCH_NAME"
OUT="/tmp/$SCRATCH_NAME-out"
mkdir -p "$OUT"

git init -q "$SCRATCH"
git -C "$SCRATCH" fetch -q "$BUNDLE" "$BUNDLE_REF"
git -C "$SCRATCH" checkout -q -b manual-ci FETCH_HEAD
rm -f "$BUNDLE"

cd "$SCRATCH"
python3 -c "import sys; assert sys.version_info[:3] == (3,13,5), f'Python {sys.version} — AITBC pins exactly 3.13.5'"

bash scripts/ci/setup-python-venv.sh \
  --cache-root /opt/gitea-runner/.cache/aitbc-venvs \
  --venv-dir ./venv \
  --extra-packages "-r requirements-dev.txt" \
  --mode copy
./venv/bin/python -m pip install -q --force-reinstall --no-deps -e cli

# The workflow's job env, with scratch-unique paths so the api-key lockfile
# and ipfs/oracle dirs cannot collide with the host's own /var/lib/aitbc.
export PYTHON="./venv/bin/python"
export API_KEY_STORAGE_PATH="$SCRATCH/api-keys.json"
export AITBC_IPFS_DIR="$SCRATCH/ipfs"
export AITBC_ORACLE_DIR="$SCRATCH/oracle"
export PYTHONPATH=""

junit_fail() {  # synthesize a one-case failing junit for check suites/timeouts
  python3 - "$1" "$2" "$3" <<'PY'
import html, os, sys
suite, reason, out = sys.argv[1], sys.argv[2], sys.argv[3]
log = out[:-4] + ".log" if out.endswith(".xml") else out + ".log"
body = html.escape(open(log, errors="replace").read()[-4000:]) if os.path.exists(log) else ""
print(f'<?xml version="1.0"?><testsuite name="{suite}" tests="1" failures="1" skipped="0" errors="0">'
      f'<testcase classname="check" name="{suite}" time="0">'
      f'<failure message="{html.escape(reason)}">{body}</failure></testcase></testsuite>',
      file=open(out, "w"))
PY
}

junit_skip() {
  printf '<?xml version="1.0"?><testsuite name="%s" tests="0" failures="0" skipped="1" errors="0"><testcase classname="check" name="%s" time="0"><skipped message="%s"/></testcase></testsuite>\n' \
    "$1" "$1" "$2" > "$3"
}

# name|command|env  — pytest suites get real junitxml; everything else is a
# one-case check whose junit is synthesized from the exit code.
run_pytest() {  # name, extra_env, pytest args...
  local name="$1" env="$2"; shift 2
  local t0 rc
  t0=$(date +%s)
  set +e
  if [ -n "$env" ]; then
    timeout "$TIMEOUT" env $env ./venv/bin/python -m pytest "$@" --junitxml="$OUT/$name.xml" -q > "$OUT/$name.log" 2>&1
  else
    timeout "$TIMEOUT" ./venv/bin/python -m pytest "$@" --junitxml="$OUT/$name.xml" -q > "$OUT/$name.log" 2>&1
  fi
  rc=$?
  set -e
  if [ "$rc" -eq 124 ]; then
    junit_fail "$name" "timeout after ${TIMEOUT}s" "$OUT/$name.xml"
  elif [ "$rc" -eq 5 ]; then
    # "no tests collected" — an empty path list must not print PASS 0p (#3199)
    junit_fail "$name" "no tests collected (rc=5)" "$OUT/$name.xml"
  elif [ "$rc" -ne 0 ] && [ "$rc" -ne 1 ]; then
    # rc 2/3/4: interrupted, internal or usage error — whatever junit exists
    # cannot be trusted to represent the suite.
    junit_fail "$name" "pytest exit $rc" "$OUT/$name.xml"
  elif [ ! -s "$OUT/$name.xml" ]; then
    junit_fail "$name" "no junit emitted (rc=$rc)" "$OUT/$name.xml"
  fi
  printf '%s\t%s\t%s\n' "$name" "$rc" "$(( $(date +%s) - t0 ))" >> "$OUT/results.tsv"
}

run_check() {  # name, env, command...
  local name="$1" env="$2"; shift 2
  local t0 rc
  t0=$(date +%s)
  set +e
  if [ -n "$env" ]; then
    timeout "$TIMEOUT" env $env "$@" > "$OUT/$name.log" 2>&1
  else
    timeout "$TIMEOUT" "$@" > "$OUT/$name.log" 2>&1
  fi
  rc=$?
  set -e
  if [ "$rc" -eq 0 ]; then
    printf '<?xml version="1.0"?><testsuite name="%s" tests="1" failures="0" skipped="0" errors="0"><testcase classname="check" name="%s" time="0"/></testsuite>\n' "$name" "$name" > "$OUT/$name.xml"
  elif [ "$rc" -eq 124 ]; then
    junit_fail "$name" "timeout after ${TIMEOUT}s" "$OUT/$name.xml"
  else
    junit_fail "$name" "exit code $rc" "$OUT/$name.xml"
  fi
  printf '%s\t%s\t%s\n' "$name" "$rc" "$(( $(date +%s) - t0 ))" >> "$OUT/results.tsv"
}

# Ratchet checks fail per *file*, not per check — tolerating check::name would
# mask every future regression in the same ratchet (#978). On failure this
# emits one failing testcase per regressed path, so the known-red list keys on
# `check::<ratchet>::<file>` and a regression in any unlisted file turns red.
junit_fail_items() {  # name, xml — failing item ids on stdin
  python3 - "$1" "$2" <<'PY'
import html, sys
name, out = sys.argv[1], sys.argv[2]
items = [line.strip() for line in sys.stdin if line.strip()]
cases = "".join(
    f'<testcase classname="check" name="{html.escape(name)}::{html.escape(i)}" time="0">'
    f'<failure message="see {name}.log"/></testcase>'
    for i in items
)
print(f'<?xml version="1.0"?><testsuite name="{name}" tests="{len(items)}" failures="{len(items)}" '
      f'skipped="0" errors="0">{cases}</testsuite>', file=open(out, "w"))
PY
}

run_ratchet() {  # name, script — regression lines carry "<file> has N violations"
  local name="$1" script="$2"
  local t0 rc items
  t0=$(date +%s)
  set +e
  timeout "$TIMEOUT" bash "$script" > "$OUT/$name.log" 2>&1
  rc=$?
  set -e
  if [ "$rc" -eq 0 ]; then
    printf '<?xml version="1.0"?><testsuite name="%s" tests="1" failures="0" skipped="0" errors="0"><testcase classname="check" name="%s" time="0"/></testsuite>\n' "$name" "$name" > "$OUT/$name.xml"
  else
    items="$(sed -n 's/.*regression: \([^ ]*\) has.*/\1/p' "$OUT/$name.log" | sort -u)"
    if [ -n "$items" ]; then
      printf '%s\n' "$items" | junit_fail_items "$name" "$OUT/$name.xml"
    elif [ "$rc" -eq 124 ]; then
      junit_fail "$name" "timeout after ${TIMEOUT}s" "$OUT/$name.xml"
    else
      junit_fail "$name" "exit code $rc" "$OUT/$name.xml"
    fi
  fi
  printf '%s\t%s\t%s\n' "$name" "$rc" "$(( $(date +%s) - t0 ))" >> "$OUT/results.tsv"
}

: > "$OUT/results.tsv"

# Checks first — fast fail-fast signal before the expensive test suites.
run_check lint-strict      "" ./venv/bin/python -m ruff check .
run_ratchet c901-ratchet   scripts/ci/check-c901-ratchet.sh
run_ratchet except-ratchet scripts/ci/check-except-ratchet.sh
run_check module-size     "" python3 scripts/ci/check-module-size.py
run_ratchet critical-path-tests scripts/ci/check-critical-path-tests.sh
run_check unawaited-async  "" python3 scripts/ci/check-unawaited-async.py --all
run_check noqa-comments    "" python3 scripts/ci/check-noqa-comments.py --all
run_check no-float-money   "" ./venv/bin/python scripts/lint/no_float_money.py
run_check typecheck        "" bash scripts/ci/mypy-precommit.sh
run_check version-check    "" ./venv/bin/python scripts/ci/check-version-consistency.py
run_check suite-parity     "" ./venv/bin/python scripts/ci/check_test_suite_parity.py
run_check openapi-check    "" bash scripts/ci/check-openapi-drift.sh
run_check cli-docs         "" bash scripts/ci/check-cli-docs.sh
run_check validate-docs    "" bash scripts/validate_docs.sh
run_check master-index     "" ./venv/bin/python scripts/docs/gen_master_index.py --check
run_check check-ports      "" ./venv/bin/python scripts/docs/check_ports.py
run_check bind-policy      "" ./venv/bin/python scripts/docs/check_bind_policy.py
run_check live-dry-run     "WALLET_URL=http://127.0.0.1:1 BLOCKCHAIN_RPC_URL=http://127.0.0.1:1" bash scripts/ci/live-scenario-dry-run.sh
# Claimed gates that ran nowhere until #986: the deprecation/light-theme
# scan docs/web/README.md says "fails the build", and the v0.23 change log
# claims env-matches-lock --strict asserts env isolation.
run_check deprecation      "" bash scripts/ci/check_deprecation_cleanup.sh
run_check env-lock         "" ./venv/bin/python scripts/ci/check-env-matches-lock.py --strict

# The required gate — one pytest run over every `fast` suite, exactly what
# `make test-required` runs in the workflow. The args come from
# scripts/ci/test_suites.py itself, not a restated list: the hand-named lists
# this replaced had silently dropped eight fast suites (ffmpeg, hermes_agent,
# ipfs, monitoring-service, shared-core, shared-domain, whisper, ops-signer)
# plus everything under coordinator-api/tests/services (#979).
# API_KEY_STORAGE_PATH is exported above; PYTHONPATH reaches aitbc_chain the
# same way the Make target does. The dead-endpoint URLs for the CLI tests
# live in those suites' conftests — setting WALLET_URL globally would break
# the coordinator/payment tests that expect the conftest defaults.
# shellcheck disable=SC2046
run_pytest required "PYTHONPATH=apps/blockchain-node/src" \
  $(./venv/bin/python scripts/ci/test_suites.py fast)

# Coverage-floor ratchet (#1860): re-runs the scoped money/consensus pytest
# selection under coverage and diffs per-file percent_covered against
# scripts/ci/coverage-baseline.txt. ~10-12 min — deliberately after the fast
# checks and the required suite, and a plain run_check (single testcase) since
# its "coverage regression:" lines do not match run_ratchet's item parser.
run_check coverage-ratchet "" bash scripts/ci/check-coverage-ratchet.sh

if [ "$WITH_CONTRACTS" = 1 ] && command -v npm >/dev/null 2>&1; then
  t0=$(date +%s)
  set +e
  (cd apps/zk-circuits && npm ci --no-audit --no-fund >/dev/null 2>&1)
  (cd contracts && npm ci --no-audit --no-fund >/dev/null 2>&1 && timeout 900 npx hardhat test) \
    > "$OUT/hardhat.log" 2>&1
  rc=$?
  set -e
  if [ "$rc" -eq 0 ]; then
    n=$(grep -c 'passing' "$OUT/hardhat.log" || true)
    printf '<?xml version="1.0"?><testsuite name="hardhat" tests="1" failures="0" skipped="0" errors="0"><testcase classname="check" name="hardhat" time="0"/></testsuite>\n' > "$OUT/hardhat.xml"
  else
    junit_fail hardhat "exit code $rc" "$OUT/hardhat.xml"
  fi
  printf 'hardhat\t%s\t%s\n' "$rc" "$(( $(date +%s) - t0 ))" >> "$OUT/results.tsv"
elif [ "$WITH_CONTRACTS" != 1 ]; then
  junit_skip hardhat "--with-contracts not passed" "$OUT/hardhat.xml"
  printf 'hardhat\t0\t0\n' >> "$OUT/results.tsv"
else
  junit_skip hardhat "npm absent on runner" "$OUT/hardhat.xml"
  printf 'hardhat\t0\t0\n' >> "$OUT/results.tsv"
fi
REMOTE
[ "$rc_remote" -eq 0 ] || { echo "remote driver failed rc=$rc_remote" >&2; exit 2; }

scp -qr "$HOST:/tmp/$SCRATCH_NAME-out/." "$OUT_DIR/"

if [ "$KEEP_SCRATCH" -eq 1 ]; then
  echo "scratch kept: $HOST:/tmp/$SCRATCH_NAME"
else
  ssh "$HOST" "rm -rf /tmp/$SCRATCH_NAME /tmp/$SCRATCH_NAME-out '$BUNDLE_REMOTE'"
fi
LEFT=$(ssh "$HOST" 'find /tmp -maxdepth 1 -name "aitbc-ci-*" | wc -l')

# ---------------------------------------------------------------------------
# Local verdict: parse junit, diff failures against the known-red list.
# ---------------------------------------------------------------------------
set +e
python3 - "$OUT_DIR" "$KNOWN_RED" <<'PY'
import re, sys, xml.etree.ElementTree as ET
from pathlib import Path

out_dir, known_path = Path(sys.argv[1]), Path(sys.argv[2])
known = {}
for line in known_path.read_text().splitlines():
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    ident, _, note = line.partition("\t")
    known[ident.strip()] = note.strip()

results = {}
for tsv in out_dir.glob("results.tsv"):
    for line in tsv.read_text().splitlines():
        name, rc, wall = line.split("\t")
        results[name] = (int(rc), int(wall))

new_red, tolerated, stale_tol, skipped = [], [], [], []
seen_ids = set()
for xml in sorted(out_dir.glob("*.xml")):
    tree = ET.parse(xml)
    for ts in tree.getroot().iter("testsuite"):
        suite = xml.stem  # junit internal name is always "pytest"; the file name is ours
        fails = [tc for tc in ts.iter("testcase")
                 if tc.find("failure") is not None or tc.find("error") is not None]
        skips = [tc for tc in ts.iter("testcase") if tc.find("skipped") is not None]
        npass = int(ts.get("tests", "0")) - len(fails) - len(skips)
        rc, wall = results.get(suite, (0, 0))
        if skips and int(ts.get("tests", "0")) == 0:
            skipped.append(suite)
            print(f"SKIP  {suite:<16} {skips[0].find('skipped').get('message','')}")
            continue
        failing_ids = {f"{tc.get('classname')}::{tc.get('name')}" for tc in fails}
        seen_ids |= failing_ids
        new = sorted(failing_ids - set(known))
        tol = sorted(failing_ids & set(known))
        if new:
            new_red.append((suite, new))
            print(f"NEW-RED {suite:<13} {npass}p/{len(fails)}f  ({wall}s)")
            for t in new[:4]:
                print(f"         {t}")
            if len(new) > 4:
                print(f"         … and {len(new)-4} more")
        elif fails:
            tolerated.append((suite, tol))
            print(f"TOLER {suite:<14} {npass}p/{len(fails)}f  ({wall}s)  all {len(tol)} failure(s) tolerated")
        elif int(ts.get("tests", "0")) == 0:
            # tests=0 with no skips or failures is pytest's "collected
            # nothing" (rc 5) or an empty junit — a suite expected to have
            # tests that runs zero is a failure, not PASS 0p (#3199).
            new_red.append((suite, [f"{suite}::<no-tests-collected>"]))
            print(f"NEW-RED {suite:<13} 0p/0f  ({wall}s)  suite collected zero tests")
        else:
            print(f"PASS  {suite:<14} {npass}p/{len(skips)}s  ({wall}s)")

for ident in set(known) - seen_ids:
    # An entry that never fired means the debt cleared (or the test moved) —
    # report it so the tolerance list cannot silently mask a renamed failure.
    stale_tol.append(ident)
    print(f"STALE-TOLERANCE {ident}  (did not fire — debt cleared or renamed; remove the entry)")

print()
if new_red:
    total = sum(len(n) for _, n in new_red)
    print(f"RESULT: FAIL — {total} new red across {len(new_red)} suite(s); tolerated {sum(len(t) for _, t in tolerated)}")
    sys.exit(1)
if stale_tol:
    # A tolerance that never fired masks nothing today and would hide a
    # renamed/returning failure tomorrow — the list must shrink with the debt.
    print(f"RESULT: FAIL — {len(stale_tol)} stale tolerance(s) in {known_path.name}; remove the dead entries and re-run")
    sys.exit(1)
print(f"RESULT: OK — 0 new red; {sum(len(t) for _, t in tolerated)} tolerated failure(s)")
sys.exit(0)
PY
rc_verdict=$?
set -e

echo
echo "junit+logs: $OUT_DIR"
echo "scratch leftovers on $HOST: $LEFT"
exit "$rc_verdict"
