#!/bin/sh
set -eu

# Shared check for restricted local-only tax data, databases, CSVs, and secrets.
# Usage:
#   check-restricted.sh --staged
#   check-restricted.sh --commit <oid> [ref-name]

mode="${1:-}"
target_oid="${2:-}"
target_ref="${3:-$target_oid}"

set -- \
    'data' \
    'data/**' \
    ':(icase,glob)**/*.sqlite' \
    ':(icase,glob)**/*.sqlite3' \
    ':(icase,glob)**/*.sqlite-*' \
    ':(icase,glob)**/*.db' \
    ':(icase,glob)**/*.bak' \
    ':(icase,glob)**/*.csv' \
    ':(icase,glob)**/.env' \
    ':(icase,glob)**/.env.*' \
    ':(icase,glob)**/credentials.json' \
    ':(icase,glob)**/secrets.json' \
    ':(exclude,icase,glob)examples/**/*.csv' \
    ':(exclude,icase,glob)**/.env.example'

case "$mode" in
    --staged)
        hits=$(git diff --cached --name-only --diff-filter=ACMR -- "$@")
        if [ -n "$hits" ]; then
            echo "ERROR: Commit aborted. Staged files match restricted patterns:" >&2
            printf '%s\n' "$hits" | sed 's/^/  /' >&2
            exit 1
        fi
        ;;
    --commit)
        if [ -z "$target_oid" ]; then
            echo "ERROR: missing commit oid" >&2
            exit 2
        fi
        hit=$(git log -n 1 --format=%H "$target_oid" -- "$@")
        if [ -n "$hit" ]; then
            echo "ERROR: Ref '$target_ref' contains restricted files (commit $hit); push aborted." >&2
            exit 1
        fi
        ;;
    *)
        echo "Usage: $0 --staged | --commit <oid> [ref]" >&2
        exit 2
        ;;
esac
