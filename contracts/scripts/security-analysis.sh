#!/usr/bin/env bash
set -euo pipefail
# Runs Slither and Mythril on ZKReceiptVerifier.sol; not a deployment verdict.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTRACTS_DIR="$(dirname "$SCRIPT_DIR")"
TARGET="$CONTRACTS_DIR/contracts/ZKReceiptVerifier.sol"
case "$#:${1-}" in
    0:) tools=(slither myth) ;;
    1:--slither-only) tools=(slither) ;;
    1:--mythril-only) tools=(myth) ;;
    *) echo "Usage: $0 [--slither-only | --mythril-only]" >&2; exit 2 ;;
esac
[[ -f "$TARGET" ]] || { echo "Analysis target missing: $TARGET" >&2; exit 1; }
for tool in "${tools[@]}" python3; do
    command -v "$tool" >/dev/null || { echo "Required analyzer dependency missing: $tool" >&2; exit 1; }
done
mkdir -p "$CONTRACTS_DIR/reports"
report_dir="$(mktemp -d "$CONTRACTS_DIR/reports/analysis.XXXXXXXX")"
echo "Analyzing $TARGET; reports: $report_dir"
cd "$CONTRACTS_DIR"
for tool in "${tools[@]}"; do
    report="$report_dir/$tool.json"
    if ! (
        if [[ "$tool" == slither ]]; then
            slither "$TARGET" --json "$report" --fail-high --exclude-dependencies \
                --solc-args "--optimize --optimize-runs 200" >"$report_dir/$tool.log" 2>&1
        else
            myth analyze "$TARGET" --solv 0.8.19 --execution-timeout 300 --max-depth 22 \
                -o json >"$report" 2>"$report_dir/$tool.log"
        fi
    ); then
        printf '%s failed; see %s\n' "$tool" "$report_dir/$tool.log" >&2
        exit 1
    fi
    python3 - "$tool" "$report" <<'PY'
import json
import sys
from pathlib import Path

tool, path = sys.argv[1:]
try:
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    if report["success"] is not True or report.get("error"):
        raise ValueError("analysis did not complete successfully")
    findings, severity = (
        (report["results"].get("detectors", []), "impact") if tool == "slither" else (report["issues"], "severity")
    )
    if not isinstance(findings, list):
        raise ValueError("findings must be a list")
    levels = [finding[severity].strip().lower() for finding in findings]
    if any(level not in {"high", "medium", "low", "informational", "optimization"} for level in levels):
        raise ValueError("unknown severity")
    if "high" in levels:
        sys.exit(f"{tool}: High findings in {path}")
except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
    sys.exit(f"{tool}: invalid or unsuccessful report {path}: {exc}")
PY
done
echo "Selected analyzers passed for ZKReceiptVerifier.sol. Review reports before deployment: $report_dir"
