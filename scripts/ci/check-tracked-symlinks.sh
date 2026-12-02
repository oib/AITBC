#!/bin/bash
# Self-referential-symlink ratchet (#3812).
#
# A tracked symlink whose target is an absolute path ending in the link's own
# repo-relative path (e.g. contracts/node_modules -> /opt/aitbc/contracts/node_modules)
# is a time bomb: on the canonical /opt/aitbc checkout it resolves to itself
# (ELOOP), and on every other checkout it dangles into a machine-specific path.
# One such blob (merge ca8035e672, verify-3532 respin) sat latent on stacked
# branches for ~4h, then detonated fleet-wide when merge 4ec5a97c84 fast-forwarded
# all six checkouts at once — hardhat dead until manual repair.
#
# This check scans every tracked symlink (git ls-files mode 120000) and fails on
# any whose blob target has that self-referential shape, minus the known
# offenders in scripts/ci/symlink-baseline.txt. Same baseline+delta mechanism as
# check-c901-ratchet.sh: the existing entry stays visible until it is untracked,
# but no NEW self-referential symlink can land — including via merge commits,
# which bypass pre-commit hooks (hence pre-push, not pre-commit).
#
# Regenerate the baseline after removing a flagged entry:
#   scripts/ci/check-tracked-symlinks.sh --update
set -euo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"
BASELINE="scripts/ci/symlink-baseline.txt"

update=0
[ "${1:-}" = "--update" ] && update=1

current="$(mktemp)"
trap 'rm -f "$current"' EXIT

# Emit "<repo-path>" for every tracked symlink that resolves to itself:
#   - absolute target: after lexical normalization (real normpath: collapses
#     //, resolves . and .., strips trailing /) the target ends with the
#     link's own repo path under some absolute prefix — the incident shape
#     (/opt/aitbc/contracts/node_modules for link contracts/node_modules).
#     Checkout-root independent: any deploy root ending in the link path is
#     self-referential on that host.
#   - relative target: resolved against the link's own directory and
#     compared to the link path — catches `x -> ./x` / `x -> y/../x` style
#     direct self-loops without flagging `x -> a/b/x` (which resolves to
#     a/b/a/b/x, not the link).
git ls-files -s -z | while IFS= read -r -d '' entry; do
  mode="${entry%% *}"
  [ "$mode" = "120000" ] || continue
  # entry: "120000 <sha> <stage>\t<path>"
  path="${entry#*$'\t'}"
  sha="$(printf '%s' "$entry" | awk '{print $2}')"
  target="$(git cat-file -p "$sha")"
  [ -n "$target" ] || continue
  case "$target" in
    /*)
      norm="$(realpath -m -- "$target" 2>/dev/null)" || continue
      case "$norm" in
        *"/$path") printf '%s\n' "$path" ;;
      esac
      ;;
    *)
      dir="$(dirname -- "$path")"
      resolved="$(realpath -m --relative-to="$REPO_ROOT" "$REPO_ROOT/$dir/$target" 2>/dev/null)" || continue
      [ "$resolved" = "$path" ] && printf '%s\n' "$path"
      ;;
  esac
done | sort -u > "$current"

if [ "$update" = "1" ]; then
  cp "$current" "$BASELINE"
  echo "symlink baseline updated: $(wc -l < "$BASELINE") entr(ies)"
  exit 0
fi

if [ ! -f "$BASELINE" ]; then
  echo "missing $BASELINE — run scripts/ci/check-tracked-symlinks.sh --update" >&2
  exit 1
fi

new="$(comm -23 "$current" <(sort -u "$BASELINE"))"
if [ -n "$new" ]; then
  echo "Self-referential tracked symlink(s) — these resolve to themselves on the" >&2
  echo "canonical /opt/aitbc checkout (ELOOP; caused #3812 fleet-wide hardhat outage):" >&2
  printf '%s\n' "$new" | sed 's/^/  /' >&2
  echo "Fix: remove the symlink from tracking (git rm --cached <path>) or point it" >&2
  echo "at a real relative target. Baseline: scripts/ci/symlink-baseline.txt" >&2
  exit 1
fi
echo "tracked-symlink check OK ($(wc -l < "$current") flagged, all baselined)"
