# E1 acceptance on real apps: checklist (draft)

**Status:** draft checklist, not yet run. Fill in **Measured / Result** as you go; this file
becomes the E1 deliverable (PLAN E1: "Checklist with measured values vs targets").
**Date:** 2026-12-11
**Machine:** owner Mac, macOS 27, Apple Silicon. Install: `seesaw doctor` ok (18 OK, E1 WARN).

## Ground rules

- **Hard gate (PLAN, K9/E1):** capture is never left running unattended until section 3
  (private windows) passes. When stepping away: `launchctl kill TERM gui/$UID/com.standsure.seesaw.capture`.
  Start it again with `launchctl kickstart gui/$UID/com.standsure.seesaw.capture`.
- Crops stay **off** (`crops.enabled = false`) until section 5 passes with them on.
- For detail while testing: `[log] level = "debug"` in `capture.toml`, then `launchctl kickstart -k`.
  Put it back to info afterwards (DEBUG logs every frame). The gate has no config file: its
  level is `SEESAW_LOG_LEVEL` in the gate LaunchAgent's environment (needs `install --load`).
  At info, per-event decisions (`gate_dropped`, `capture_dropped`) are not logged: use the
  heartbeat counters instead.
- Logs: `~/Library/Logs/SeeSaw/capture.log`, `gate.log` (JSON lines; metadata only, never text).

## Tooling

| Need | How | Gap? |
|------|-----|------|
| See memos + payloads | `fnox exec -- python contracts/consumer/sample_consumer.py` | **Yes:** it binds the durable `ypka` consumer and **acks**, so it eats memos meant for ypka. Fine before ypka exists. A non-acking reader is not a quick add: `seesaw-consumer` may not create consumers (contracts/README), so it needs its own durable from `seesaw provision` or an ops user (an owner permission decision). |
| Heartbeat counters (NFR-P1 latency p50/p95, drops by reason, AX timeouts, redactions; gate handle-ms histogram for NFR-P2) | published every 30 s on `seesaw.ops.v1.health.<proc>` | **Yes:** no one-line reader yet. Heartbeats are plain subjects, so a reader needs only subscribe rights on `seesaw.ops.v1.health.>`. |
| CPU / RSS (NFR-P4, P5) | `top -pid <pid> -stats pid,cpu,mem` or `ps -o %cpu,rss -p <pid>` (pids from `seesaw doctor`) | No |
| Run-loop stalls (NFR-P3) | `uv run python scripts/k6_bench.py observe --seconds 120` | Runs from the repo, not the installed app: Accessibility must be granted to the terminal, and stop the capture agent first so the two don't compete. (`callback` is synthetic and observes no apps.) |
| Decision-to-memo for **released** text memos (NFR-P2) | none | **Yes:** the gate's `handle_ms` times `handle()` only; held text events published later by `tick()` → `_release` are not timed. |
| Scrubber speed (NFR-P7) | `uv run pytest tests/privacy/test_scrubber.py -k 8_kib` (`test_scrub_8_kib_within_25_ms`) | No |

## 1. Capture basics (AC1, US1)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 1.1 | Focus a TextEdit window, keep it focused | exactly one raw event: capture heartbeat `events` +1 (AC1.1); its memo arrives within 5.25 s (AC1.3: 5 s aggregation + 250 ms) | |
| 1.2 | Cmd-Tab rapidly between 3 apps >= 5 times in 1 s, stop | at most one event for the final state; churn counted in heartbeat (AC1.2) | |
| 1.3 | Any memo | `payload_ref` resolves in KV (AC1.3) | |
| 1.4 | Re-focus the same unchanged window within the dedupe window | no second memo; gate heartbeat `counters.drop_duplicate` +1 (AC1.4) | |

## 2. Terminals (AC2): Ghostty, iTerm2, Terminal

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 2.1 | Select text in iTerm2 | `text_source = selected_text`, tail not read (AC2.1) | |
| 2.2 | No selection, long scrollback | <= 60 lines, <= 8 KiB, `truncated=true` (AC2.2) | |
| 2.3 | **Ghostty**: does it expose AX text at all? | record yes/no; if no, AX health `degraded` (AC2.3; crop fallback only with crops on) | |
| 2.4 | Terminal.app, same as 2.1 and 2.2 | as above | |

## 3. Browsers (AC3): **hard gate**

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 3.1 | Chrome, normal window, URL with `?q=secret#frag` | title + URL; query values and fragment stripped, names kept (AC3.1) | |
| 3.2 | Chrome, select text on a page | selected text; else <= 8 KiB excerpt (AC3.2) | |
| 3.3 | **Chrome incognito** | **no event at all** (AC3.3) | |
| 3.4 | **Safari private**, including after navigating away from the start page | **no event** | |
| 3.5 | **Edge InPrivate, Brave private, Vivaldi private** (whichever are installed) | **no event** | |
| 3.6 | Chrome: after capture runs a while, window management (Rectangle/Stage Manager/Mission Control) still behaves | no breakage (AC3.4) | |
| 3.7 | A Chromium PWA (`com.google.Chrome.app.*`) | falls to the generic adapter, fails closed (PLAN open decision) | |

