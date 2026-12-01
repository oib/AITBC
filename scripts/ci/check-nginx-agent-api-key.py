#!/usr/bin/env python3
"""Deploy check: no literal X-Api-Key injection on agent-coordinator routes (#3489).

The agent-coordinator shared key must reach the upstream exactly as the
caller sent it. nginx passes client headers through by default, so a
``location`` block proxying to ``agent_coordinator`` needs no api-key
``proxy_set_header`` at all — and if one is present its value must be
``$http_x_api_key``. Any other value (a literal key, ``""``, another
variable) overwrites the caller's credential: shared-key callers get 401
from outside, and a refreshed literal would hand the key to every
anonymous caller.

Scope is deliberately the ``agent_coordinator`` upstream only. Other
services have sanctioned edge-injected keys (e.g. the wallet
``X-API-Key`` literals under the #1204 public-read pattern) that this
check must not flag.

Usage:

    check-nginx-agent-api-key.py [path ...]     # files or directories

With no arguments, scans ``examples/nginx/`` in the repo. Directories are
searched recursively for ``*.conf``/``*.example``/``*.conf.*`` files;
backup-looking names (``*.bak*``, ``*backup*``, ``*.orig``, ``*.xfp-bak*``,
``*-old*``) are skipped — historical configs legitimately contain the
literal this check exists to catch. Exit status is 1 when any
agent_coordinator location carries a non-pass-through api-key header.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCAN = REPO_ROOT / "examples" / "nginx"

_UPSTREAM_RE = re.compile(r"proxy_pass\s+http://agent_coordinator\b")
_LOCATION_RE = re.compile(r"^\s*location\b")
_HEADER_RE = re.compile(
    r"^\s*proxy_set_header\s+(?P<name>\S+)\s+(?P<value>.*?)\s*;",
    re.IGNORECASE,
)
_API_KEY_NAME_RE = re.compile(r"^x-api-key$", re.IGNORECASE)
_PASS_THROUGH = "$http_x_api_key"
_SKIP_NAME_RE = re.compile(r"(\.bak|backup|\.orig$|\.xff?-bak|xfp-bak|-old)", re.IGNORECASE)
_SCAN_SUFFIXES = (".conf", ".example")


def _location_spans(text: str) -> list[tuple[int, str]]:
    """Return ``(start_offset, body)`` for each brace-balanced location."""
    spans: list[tuple[int, str]] = []
    for match in re.finditer(r"(?m)^\s*location\b[^\n{]*\{", text):
        depth = 0
        start = match.end() - 1  # at the opening brace
        for pos in range(start, len(text)):
            char = text[pos]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    spans.append((start + 1, text[start + 1 : pos]))
                    break
    return spans


def find_violations(path: Path) -> list[str]:
    """Return ``path:line: value`` violations inside agent_coordinator blocks."""
    text = path.read_text(errors="replace")
    violations: list[str] = []
    for start, block in _location_spans(text):
        if not _UPSTREAM_RE.search(block):
            continue
        offset = start
        for line in block.splitlines(keepends=True):
            header = _HEADER_RE.match(line)
            if header and _API_KEY_NAME_RE.match(header.group("name")):
                value = header.group("value").rstrip(";").strip().strip('"')
                if value != _PASS_THROUGH:
                    line_no = text.count("\n", 0, offset) + 1
                    violations.append(f"{path}:{line_no}: {value!r}")
            offset += len(line)
    return violations


def _iter_conf_files(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths or [str(DEFAULT_SCAN)]:
        path = Path(raw)
        if path.is_file():
            # An explicitly named file is scanned as-is — suffix filters
            # only apply to directory sweeps (mktemp render targets like
            # install-nginx-node.sh's TMP_CONF carry no .conf suffix).
            files.append(path)
            continue
        if path.is_dir():
            candidates = sorted(path.rglob("*"))
        else:
            print(f"check-nginx-agent-api-key: no such path: {path}", file=sys.stderr)
            continue
        for candidate in candidates:
            if not candidate.is_file():
                continue
            if _SKIP_NAME_RE.search(candidate.name):
                continue
            if candidate.suffix in _SCAN_SUFFIXES or ".conf." in candidate.name:
                files.append(candidate)
    return files


def main(argv: list[str]) -> int:
    files = _iter_conf_files(argv[1:])
    if not files:
        print("check-nginx-agent-api-key: no config files found", file=sys.stderr)
        return 2
    bad = 0
    for conf in files:
        for violation in find_violations(conf):
            print(f"FAIL {violation}")
            bad += 1
    if bad:
        print(
            f"check-nginx-agent-api-key: {bad} literal/non-pass-through "
            "X-Api-Key injection(s) on agent_coordinator routes — the "
            "caller key must pass through as $http_x_api_key (#3489)",
            file=sys.stderr,
        )
        return 1
    print(f"check-nginx-agent-api-key: {len(files)} file(s) clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
