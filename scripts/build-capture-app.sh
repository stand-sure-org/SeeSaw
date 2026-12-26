#!/usr/bin/env bash
# Build and sign the SeeSaw Capture app bundle (PLAN K9b; DESIGN 10). The OWNER runs this:
# it signs with the Developer ID whose SHA-1 hash is SEESAW_SIGN_IDENTITY (from the
# environment, else `fnox get SEESAW_SIGN_IDENTITY` where fnox.toml is: this checkout, or for
# a worktree without one, the main checkout; never printed).
#
#   scripts/build-capture-app.sh [--dry-run]
#
# Steps (S1, packaging/capture-spike/FINDINGS.md):
#   1. The bundle's requirements, pinned to uv.lock with hashes (what CI's pip-audit and
#      license check cover): `uv export --frozen --no-dev --no-emit-project` writes
#      packaging/capture/build/pinned/requirements.txt, `uv build --wheel` builds this
#      checkout's seesaw, and its line `seesaw @ file://<wheel> --hash=sha256:<hash>` is
#      added. pip's hash-checking mode is all or nothing (a source directory such as
#      `../..` cannot be hashed), so the project joins the hashed set as a wheel.
#   2. `briefcase create` (first time) or `briefcase update -r` in packaging/capture, with
#      `-C requires=["-r", <that file>]` and `-C requirement_installer_args=
#      ["--require-hashes"]`: Briefcase's one pip call installs exactly that file. Every
#      hash is checked, and a dependency missing from the file is an error, not a fresh
#      resolve. (These override the `requires` in packaging/capture/pyproject.toml.)
#   3. The installed set (app_packages/*.dist-info) must equal the file, name and version,
#      or the build stops before anything is signed.
#   4. `briefcase build`: renames the stub binary (Contents/MacOS/Stub) to the app's name,
#      which Info.plist's CFBundleExecutable names, and signs ad-hoc. `package` runs this
#      step only when the .app is missing, so after `create` it would sign a bundle whose
#      main executable is absent and codesign fails ("code object is not signed at all,
#      In subcomponent: .../Contents/MacOS/Stub"). The ad-hoc signature is replaced next.
#   5. `briefcase package -i <hash> --no-notarize -p zip`: signs the app in build/ in place
#      with hardened runtime, every nested Mach-O under the one Team ID. (`briefcase
#      build`/`run` always sign ad-hoc, so a TCC grant would not survive them: never
#      install or run an app they leave behind; here `package` always re-signs after.)
#   6. codesign --verify --deep --strict, and the identity, flags and designated requirement.
# Then: scripts/seesaw-agents.sh install --app "<printed path>" [--load]
# Notarisation (release only) is in FINDINGS.md; the local LaunchAgent does not need it.
# Tools come from PATH (uv, uvx, codesign, shasum), so tests can stub them.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PROJECT="$ROOT/packaging/capture"
APP="$PROJECT/build/capture/macos/app/SeeSaw Capture.app"
PINNED="$PROJECT/build/pinned"
REQ="$PINNED/requirements.txt"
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

die() {
  echo "build-capture-app: $*" >&2
  exit 1
}

run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf 'would run:'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

# name version, one per line: lower case, runs of - _ . as one - (PEP 503), sorted.
normalize() {
  awk '{ n = tolower($1); gsub(/[-_.]+/, "-", n); print n " " $2 }' | sort
}

