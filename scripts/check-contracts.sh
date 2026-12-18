#!/bin/sh
# Export the live binary's native contracts and diff them against the bundled
# set. This is the required validation step before supporting a new minor
# series: exit 0 means the surfaces are identical, exit 1 means drift (the
# diff is printed) or missing bundled contracts, exit 2 means usage error.
#
# Usage: scripts/check-contracts.sh [--compat] <polytoken-binary> [contracts-dir]
set -eu

compat_only=0
if [ "${1:-}" = "--compat" ]; then
    compat_only=1
    shift
fi

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ] || [ "$#" -lt 1 ]; then
    echo "Usage: scripts/check-contracts.sh [--compat] <polytoken-binary> [contracts-dir]" >&2
    exit 2
fi

binary=$1
dir=${2:-}
repo_root="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
version=$("$binary" --version | awk '{print $2}')
if [ -z "$dir" ]; then
    dir="$repo_root/contracts/$version"
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
"$binary" print commands > "$tmp/commands.json"
"$binary" print openapi > "$tmp/openapi.json"
"$binary" print event-schema > "$tmp/event-schema.json"
"$binary" print sync-event-schema > "$tmp/sync-event-schema.json"

if [ "$compat_only" -eq 1 ]; then
    PYTHONPATH="$repo_root/src${PYTHONPATH:+:$PYTHONPATH}" python3 -m polytoken_discord.contracts \
        "$tmp/commands.json" "$tmp/openapi.json"
    exit $?
fi

if [ ! -d "$dir" ]; then
    echo "No bundled contracts for $version (expected $dir)." >&2
    echo "Review the exports in $tmp; if the diff against the previous series" >&2
    echo "is additive-only, copy them to $dir and add series $(echo "$version" | cut -d. -f1-2) to SUPPORTED_CONTRACT_SERIES." >&2
    exit 1
fi

status=0
for name in commands openapi event-schema sync-event-schema; do
    if ! diff -u "$dir/$name.json" "$tmp/$name.json" > "$tmp/$name.diff"; then
        echo "Contract drift in $name between $dir and binary $version:"
        head -40 "$tmp/$name.diff"
        status=1
    fi
done

if [ "$status" -eq 0 ]; then
    echo "Contracts for $version match the bundled exports."
fi
exit $status
