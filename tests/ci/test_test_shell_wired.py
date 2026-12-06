"""#4273: `make test-shell` must stay wired into a gate.

The four hermetic shell regression tests were added by #1001 as "the caller
they were missing" — and then nothing called `test-shell` either: not a
`make ci` prerequisite, not a workflow step, not a hook. A target no gate
reaches is a test that cannot fail a build. These pins fail if the wiring
drifts again.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _makefile_ci_prereqs() -> str:
    prereqs = ""
    for line in (REPO_ROOT / "Makefile").read_text().splitlines():
        if line.startswith("ci:"):
            prereqs += line
    assert prereqs, "no `ci:` target found in Makefile"
    return prereqs


def test_test_shell_is_a_ci_prerequisite():
    assert "test-shell" in _makefile_ci_prereqs().split()


def test_test_shell_runs_in_both_workflows():
    # #4275: workflows run `make ci` as one step; test-shell is a ci:
    # prerequisite (pinned above), so `make ci` in each workflow is what
    # keeps the shell tests gated — an explicit `make test-shell` step is
    # now forbidden drift (see test_workflow_ci_parity.py).
    for wf in (".gitea/workflows/ci.yml", ".github/workflows/ci.yml"):
        text = (REPO_ROOT / wf).read_text()
        assert "run: make ci" in text, f"{wf} does not run the ci gate that includes test-shell"
