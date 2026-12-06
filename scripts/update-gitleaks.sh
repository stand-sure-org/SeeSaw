#!/usr/bin/env bash
# Re-vendor gitleaks rules from a local gitleaks checkout at the wanted tag, then run tests.
#   scripts/update-gitleaks.sh /path/to/gitleaks
# Fetching the checkout is up to you (it is a download). Afterwards bump GITLEAKS_VERSION in
# src/seesaw/privacy/rules.py, the tag/commit in the vendor README, and the fixtures' scrubber
# version if it changed, and GITLEAKS_VERSION plus GITLEAKS_SHA256 in .github/workflows/
# merge-checks.yaml (the sha256 of gitleaks_<version>_linux_x64.tar.gz from that release).
set -euo pipefail

src="${1:?usage: $0 <gitleaks checkout>}"
here="$(cd "$(dirname "$0")/.." && pwd)"
dest="$here/src/seesaw/privacy/vendor/gitleaks"

test -f "$src/config/gitleaks.toml" || { echo "no config/gitleaks.toml in $src" >&2; exit 1; }
test -f "$src/LICENSE" || { echo "no LICENSE in $src" >&2; exit 1; }

cp "$src/config/gitleaks.toml" "$dest/gitleaks.toml"
cp "$src/LICENSE" "$dest/LICENSE"
echo "vendored from $(git -C "$src" describe --tags --always 2>/dev/null || echo unknown)" \
  "commit $(git -C "$src" rev-parse HEAD 2>/dev/null || echo unknown)"

cd "$here"
uv run pytest -q tests/privacy
uv run python scripts/gitleaks_crosscheck.py
