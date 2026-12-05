#!/bin/bash
# git-update-guard.sh — shared transport + provenance guards for the deploy
# path (setup.sh clone, update.sh pull, deploy.sh, ops sync/bootstrap).
#
# DEPLOY-FETCH-UNSIGNED-HTTP-1 (#4094): LAN nodes used to fetch/clone
# plaintext http://gitea remotes and merge FETCH_HEAD with no signature or
# tag check — a LAN MITM (or compromised forge) landed arbitrary code that
# update.sh then executed as root. Two guards live here:
#
#   aitbc_git_check_transport <url> [what]
#       Refuse http:// URLs unless AITBC_ALLOW_INSECURE_HTTP=1. Local paths,
#       ssh://, git://, https:// and file URLs pass.
#
#   aitbc_git_verify_range <repo> <old> <new> <label>
#   aitbc_git_verify_head  <repo> <rev> <label>
#       Verify commit signatures on the incoming commits. Mode via
#       AITBC_UPDATE_SIGVERIFY:
#         off     — skip entirely
#         warn    — default: warn on unsigned/untrusted commits, never block
#         require — fail if any incoming commit is unsigned or untrusted
#       Trust anchors: AITBC_ALLOWED_SIGNERS (ssh allowed_signers file) or
#       <this dir>/allowed-signers when present; openpgp signatures are
#       verified against the host gpg keyring as well.
#
# Sourced, not executed — safe under `set -u`.

aitbc_git_check_transport() {
    local url="$1" what="${2:-git remote}"
    case "$url" in
        http://*)
            if [ "${AITBC_ALLOW_INSECURE_HTTP:-0}" = "1" ]; then
                echo "WARNING: $what uses plaintext http ($url) — allowed by AITBC_ALLOW_INSECURE_HTTP=1" >&2
                return 0
            fi
            echo "ERROR: refusing plaintext-http $what: $url" >&2
            echo "       use an https:// URL, or set AITBC_ALLOW_INSECURE_HTTP=1 to override" >&2
            return 1
            ;;
    esac
    return 0
}

# _aitbc_git_verify_one <repo> <rev> <signers>
#   0 = signature verified, 2 = unsigned, 1 = signed but invalid/untrusted.
_aitbc_git_verify_one() {
    local repo="$1" rev="$2" signers="$3"
    # Signature presence lives in the commit object — %G? reports "N" for
    # ssh-signed commits when the checking repo lacks an allowedSignersFile,
    # so it cannot be used to detect "unsigned".
    if ! git -C "$repo" cat-file commit "$rev" 2>/dev/null | grep -q '^gpgsig '; then
        return 2
    fi
    # Signed: try the configured format first, then ssh sigs.
    if git -C "$repo" verify-commit "$rev" >/dev/null 2>&1; then
        return 0
    fi
    if [ -n "$signers" ] && [ -f "$signers" ] \
        && git -C "$repo" -c gpg.format=ssh \
            -c "gpg.ssh.allowedSignersFile=$signers" \
            verify-commit "$rev" >/dev/null 2>&1; then
        return 0
    fi
    return 1
}

_aitbc_git_signers_file() {
    if [ -n "${AITBC_ALLOWED_SIGNERS:-}" ]; then
        printf '%s' "$AITBC_ALLOWED_SIGNERS"
        return 0
    fi
    local guard_dir
    guard_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || return 1
    [ -f "$guard_dir/allowed-signers" ] && printf '%s' "$guard_dir/allowed-signers"
    return 0
}

# _aitbc_git_verify_commits <repo> <revs...> <label> — echoes diagnostics,
# returns 0 when every rev verified (or mode allows), 1 otherwise.
_aitbc_git_verify_commits() {
    local repo="$1" label="$2" mode="$3" signers="$4"
    shift 4
    local rev rc=0 unsigned=0 bad=0 total=0
    for rev in "$@"; do
        [ -z "$rev" ] && continue
        total=$((total + 1))
        _aitbc_git_verify_one "$repo" "$rev" "$signers"
        case $? in
            0) ;;
            2) unsigned=$((unsigned + 1)) ;;
            *) bad=$((bad + 1)) ;;
        esac
    done
    [ "$total" -eq 0 ] && return 0

    if [ "$unsigned" -gt 0 ] || [ "$bad" -gt 0 ]; then
        echo "WARNING: $label — $unsigned unsigned, $bad untrusted/invalid of $total incoming commit(s) (AITBC_UPDATE_SIGVERIFY=$mode)" >&2
        if [ -z "$signers" ] || [ ! -f "$signers" ]; then
            echo "WARNING: no allowed-signers truststore configured (AITBC_ALLOWED_SIGNERS / allowed-signers); ssh signature checks are inert" >&2
        fi
        [ "$mode" = "require" ] && rc=1
    fi
    return $rc
}

aitbc_git_verify_head() {
    local repo="$1" rev="$2" label="${3:-head}"
    local mode="${AITBC_UPDATE_SIGVERIFY:-warn}"
    [ "$mode" = "off" ] && return 0
    case "$mode" in warn|require) ;; *)
        echo "ERROR: AITBC_UPDATE_SIGVERIFY must be off|warn|require (got '$mode')" >&2
        return 1 ;;
    esac
    _aitbc_git_verify_commits "$repo" "$label" "$mode" "$(_aitbc_git_signers_file)" "$rev"
}

aitbc_git_verify_range() {
    local repo="$1" old="$2" new="$3" label="${4:-update}"
    local mode="${AITBC_UPDATE_SIGVERIFY:-warn}"
    [ "$mode" = "off" ] && return 0
    case "$mode" in warn|require) ;; *)
        echo "ERROR: AITBC_UPDATE_SIGVERIFY must be off|warn|require (got '$mode')" >&2
        return 1 ;;
    esac

    local revs
    if [ -n "$old" ] && git -C "$repo" rev-parse --verify --quiet "$old^{commit}" >/dev/null 2>&1; then
        revs=$(git -C "$repo" rev-list "$old..$new" 2>/dev/null || true)
    fi
    # No resolvable base (fresh clone, first pull): verify the head only.
    [ -z "${revs:-}" ] && revs="$new"
    # shellcheck disable=SC2086
    _aitbc_git_verify_commits "$repo" "$label" "$mode" "$(_aitbc_git_signers_file)" $revs
}
