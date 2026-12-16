# E1 acceptance on real apps: checklist and results

**Status:** run 2026-12-15 to 2026-12-16. Sections 1-8 complete; 8.1 (24 h durable
consumer) passed on 2026-12-16 after 16 h offline.
Section 3 (hard gate) passed with no waiver. This file is the E1 deliverable (PLAN E1:
"Checklist with measured values vs targets").
**Date:** 2026-12-11 (checklist), 2026-12-15 to 2026-12-16 (run)
**Machine:** owner Mac, macOS 27, Apple Silicon. Install: `seesaw doctor` ok (18 OK, E1 WARN).
**Builds:** main at PR #54 (front app only) for sections 1-2; rebuilt after PR #56 (Safari
private start page) for 3.4 onwards; rebuilt after PR #57 (Xcode routed) for P6 and section 5.

## Summary

| Section | Result |
|---------|--------|
| 1 Capture basics | 1.1-1.4 pass (1.1 after #54) |
| 2 Terminals | 2.2-2.4 pass; **2.1 waived** (iTerm2, #55) |
| 3 Browsers (hard gate) | 3.1-3.4, 3.6, 3.7 pass (3.4 after #56); 3.5 N/A |
| 4 Privacy | 4.1-4.5 pass; the secure-field guard (AC5.2 layer 2) was not exercised live, unit-tested only (see Findings) |
| 5 Crops | 5.1-5.4 pass; 5.3a noted; 5.5 partial (#63); 5.6 decided: default off |
| 6 Resilience | 6.1-6.4 pass |
| 7 Performance | P1-P7 pass |
| 8 Contracts | 8.1-8.3 pass |

Fixes made during E1: #54 (capture only the frontmost app), #56 (Safari private start page
and no-window frames fail closed), #57 (Xcode routed as a native IDE).
Follow-ups filed: #55, #58-#63 (see Findings).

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
| See memos + payloads | `fnox exec -- python contracts/consumer/sample_consumer.py` | **Yes:** it binds the durable `ypka` consumer and **acks**, so it eats memos meant for ypka. Fine before ypka exists. A non-acking reader is not a quick add: `seesaw-consumer` may not create consumers (contracts/README), so it needs its own durable from `seesaw provision` or an ops user (an owner permission decision). **E1:** a wrapper around the sample consumer wrote each memo and its hydrated payload to a JSON-lines file; no ypka was running. |
| Heartbeat counters (NFR-P1 latency p50/p95, drops by reason, AX timeouts, redactions; gate handle-ms histogram for NFR-P2) | published every 30 s on `seesaw.ops.v1.health.<proc>` | **Yes:** no one-line reader yet. Heartbeats are plain subjects, so a reader needs only subscribe rights on `seesaw.ops.v1.health.>`. **E1:** `nats sub seesaw.ops.v1.health.capture --count 1 --raw`, gate credentials from the environment. |
| CPU / RSS (NFR-P4, P5) | `top -pid <pid> -stats pid,cpu,mem` or `ps -o %cpu,rss -p <pid>` (pids from `seesaw doctor`) | No |
| Run-loop stalls (NFR-P3) | `uv run python scripts/k6_bench.py observe --seconds 120` | Runs from the repo, not the installed app: Accessibility must be granted to the terminal, and stop the capture agent first so the two don't compete. (`callback` is synthetic and observes no apps.) |
| Decision-to-memo for **released** text memos (NFR-P2) | none | **Yes:** the gate's `handle_ms` times `handle()` only; held text events published later by `tick()` → `_release` are not timed. |
| Scrubber speed (NFR-P7) | `uv run pytest tests/privacy/test_scrubber.py -k 8_kib` (`test_scrub_8_kib_within_25_ms`) | No |

Stream checks (raw, memo, payload searches; schema validation; outage and restart analysis)
used short nats-py scripts with ordered consumers, kept outside the repo.

## 1. Capture basics (AC1, US1)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 1.1 | Focus a TextEdit window, keep it focused | exactly one raw event: capture heartbeat `events` +1 (AC1.1); its memo arrives within 5.25 s (AC1.3: 5 s aggregation + 250 ms) | **Pass** (after #54). One raw event; memo after 5.08 s. The build before #54 also captured background apps (Activity Monitor about once a second, in-page focus in Chrome); #54 captures the front app only and counts the rest as `background`. |
| 1.2 | Cmd-Tab rapidly between 3 apps >= 5 times in 1 s, stop | at most one event for the final state; churn counted in heartbeat (AC1.2) | **Pass.** Scripted: 6 activations in 1016 ms, ending on TextEdit, gave exactly one raw event (TextEdit focus, +1.20 s); memo at +6.21 s. By hand, Cmd-Tab could not switch faster than about one app per 1.8 s. |
| 1.3 | Any memo | `payload_ref` resolves in KV (AC1.3) | **Pass.** Hydrated by the sample consumer; see also 8.3 (1394 of 1394 resolved). |
| 1.4 | Re-focus the same unchanged window within the dedupe window | no second memo; gate heartbeat `counters.drop_duplicate` +1 (AC1.4) | **Pass.** Re-focusing unchanged TextEdit at +13.85 s and +33.96 s gave raw focus events, no memo, and `drop_duplicate` rose. In an instrumented run, each of 6 macOS activations produced a capture focus event about 230 ms later. |

## 2. Terminals (AC2): Ghostty, iTerm2, Terminal

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 2.1 | Select text in iTerm2 | `text_source = selected_text`, tail not read (AC2.1) | **Fail, waived by the owner (2026-12-15).** `AXSelectedText` returns the selection, but iTerm2 posts no `AXSelectedTextChanged` when a mouse selection completes (one at drag start, before text is selected), so capture reads the tail. Polling option tracked in #55. |
| 2.2 | No selection, long scrollback | <= 60 lines, <= 8 KiB, `truncated=true` (AC2.2) | **Pass** (iTerm2): 60 lines, 343 chars, `truncated=true`. |
| 2.3 | **Ghostty**: does it expose AX text at all? | record yes/no; if no, AX health `degraded` (AC2.3; crop fallback only with crops on) | **Yes.** Ghostty exposes AX text (500 tail memos, 8 `selected_text`); no crop fallback needed. |
| 2.4 | Terminal.app, same as 2.1 and 2.2 | as above | **Pass.** Selection: `selected_text` (282 chars). `seq 1 5000`: tail 343 chars, `truncated=true`. Typing in Terminal.app fires a selection event per keystroke (about 10 raw events per typed command), within the rate budget. |

## 3. Browsers (AC3): **hard gate**

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 3.1 | Chrome, normal window, URL with `?q=secret#frag` | title + URL; query values and fragment stripped, names kept (AC3.1) | **Pass.** Captured as `https://example.com/?q=`. `q=secret` not in any URL field or log. |
| 3.2 | Chrome, select text on a page | selected text; else <= 8 KiB excerpt (AC3.2) | **Pass.** Selection: `selected_text` (156 chars). Focus: `web_excerpt` 905 chars. Chrome notifies when a selection completes (unlike iTerm2). |
| 3.3 | **Chrome incognito** | **no event at all** (AC3.3) | **Pass.** `private_window` +14; nothing in raw, memos or logs. |
| 3.4 | **Safari private**, including after navigating away from the start page | **no event** | **Pass** (after #56). First runs failed: the macOS 27 private Start Page is titled just "Start Page" (no "Private Browsing" marker), so 2 metadata-only "Start Page" events and 3 no-window focus events leaked (no URL, no text); navigation away was already refused. #56 makes Safari fail closed on its start page and on frames with no focused window (reason `private_fail_closed` / `no_window`). Re-run on the rebuilt app (only a Private window, Start Page ~5 s, then a URL with a unique token): raw seq 30866-30895 hold zero Safari events; `private_window` 20. |
| 3.5 | **Edge InPrivate, Brave private, Vivaldi private** (whichever are installed) | **no event** | **N/A:** none installed. |
| 3.6 | Chrome: after capture runs a while, window management (Rectangle/Stage Manager/Mission Control) still behaves | no breakage (AC3.4) | **Pass** (owner): after about 1 h of capture, including the Chrome wake, Rectangle snaps and Mission Control behave normally. |
| 3.7 | A Chromium PWA (`com.google.Chrome.app.*`) | falls to the generic adapter, fails closed (PLAN open decision) | **Pass.** A standalone PWA window: zero events from it in two runs; `unsupported_browser` 13 → 31. Routed to generic, web area found, dropped (fails closed). Note: a recent Chrome update opens most installed PWAs as tabs in Chrome; those are ordinary Chrome browser events. |

## 4. Privacy (AC5)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 4.1 | Turn on Secure Keyboard Entry (Terminal menu), switch apps | no events while on (AC5.1); `secure_input` drop counter rises | **Pass.** Secure input held 15:31:03.4-15:31:20.3Z and 15:31:36.6-15:31:38.5Z (Terminal holds it only while frontmost). Zero raw events inside either window (the guard is checked per frame before and after extraction). `secure_input` 0 → 5. |
| 4.2 | Focus a password field (any login form) | never read; no value in any event (AC5.2) | **Pass** (secure-input layer; the secure-field guard is unit-tested only, see Findings). A two-step cloud sign-in in Chrome: Chrome itself holds secure event input while a password field is focused, so every frame drops as `secure_input` (5 → 14) before the secure-field guard is reached (`secure_field` 0; that layer was not exercised). The one password-page frame captured outside that window held page labels only. The typed test token: 0 hits in memos and logs. |
| 4.3 | Focus 1Password / Passwords.app / Keychain Access | no event, not even a title (AC5.3) | **Pass** (Passwords.app, Keychain Access; 1Password not installed, denylisted anyway). No event or title from either; `denylist` 0 → 2. Denylisted apps get no observer and no reader calls. |
| 4.4 | Plant two secrets in a TextEdit doc and focus it. Generate them (never the AWS docs key `AKIA…EXAMPLE`: the vendored `aws-access-token` rule allowlists `EXAMPLE$`, so it is never redacted; see `test_the_aws_docs_example_key_is_allowlisted_but_a_random_one_is_redacted`): `python3 -c "import secrets,string as s;print('AKIA'+''.join(secrets.choice(s.ascii_uppercase+'234567') for _ in range(16)));print('gh'+'p_'+''.join(secrets.choice(s.ascii_letters+s.digits) for _ in range(36)))"` | payload shows `[REDACTED:aws-access-token]` and `[REDACTED:github-pat]`; heartbeat `redactions` +2 (AC5.4) | **Pass.** Values written straight to a mode-600 file (never shown), opened in TextEdit, focus + Cmd-A. All 5 TextEdit raw events (`focused_value`, `selected_text`) and the payload carry both markers. `redactions` 95 → 106 (2 per event, plus 1 elsewhere). File deleted afterwards. |
| 4.5 | Search for both planted values on every surface (AC5.5): (a) the hydrated payload (sample consumer), (b) the memo, (c) the raw stream (`nats stream view SEESAW_RAW` with a credential that may read it), (d) `grep` both logs | no match anywhere | **Pass.** Full values and a 12-char inner fragment: raw (55 events) 0, last 401 memos 0, their 401 payloads (read from KV directly) 0, all four log files 0. The search printed counts only. |

## 5. Crops (AC4) and Screen Recording on macOS 27

Only after 3 and 4 pass. Set `[crops] enabled = true`, grant Screen Recording, kickstart -k.

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 5.1 | Ghostty (if 2.3 = no AX text) | crop of the focused window only, long edge <= 1600 px, <= 1 MiB JPEG, `has_crop` (AC4.2) | **Pass** (System Settings instead: Ghostty has AX text, so it never degrades). 8 visual events, all degraded/`no_text`; crops 1240x1068 or 1508x1250, 148-233 KB JPEG; one viewed: focused window only; all 8 memos `has_crop`. Local copies deleted. |
| 5.2 | Repeat 4.1 to 4.3 with crops on | no crop in any of them (AC4.1 c, d, b) | **Pass.** Secure Keyboard Entry, a Chrome password field, Passwords.app: zero visual events, `crop_published` unchanged. Those frames drop before the crop path (`secure_input` / `denylist`); as in 4.2, the secure-field guard was not reached. |
| 5.3 | Private browser window with crops on | no crop (browser frames get no crop until E1 decides) | **Pass.** Chrome Incognito: `private_window` +5, no crop. |
| 5.3a | Known limit (AC5.6): crops cannot be scrubbed. Record that 5.2 and 5.3 held, since those are the mitigations | noted | **Noted:** 5.2 and 5.3 held. |
| 5.3b | Focus the same degraded app twice within 5 s | at most one crop per app per 5 s (AC4.1 f) | **Pass.** Consecutive crops >= 5.2 s apart; `crop_rate_limited` 12. |
| 5.4 | Revoke Screen Recording | `permission_missing` once, text continues (AC4.3) | **Pass.** One `capture_crop_permission_missing` log line ("crops are disabled until restart; text capture continues"); heartbeat `permission_missing: ['screen_recording']`; text kept publishing. A re-grant needs a capture restart by design (doctor fails `tcc.screen_recording` until then). |
| 5.5 | **macOS 27 re-consent**: does Screen Recording prompt again (weekly / after rebuild)? | record behaviour | **Partial.** A capture restart of the same signed bundle did not re-prompt. After a rebuild and the periodic prompt (check 2026-12-22): #63. |
| 5.6 | Decide the default for `crops.enabled` (PLAN open item) | owner decision | **Decided (owner, 2026-12-15):** default stays `false` (opt-in), and stays off on the owner's Mac until a consumer reads images. |

## 6. Resilience and ops (AC7)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 6.1 | Heartbeats every 30 s from both, with counters (AC7.2) | | **Pass.** Both every 30.0 s, with counters. |
| 6.2 | Stop NATS 1 min, keep working, start it | capture buffers in memory (bounded), reconnects, events resume; nothing on disk (AC7.3) | **Pass.** NATS down 16:21:08-16:22:12Z. 34 raw events captured meanwhile were published contiguously (seq 32398-32431) on reconnect; no duplicate ids; `outbox_overflow` 0; no file under the SeeSaw directories changed. The gate retried 4 in-flight events; no duplicate memos. Log noise: a WARNING per 2 s retry (#59). |
| 6.3 | `launchctl kill TERM gui/$UID/com.standsure.seesaw.gate`, keep working 1 min, then `launchctl kickstart gui/$UID/com.standsure.seesaw.gate` (a clean exit is not restarted: KeepAlive `SuccessfulExit=false`) | gate resumes, no duplicate memos (AC7.4) | **Pass.** Gate down 15:46:54-15:48:05Z (not restarted by launchd, as designed). The restarted gate handled all 50 raw events since the kill plus ~4 redeliveries (`handle_ms` <= 25 ms); no duplicate memo ids over 315 memos. |
| 6.4 | Revoke Accessibility while running, restore it | `permission_missing`, recovers **without restart** (AC7.5) | **Pass.** Revoked 16:27:32.8Z (observing 0 apps), restored 16:29:02.1Z (observing 17). Zero raw events while revoked; `permission_missing` 0 → 4; same pid throughout. |

## 7. Performance (NFR-P1 to P7), over a normal 10 min work session

Measured over 6762 s (1 h 53 min, capture uptime at the 15:27Z heartbeat, so about 13:34-15:27Z) of normal and unattended use, except P3 and P6.

| NFR | Target | Measured | Pass? |
|-----|--------|----------|-------|
| P1 focus-settled to raw published, p95 | <= 700 ms | capture `latency_ms` p95 260.8 ms (p50 210.3), 875 samples | **Pass** |
| P2 decision to memo, p95 | <= 250 ms | gate `handle_ms` <= 250 ms: 878 of 880 = 99.8 % (2 in le_1000, none > 1 s). Released text memos are not timed (Tooling) | **Pass** |
| P3 run-loop callback, max | <= 5 ms | `k6_bench.py observe --seconds 120` with Xcode launched ~20 s in: callback body n=878, p95 0.053 ms, **max 0.085 ms**. Xcode's launch caused 2 `ax_timeout` and a 30 s quarantine; the callback was unaffected (the DESIGN "Xcode stall" item). Found Xcode unrouted: fixed in #57 | **Pass** |
| P4 capture CPU, 10 min avg / idle | <= 3 % / <= 0.5 % | 0.29 % average over 6762 s. Idle not measured separately: a 60 s sample taken while the owner was active gave 0.20 %, an upper bound for idle | **Pass** (idle by upper bound) |
| P5 RSS capture / gate | <= 200 MiB / <= 150 MiB | 57 MiB / 31 MiB | **Pass** |
| P6 sustained rate | 2/s per process, excess dropped oldest-first | Scripted Finder ↔ Activity Monitor churn, 259 activations in 120 s: 130 raw published (1.08/s, per-second max 2, none above); `queue_overflow` and `outbox_overflow` 0. Debounce and front-app-only absorb focus churn, so the drop-oldest queues could not be filled live: drop-oldest is covered by unit tests only. Every Activity Monitor frame during churn ended as `ax_error` (#60) | **Pass** (rate ceiling) |
| P7 scrubber, 8 KiB | <= 25 ms | `test_scrub_8_kib_within_25_ms` | **Pass** |

## 8. Contracts and doctor (AC6, AC7.1)

| # | Scenario | Expect | Measured / Result |
|---|----------|--------|-------------------|
| 8.1 | Stop the consumer for some hours (up to 24 h), keep working, resume | all memos of the window received; unexpired `payload_ref`s resolve; an expired one is "not found" (AC6.4) | **Pass.** Durable `ypka` stopped 2026-12-15 20:33:33Z with everything acked up to stream seq 5556; resumed 2026-12-16 12:34:20Z (16 h 01 min; 879 pending at resume, stream last seq 6435; 2 more published while the consumer caught up, so the window closed at seq 6437). Window seq 5557-6437: the stream held 881 memos and the resumed consumer received all 881 (0 missing, 0 redelivered, 0 outside the window), every payload `ok`. Re-hydrating the 3150 memos seen 2026-12-15: 614 past `expires_at_ms` returned "not found" (`expired`), 2536 not yet expired resolved `ok`; no `missing` (not found before expiry). The stream's first seq moved 2407 → 3021 over the window as memos aged out at 24 h. |
| 8.2 | `seesaw doctor` | lists signature identity + DR, Accessibility, Screen Recording, secure input, NATS login, stream/KV/Object Store (AC7.1) | **Pass.** All listed. |
| 8.3 | Memos and payloads seen during E1 validate against `contracts/*.v1.schema.json` | valid; unknown fields ignored (AC6.1-AC6.3; CI covers the fixtures, AC6.2) | **Pass.** jsonschema 4.26, Draft 2020-12 with format checking: 253 raw events (from the stream's retention floor), 1394 memos and their 1394 payloads (all resolved): 0 invalid. Unknown-field tolerance is covered by the CI fixtures (AC6.2). |

## Findings

| Finding | Where seen | Outcome |
|---------|------------|---------|
| Background apps were captured | 1.1 | Fixed: #54 |
| Safari private Start Page and no-window frames leaked metadata | 3.4 | Fixed: #56 |
| Xcode unrouted, so its web views dropped as `unsupported_browser` | P3 | Fixed: #57 |
| iTerm2 sends no selection-changed notification at the end of a mouse selection | 2.1 | Waived; #55 |
| `seesaw-agents.sh install --load` failed "Bootstrap failed: 5" on all 3 reinstalls (bootout race); manual bootstrap worked | install | #58 |
| A WARNING per 2 s NATS reconnect attempt | 6.2 | #59 |
| Activity Monitor frames all `ax_error` under fast churn; AX error codes not logged | P6 | #60 |
| Ghostty's title spinner (Claude Code) yields a focus event and memo about every second | soak | #61 (owner decision) |
| Other native apps hosting web areas may be unrouted, like Xcode | P3 | #62 (bundle-id audit) |
| Screen Recording re-consent after a rebuild / weekly not yet observed | 5.5 | #63 |
| Secure-field guard (AC5.2 layer 2) not exercised live: Chrome takes secure event input when a password field is focused, so frames drop as `secure_input` first (`secure_field` 0 in 4.2 and 5.2). Live before E1 only in the K7 owner run (2026-12-09, `scripts/k7_guards.py password` and the `ax_live` password-field tests, on a real `NSSecureTextField`, run from the repo, not the installed app). Covered by `tests/capture/test_guards.py` and the goldens `tests/capture/golden/browser/chrome_secure_field.json`, `terminal/terminal_secure_field.json`. PLAN K8's "secure field verified live" condition for crops is therefore unmet, which agrees with 5.6 (crops default off) | 4.2, 5.2 | Open: run once if an app is found that focuses an `AXSecureTextField` without taking secure input |
| Two intermittent missed activations early in the run (an osascript-activated TextEdit while its observer logged `-25204` retries; one click on Ghostty); an instrumented repeat of 6 activations lost none | 1.x | Watch |
| Quarantines (30 s, `observer_timeout -25204` or `ax_timeout`) seen for Typora, the Claude desktop app, Xcode at launch, and System Settings while toggling permissions | soak, P3, 5.4 | Working as designed |

## Waivers

- **2.1** (iTerm2 mouse selection): waived by the owner on 2026-12-15; #55.
- **3.5**: N/A, no Edge, Brave or Vivaldi installed. Section 3 has no waiver.

## Exit

Every row in sections 1-8 passes, or has an owner-accepted waiver noted inline; **section 3
has no waiver**. The NFR table is filled in. Then:
`scripts/seesaw-agents.sh install --load --enable-capture-autostart`, and the E1 WARN in
`seesaw doctor` clears.
