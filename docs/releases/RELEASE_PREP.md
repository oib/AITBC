# AITBC 2026 Release Preparation Checklist

**Last updated**: December 21, 2026
**Freeze window**: Week of December 21, 2026
**Target public export**: December 30, 2026

The annual release is tracked in #4551. The freeze has been declared; the
release target is the canonical `main` tip captured at the cut, not the
previously verified preparation commit `92f826355b`.

## Verify the frozen commit

- [ ] Record the exact freeze-time `main` SHA.
- [ ] Confirm every commit in `92f826355b..tip` carries a Validator stamp;
  explicitly record any exceptions.
- [ ] On a clean checkout of the frozen SHA, run the full release gates:
  hooks, Ruff, mypy, pytest, and both Foundry and Hardhat suites where
  applicable. Record the results.
- [ ] Run `python3 scripts/ci/check-version-consistency.py` and confirm the
  canonical package, project, and CLI versions are `2026.0.0`. The removed
  README version badge is optional; a missing badge is a warning, not a
  failed check.
- [ ] Confirm the [annual notes](2026/RELEASE-2026.md) describe the shipped
  scope and keep historical development windows separate.

## Publish the canonical release

Legacy tags and release objects were retired before the freeze. No legacy
cleanup remains in this cutover.

- [ ] Create annotated `v2026.0.0` on the verified freeze-time SHA. Include
  the verification statement in the tag message.
- [ ] Push and read back the tag on canonical Gitea; confirm it is the only tag.
- [ ] Create and read back the single canonical `AITBC 2026` release object.

## Public export (December 30 target)

- [ ] Run the approved public export after verifying the canonical tag.
- [ ] Confirm export verification passes and the only GitHub tag is `v2026.0.0`.
- [ ] Publish the `AITBC 2026` GitHub Release after export and verify it is
  the sole release object on the public mirror.
- [ ] Record the frozen SHA, gate evidence, tag readbacks, export evidence,
  and release links in #4551.

## Non-goals

- Do not rewrite product git history for this cutover.
- Do not delete historical release notes merely because their tags are retired.
- Do not start a service restart wave for documentation/version metadata alone.
