#!/usr/bin/env bash
# Install, uninstall or show the SeeSaw LaunchAgents (PLAN K9b). The OWNER runs this.
#
#   scripts/seesaw-agents.sh install [--load] [--app PATH] [--enable-capture-autostart]
#                                    [--no-second-opinion] [--fnox PATH]
#                                    [--llama-server PATH] [--dry-run]
#   scripts/seesaw-agents.sh uninstall [--dry-run]
#   scripts/seesaw-agents.sh status
#
# install (idempotent; running it again is also the upgrade):
#   1. ~/Library/Application Support/SeeSaw and ~/Library/Logs/SeeSaw, mode 700.
#   2. The gate's own venv, ~/Library/Application Support/SeeSaw/venv, from uv.lock
#      (`uv export --frozen`, hashes required), plus this checkout's seesaw (no deps), on a
#      uv-managed Python 3.13 (`--managed-python`). A venv on any other interpreter (its
#      pyvenv.cfg `home` outside `uv python dir`) is recreated with `--clear`; a loaded gate
#      is booted out first, so without --load install refuses up front (exit 2).
#      Then `seesaw sidecar fetch`: the pinned model for the gate's second opinion (168 MB,
#      once; ~/Library/Application Support/SeeSaw/models). If that fails, or a first install
#      finds no llama-server, the rest is still installed and the script exits 1: with no
#      sidecar installed before, the second opinion stays off; an installed one keeps its
#      model.
#   3. With --app: replace ~/Applications/SeeSaw Capture.app with the signed capture bundle
#      (scripts/build-capture-app.sh); without it, that bundle must already be there. TCC
#      grants follow the signature, not the path or the hash. The replacement:
#        a. codesign --verify the source, copy it to "<dest>.new" beside the old app, and
#           verify the copy;
#        b. if capture is loaded, `launchctl bootout` it now: it imports lazily from its
#           bundle, so it must not run while the bundle changes. Only --load starts it
#           again, so --app without --load refuses up front (exit 2, nothing changed)
#           while capture is loaded;
#        c. rename the old app to "<dest>.old", rename "<dest>.new" to the destination,
#           and remove "<dest>.old".
#      A failure or a signal between the two renames puts "<dest>.old" back, and the next
#      install recovers one left by a kill, so the destination always holds a whole app.
#   4. capture.toml (mode 600, defaults, crops off) via `seesaw init-config`, only if missing.
#   5. The plists (sidecar, gate, capture) rendered from packaging/launchd/ into
#      ~/Library/LaunchAgents. Capture has no RunAtLoad and no KeepAlive (E1 pending) unless
#      --enable-capture-autostart. The gate asks for second opinions (`shadow`) only if the
#      sidecar is installed.
#      --no-second-opinion installs no sidecar, and stops and removes an earlier one; since
#      a loaded gate keeps asking until it is reloaded, that needs --load while the sidecar
#      is loaded (exit 2, nothing changed).
#   6. Only with --load: for each agent, `launchctl bootout` (if still loaded) and wait until
#      launchd has removed it (else bootstrap fails with 5), then
#      `bootstrap`. Without --load nothing is (re)loaded: a loaded agent keeps its old
#      definition (and step 3b never runs: see its refusal).
#
# uninstall: bootout the agents and remove their plists. The app, the venv, the model,
# capture.toml and the logs stay (listed at the end).
#
# pyxis (packaging/pyxis/*.pyxis.toml) can own a plist instead: it wraps gate and sidecar in a
# signed launcher app, names the capture bundle, and locks the plist (chflags uchg). A plist
# with AssociatedBundleIdentifiers is pyxis's: install never writes it (options that would
# change it, such as --enable-capture-autostart, go in its manifest: install refuses them,
# exit 2), but --load still boots it out and in again, so the agent runs the new venv or app. Removing one (uninstall,
# --no-second-opinion) refuses up front (exit 2, nothing changed): `pyxis uninstall` first.
#
# --dry-run prints every command that would change something, and changes nothing.
# Tools come from PATH (launchctl, uv, ditto, codesign, mv, plutil), so tests can stub them.
set -euo pipefail
shopt -u patsub_replacement 2>/dev/null || true # bash 5.2: & in a replacement stays literal

