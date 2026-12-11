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
  Put it back to info afterwards (DEBUG logs every frame).
- Logs: `~/Library/Logs/SeeSaw/capture.log`, `gate.log` (JSON lines; metadata only, never text).

## Tooling

| Need | How | Gap? |
|------|-----|------|
| See memos + payloads | `fnox exec -- python contracts/consumer/sample_consumer.py` | **Yes:** it binds the durable `ypka` consumer and **acks**, so it eats memos meant for ypka. Fine before ypka exists. A non-acking reader is not a quick add: `seesaw-consumer` may not create consumers (contracts/README), so it needs its own durable from `seesaw provision` or an ops user (an owner permission decision). |
| Heartbeat counters (NFR-P1 latency p50/p95, drops by reason, AX timeouts, redactions; gate handle-ms histogram for NFR-P2) | published every 30 s on `seesaw.ops.v1.health.<proc>` | **Yes:** no one-line reader yet. Heartbeats are plain subjects, so a reader needs only subscribe rights on `seesaw.ops.v1.health.>`. |
| CPU / RSS (NFR-P4, P5) | `top -pid <pid> -stats pid,cpu,mem` or `ps -o %cpu,rss -p <pid>` (pids from `seesaw doctor`) | No |
| Run-loop stalls (NFR-P3) | `scripts/k6_bench.py` (K6 harness) | Check it runs against the installed app |
| Scrubber speed (NFR-P7) | `uv run pytest tests/privacy/test_scrubber.py -k 8_kib` (`test_scrub_8_kib_within_25_ms`) | No |

## 1. Capture basics (AC1, US1)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 1.1 | Focus a TextEdit window, wait 1 s | exactly one memo (AC1.1) | |
| 1.2 | Cmd-Tab rapidly between 3 apps >= 5 times in 1 s, stop | at most one event for the final state; churn counted in heartbeat (AC1.2) | |
| 1.3 | Any memo | `payload_ref` resolves in KV (AC1.3) | |
| 1.4 | Re-focus the same unchanged window within the dedupe window | no second memo; gate logs Drop/duplicate (AC1.4) | |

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
| 4.4 | Paste a fake AWS key (e.g. `AKIAIOSFODNN7EXAMPLE`) into a TextEdit doc, focus it | payload shows `[REDACTED:<rule_id>]`; heartbeat `redactions` rises (AC5.4) | |
| 4.5 | Grep both logs for the fake key | no match (AC5.5) | |

## 5. Crops (AC4) and Screen Recording on macOS 27

Only after 3 and 4 pass. Set `[crops] enabled = true`, grant Screen Recording, kickstart -k.

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 5.1 | Ghostty (if 2.3 = no AX text) | crop of the focused window only, long edge <= 1600 px, <= 1 MiB JPEG, `has_crop` (AC4.2) | |
| 5.2 | Repeat 4.1 to 4.3 with crops on | no crop in any of them (AC4.1 c, d, b) | |
| 5.3 | Private browser window with crops on | no crop (browser frames get no crop until E1 decides) | |
| 5.4 | Revoke Screen Recording | `permission_missing` once, text continues (AC4.3) | |
| 5.5 | **macOS 27 re-consent**: does Screen Recording prompt again (weekly / after rebuild)? | record behaviour | |
| 5.6 | Decide the default for `crops.enabled` (PLAN open item) | owner decision | |

## 6. Resilience and ops (AC7)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 6.1 | Heartbeats every 30 s from both, with counters (AC7.2) | | |
| 6.2 | Stop NATS 1 min, keep working, start it | capture buffers in memory (bounded), reconnects, events resume; nothing on disk (AC7.3) | |
| 6.3 | `launchctl kill TERM` the gate 1 min, restart | gate resumes, no duplicate memos (AC7.4) | |
| 6.4 | Revoke Accessibility while running, restore it | `permission_missing`, recovers **without restart** (AC7.5) | |

## 7. Performance (NFR-P1 to P7), over a normal 10 min work session

| NFR | Target | Measured | Pass? |
|-----|--------|----------|-------|
| P1 focus-settled to raw published, p95 | <= 700 ms | (capture heartbeat `latency_ms.p95`) | |
| P2 decision to memo, p95 | <= 250 ms | (gate heartbeat handle-ms histogram) | |
| P3 run-loop callback, max | <= 5 ms | (k6_bench; launch Xcode during it) | |
| P4 capture CPU, 10 min avg / idle | <= 3 % / <= 0.5 % | | |
| P5 RSS capture / gate | <= 200 MiB / <= 150 MiB | | |
| P6 sustained rate | 2/s per process, excess dropped oldest-first | | |
| P7 scrubber, 8 KiB | <= 25 ms | | |

## Exit

All of section 3 passes, section 4 passes, and the NFR table is filled in. Then:
`scripts/seesaw-agents.sh install --load --enable-capture-autostart`, and the E1 WARN in
`seesaw doctor` clears.