# Where fnox finds this repo's secrets. fnox.toml is not in git, so a worktree has none of
# its own and uses the main checkout's.
fnox_dir() {
  local common
  if [ ! -f "$ROOT/fnox.toml" ] &&
    common=$(git -C "$ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) &&
    [ -f "${common%/*}/fnox.toml" ]; then
    echo "${common%/*}"
  else
    echo "$ROOT"
  fi
}

# Step 1. Writes $REQ; prints the seesaw wheel's version.
pin_requirements() {
  case "$PINNED" in *'"'* | *\\*) die "path not usable in a TOML string: $PINNED" ;; esac
  run rm -rf -- "$PINNED"
  run mkdir -p "$PINNED/wheel"
  run uv export --project "$ROOT" --frozen --no-dev --no-emit-project \
    --format requirements.txt -o "$REQ"
  run uv build --wheel --out-dir "$PINNED/wheel" "$ROOT"
  if [ "$DRY_RUN" = 1 ]; then
    echo "would add: seesaw @ file://$PINNED/wheel/seesaw-<version>-py3-none-any.whl --hash=sha256:<hash>"
    return 0
  fi
  local wheels=("$PINNED"/wheel/seesaw-*.whl) hash
  [ "${#wheels[@]}" = 1 ] && [ -f "${wheels[0]}" ] || die "expected one seesaw wheel in $PINNED/wheel"
  hash=$(shasum -a 256 "${wheels[0]}" | awk '{ print $1 }')
  [[ "$hash" =~ ^[0-9a-f]{64}$ ]] || die "could not hash ${wheels[0]}"
  printf 'seesaw @ file://%s --hash=sha256:%s\n' "${wheels[0]}" "$hash" >>"$REQ"
}

# Step 3. Every package in the bundle is in $REQ at its locked version, and nothing else.
# (All locked markers are sys_platform == 'darwin', so the whole file installs here.)
check_installed() {
  local pkgs="$APP/Contents/Resources/app_packages" expected actual d b
  expected=$(
    sed -nE 's/^([A-Za-z0-9][A-Za-z0-9._-]*)==([^ ;\\]+).*/\1 \2/p' "$REQ"
    for d in "$PINNED"/wheel/seesaw-*.whl; do
      b=${d##*/}
      b=${b#seesaw-}
      echo "seesaw ${b%%-*}"
    done
  )
  expected=$(normalize <<<"$expected")
  actual=$(
    for d in "$pkgs"/*.dist-info; do
      b=${d##*/}
      b=${b%.dist-info}
      echo "${b%-*} ${b##*-}"
    done
  )
  actual=$(normalize <<<"$actual")
  if [ "$expected" != "$actual" ]; then
    echo "build-capture-app: the bundle's packages differ from uv.lock:" >&2
    diff <(echo "$expected") <(echo "$actual") >&2 || true
    exit 1
  fi
}

if [ "$DRY_RUN" = 1 ]; then
  identity="<SEESAW_SIGN_IDENTITY>"
else
  identity=${SEESAW_SIGN_IDENTITY:-}
  if [ -z "$identity" ]; then
    identity=$(cd "$(fnox_dir)" && "$FNOX" get SEESAW_SIGN_IDENTITY) ||
      { echo "build-capture-app: set SEESAW_SIGN_IDENTITY or store it in fnox" >&2; exit 1; }
  fi
  # A SHA-1 hash, never a name: a name can match the same certificate once per keychain.
  if ! [[ "$identity" =~ ^[0-9A-Fa-f]{40}$ ]]; then
    echo "build-capture-app: SEESAW_SIGN_IDENTITY must be the 40-hex SHA-1 of the Developer ID" >&2
    exit 1
  fi
  # `security find-identity` prints upper case, and Briefcase compares the text.
  identity=$(tr 'a-f' 'A-F' <<<"$identity")
fi

pin_requirements
PINS=(
  -C "requires = [\"-r\", \"$REQ\"]"
  -C 'requirement_installer_args = ["--require-hashes"]'
)

cd "$PROJECT"
if [ -d "$APP" ]; then
  run "${BRIEFCASE[@]}" update macOS app --no-input -r "${PINS[@]}"
else
  run "${BRIEFCASE[@]}" create macOS app --no-input "${PINS[@]}"
fi
if [ "$DRY_RUN" = 0 ]; then
  check_installed
fi
run "${BRIEFCASE[@]}" build macOS app --no-input "${PINS[@]}"
run "${BRIEFCASE[@]}" package macOS app --no-input -i "$identity" --no-notarize -p zip "${PINS[@]}"

run codesign --verify --deep --strict --verbose=2 "$APP"
if [ "$DRY_RUN" = 0 ]; then
  codesign -dv --verbose=4 "$APP" 2>&1 | grep -E '^(Identifier|Authority|TeamIdentifier|CodeDirectory|Runtime Version)' || true
  codesign -d -r- "$APP" 2>&1 | grep designated || true
fi
echo
echo "Built: $APP"
echo "Next:  scripts/seesaw-agents.sh install --app \"$APP\" --load"
