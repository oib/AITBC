"""#4275: both CI workflows must run `make ci`, not a hand-picked subset.

The workflows used to invoke each gate as its own step, and the lists drifted
behind the Makefile: `.gitea` never ran critical-path-tests or noqa-comments,
`.github` also lacked coverage-ratchet, except-ratchet and test-collection.
A workflow green on a subset proves nothing about `make ci`. These pins fail
if a workflow goes back to enumerating gates by hand.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = (".gitea/workflows/ci.yml", ".github/workflows/ci.yml")


def test_both_workflows_run_make_ci():
    for wf in WORKFLOWS:
        text = (REPO_ROOT / wf).read_text()
        assert "run: make ci" in text, f"{wf} does not run the full `make ci` gate"


def test_no_workflow_steps_make_ci_prerequisites_by_hand():
    """A `run: make <target>` step for a `ci:` prerequisite reintroduces the
    drift this row removed — the step list must not enumerate gate targets."""
    import re

    makefile = (REPO_ROOT / "Makefile").read_text()
    prereqs = set()
    for line in makefile.splitlines():
        if line.startswith("ci:"):
            prereqs.update(line.split()[1:])
    assert prereqs, "no `ci:` prerequisites found"
    for wf in WORKFLOWS:
        for m in re.finditer(r"run: make (\S+)", (REPO_ROOT / wf).read_text()):
            assert m.group(1) not in prereqs, (
                f"{wf} runs `make {m.group(1)}` by hand — a ci: prerequisite; "
                "the workflow must run `make ci` so the lists cannot drift"
            )
