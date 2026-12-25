#!/bin/bash
# ============================================================================
# systemd-env.sh — EnvironmentFile-compatible KEY=VALUE reader/writer
# ----------------------------------------------------------------------------
# systemd EnvironmentFile= semantics differ from shell `source` in ways that
# have bitten deploy scripts: `source` executes the file (command substitution,
# globbing, `export` side effects, syntax errors on unquoted spaces and `#`),
# while systemd only parses KEY=VALUE lines. Values with spaces or an inline
# ` # comment` either broke the read or silently produced a different value —
# and an unparseable file degraded to a default instead of failing loudly.
#
# This helper implements the subset of EnvironmentFile parsing the deploy
# scripts need, as a subprocess so nothing it reads enters the caller's shell:
#
#   systemd-env.sh get    <file> <key>   print the value
#                                        rc 0 = found, 1 = absent, 2 = malformed
#   systemd-env.sh parse  <file>         print every valid KEY=VALUE line
#                                        rc 0 = ok, 2 = a malformed assignment was seen
#   systemd-env.sh append <file> <line>  append a line, writing a newline first
#                                        when the file's last byte is not one
#   systemd-env.sh remove <file> <key>   delete every assignment of the key,
#                                        writing through the existing inode so
#                                        ownership and mode survive (#5291)
#   systemd-env.sh set <file> <key> <v>  replace-or-append the key's assignment,
#                                        same write-through discipline (#5295)
#
# Parse rules (mirroring systemd's EnvironmentFile):
#   - blank lines and lines whose first non-blank char is '#' are skipped
#   - an optional leading 'export ' is dropped
#   - KEY matches [A-Za-z_][A-Za-z0-9_]*; whitespace around '=' is ignored
#   - a value wrapped in matching single or double quotes is unquoted
#     (unbalanced quotes are malformed)
#   - an unquoted value runs to end of line — '#' does NOT start a comment
#     (systemd keeps ' # comment' inside the value; only a line whose first
#     non-blank char is '#' is a comment). Comments belong on their own
#     lines. Surrounding whitespace is trimmed
#   - no variable expansion, no command execution, ever
# ============================================================================

set -euo pipefail

_SYSTEMD_ENV_KEY_RE='^[A-Za-z_][A-Za-z0-9_]*$'

