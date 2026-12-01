#!/bin/sh
# verify-backup.sh — basic integrity check for the AUTONOMOUS repo.
# Checks: MANIFEST.sha256 (which lists every tracked file EXCEPT itself),
# the four core docs, and a clean working tree. This is a basic check only;
# see RECOVERY.md / PUBLIC-RELEASE-NOTES.md for the full verification list
# (clean clone, secret scan, sanitization review).
set -eu
cd "$(dirname "$0")/.."
test -f MANIFEST.sha256
sha256sum -c MANIFEST.sha256
for f in README.md AGENTS.md RECOVERY.md SECURITY.md; do test -f "$f"; done
test -z "$(git status --porcelain)"
if git ls-files | grep -qiE 'secrets\.env|\.env$|auth\.json|\.pem$'; then
  echo "FAIL: secret-named file tracked" >&2
  exit 1
fi
echo "verify-backup.sh: OK"
