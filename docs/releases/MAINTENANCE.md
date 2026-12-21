# Release Documentation Maintenance

**Last Updated**: December 21, 2026
**Version**: 2.0
**Maintainers**: Documentation Team

## Purpose

This document provides guidelines for maintaining the AITBC release documentation
structure, including how to add new release notes and supporting artifacts under
the topic-organized layout introduced by DOCS-RELEASES-TOPIC-REORG-1 (#2974).

## Current Structure

```
docs/releases/
  README.md              - annual release and history index
  STATUS.md              - annual release status and historical snapshots
  MAINTENANCE.md         - this file
  RELEASE_PREP.md        - annual release preparation checklist
  2026/
    README.md            - topic index + per-version -> topic-files index
    RELEASE-2026.md       - curated 2026 annual release notes
    MANIFEST.csv         - reorg accounting (old path -> new path, hashes)
    <topic>_release.log  - running per-topic history, versions as sections
    versions/<vX.Y>/     - supporting artifacts, byte-identical per version dir
```

The 14 topic files (`consensus`, `bridge`, `market`, `escrow`, `agent`,
`wallet`, `cli`, `deploy_ops`, `security`, `website`, `testing`,
`performance`, `docs_meta`, `general`) each hold every release's sections
for that subsystem as `## vX.Y.Z` groups, newest first. Version-level
material (overviews, verification summaries, breaking changes, migration
guides) lives in `general_release.log`.

Historical note: the pre-#2974 tree was version-organized (`vX.Y/`
directories of `*_change.log` + supporting files). It is preserved in git
history; `MANIFEST.csv` accounts for every file. The old `archive/`
subdirectory (v0.0.x–v0.4.x single-file releases) folded into
`2026/versions/`.

## Updating the annual release

1. Update the [annual notes](2026/RELEASE-2026.md) with user-visible changes,
   compatibility notes, and operational caveats confirmed for the cut.
2. Keep the [release index](README.md) and [status](STATUS.md) aligned with
   verified publication state. Do not mark an artifact published until it
   has been read back.
3. Follow the [cutover checklist](RELEASE_PREP.md) for the annotated tag
   and public export. Do not create a new version window in the archive.

Preserve existing topic logs, version headings, supporting artifacts, and
`MANIFEST.csv` as historical records. If documentation paths change,
regenerate `docs/MASTER_INDEX.md` with `python3 scripts/docs/gen_master_index.py`.

## Deprecation Notices

When features are deprecated:

1. Add a deprecation notice at the top of relevant documentation files
2. Include the version number when the deprecation occurred
3. Explain what replaced the deprecated feature
4. Provide migration guidance if applicable

## Documentation Standards

### File Naming

- Topic logs: `2026/<topic>_release.log` (snake_case, `_release.log` suffix)
- Supporting artifacts: `2026/versions/vX.Y/<original-filename>`
- Use descriptive names for extra topic files

### Markdown Formatting

- Topic logs are `.log` files but follow markdown conventions
- Use consistent heading levels: `## vX.Y.Z` version groups, `###` sections
- Include metadata at the top of files:

  ```markdown
  **Last Updated**: YYYY-MM-DD
  **Version**: X.Y
  **Status**: Planned/In Progress/Complete
  ```

- Use code blocks for commands and code examples
- Use tables for structured data

### Link References

- Use relative paths for internal links
- Links between `versions/` files keep the old `vX.Y/` relative shape
- Links to split release logs should target `2026/README.md#v<x.y.z>`
  (the per-version index) rather than a single topic file
- Test links after adding them

## Version References in Documentation

When referencing specific versions in documentation:

1. Prefer version-agnostic language when possible
2. When specific versions are necessary, explain why
3. Update version references when new releases are made
4. Consider using "latest" or "current" for user-facing documentation

## Maintenance Checklist

When adding a new release:

- [ ] Update annual notes and link to them from the release index.
- [ ] Confirm release status agrees with verified tag and release readbacks.
- [ ] Distinguish shipped changes from features that require activation.
- [ ] Preserve archival version anchors and topic logs.
- [ ] Check new relative links.

## Common Issues

### Issue: Dangling links after the reorg

**Symptom**: Links to `docs/releases/vX.Y/...` return 404

**Solution**: The old tree only exists in git history. Point links at
`docs/releases/2026/README.md#v<x.y.z>` (version index) for split logs, or
`docs/releases/2026/versions/vX.Y/<file>` for moved artifacts. The reorg's
`MANIFEST.csv` maps every old path to its new location.

### Issue: Release Index Out of Date

**Symptom**: New releases not listed in the indexes

**Solution**: Update the annual release link and status in the [release index](README.md).

## Contact

For questions about release documentation maintenance, contact the documentation team or refer to the main [Documentation Home](../README.md).

---

*Last Updated: December 21, 2026*
*Version: 2.0*
