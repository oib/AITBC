#!/usr/bin/env python3
"""Gate logic for scripts/ci/check-coverage-ratchet.sh (#1860, hardened #3197).

The shell wrapper runs the two app suites under coverage and hands this
script the resulting coverage.py JSON report plus scripts/ci/coverage-baseline.txt.

Two modes:

  check (default):  fail (exit 1) when
    - a floored file's measured percent_covered drops below its floor,
    - a baseline floor names a file the report no longer measures (STALE —
      the module moved or a --cov target was dropped; floors must not expire
      silently), or
    - a measured file inside the money/consensus scope has no floor at all
      (the c901/module-size splits produced exactly this: measured modules
      with no enforced coverage).
    Measured files OUTSIDE the money/consensus scope still only warn — the
    scope prefixes are passed in by the shell wrapper from the same --cov
    target list, so a future non-money --cov addition degrades to warn
    instead of failing the gate.

  --update:          regenerate the baseline from the report (floors are the
    measured percent_covered rounded DOWN to the integer). This is the only
    sanctioned way to change coverage-baseline.txt.

The file is deliberately standalone (stdlib only) so tests can drive it with
synthetic reports — see tests/ci/test_coverage_ratchet_gate.py.
"""

import argparse
import json
import math
import sys
from pathlib import Path

BASELINE_HEADER = [
    "# Coverage floors for the money/consensus ratchet (#1860).",
    "# Format: <floor_pct> <repo-relative path>. Floors are the measured",
    "# percent_covered rounded DOWN to the integer, so sub-percent noise cannot",
    "# trip the gate. Regenerate ONLY via scripts/ci/check-coverage-ratchet.sh --update.",
    "#",
    "# #3197: a measured money/consensus file with no floor FAILS the gate,",
    "# and a floor whose file vanished (STALE) FAILS too — run --update after",
    "# intentional module moves/splits so floors track the measured set.",
    "#",
]


def load_baseline(path: str) -> dict[str, int]:
    floors: dict[str, int] = {}
    for line in open(path):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        floor, _, file_path = line.partition(" ")
        floors[file_path.strip()] = int(floor)
    return floors


def load_measured(path: str) -> dict[str, float]:
    data = json.load(open(path))
    return {f: s["summary"]["percent_covered"] for f, s in data["files"].items()}


def in_money_consensus(file_path: str, prefixes: list[str]) -> bool:
    """A scope entry ending in '/' is a directory prefix; anything else is an
    exact file path (e.g. a --cov target that names a single module)."""
    for prefix in prefixes:
        if prefix.endswith("/"):
            if file_path.startswith(prefix):
                return True
        elif file_path == prefix:
            return True
    return False


def cmd_update(report_path: str, baseline_path: str) -> int:
    data = json.load(open(report_path))
    rows = []
    for f, s in sorted(data["files"].items()):
        rows.append(f"{math.floor(s['summary']['percent_covered']):3d} {f}")
    Path(baseline_path).write_text("\n".join(BASELINE_HEADER + rows) + "\n")
    print(f"coverage baseline updated: {len(rows)} files")
    return 0


def cmd_check(
    report_path: str,
    baseline_path: str,
    scope_prefixes: list[str],
) -> int:
    base = load_baseline(baseline_path)
    data = json.load(open(report_path))
    measured = {f: s["summary"]["percent_covered"] for f, s in data["files"].items()}

    status = 0
    for path, floor in sorted(base.items()):
        if path not in measured:
            # #3197: a stale floor used to only print — the ratchet passed
            # while floored money/consensus coverage silently expired.
            print(
                f"coverage ratchet: STALE floor {path} (no longer measured — "
                "module moved or --cov target dropped); run --update"
            )
            status = 1
            continue
        pct = measured[path]
        if pct < floor:
            print(f"coverage regression: {path} is {pct:.2f}% (floor {floor}%)")
            status = 1
        elif pct >= floor + 1:
            print(
                f"coverage improvement: {path} is {pct:.2f}% (floor {floor}%) — "
                "run scripts/ci/check-coverage-ratchet.sh --update"
            )

    for path in sorted(set(measured) - set(base)):
        pct = measured[path]
        if in_money_consensus(path, scope_prefixes):
            # #3197: unfloored money/consensus modules used to only warn —
            # the split modules shipped with no enforced coverage at all.
            print(
                f"coverage ratchet: FAIL {path} is measured ({pct:.2f}%) but has "
                "no coverage floor — money/consensus paths must be floored; "
                "run scripts/ci/check-coverage-ratchet.sh --update to pin it"
            )
            status = 1
        else:
            print(f"coverage ratchet: WARNING {path} is measured ({pct:.2f}%) but has no floor — run --update to pin it")

    if status == 0:
        print(
            f"coverage ratchet: no coverage drop across {len(base)} floored files "
            f"(total {data['totals']['percent_covered']:.2f}%)"
        )
    else:
        print(
            """
A money/consensus path lost coverage, went stale, or has no floor. Add or
fix tests that exercise the dropped lines — do NOT regenerate the baseline
to hide the loss. Re-run with --update only after coverage legitimately
improved or the measured set intentionally changed:

    scripts/ci/check-coverage-ratchet.sh --update
""",
            file=sys.stderr,
        )
    return status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", required=True, help="coverage.py JSON report")
    parser.add_argument("--baseline", required=True, help="coverage-baseline.txt")
    parser.add_argument(
        "--update",
        action="store_true",
        help="regenerate the baseline from the report instead of checking",
    )
    parser.add_argument(
        "--scope-prefix",
        action="append",
        default=[],
        help=(
            "repo-relative path prefix (trailing /) or exact file that counts "
            "as money/consensus; measured files under it must have a floor. "
            "Repeatable."
        ),
    )
    args = parser.parse_args()
    if args.update:
        return cmd_update(args.report, args.baseline)
    return cmd_check(args.report, args.baseline, args.scope_prefix)


if __name__ == "__main__":
    sys.exit(main())