# Read one logical line's KEY=VALUE. $1 = raw line.
# Prints "KEY=value" on stdout; rc 1 = not an assignment, rc 2 = malformed.
_systemd_env_parse_line() {
    local line="$1"

    # trim leading whitespace; skip blanks and comments
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "$line" || "$line" == \#* ]] && return 1

    # optional export prefix
    [[ "$line" == export[[:space:]]* ]] && line="${line#export}"

    # split at the first '='
    [[ "$line" == *=* ]] || return 1
    local key="${line%%=*}" value="${line#*=}"

    # trim whitespace around the key
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ "$key" =~ $_SYSTEMD_ENV_KEY_RE ]] || return 2

    # trim leading whitespace of the value
    value="${value#"${value%%[![:space:]]*}"}"

    if [[ "$value" == \"* || "$value" == \'* ]]; then
        # quoted: the closing quote must match the opener
        local q="${value:0:1}"
        if [[ ${#value} -ge 2 && "${value: -1}" == "$q" ]]; then
            value="${value:1:${#value}-2}"
        else
            return 2
        fi
    else
        # unquoted: the value runs to end of line. systemd does not strip
        # ' # comment' — it is part of the value, so we keep it too.
        # trim trailing whitespace
        value="${value%"${value##*[![:space:]]}"}"
    fi

    printf '%s=%s\n' "$key" "$value"
}

cmd_get() {
    local file="$1" want="$2" line parsed parsed_key
    [[ -f "$file" ]] || return 1
    local found=1 prc
    while IFS= read -r line || [[ -n "$line" ]]; do
        parsed=$(_systemd_env_parse_line "$line") && prc=0 || prc=$?
        [[ $prc -eq 2 ]] && return 2
        [[ $prc -ne 0 ]] && continue
        parsed_key="${parsed%%=*}"
        if [[ "$parsed_key" == "$want" ]]; then
            printf '%s\n' "${parsed#*=}"
            found=0
        fi
    done < "$file"
    return $found
}

cmd_parse() {
    local file="$1" line parsed rc=0 prc
    [[ -f "$file" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        parsed=$(_systemd_env_parse_line "$line") && prc=0 || prc=$?
        if [[ $prc -eq 0 ]]; then
            printf '%s\n' "$parsed"
        elif [[ $prc -eq 2 ]]; then
            rc=2
        fi
    done < "$file"
    return $rc
}

cmd_append() {
    local file="$1" line="$2"
    # The file's last byte must be a newline, or the appended line glues itself
    # onto the existing last line and corrupts both (seen in env appenders).
    if [[ -f "$file" && -s "$file" ]]; then
        local last_byte
        last_byte=$(tail -c 1 "$file" | od -An -tx1 | tr -d '[:space:]')
        [[ "$last_byte" != "0a" ]] && printf '\n' >> "$file"
    fi
    printf '%s\n' "$line" >> "$file"
}

cmd_remove() {
    local file="$1" key="$2"
    [[ -f "$file" ]] || return 0
    [[ "$key" =~ $_SYSTEMD_ENV_KEY_RE ]] || return 2
    local tmp rc=0
    tmp=$(mktemp) || return 1
    # Drop every line whose assignment head names the key (optional leading
    # whitespace, optional 'export ' prefix) — the same line-matching the
    # callers' sed -i rewrites used. Everything else is kept byte-for-byte,
    # malformed lines included: removing a key must not silently eat a line
    # the parser would have flagged.
    sed -E "/^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=/d" "$file" >"$tmp" || rc=$?
    if [[ $rc -eq 0 ]]; then
        # Write through the EXISTING inode instead of the sed -i temp+rename:
        # a rename replaces the file with the temp's fresh metadata, which
        # under sudo is root:root — the aitbc-owned env file becomes
        # unreadable to the very services it configures (#5291 crash-looped
        # node0's validator). The cat-through keeps owner, group, mode,
        # xattrs and hard links exactly as they were.
        cat "$tmp" >"$file" || rc=$?
    fi
    rm -f "$tmp"
    return $rc
}

cmd_set() {
    local file="$1" key="$2" value="$3"
    [[ "$key" =~ $_SYSTEMD_ENV_KEY_RE ]] || return 2
    # The assignment-rewrite shape the deploy scripts need, on the same
    # write-through discipline as remove (#5295): sed -i "s|^KEY=.*|...|"
    # is the identical temp+rename incident class — under sudo the aitbc-owned
    # mode-600 env file comes back root-owned and the services it configures
    # lose read access. The first matching assignment is replaced in place,
    # duplicate assignments of the key are dropped (a rewrite that turns two
    # lines into two identical lines helps nobody), and an absent key is
    # appended — the exact replace-or-append semantics of the grep-gated sed
    # sites this verb replaces. Everything else is kept byte-for-byte,
    # comments and malformed lines included.
    [[ -f "$file" ]] || { printf '%s=%s\n' "$key" "$value" >"$file"; return 0; }
    local tmp rc=0 written=0 line head
    tmp=$(mktemp) || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        # assignment head: optional whitespace, optional export prefix, key, optional whitespace, '='
        if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*= ]]; then
            if [[ $written -eq 0 ]]; then
                printf '%s=%s\n' "$key" "$value" >>"$tmp"
                written=1
            fi
        else
            printf '%s\n' "$line" >>"$tmp"
        fi
    done <"$file"
    if [[ $written -eq 0 ]]; then
        # absent — append. The copy loop above normalizes line endings as it
        # copies (printf always emits the newline), so a missing trailing
        # newline in the original is already healed in the temp and no
        # separator is needed here.
        printf '%s=%s\n' "$key" "$value" >>"$tmp"
    fi
    cat "$tmp" >"$file" || rc=$?
    rm -f "$tmp"
    return $rc
}

main() {
    local sub="${1:-}"
    case "$sub" in
        get)    cmd_get "$2" "$3" ;;
        parse)  cmd_parse "$2" ;;
        append) cmd_append "$2" "$3" ;;
        remove) cmd_remove "$2" "$3" ;;
        set)    cmd_set "$2" "$3" "$4" ;;
        *)
            echo "usage: $0 {get <file> <key>|parse <file>|append <file> <line>|remove <file> <key>|set <file> <key> <value>}" >&2
            return 2
            ;;
    esac
}

main "$@"
