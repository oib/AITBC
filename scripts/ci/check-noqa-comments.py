#!/usr/bin/env python3
"""Ratchet: ``# noqa`` directives carry codes only — rationale lives above.

Convention (#4054): a noqa directive is ``# noqa: <codes>`` and nothing
else. Explanations move to a preceding comment line:

    # This startup failure is intentionally non-fatal.
    except Exception as e:  # noqa: BLE001

not:

    except Exception as e:  # noqa: BLE001 - non-fatal startup probe

This check tokenizes every tracked ``*.py`` file (so strings and
docstrings containing the literal text are ignored) and fails on:

- ``# noqa`` with no ``: <codes>`` — a bare noqa suppresses every rule.
- ``# noqa:`` with an empty or unparseable code list.
- Text after the code list (``- reason``, ``# reason``, ``(reason)`` …).
- Code tokens that are not ruff-shaped (``[A-Z]+[0-9]+``). The custom
  ratchet markers (``# ratchet: unawaited-async`` / ``# ratchet:
  fake-async``) are plain comments, not noqa directives — ruff warns
  ``Invalid # noqa directive`` on custom codes it does not know
  (#4270), so they moved out of the ``noqa:`` namespace entirely.
- A stand-alone ``# type: ignore[...]`` comment line (#4239): a type
  ignore only applies to the line it ends, so on a comment-only line
  it suppresses nothing — dead directive. Inline ignores on code
  lines are fine; when a directive must share a line with a noqa,
  the noqa goes last (``# type: ignore[x]  # noqa: E402``).

Usage: ``check-noqa-comments.py [file ...]`` (changed-file mode) or
``--all`` for the whole tree.
"""

from __future__ import annotations

import io
import re
import subprocess
import sys
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

_RUFF_CODE = r"[A-Z]+[0-9]+"
_CODE = _RUFF_CODE
# The whole directive, anchored: noqa-colon + codes separated by commas
# and/or whitespace, then nothing but trailing whitespace.
_VALID_RE = re.compile(rf"^#\s*noqa:\s*{_CODE}(?:[\s,]+{_CODE})*\s*$")
# A noqa directive may sit inside a longer comment (a type-ignore comment
# can carry one too); find the directive wherever it starts and validate
# to the end of the comment.
_NOQA_RE = re.compile(r"#\s*noqa\b")
# A type-ignore directive on a comment-only line is dead: it can only
# suppress errors on the line it ends, and that line is itself a
# comment (#4239 — NOQA-COMMENT-STD-1 stranded one this way).
_TYPE_IGNORE_RE = re.compile(r"#\s*type:\s*ignore\b")


def _iter_py_files(args: list[str]) -> list[Path]:
    if args:
        return [Path(a) for a in args]
    out = subprocess.run(["git", "ls-files", "*.py"], cwd=REPO_ROOT, capture_output=True, text=True, check=True).stdout.split()
    return [REPO_ROOT / rel for rel in out]


def check_file(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        findings = []
        for tok in tokens:
            if tok.type != tokenize.COMMENT:
                continue
            if _TYPE_IGNORE_RE.match(tok.string) and not tok.line[: tok.start[1]].strip():
                findings.append(
                    f"{path}:{tok.start[0]}: stand-alone type-ignore comment "
                    f"(dead directive — attach it to the line it must suppress): {tok.string.strip()}"
                )
            for m in _NOQA_RE.finditer(tok.string):
                directive = tok.string[m.start() :]
                if _VALID_RE.match(directive):
                    continue
                findings.append(f"{path}:{tok.start[0]}: {directive.strip()}")
        return findings
    except (OSError, tokenize.TokenError, SyntaxError, IndentationError) as e:
        return [f"{path}: could not tokenize ({e})"]


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--all"]
    files = _iter_py_files(args)
    findings: list[str] = []
    for path in files:
        findings.extend(check_file(path))
    if findings:
        print(
            "Malformed noqa directives / dead type-ignore comments — codes only on noqa; rationale and ignores belong on code lines:"
        )
        for f in findings:
            print(f"  {f}")
        print(f"\n{len(findings)} violation(s) in {len(files)} file(s) scanned.")
        return 1
    print(f"noqa-comments: {len(files)} file(s) clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
