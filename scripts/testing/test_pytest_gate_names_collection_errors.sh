#!/bin/bash
# #4236 pin: scripts/ci/pytest-gate.sh must keep pytest's exit code AND
# name the offending file loudly when collection fails — the stale
# test_middleware.py import used to end `make test` with a bare
# "Interrupted: errors during collection".
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
GATE="$REPO_ROOT/scripts/ci/pytest-gate.sh"
SBX="$(mktemp -d /tmp/t4236-gate.XXXXXX)"
trap 'rm -rf "$SBX"' EXIT

FAILS=0
check() { # description command...
    local desc="$1"; shift
    if "$@" >/dev/null 2>&1; then
        echo "  PASS: $desc"
    else
        echo "  FAIL: $desc"
        FAILS=$((FAILS + 1))
    fi
}

mkdir -p "$SBX/tests"
cat > "$SBX/tests/test_ok.py" <<'PY'
def test_ok():
    assert True
PY
cat > "$SBX/tests/test_broken_import.py" <<'PY'
import definitely_not_a_real_module_4236  # noqa: F401

def test_never_runs():
    assert True
PY

# 1. collection error: nonzero exit, file named in the loud banner
set +e
"$GATE" python3 -m pytest "$SBX/tests" -q > "$SBX/out.txt" 2>&1
rc=$?
set -e
check "collection error exits nonzero" test "$rc" -ne 0
check "banner names the broken file" bash -c "grep -qF '::error::' '$SBX/out.txt' && grep -qF 'test_broken_import.py' '$SBX/out.txt'"
check "interrupted marker still present" grep -qF "Interrupted: 1 error during collection" "$SBX/out.txt"

# 2. clean run: exit 0, no error banner
rm "$SBX/tests/test_broken_import.py"
"$GATE" python3 -m pytest "$SBX/tests" -q > "$SBX/out2.txt" 2>&1
check "clean run exits zero" test "$?" -eq 0
check "clean run prints no error banner" bash -c "! grep -qF '::error::' '$SBX/out2.txt'"

if [ "$FAILS" -gt 0 ]; then
    echo "FAILED: $FAILS assertion(s)"
    exit 1
fi
echo "pytest-gate collection-error naming: all checks passed"