GATE_LABEL=com.standsure.seesaw.gate
CAPTURE_LABEL=com.standsure.seesaw.capture
SIDECAR_LABEL=com.standsure.seesaw.sidecar
APP_NAME="SeeSaw Capture"

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
LAUNCHD_SRC="$ROOT/packaging/launchd"
PYXIS_SRC="$ROOT/packaging/pyxis"
SUPPORT="$HOME/Library/Application Support/SeeSaw"
LOG_DIR="$HOME/Library/Logs/SeeSaw"
VENV="$SUPPORT/venv"
SEESAW="$VENV/bin/seesaw"
AGENTS="$HOME/Library/LaunchAgents"
APP_DEST="$HOME/Applications/$APP_NAME.app"
APP_NEW="$APP_DEST.new" # siblings: same directory, so each swap step is one rename
APP_OLD="$APP_DEST.old"
CAPTURE_EXE="$APP_DEST/Contents/MacOS/$APP_NAME"
DOMAIN="gui/$(id -u)"

DRY_RUN=0
LOAD=0
AUTOSTART=0
APP_SRC=""
FNOX=/opt/homebrew/bin/fnox
LLAMA_SERVER=/opt/homebrew/bin/llama-server
SECOND_OPINION=1
SIDECAR_PROBLEM="" # why the model could not be set up; the install then exits 1
STAGING=""
SWAPPING=0
STOPPED=" " # labels booted out earlier in this install, space-separated
VENV_RECREATE=0

die() {
  echo "seesaw-agents: $*" >&2
  exit 1
}

# Run a command that changes something, or print it under --dry-run.
run() {
  if [ "$DRY_RUN" = 1 ]; then
    printf 'would run:'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

usage() {
  sed -n '2,9p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 2
}

# A value that goes into a plist must need no XML escaping.
xml_safe() {
  case "$1" in
    *'&'* | *'<'* | *'>'* | *'"'*) die "path not usable in a plist (has & < > or \"): $1" ;;
  esac
}

