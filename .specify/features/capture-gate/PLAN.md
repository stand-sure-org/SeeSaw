# Plan: SeeSaw capture + gate (v1)

**Version:** 1.5 (related_id resolution)
**Date:** 2026-12-02
**Changes:** v1.5: G2 cases (d)/(e) for `related_id` (issue #6). v1.4: signing = Developer ID (R4); S1 (c) deep-sign under one Team ID, (e) notarisation + stapling. v1.3: review-driven tests added to C1, G3, G4, N1, K1, K6, K8 (see section below). v1.2: owner's NATS migration done (N2 is now docs only). v1.1: Arc dropped; iTerm2 installed; signing = `fnox-signing-cert`; N2 reframed as user setup docs + owner's own migration (R2).

Estimates are Fibonacci complexity points (1,2,3,5,8,13); nothing is >= 21. Approach: TDD (red/green/refactor per
increment), outside-in (the consuming layer defines the interface the next layer implements), contract first.
Legend: **[OWNER]** = needs the owner (certs, TCC grants, NATS config, installs). Branching: each increment on its own
branch off the feature branch; agent commits use `--no-gpg-sign`; merge commits (ledger rule).

## Ordering rationale
1. Contracts first (the ypka-facing surface), then the gate (consumes contracts), then capture (feeds the gate).
2. The two riskiest unknowns are de-risked early as spikes: **S1** (stable TCC identity from a Python bundle) and, in parallel, **N1** (NATS permissions/provisioning against an ephemeral server).
3. All logic above PyObjC/NATS edges is built against fakes; real adapters come last and are thin.

## Increments

| ID | Increment | Pts | Owner? | Depends | Test-first deliverable / exit criteria |
|----|-----------|----:|:------:|---------|----------------------------------------|
| S0 | **Scaffold**: `pyproject.toml` (uv), `src/seesaw`, pytest + hypothesis + pytest-asyncio, ruff, pre-commit (existing hooks kept), swap CI to the Python Oui-DELIVER workflow, `LoggerMessages`-style structured logging helper | 2 | - | - | `uv run pytest` green with one smoke test; CI green |
| S1 | **Spike: packaging + TCC identity.** Minimal Briefcase GUI app (`LSUIElement`), PyObjC `AXIsProcessTrustedWithOptions`, signed with a stable identity; verify (a) grant survives an incremental rebuild, (b) dev `run`/`build` is not ad-hoc signed, (c) hardened runtime + library validation pass with every nested binary deep-signed by the Developer ID hash (`disable-library-validation` only as a documented fallback), (d) LaunchAgent launch keeps the bundle as the responsible process, (e) notarisation and stapling succeed (`notarytool submit --wait`, `stapler validate`, `spctl -a -vv`). Fallback path: py2app. Output: short findings note + working `packaging/` config | 8 | **[OWNER]** set `SEESAW_SIGN_IDENTITY` (Developer ID hash) and the notary profile in fnox/keychain; grant Accessibility (and Screen Recording) to the spike bundle | S0 | Documented yes/no on each of (a)-(e); decision recorded in DESIGN section 10 |
| C1 | **Contracts**: JSON Schemas (`raw-event`, `payload`, `memo` v1), Pydantic models validated against them, golden fixtures (typical, truncated, redacted, crop, aggregate), versioning/unknown-field tests, `contracts/` README as the ypka-reusable pack | 5 | - | S0 | Schema validation tests red then green; fixtures round-trip; unknown fields/enum values tolerated; versioning policy encoded as tests |
| G1 | **Gate core (outside-in)**: `GateService` with ports `RawSource`, `PayloadStore`, `MemoPublisher`, `DecisionModel`; flow validate -> re-scrub -> decide -> payload -> memo -> ack; idempotency; failure/nak paths; all with in-memory fakes; the memo is never published before the payload | 5 | - | C1 | Unit tests incl. duplicate delivery, crash between KV put and memo publish, poison message, scrub failure |
| G2 | **Heuristic `DecisionModel` v1**: disposition + label + actionable answers in the Julia-shaped API; dedupe, aggregate, classification rules; labelled fixture set of >= 60 synthetic/redacted events across app families | 8 | - | G1 | Rule tests; fixture accuracy report committed; deterministic; p95 decide <= 5 ms |
| G3 | **Scrubber**: vendor gitleaks v8.30.1 + LICENSE, update script, RE2 compile of all rules, keyword prefilter, entropy + allowlist handling, extra rules (PEM, JWT, Bearer, `KEY=value`, URL userinfo), URL query/fragment stripping, planted-secret corpus + hypothesis "no leak" tests, perf test (<= 25 ms / 8 KiB) | 8 | - | S0 | All vendored rule examples redacted; corpus has zero survivors; perf budget met; gitleaks binary CI cross-check script |
| N1 | **NATS harness + provisioning**: ephemeral `nats-server` fixture on a random port with the section 9.2 account config; `seesaw provision` (stream, KV, Object Store, consumer; idempotent); permission tests: capture can publish raw + put crops, **cannot** read KV, subscribe/publish memo; finalise the minimal `seesaw-consumer` permission set; quota test | 8 | - | C1 | Integration tests green; exact permission blocks written back into DESIGN 9.2 |
| N2 | **Local NATS setup guide + sample SeeSaw account config** for users (R2), (owner's own migration **done 2026-12-02**, summary in DESIGN §9.5, full report kept private; remaining: user-facing guide/sample config, `seesaw provision` live) per DESIGN 9.5: rehearsal on a copy of the store dir, consumer-count comparison, backup, config edit, directory move, restart, verify 13 streams / 169 consumers / 3 clients, `seesaw provision` live, fnox secrets. Fallback decision point: second server (option B) if consumer state is lost | 3 | **[OWNER]** edits `/opt/homebrew/etc/nats.conf`, restarts the launchd service, approves downtime window; generates bcrypt hashes; stores secrets in fnox | N1 | Existing users (PRESENCE*, cygnus-*, SESSION_REGISTRY) verified working before and after |
| G4 | **Gate service**: real nats-py adapters for the ports, config, durable consumer loop, graceful shutdown, heartbeats, LaunchAgent plist template, ephemeral-server end-to-end test (raw in -> KV + memo out; restart; redelivery) | 5 | - | G1, G2, G3, N1 | E2E test green: 100 raw events in, expected memos/payloads, no duplicates after forced restart |
| K1 | **Capture core + privacy pipeline (outside-in)**: `CaptureService` against `AxReader`/`AppAdapter`/`RawPublisher` ports; debouncer (trailing 200 ms, max-wait 1 s, per-pid) with fake clock; denylist; secure-input and secure-field guards as injected predicates; event builder; bounded queues with drop-oldest counters | 8 | - | C1, G3 | Debounce, churn, overflow, denylist, "nothing leaks" property tests green with fakes |
| K2 | **Generic adapter** + adapter registry (bundle id -> adapter, fallback) over fake trees | 3 | - | K1 | Unit tests incl. hostile trees (deep, huge, timeouts -> `ax_health`) |
| K3 | **Terminal adapter** (Ghostty, iTerm2, Terminal): selected text first, tail <= 60 lines / 8 KiB, empty -> degraded | 5 | - (iTerm2 installed) | K2 | Fake-tree tests; golden extractions |
| K4 | **Browser adapter** (Chrome, Safari; other Chromium by config): Chromium wake (`AXManualAccessibility`), URL from web area, selected text, excerpt, private-window skip, URL sanitisation | 8 | - | K2, G3 | Fake-tree tests; private-window and URL-token cases |
| K5 | **Real `AxReader` (PyObjC)**: bounded walks, `AXUIElementSetMessagingTimeout` 0.1 s, node budget, deadline, never raises, secure-node protection; contract tests run against the same suite as the fake | 5 | **[OWNER]** Accessibility grant to the dev terminal/bundle | K2, S1 | Manual-marked tests against TextEdit; hung-app simulation |
| K6 | **Observer + threading**: NSApplication accessory run loop, `NSWorkspace` notifications, per-pid `AXObserver`, signal queue, worker thread, asyncio thread bridge (`call_soon_threadsafe`), quarantine, runtime trust revoke/restore handling | 8 | **[OWNER]** grants as above | K5 | Run-loop callback <= 5 ms measured; focus-to-raw p95 reported; revoke/restore test |
| K7 | **Secure input + secure field** real implementations (`IsSecureEventInputEnabled` via ctypes, `AXSecureTextField` subrole; diagnostic `kCGSSessionSecureInputPID`) | 3 | **[OWNER]** manual check using a password field / Terminal Secure Keyboard Entry | K5 | Manual script proves suppression; counters visible |
| K8 | **Crops**: ScreenCaptureKit single-window capture, window matching (`_AXUIElementGetWindow` + fallback), ImageIO JPEG, size cap, Object Store put, rate limit, permission-missing path, degrade trigger from `ax_health` | 8 | **[OWNER]** Screen Recording grant | K6, N1 | Manual crop of a TextEdit window <= 1 MiB; crop suppressed under every AC4.1 negative condition (fakes) |
| K9 | **Capture service wiring**: real publisher (JetStream + Object Store), config, heartbeats, `seesaw doctor`, LaunchAgent plists (capture + gate), install/uninstall script | 5 | **[OWNER]** loads LaunchAgents | K6, K8, G4, S1 | `seesaw doctor` green on the owner machine |
| E1 | **Acceptance on real apps** (AC1-AC7): Ghostty, Chrome, Safari; iTerm2; measure NFR-P1..P7; verify Ghostty AX exposure, private-window detection, Screen Recording re-consent behaviour on macOS 27; write `reviews/acceptance-<date>.md` | 8 | **[OWNER]** run through the scenarios, run the scenarios | K9 | Checklist with measured values vs targets |
| H1 | **ypka hand-off**: contract pack (schemas + fixtures + sample consumer snippet + subjects/permissions) delivered for `../ypka`; one real consumer round-trip | 3 | - | C1, G4 | Sample consumer receives a memo and hydrates payload and expiry |
| J1 | *(optional, post-v1)* **Julia 1 evaluation**: label >= 200 real captures, compare heuristic vs `ggml-org/Julia-1-GGUF` via `llama-server -b 2048 -ub 2048` `/v1/systemone`; only if it wins, implement `JuliaDecisionModel` + sidecar LaunchAgent | 5 | **[OWNER]** labels | G2, E1 | Accuracy and latency table; go/no-go note |

### Totals
- Required for v1 (all except J1): S0 2 + S1 8 + C1 5 + G1 5 + G2 8 + G3 8 + N1 8 + N2 3 + G4 5 + K1 8 + K2 3 + K3 5 + K4 8 + K5 5 + K6 8 + K7 3 + K8 8 + K9 5 + E1 8 + H1 3 = **116 points**.
- With optional J1: **121 points**.
- Owner-dependent increments: S1 (8), N2 (3), K5/K6/K7/K8/K9 grant steps, E1 (8), J1 labelling.
- Fastest useful slice for ypka (no macOS access needed): S0, C1, G1, G2, G3, N1, G4, H1 = 44 points (gate, contract and NATS fully working against synthetic raw events).

## Review-driven tests (PR #4 Claude review)
Each is required in the named increment; written first (TDD).
- **N1:** as `seesaw-consumer`, expect a permissions violation on consumer create on `SEESAW_RAW`, `STREAM.MSG.GET.SEESAW_RAW`, `DIRECT.GET.SEESAW_RAW`, and `CONSUMER.DELETE.SEESAW_RAW.seesaw-gate`. Still succeed on memo consume, KV get, and **Object Store get** (ordered consumer + flow control). Then apply the proven permission set to the live server (`nats-server -t`, then `--signal reload`).
- **K1:** fake `AxReader` records calls: a denylisted pid gets zero reader calls and no observer. A secure-input predicate that flips to true during `extract()` produces no raw event and counts drop reason `secure_input`. The signal deque at N+100 pushes keeps N, drops the oldest, and counts `queue_overflow == 100`.
- **K6:** a fake `AxApi.add_notification` sleeping 2 s keeps the run-loop callback <= 5 ms, and the attach happens on the worker; timeout leads to backoff and quarantine. Manual E1: launch Xcode and record the run-loop stall histogram.
- **K8:** a fake crop capture taking 1.5 s, interleaved degraded-Ghostty and Chrome-focus frames: the Chrome raw event still publishes within debounce + 400 ms, and the crop arrives as a follow-up `visual` event. With default config (`crops.enabled=false`) there is no crop. Each AC4.1 negative condition (a)-(h) has its own test.
- **G3/K1:** a scrubber fake that raises yields zero raw events and `scrub_error`+1. Text containing a lone surrogate is scrubbed or dropped, never published. Startup with a corrupt `gitleaks.toml` exits non-zero. The gate re-scrub raising leads to drop + `scrub_failure`.
- **G4:** with a small raw `max_age` and memo `duplicate_window >= max_age`: kill the gate after memo publish and before ack, wait past the old 2 min default (scaled), restart, and get exactly one memo per id.
- **G2:** (a) text event T then `visual` V for the same window 1 s apart: both published; V's memo has `has_crop: true`, label `visual_only`, `related_id == T.id`. (b) V alone (no prior T) is published. (c) Two V events for the same window within 5 s are governed by the capture crop rate limit, not text dedupe. (d) T dropped as low-info, then V: V's memo has `related_id: null`. (e) T1 and T2 aggregated within 5 s, then V related to T1: V's `related_id` equals the published aggregate's id. **G4:** the same flow end to end with a fake crop.
- **C1:** a memo with an extra top-level field and `classification: "future_label"` validates against the published consumer schema and fails the producer schema. The documented consumer behaviour for an unknown `event_type` is covered.

## Owner-action checklist
1. **Signing identity** (before S1): **decided (R4)**, Developer ID Application, by hash from `SEESAW_SIGN_IDENTITY` (fnox); notarisation credentials in fnox. Bundle id `com.standsure.seesaw.capture` confirmed.
2. **TCC grants**: Accessibility (S1, K5, K6) and Screen Recording (K8) for the signed bundle (and for the terminal during development). Granted once to the Developer ID-signed bundle; any later identity change needs a re-grant.
3. ~~**NATS** (N2)~~ **done 2026-12-02**: approve edit of `/opt/homebrew/etc/nats.conf`, a restart window, and the one-time `$G` -> `LEGACY` directory move; supply bcrypt hashes and store plaintexts with `fnox set`; optionally bind `host: 127.0.0.1`.
4. ~~Installs for acceptance~~: done (iTerm2 installed; Arc dropped).
5. ~~Review F1-F3~~: resolved (DECISION R1-R3). Open: the default for `crops.enabled`.
6. **Secure input/password tests** (K7): perform the manual suppression checks.
7. **Labelling** (J1, optional).

## Risks and tripwires
- Two-strike rule applies to every dependency: first failure -> one fix, second -> re-evaluate, third -> stop and research. Packaging (S1) fails twice -> switch to py2app; if that fails too, escalate to the owner about a thin Swift helper (outside D1).
- If S1 shows dev builds cannot be signed stably, developers iterate with grants on the terminal and only `package` output is TCC-tested.
- If the NATS rehearsal loses consumer state, stop N2 and take option B (second server).
- Any dependency found to lack a release within 2 years during implementation is replaced before use.

## Definition of done (per increment)
Tests written first and green; lint clean; no captured text in logs; contracts unchanged unless versioned; DESIGN updated in place with a version header if the design moved; SPEC acceptance criteria referenced in test names.
