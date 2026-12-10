#!/usr/bin/env bash
# Build and sign the SeeSaw Capture app bundle (PLAN K9b; DESIGN 10). The OWNER runs this:
# it signs with the Developer ID whose SHA-1 hash is SEESAW_SIGN_IDENTITY (from the
# environment, else `fnox get SEESAW_SIGN_IDENTITY`; never printed).
#
#   scripts/build-capture-app.sh [--dry-run]
#
# Steps (S1, packaging/capture-spike/FINDINGS.md):
#   1. `briefcase create` (first time) or `briefcase update -r` (refreshes the seesaw package
#      and its dependencies from this checkout) in packaging/capture.
#   2. `briefcase package -i <hash> --no-notarize -p zip`: signs the app in build/ in place
#      with hardened runtime, every nested Mach-O under the one Team ID. (`briefcase
#      build`/`run` always sign ad-hoc, so a TCC grant would not survive them: never use
#      them for an app that holds a grant.)
#   3. codesign --verify --deep --strict, and the identity, flags and designated requirement.
# Then: scripts/seesaw-agents.sh install --app "<printed path>" [--load]
# Notarisation (release only) is in FINDINGS.md; the local LaunchAgent does not need it.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT="$ROOT/packaging/capture"
APP="$PROJECT/build/capture/macos/app/SeeSaw Capture.app"
BRIEFCASE=(uvx --python 3.13 --from briefcase==0.4.7 briefcase)
FNOX=${SEESAW_FNOX:-/opt/homebrew/bin/fnox}
DRY_RUN=0

case "${1:-}" in
  "") ;;
  --dry-run) DRY_RUN=1 ;;
  *)
    echo "usage: $0 [--dry-run]" >&2
    exit 2
    ;;
esac

run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf 'would run:'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

if [ "$DRY_RUN" = 1 ]; then
  identity="<SEESAW_SIGN_IDENTITY>"
else
  identity=${SEESAW_SIGN_IDENTITY:-}
  if [ -z "$identity" ]; then
    identity=$(cd / && "$FNOX" get SEESAW_SIGN_IDENTITY) ||
      { echo "build-capture-app: set SEESAW_SIGN_IDENTITY or store it in fnox" >&2; exit 1; }
  fi
  # A SHA-1 hash, never a name: a name can match the same certificate once per keychain.
  if ! [[ "$identity" =~ ^[0-9A-Fa-f]{40}$ ]]; then
    echo "build-capture-app: SEESAW_SIGN_IDENTITY must be the 40-hex SHA-1 of the Developer ID" >&2
    exit 1
  fi
fi

cd "$PROJECT"
if [ -d "$APP" ]; then
  run "${BRIEFCASE[@]}" update macOS app --no-input -r
else
  run "${BRIEFCASE[@]}" create macOS app --no-input
fi
run "${BRIEFCASE[@]}" package macOS app --no-input -i "$identity" --no-notarize -p zip

run codesign --verify --deep --strict --verbose=2 "$APP"
if [ "$DRY_RUN" = 0 ]; then
  codesign -dv --verbose=4 "$APP" 2>&1 | grep -E '^(Identifier|Authority|TeamIdentifier|CodeDirectory|Runtime Version)' || true
  codesign -d -r- "$APP" 2>&1 | grep designated || true
fi
echo
echo "Built: $APP"
echo "Next:  scripts/seesaw-agents.sh install --app \"$APP\" --load"
