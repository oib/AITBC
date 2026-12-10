# AITBC 2026 Release Preparation Checklist

**Last Updated**: December 10, 2026
**Target cutover**: December 30, 2026

This checklist replaces the retired per-minor-version preparation roadmap.
The 2026 end-state is one annual release, one canonical version, and one tag.

## Release identity

- [ ] `aitbc/_version.py` is `2026.0.0`
- [ ] `pyproject.toml` is `2026.0.0`
- [ ] `cli/aitbc_cli/__init__.py` is `2026.0.0`
- [ ] README badge reports `v2026.0.0`
- [ ] `python3 scripts/ci/check-version-consistency.py` passes

## Documentation

- [ ] `docs/releases/README.md` describes the annual-release model
- [ ] historical `v0.x` material is framed as archival development history
- [ ] no current-release document claims untagged historical `v0.x` rows are active release lines
- [ ] the consolidated AITBC 2026 notes summarize themes rather than attempting a per-commit changelog

## Tag cutover — operator-approved destructive step

- [ ] final release commit is verified and landed on canonical main
- [ ] annotated tag `v2026.0.0` is created on that commit and pushed to Gitea
- [ ] the exact legacy-tag inventory is refreshed immediately before deletion
- [ ] the operator explicitly approves deletion of that exact inventory
- [ ] every legacy tag is deleted from canonical Gitea, including non-version tags
- [ ] no tag deletion happens before `v2026.0.0` exists

## Final public export — December 30

- [ ] the final GitHub export is run after the canonical tag set is correct
- [ ] export verification is green
- [ ] GitHub tag readback is exactly `v2026.0.0`
- [ ] one GitHub Release object named `AITBC 2026` exists
- [ ] the issue ledger records canonical tag set, mirror tag set, export evidence, and release URL

## Non-goals

- Do not rewrite product git history for this cutover.
- Do not delete historical release notes merely because their tags are retired.
- Do not start a service restart wave for documentation/version metadata alone.
