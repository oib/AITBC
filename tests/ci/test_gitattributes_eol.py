"""Pin the line-ending rules in .gitattributes (#4278).

The file's header describes a real incident — a Windows checkout writing CRLF
into .sh files broke `#!/bin/bash` shebangs — but the merge-driver comment used
to cite a pinning test (`tests/tooling/test-gitattributes-eol.sh`) that never
existed in this tree. These checks assert the EOL attributes via
`git check-attr`, which reads .gitattributes without touching the worktree.
"""

import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _attr(path: str, *names: str) -> dict[str, str]:
    out = subprocess.run(
        ["git", "check-attr", *names, "--", path],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    # "path: name: value" per line
    return {line.split(": ")[1]: line.rsplit(": ", 1)[1] for line in out.splitlines()}


def test_shell_scripts_check_out_lf():
    attrs = _attr("scripts/deployment/setup.sh", "text", "eol")
    # *.sh text eol=lf — text reports "set" (not "auto") for the explicit rule
    assert attrs["eol"] == "lf"
    assert attrs["text"] == "set"


def test_generic_text_files_check_out_lf():
    attrs = _attr("Makefile", "eol")
    assert attrs["eol"] == "lf"


def test_dead_merge_union_rule_stays_gone():
    # #4278: the rule targeted a file absent from the tree; re-adding it
    # without the file and its test re-creates the empty promise.
    attrs = _attr("docs/sop/ORCHESTRATOR_SOP_CHANGELOG.md", "merge")
    assert attrs["merge"] == "unspecified"
