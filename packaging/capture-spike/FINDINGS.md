# S1 findings: packaging + TCC identity

Spike for PLAN increment S1. The decision and the yes/no table live in
`.specify/features/capture-gate/DESIGN.md` section 10.1; this note keeps the
commands so the checks can be re-run. Run on 2026-12-03, macOS 27, Briefcase
0.4.7, PyObjC 13.1, Python 3.13 support package.

## What the app does

`src/capture_spike/probe.py` runs once and appends one JSON line to
`~/Library/Logs/SeeSaw/capture-spike.jsonl`: pid, ppid, launchd label, bundle
path and id, `AXIsProcessTrusted`, two AX reads (system-wide focused app, and the
frontmost app's focused window), and `CGPreflightScreenCaptureAccess`. With
`--prompt` it first asks for both grants.

## Commands

```bash
cd packaging/capture-spike
B="uvx --python 3.13 --from briefcase==0.4.7 briefcase"
ID=$(fnox get SEESAW_SIGN_IDENTITY)          # Developer ID hash, never the name

$B create macOS app --no-input               # once
$B update macOS app --no-input -r            # after requirement changes
$B package macOS app --no-input -i "$ID" --no-notarize -p zip   # signs build/ in place

APP="build/capture-spike/macos/app/SeeSaw Capture Spike.app"
codesign --verify --deep --strict --verbose=2 "$APP"
codesign -d --entitlements - --xml "$APP" | plutil -p -
open -n -W "$APP" --args --prompt            # first run: grant both
open -n -W "$APP"                            # later runs
tail -1 ~/Library/Logs/SeeSaw/capture-spike.jsonl
```

Notarise and check (release only; the first submission for a team can take hours):

```bash
xcrun notarytool submit "dist/SeeSaw Capture Spike-0.0.1.app.zip" --keychain-profile login --wait
xcrun stapler staple "$APP" && xcrun stapler validate "$APP"
spctl -a -vv -t exec "$APP"                  # expect: source=Notarized Developer ID
```

`briefcase build` and `briefcase run` always sign ad-hoc; use them only for
non-TCC smoke runs.

## Results

| Check | Result |
|-------|--------|
| (a) grant survives rebuild | Yes: CDHash changed, grants held, no prompt |
| (b) `build`/`run` use the identity | No: always ad-hoc; use `package -i` |
| (c) library validation, one Team ID | Yes: 110 Mach-O files, all Developer ID, runtime flag, no relaxing entitlements |
| (d) LaunchAgent keeps the bundle responsible | Yes: ppid 1, own label, grants held |
| (e) notarisation + stapling | Yes: Accepted with no issues, stapled, `spctl` says Notarized Developer ID |

## Gotchas found

- **codesign `errSecInternalComponent` / "unable to build chain to self-signed
  root"**: a custom user-domain trust setting on the Developer ID leaf. Reset it
  to "Use System Defaults" (`security dump-trust-settings` should not list the
  leaf). The Developer ID G2 intermediate must also be in a keychain.
- **AX `-25204` from the system-wide element**: `kAXFocusedApplicationAttribute`
  on `AXUIElementCreateSystemWide()` fails from this `LSUIElement` process even
  when trusted. `AXUIElementCreateApplication(NSWorkspace...frontmostApplication().processIdentifier())`
  reads fine. Untrusted, both reads fail.
- **Briefcase defaults** turn on `allow-unsigned-executable-memory` and
  `disable-library-validation`; `pyproject.toml` overrides both to `false`.
- **Package module name** must match the app name (`capture_spike`), or
  Briefcase refuses the sources.
- macOS 27 calls the Accessibility pane **Device Control and Data Access**.

## LaunchAgent used for (d)

Loaded with `launchctl bootstrap gui/$(id -u) <plist>`, removed with
`launchctl bootout gui/$(id -u)/com.standsure.seesaw.capture-spike`:

```xml
<dict>
  <key>Label</key><string>com.standsure.seesaw.capture-spike</string>
  <key>ProgramArguments</key>
  <array><string>/path/to/SeeSaw Capture Spike.app/Contents/MacOS/SeeSaw Capture Spike</string></array>
  <key>RunAtLoad</key><true/>
  <key>ProcessType</key><string>Interactive</string>
</dict>
```

## Cleanup

Revoke the spike's grants when done:
`tccutil reset Accessibility com.standsure.seesaw.capture-spike` and
`tccutil reset ScreenCapture com.standsure.seesaw.capture-spike`.
