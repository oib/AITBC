# CI verification sources and the public mirror

This page records where CI and verification signals actually live, so an
operator reading the public tree does not misread absent checks as failures.

## Canonical vs mirror

The canonical repository is the operator's private forge (Gitea). The public
GitHub tree is a **rewritten-history export** of it — the two histories share
no merge-base, so the GitHub `main` is not a fast-forward of the canonical
branch and forge-side automation does not carry over.

## What "no CI status" means

- **Gitea Actions are operator-gated.** Whether pushes spawn pipeline runs is
  a forge setting the operator controls; a quiet pipeline is a policy choice,
  not a broken build.
- **The GitHub mirror may show no commit statuses at all.** Because the export
  rewrites history, statuses posted on the canonical forge never appear on
  the mirror. Absence of a green check on GitHub therefore says nothing about
  whether the code passed tests.

## Where release confidence actually comes from

1. **Independent verification on the canonical forge** — reviewed commits
   carry an explicit verification record before they are landed.
2. **Targeted test runs** — the suites covering the touched paths, run on a
   dev-tier host against the exact commit.
3. **The manual CI suite** — `scripts/ci/run-suite-manual.sh` runs the same
   gate set locally when forge Actions are off.
4. **Post-deploy fleet checks** — service freshness vs commit time, chain
   convergence, and alert state after rollout.

If your deployment policy requires a visible status on the public mirror,
enabling Actions (or an equivalent status publisher) on the export is an
operator decision — it is intentionally not part of the default export.
