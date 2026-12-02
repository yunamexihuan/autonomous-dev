#!/bin/sh
# pre-release-check.sh -- deterministic pre-release desensitization check.
#
# D-batch (2026-12-02 user decision): a public release must be certified
# by scanning the ACTUAL tree to be published, never by a MANIFEST check
# or a RELEASE-NOTES declaration alone. The check fails closed: any
# finding, or a missing/unreadable sensitive-values file, exits non-zero
# and the public push must stop.
#
# Usage:
#   pre-release-check.sh <public-tree-dir> <sensitive-values-file> [allowlist-file]
#
#   <sensitive-values-file>: one exact forbidden string per line
#     (real machine id, Drive folder ids, real emails, ...). It is
#     generated at sync time from the PRIVATE config, passed in from
#     outside the tree, and deleted after the check. It is never
#     committed anywhere, and its contents are NEVER printed: matches
#     are reported only as counts.
#   [allowlist-file]: exact fictional values that pattern scans must
#     ignore (e.g. the sk- test fixture). Defaults to the allowlist
#     next to this script. Lines are matched as exact strings.
#
# Evidence: the stdout log (check names + counts + PASS/FAIL) is the
# release evidence. No matched value is ever printed.
set -u

TREE=${1:-}
VALUES=${2:-}
ALLOWLIST=${3:-$(dirname "$0")/pre-release-allowlist.txt}

if [ -z "$TREE" ] || [ -z "$VALUES" ]; then
    echo "usage: pre-release-check.sh <public-tree-dir> <sensitive-values-file> [allowlist-file]" >&2
    exit 2
fi
if [ ! -d "$TREE" ]; then
    echo "FAIL: tree dir not found: $TREE" >&2
    exit 2
fi
if [ ! -r "$VALUES" ]; then
    # Fail closed: without the values file the check cannot verify that
    # known sensitive values were replaced.
    echo "FAIL: sensitive-values file missing or unreadable" >&2
    exit 2
fi

TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT INT TERM

fail=0

# 1. Exact forbidden values (from the private config). Count only.
exact_hits=0
while IFS= read -r val || [ -n "$val" ]; do
    case "$val" in
        ""|"#"*) continue ;;
    esac
    if grep -rIFq -- "$val" "$TREE" 2>/dev/null; then
        exact_hits=$((exact_hits + 1))
    fi
done < "$VALUES"
echo "check=exact-values hits=$exact_hits"
if [ "$exact_hits" -gt 0 ]; then
    echo "FAIL: $exact_hits forbidden value(s) present in the tree (values not shown)"
    fail=1
fi

# 2. Secret-shaped patterns, minus the allowlisted fictional values.
patterns='sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|Bearer [A-Za-z0-9._~+/-]{20,}'
if grep -rIEho -- "$patterns" "$TREE" \
        --exclude-dir=.git --exclude-dir=__pycache__ --exclude-dir=.venv --exclude-dir=node_modules \
        2>/dev/null > "$TMPD/pattern_matches.txt"; then
    :
fi
if [ -r "$ALLOWLIST" ]; then
    grep -vFf "$ALLOWLIST" "$TMPD/pattern_matches.txt" > "$TMPD/pattern_filtered.txt" 2>/dev/null || true
else
    cp "$TMPD/pattern_matches.txt" "$TMPD/pattern_filtered.txt"
fi
pattern_hits=$(grep -c . "$TMPD/pattern_filtered.txt" 2>/dev/null || echo 0)
pattern_hits=$(echo "$pattern_hits" | tr -d ' ')
echo "check=secret-patterns hits=$pattern_hits"
if [ "$pattern_hits" -gt 0 ]; then
    echo "FAIL: $pattern_hits secret-shaped match(es) in the tree (values not shown)"
    fail=1
fi

# 3. Known sensitive field: config.json ssk_machine_id must actually be
# the placeholder (checked against its real value, not a declaration).
if [ ! -f "$TREE/config.json" ]; then
    echo "FAIL: config.json missing from the tree"
    fail=1
else
    field_value=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('ssk_machine_id',''))" "$TREE/config.json" 2>/dev/null || echo "__UNREADABLE__")
    if [ "$field_value" = "YOUR_SSK_MACHINE_ID" ]; then
        echo "check=config-field ssk_machine_id=placeholder"
    else
        echo "FAIL: config.json ssk_machine_id is not the placeholder (value not shown)"
        fail=1
    fi
fi

if [ "$fail" -eq 0 ]; then
    echo "result=PASS"
    exit 0
else
    echo "result=FAIL"
    exit 1
fi