## 4. Privacy (AC5)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 4.1 | Turn on Secure Keyboard Entry (Terminal menu), switch apps | no events while on (AC5.1); `secure_input` drop counter rises | |
| 4.2 | Focus a password field (any login form) | never read; no value in any event (AC5.2) | |
| 4.3 | Focus 1Password / Passwords.app / Keychain Access | no event, not even a title (AC5.3) | |
| 4.4 | Plant two secrets in a TextEdit doc and focus it. Generate them (never the AWS docs key `AKIA…EXAMPLE`: the vendored `aws-access-token` rule allowlists `EXAMPLE$`, so it is never redacted; see `test_the_aws_docs_example_key_is_allowlisted_but_a_random_one_is_redacted`): `python3 -c "import secrets,string as s;print('AKIA'+''.join(secrets.choice(s.ascii_uppercase+'234567') for _ in range(16)));print('gh'+'p_'+''.join(secrets.choice(s.ascii_letters+s.digits) for _ in range(36)))"` | payload shows `[REDACTED:aws-access-token]` and `[REDACTED:github-pat]`; heartbeat `redactions` +2 (AC5.4) | |
| 4.5 | Search for both planted values on every surface (AC5.5): (a) the hydrated payload (sample consumer), (b) the memo, (c) the raw stream (`nats stream view SEESAW_RAW` with a credential that may read it), (d) `grep` both logs | no match anywhere | |

## 5. Crops (AC4) and Screen Recording on macOS 27

Only after 3 and 4 pass. Set `[crops] enabled = true`, grant Screen Recording, kickstart -k.

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 5.1 | Ghostty (if 2.3 = no AX text) | crop of the focused window only, long edge <= 1600 px, <= 1 MiB JPEG, `has_crop` (AC4.2) | |
| 5.2 | Repeat 4.1 to 4.3 with crops on | no crop in any of them (AC4.1 c, d, b) | |
| 5.3 | Private browser window with crops on | no crop (browser frames get no crop until E1 decides) | |
| 5.3a | Known limit (AC5.6): crops cannot be scrubbed. Record that 5.2 and 5.3 held, since those are the mitigations | noted | |
| 5.3b | Focus the same degraded app twice within 5 s | at most one crop per app per 5 s (AC4.1 f) | |
| 5.4 | Revoke Screen Recording | `permission_missing` once, text continues (AC4.3) | |
| 5.5 | **macOS 27 re-consent**: does Screen Recording prompt again (weekly / after rebuild)? | record behaviour | |
| 5.6 | Decide the default for `crops.enabled` (PLAN open item) | owner decision | |

## 6. Resilience and ops (AC7)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 6.1 | Heartbeats every 30 s from both, with counters (AC7.2) | | |
| 6.2 | Stop NATS 1 min, keep working, start it | capture buffers in memory (bounded), reconnects, events resume; nothing on disk (AC7.3) | |
| 6.3 | `launchctl kill TERM gui/$UID/com.standsure.seesaw.gate`, keep working 1 min, then `launchctl kickstart gui/$UID/com.standsure.seesaw.gate` (a clean exit is not restarted: KeepAlive `SuccessfulExit=false`) | gate resumes, no duplicate memos (AC7.4) | |
| 6.4 | Revoke Accessibility while running, restore it | `permission_missing`, recovers **without restart** (AC7.5) | |

## 7. Performance (NFR-P1 to P7), over a normal 10 min work session

| NFR | Target | Measured | Pass? |
|-----|--------|----------|-------|
| P1 focus-settled to raw published, p95 | <= 700 ms | (capture heartbeat `latency_ms.p95`) | |
| P2 decision to memo, p95 | <= 250 ms | (gate heartbeat `handle_ms`: pass if `(le_5+le_25+le_100+le_250)/handled >= 0.95`; immediate publishes only, released text memos are not timed) | |
| P3 run-loop callback, max | <= 5 ms | (`k6_bench.py observe --seconds 120`, launch Xcode during it; record the callback body max) | |
| P4 capture CPU, 10 min avg / idle | <= 3 % / <= 0.5 % | | |
| P5 RSS capture / gate | <= 200 MiB / <= 150 MiB | | |
| P6 sustained rate | 2/s per process, excess dropped oldest-first | | |
| P7 scrubber, 8 KiB | <= 25 ms | | |

## 8. Contracts and doctor (AC6, AC7.1)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 8.1 | Stop the consumer for some hours (up to 24 h), keep working, resume | all memos of the window received; unexpired `payload_ref`s resolve; an expired one is "not found" (AC6.4) | |
| 8.2 | `seesaw doctor` | lists signature identity + DR, Accessibility, Screen Recording, secure input, NATS login, stream/KV/Object Store (AC7.1) | |
| 8.3 | Memos and payloads seen during E1 validate against `contracts/*.v1.schema.json` | valid; unknown fields ignored (AC6.1-AC6.3; CI covers the fixtures, AC6.2) | |

## Exit

Every row in sections 1-8 passes, or has an owner-accepted waiver noted inline; **section 3
has no waiver**. The NFR table is filled in. Then:
`scripts/seesaw-agents.sh install --load --enable-capture-autostart`, and the E1 WARN in
`seesaw doctor` clears.