# render TEMPLATE OUT: substitute the placeholders; capture's AUTOSTART line and the gate's
# SECOND_OPINION line each become their fragment or nothing.
render() {
  local template="$1" out="$2" autostart="" second="" text
  if [ "$AUTOSTART" = 1 ]; then
    autostart="$LAUNCHD_SRC/capture-autostart.fragment.xml"
  fi
  if [ "$SECOND_OPINION" = 1 ]; then
    second="$LAUNCHD_SRC/gate-second-opinion.fragment.xml"
  fi
  text=$(awk -v autostart="$autostart" -v second="$second" '
    function insert(frag) {
      if (frag != "") { while ((getline line < frag) > 0) print line }
    }
    $0 == "@AUTOSTART@" { insert(autostart); next }
    $0 == "@SECOND_OPINION@" { insert(second); next }
    { print }' "$template")
  text=${text//@FNOX@/$FNOX}
  text=${text//@SEESAW@/$SEESAW}
  text=${text//@LLAMA_SERVER@/$LLAMA_SERVER}
  text=${text//@LOG_DIR@/$LOG_DIR}
  text=${text//@CAPTURE_EXE@/$CAPTURE_EXE}
  if grep -Eq '@[A-Z_]+@' <<<"$text"; then
    die "placeholder left in $template"
  fi
  printf '%s\n' "$text" >"$out"
}

is_loaded() {
  launchctl print "$DOMAIN/$1" >/dev/null 2>&1
}

private_dir() {
  run mkdir -p "$1"
  run chmod 700 "$1"
}

# True if the gate venv exists on an interpreter uv does not manage (its pyvenv.cfg `home` is
# not under `uv python dir`), such as a Homebrew or conda Python that can be upgraded or
# removed under it. uv's managed 3.13 is linked by minor version, so patch upgrades keep a
# venv on it working.
venv_needs_recreate() {
  local cfg="$VENV/pyvenv.cfg" home managed
  [ -f "$cfg" ] || return 1
  home=$(sed -n 's/^home[[:space:]]*=[[:space:]]*//p' "$cfg" | head -n 1)
  # Separate from `local` (which would hide the exit status). An empty $managed would make
  # the pattern "/*", matching every home: a venv on any Python would be kept silently.
  if ! managed=$(uv python dir) || [ -z "$managed" ]; then
    die "uv python dir failed; cannot check the gate venv's interpreter"
  fi
  case "$home" in "$managed"/*) return 1 ;; esac
  return 0
}

stopped() {
  case "$STOPPED" in *" $1 "*) return 0 ;; esac
  return 1
}

# launchd removes a job after `bootout` returns, and bootstrapping it before then fails with
# "5: Input/output error". So every bootout waits until the job is gone, whatever it exits with: 0.2 s steps, 50 by
# default (SEESAW_AGENTS_UNLOAD_TRIES, for tests).
bootout() {
  # Its exit code is not the verdict (36: still in progress; 3: already gone); the wait is.
  local code=0
  run launchctl bootout "$DOMAIN/$1" || code=$?
  [ "$DRY_RUN" = 1 ] && return 0
  if [ "$code" != 0 ]; then
    echo "seesaw-agents: launchctl bootout $1 exited $code; waiting for launchd" >&2
  fi
  local tries="${SEESAW_AGENTS_UNLOAD_TRIES:-50}"
  while is_loaded "$1"; do
    tries=$((tries - 1))
    [ "$tries" -gt 0 ] || die "$1 is still loaded after launchctl bootout; try again in a moment"
    sleep 0.2
  done
}

stop_agent() {
  bootout "$1"
  STOPPED="$STOPPED$1 "
}

install_venv() {
  local req="$STAGING/requirements.txt"
  (cd "$ROOT" && uv export --frozen --no-dev --no-emit-project --format requirements.txt -o "$req" >/dev/null)
  if [ "$VENV_RECREATE" = 1 ]; then
    # --clear deletes site-packages under a running gate: stop it first (only reached
    # with --load, or with the gate unloaded; see refuse_unsafe_stops).
    if is_loaded "$GATE_LABEL"; then
      stop_agent "$GATE_LABEL"
    fi
    run uv venv --clear --managed-python --python 3.13 "$VENV"
  else
    run uv venv --allow-existing --managed-python --python 3.13 "$VENV"
  fi
  run uv pip install --python "$VENV/bin/python" --require-hashes -r "$req"
  run uv pip install --python "$VENV/bin/python" --no-deps --reinstall-package seesaw "$ROOT"
}

# The second opinion is optional: a failed download (offline, or a file that is not the pinned
# one) must not stop the rest, least of all after install_venv stopped the gate.
fetch_model() {
  [ "$SECOND_OPINION" = 1 ] || return 0
  if ! run "$SEESAW" sidecar fetch; then
    SIDECAR_PROBLEM="the model was not fetched"
    [ -e "$AGENTS/$SIDECAR_LABEL.plist" ] || SECOND_OPINION=0
  fi
}

# True if pyxis wrote this plist (it marks every one with AssociatedBundleIdentifiers).
pyxis_owned() {
  [ -f "$AGENTS/$1.plist" ] && grep -q AssociatedBundleIdentifiers "$AGENTS/$1.plist"
}

pyxis_manifest() {
  echo "$PYXIS_SRC/seesaw-${1##*.}.pyxis.toml"
}

# Refuse (exit 2) before anything changes if pyxis owns any of these labels' plists.
refuse_pyxis_owned() {
  local label owned=""
  for label in "$@"; do
    if pyxis_owned "$label"; then owned="$owned $label"; fi
  done
  [ -n "$owned" ] || return 0
  echo "seesaw-agents: pyxis owns the plist of:$owned; this would remove it. Take it out" >&2
  echo "  with pyxis first, from ~/services/pyxis:" >&2
  for label in $owned; do
    echo "  deno task pyxis uninstall $(printf '%q' "$(pyxis_manifest "$label")") --restore" >&2
  done
  exit 2
}

# An owned plist as XML, and for a pyxis launcher its app's Info.plist too (CygnusLaunch
# holds the arguments). plutil converts, so a binary plist reads the same.
plist_xml() {
  plutil -convert xml1 -o - -- "$1" 2>/dev/null || die "$1: not a plist plutil can read"
}

owned_text() {
  local plist="$AGENTS/$1.plist" text program info
  text=$(plist_xml "$plist")
  printf '%s\n' "$text"
  # No Program (a hand-edited plist): not a launcher, so the plist alone is compared.
  program=$(grep -A1 '<key>Program</key>' <<<"$text" | sed -n 's:.*<string>\(.*\)</string>.*:\1:p' || true)
  case "$program" in
  */Contents/MacOS/cygnus-launcher)
    info="${program%/MacOS/cygnus-launcher}/Info.plist"
    [ -f "$info" ] || die "$1: its pyxis launcher app has no Info.plist ($info); reinstall it with pyxis"
    plist_xml "$info"
    ;;
  esac
}

# An option that would change a plist pyxis owns is never ignored: refuse (exit 2) up front
# and name the manifest field to change instead.
refuse_owned_drift() {
  local problems="" text asks=0
  if pyxis_owned "$GATE_LABEL"; then
    text=$(owned_text "$GATE_LABEL")
    if grep -q SEESAW_GATE_SECOND_OPINION <<<"$text"; then asks=1; fi
    if [ "$SECOND_OPINION" = 0 ] && [ "$asks" = 1 ]; then
      problems="$problems  --no-second-opinion: remove SEESAW_GATE_SECOND_OPINION from [launchd.environment] in $(pyxis_manifest "$GATE_LABEL")\n"
    elif [ "$SECOND_OPINION" = 1 ] && [ "$asks" = 0 ]; then
      problems="$problems  the second opinion is on, but the gate does not ask: add SEESAW_GATE_SECOND_OPINION = \"shadow\" to [launchd.environment] in $(pyxis_manifest "$GATE_LABEL"), or pass --no-second-opinion\n"
    fi
    if ! grep -qF "<string>$FNOX</string>" <<<"$text"; then
      problems="$problems  --fnox $FNOX: set it in [app] arguments in $(pyxis_manifest "$GATE_LABEL")\n"
    fi
  fi
  if [ "$SECOND_OPINION" = 1 ] && pyxis_owned "$SIDECAR_LABEL"; then
    text=$(owned_text "$SIDECAR_LABEL")
    if ! grep -qF "<string>$LLAMA_SERVER</string>" <<<"$text"; then
      problems="$problems  --llama-server $LLAMA_SERVER: set it in [app] arguments in $(pyxis_manifest "$SIDECAR_LABEL")\n"
    fi
  fi
  if pyxis_owned "$CAPTURE_LABEL"; then
    local has=0
    text=$(plist_xml "$AGENTS/$CAPTURE_LABEL.plist")
    if grep -q '<true/>' <<<"$(grep -A1 '<key>RunAtLoad</key>' <<<"$text")"; then has=1; fi
    if [ "$AUTOSTART" != "$has" ]; then
      problems="$problems  capture autostart: run_at_load and keep_alive in $(pyxis_manifest "$CAPTURE_LABEL") say $([ "$has" = 1 ] && echo on || echo off); pass --enable-capture-autostart only if on\n"
    fi
  fi
  [ -n "$problems" ] || return 0
  echo "seesaw-agents: these options would change plists pyxis owns, which install never writes:" >&2
  printf '%b' "$problems" >&2
  echo "  Change the manifest, then pyxis install it (claude.pyxis, with the owner's OK)." >&2
  exit 2
}

# bootout (if loaded) and remove the plist.
remove_agent() {
  if is_loaded "$1"; then
    bootout "$1"
  fi
  if [ -e "$AGENTS/$1.plist" ]; then
    run rm -f -- "$AGENTS/$1.plist"
  fi
}

# The old app set aside during a swap; if the destination is missing, it goes back.
restore_app() {
  if [ ! -e "$APP_DEST" ] && [ -e "$APP_OLD" ]; then
    run mv -- "$APP_OLD" "$APP_DEST"
  fi
}

# Step 3. Every change to the destination is a rename within ~/Applications.
install_app() {
  restore_app # a swap a kill interrupted
  [ ! -e "$APP_OLD" ] || run rm -rf -- "$APP_OLD"
  if [ -z "$APP_SRC" ]; then
    [ -x "$CAPTURE_EXE" ] || [ "$DRY_RUN" = 1 ] ||
      die "no capture app at $APP_DEST: build it (scripts/build-capture-app.sh), then pass --app"
    return 0
  fi
  [ -d "$APP_SRC" ] || die "--app: not a directory: $APP_SRC"
  case "$APP_SRC" in *.app | *.app/) ;; *) die "--app must be a .app bundle" ;; esac
  codesign --verify --deep --strict "$APP_SRC" || die "--app: codesign --verify failed"
  run mkdir -p "$HOME/Applications"
  [ ! -e "$APP_NEW" ] || run rm -rf -- "$APP_NEW"
  run ditto "$APP_SRC" "$APP_NEW"
  if ! run codesign --verify --deep --strict "$APP_NEW"; then
    run rm -rf -- "$APP_NEW"
    die "--app: the copy at $APP_NEW failed codesign --verify; nothing replaced"
  fi
  if is_loaded "$CAPTURE_LABEL"; then
    stop_agent "$CAPTURE_LABEL"
  fi
  local had_old=0
  SWAPPING=1 # from here until the new app is in place, the EXIT trap runs restore_app
  if [ -e "$APP_DEST" ]; then
    run mv -- "$APP_DEST" "$APP_OLD"
    had_old=1
  fi
  if ! run mv -- "$APP_NEW" "$APP_DEST"; then
    die "could not move $APP_NEW into place; putting the old app back" # on_exit does
  fi
  SWAPPING=0
  if [ "$had_old" = 1 ]; then
    run rm -rf -- "$APP_OLD"
  fi
}

install_plist() {
  local label="$1" template="$2" staging="$3" owned=0
  if pyxis_owned "$label"; then
    owned=1
    echo "seesaw-agents: $label: plist left as pyxis wrote it; it is set by"
    echo "  $(pyxis_manifest "$label")"
  else
    render "$template" "$staging/$label.plist"
  fi
  if [ "$LOAD" = 1 ] && is_loaded "$label" && ! stopped "$label"; then
    bootout "$label"
  fi
  if [ "$owned" = 0 ]; then
    run install -m 644 "$staging/$label.plist" "$AGENTS/$label.plist"
  fi
  if [ "$LOAD" = 1 ]; then
    run launchctl bootstrap "$DOMAIN" "$AGENTS/$label.plist"
  fi
}

on_exit() {
  if [ "$SWAPPING" = 1 ]; then
    restore_app
  fi
  rm -rf -- "$STAGING"
}

# Replacing the app stops a loaded capture (step 3b), and recreating the venv stops a loaded
# gate (step 2); only --load starts them again: refuse rather than leave one stopped. Likewise
# --no-second-opinion stops a loaded sidecar, and only --load tells the gate.
# Checked first, so a refusal changes nothing.
refuse_unsafe_stops() {
  if [ "$SECOND_OPINION" = 0 ]; then
    refuse_pyxis_owned "$SIDECAR_LABEL"
  fi
  refuse_owned_drift
  if venv_needs_recreate; then
    VENV_RECREATE=1
  fi
  [ "$LOAD" = 0 ] || return 0
  if [ -n "$APP_SRC" ] && is_loaded "$CAPTURE_LABEL"; then
    echo "seesaw-agents: capture is loaded, and replacing its app stops it; without --load it" >&2
    echo "  would stay stopped. Rerun with --load (stop, replace, start again), or stop it" >&2
    echo "  first: launchctl bootout $DOMAIN/$CAPTURE_LABEL" >&2
    exit 2
  fi
  if [ "$VENV_RECREATE" = 1 ] && is_loaded "$GATE_LABEL"; then
    echo "seesaw-agents: the gate venv must be recreated on a uv-managed Python, which stops the" >&2
    echo "  loaded gate; without --load it would stay stopped. Rerun with --load, or stop it" >&2
    echo "  first: launchctl bootout $DOMAIN/$GATE_LABEL" >&2
    exit 2
  fi
  if [ "$SECOND_OPINION" = 0 ] && is_loaded "$SIDECAR_LABEL"; then
    echo "seesaw-agents: the sidecar is loaded, and --no-second-opinion removes it; without --load" >&2
    echo "  a loaded gate would keep asking it. Rerun with --load, or stop it first:" >&2
    echo "  launchctl bootout $DOMAIN/$SIDECAR_LABEL" >&2
    exit 2
  fi
}

cmd_install() {
  refuse_unsafe_stops
  STAGING=$(mktemp -d "${TMPDIR:-/tmp}/seesaw-agents.XXXXXX")
  trap on_exit EXIT
  trap 'exit 130' INT # make sure a signal goes through on_exit
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  for p in "$HOME" "$FNOX" "$LLAMA_SERVER" "$APP_DEST"; do xml_safe "$p"; done
  case "$FNOX" in /*) ;; *) die "--fnox must be an absolute path" ;; esac
  case "$LLAMA_SERVER" in /*) ;; *) die "--llama-server must be an absolute path" ;; esac
  local opted_out=$((1 - SECOND_OPINION))
  if [ "$SECOND_OPINION" = 1 ] && [ ! -x "$LLAMA_SERVER" ]; then
    echo "seesaw-agents: warning: $LLAMA_SERVER is not executable (the sidecar needs it:" >&2
    echo "  brew install llama.cpp, or pass --llama-server or --no-second-opinion)" >&2
    if [ ! -e "$AGENTS/$SIDECAR_LABEL.plist" ]; then
      SECOND_OPINION=0 # or the gate would ask a port nobody listens on
      SIDECAR_PROBLEM="there is no llama-server"
    fi
  fi
  [ -x "$FNOX" ] || echo "seesaw-agents: warning: $FNOX is not executable (the gate needs it)" >&2

  private_dir "$SUPPORT"
  private_dir "$LOG_DIR"
  run mkdir -p "$AGENTS"
  install_venv
  fetch_model
  install_app
  if [ "$DRY_RUN" = 1 ]; then
    echo "would run: $(printf '%q' "$SEESAW") init-config   (creates capture.toml only if missing)"
  else
    "$SEESAW" init-config
  fi

  if [ "$SECOND_OPINION" = 1 ]; then # before the gate, which asks it
    install_plist "$SIDECAR_LABEL" "$LAUNCHD_SRC/$SIDECAR_LABEL.plist.template" "$STAGING"
  fi
  install_plist "$GATE_LABEL" "$LAUNCHD_SRC/$GATE_LABEL.plist.template" "$STAGING"
  if [ "$opted_out" = 1 ]; then # after the gate, which no longer asks it
    remove_agent "$SIDECAR_LABEL"
  fi
  install_plist "$CAPTURE_LABEL" "$LAUNCHD_SRC/$CAPTURE_LABEL.plist.template" "$STAGING"

  echo
  if [ "$LOAD" = 0 ]; then
    echo "Files written; nothing (re)loaded. Load with: $(printf '%q' "$0") install --load"
  fi
  if [ "$AUTOSTART" = 0 ]; then
    echo "Capture auto-start is OFF (E1 pending): start it once with"
    echo "  launchctl kickstart $DOMAIN/$CAPTURE_LABEL"
    echo "After E1 passes: $(printf '%q' "$0") install --load --enable-capture-autostart"
  fi
  echo "Then: $(printf '%q' "$SEESAW") doctor"
  if [ -n "$SIDECAR_PROBLEM" ]; then
    echo "seesaw-agents: $SIDECAR_PROBLEM (see above); everything else is installed." >&2
    if [ "$SECOND_OPINION" = 0 ]; then
      echo "  The gate's second opinion is off. Rerun install to try again." >&2
    else
      echo "  The sidecar keeps the model it had. Rerun install to try again." >&2
    fi
    exit 1
  fi
}

cmd_uninstall() {
  refuse_pyxis_owned "$CAPTURE_LABEL" "$GATE_LABEL" "$SIDECAR_LABEL"
  for label in "$CAPTURE_LABEL" "$GATE_LABEL" "$SIDECAR_LABEL"; do
    remove_agent "$label"
  done
  echo "Kept: $APP_DEST, $VENV, $SUPPORT/models, $SUPPORT/capture.toml, $LOG_DIR"
}

cmd_status() {
  for label in "$GATE_LABEL" "$CAPTURE_LABEL" "$SIDECAR_LABEL"; do
    echo "== $label"
    if [ -e "$AGENTS/$label.plist" ]; then echo "plist: $AGENTS/$label.plist"; else echo "plist: missing"; fi
    if pyxis_owned "$label"; then echo "owned by pyxis: $(pyxis_manifest "$label")"; fi
    if is_loaded "$label"; then
      launchctl print "$DOMAIN/$label" | grep -E '^\s*(state|pid|runs|last exit code) =' || true
    else
      echo "not loaded"
    fi
  done
}

[ $# -ge 1 ] || usage
COMMAND="$1"
shift
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1 ;;
    --load) LOAD=1 ;;
    --enable-capture-autostart) AUTOSTART=1 ;;
    --no-second-opinion) SECOND_OPINION=0 ;;
    --llama-server)
      [ $# -ge 2 ] || die "--llama-server needs a path"
      LLAMA_SERVER="$2"
      shift
      ;;
    --app)
      [ $# -ge 2 ] || die "--app needs a path"
      APP_SRC="$2"
      shift
      ;;
    --fnox)
      [ $# -ge 2 ] || die "--fnox needs a path"
      FNOX="$2"
      shift
      ;;
    *) die "unknown option: $1" ;;
  esac
  shift
done

case "$COMMAND" in
  install) cmd_install ;;
  uninstall) cmd_uninstall ;;
  status) cmd_status ;;
  *) usage ;;
esac
