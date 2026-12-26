# Spec: SeeSaw capture + gate (v1)

**Version:** 1.8 (Zellij exposes its title only)
**Date:** 2026-12-26
**Changes:** v1.8: FR-007 records that Zellij's app exposes only its window title. v1.7: FR-026 to FR-029, the known-apps list (from DECISION 1.3, D9). v1.6: FR-007 adds `dev.zellij.Zellij` (owner, 2026-12-26). v1.5: NFR-P8 revised from 40 ms to a 1.5 s wait within a 2.5 s-per-30 s budget (owner decision 2026-12-24: memos feed periodic summaries; julia-eval DESIGN v0.16). v1.4: AC1.3 and NFR-P2 measure memo latency from the gate's decision to publish; text events wait for their aggregation bucket (FR-032), so their raw-to-memo latency is up to the 5 s window plus 250 ms. These targets predated v1.3. v1.3: FR-032 aggregation window is fixed, not sliding. v1.2: signing identity is Developer ID (R4). v1.1: AC4.1 adds `crops.enabled` (default off) and private-window conditions; scrubber fails closed (FR-023/FR-034); consumer cannot read raw or delete consumers (FR-040); bundle id confirmed; Arc removed. v1.0: Initial functional specification. Implements decisions D1-D8 in `DECISION.md` (fixed; not re-litigated here).

This spec says WHAT and WHY. Technology, threading, and NATS configuration live in `DESIGN.md`; sequencing in `PLAN.md`.
Items marked **[target]** are budgets to be validated by a benchmark increment, not measurements.

## 1. Purpose and scope

SeeSaw replaces Pieces OS (defunct) as the owner's local-first "what was I doing" signal. It observes the macOS
Accessibility (AX) tree, removes noise and secrets, and publishes compact **memos** to NATS, with a full **payload**
retrievable for 24 hours. The consumer is **ypka**, which triages memos and hydrates payloads.

Two processes (D2):

- `seesaw-capture` - privileged (Accessibility, Screen Recording). Observes, debounces, extracts, applies deterministic privacy rules, publishes a *raw capture event*.
- `seesaw-gate` - unprivileged. Consumes raw events, decides Drop / Aggregate / Publish, classifies, writes the payload to KV (24 h TTL) and publishes the memo.

**In scope (v1):** focus and window/document context (app, title, `AXDocument`, `AXURL`); selected/focused text via
adapters; generic fallback + terminal (Ghostty, iTerm2) + browser (Chrome, Safari) adapters; window crops only
when AX is degraded; deterministic privacy rules; heuristic gate behind a swappable interface; the versioned
memo/payload contract.

**Out of scope (D3, D5):** embeddings, vector index/search, GLiNER, ypka triage, clipboard capture, Rider/Xcode and
Slack/Electron adapters, Julia 1 in the production path (interface only), screen-wide screenshots.

## 2. Actors

| Actor | Role |
|-------|------|
| Owner | Uses the Mac; grants Accessibility/Screen Recording once; edits the denylist; runs `seesaw doctor`. |
| ypka | Primary consumer. Subscribes to memos, reads payloads/crops by reference within 24 h. |
| Other consumers | Future workers (memory service, metrics). Read-only, same contract. |

## 3. User scenarios

### US1 - Context memo on focus change (P1)
The owner switches to a window. After the window settles, one memo describes the app, window title, document/URL and a
bounded text excerpt, and a payload with the full excerpt is stored.

- **AC1.1** Given the owner focuses a window of an allowed app, when focus is stable for the debounce interval (default 200 ms trailing), then exactly one raw event is published for that window state.
- **AC1.2** Given rapid focus churn (>= 5 changes within 1 s), when the churn stops, then at most one raw event is published for the final state and the churn count is recorded in telemetry.
- **AC1.3** Given a published raw event, when the gate accepts it, then a memo exists on `seesaw.memo.v1.*` and its `payload_ref` resolves in KV within **[target]** 250 ms of the gate's publish decision. That is 250 ms of raw publish for events published at once (`visual` events not waiting on a related bucket). A text event waits for its aggregation bucket to close (FR-032), so its bound is the 5 s window plus 250 ms.
- **AC1.4** Given the same app/window/text hash repeated within the dedupe window, when the gate sees it, then no second memo is published (the decision is logged as Drop/duplicate).

### US2 - Terminal context (P1)
In Ghostty or iTerm2 the owner selects text or runs a command.

- **AC2.1** Given a non-empty `AXSelectedText`, then the payload text source is `selected_text` and the tail is not read.
- **AC2.2** Given no selection, then the payload contains at most the last N lines (default 60) and at most 8 KiB of the terminal text, never the full scrollback, and `truncated=true` when clipped.
- **AC2.3** Given the app exposes no usable AX text (e.g. Metal-rendered Ghostty), then AX health is `degraded` and the crop fallback (US4) applies.

### US3 - Browser context (P1)
In Chrome or Safari the owner browses.

- **AC3.1** The payload carries window title and page URL. URL query values and fragments are removed by default (parameter names kept); a per-host allowlist may re-enable queries.
- **AC3.2** Selected text is captured when present; otherwise a bounded excerpt of the focused web-area text (<= 8 KiB) is captured.
- **AC3.3** Private/incognito windows produce no event (best-effort detection; see FR-024).
- **AC3.4** For Chromium-family browsers the tree is woken without leaving app-wide accessibility modes on that break window management.

### US4 - Degraded-AX crop fallback (P2)
When AX yields no usable text for an allowed app, a single window crop is captured so the gate/consumers have a visual fallback.

- **AC4.1** A crop is captured only if (a) AX health is `degraded` or `empty`, (b) app is not denylisted, (c) secure input is off, (d) focused element is not secure, (e) Screen Recording is granted, (f) the per-app crop rate limit (default 1 per 5 s) allows it, (g) `crops.enabled` is true (user opt-in/out, R1; **default `false`, fail closed** until the owner sets it), and (h) the window is not private (FR-024). The crop is captured asynchronously and published as a follow-up `visual` raw event; it never delays the text event.
- **AC4.2** The crop is of the focused window only (never full screen), long edge <= 1600 px, JPEG, <= 1 MiB, stored in an Object Store with the 24 h TTL, and referenced from the raw event, payload and memo (`has_crop`).
- **AC4.3** Without Screen Recording permission, crops are disabled, a `permission_missing` health event is published once, and text capture continues.

### US5 - Privacy: nothing sensitive reaches the bus (P1)
- **AC5.1** While secure keyboard input is enabled system-wide, no event or crop is produced (policy `strict`, default).
- **AC5.2** Elements with subrole `AXSecureTextField` are never read; their value is not placed in any event. A crop is not taken when one is focused.
- **AC5.3** Apps on the denylist (default: password managers, Keychain/Passwords, login window; owner-extensible) produce no events at all - not even a title.
- **AC5.4** Captured text and titles/URLs pass the secret scrubber; matches are replaced with `[REDACTED:<rule_id>]`; only rule ids and counts are recorded, never the secret.
- **AC5.5** A planted corpus of secrets (all vendored gitleaks rule examples + project fixtures) never appears in raw events, payloads, memos, logs or crops-metadata. The gate re-scrubs as defence in depth.
- **AC5.6** Known limit, documented: image crops cannot be scrubbed (see DESIGN "Findings that challenge decisions", F1). Mitigations are AC4.1 (c)(d) and denylist.
- **AC5.7** (FR-027) (a) Given an app with policy `ignore` when capture starts, when it sends signals, then it has no observer, and there is no AX read, no event and no crop. (b) Given `ignore` is added while capture runs, then the same holds after the next poll (at most 2 s); events already published stay until they expire. A denylisted app stays blocked whatever its entry says.
- **AC5.8** (FR-028) Given an app with no entry, when its first event in a run is published, then it is reported as new, exactly once in that run.

### US6 - Consumer contract (P1)
ypka (or any consumer) can rely on the memo and payload formats without reading SeeSaw code.

- **AC6.1** Memo, payload and raw-event formats are defined by JSON Schema files in `contracts/`, with `schema` identifiers carrying a major version (`seesaw.memo/1`).
- **AC6.2** Golden fixtures for each schema validate in CI, and a contract-test pack can be consumed by ypka's repo unchanged.
- **AC6.3** Additive changes (new optional fields) do not bump the major; consumers must ignore unknown fields. A breaking change introduces `.../2` on new subjects while v1 continues for a documented overlap.
- **AC6.4** A durable consumer that was offline for up to 24 h can resume and receive all memos in that window, and can resolve each `payload_ref` that has not expired; an expired ref returns "not found" (consumers treat this as expected).

### US7 - Operability (P2)
- **AC7.1** `seesaw doctor` reports: signature identity and designated requirement, Accessibility trusted, Screen Recording granted, secure-input state, NATS reachability with the SeeSaw credentials, stream/KV/Object Store presence.
- **AC7.2** Both processes publish heartbeats on `seesaw.ops.v1.health.<proc>` every 30 s with counters (events, drops by reason, AX timeouts, redactions).
- **AC7.3** If NATS is unreachable, capture keeps a bounded in-memory buffer (drop-oldest), never writes captured content to disk, and reconnects automatically.
- **AC7.4** If the gate is down, the raw stream retains events for its retention window and the gate resumes without duplicates (idempotent by event id).
- **AC7.5** If AX trust is revoked at runtime, capture stops observing, publishes `permission_missing`, and recovers when trust returns, without restart.

## 4. Functional requirements

### Capture
- **FR-001** Observe app activation and focused-window/element/title changes via AX observers, one observer per running GUI app, attached/detached on launch/terminate.
- **FR-002** Debounce per app with a trailing interval (default 200 ms, range 150-250 ms) and a max-wait cap (default 1 s).
- **FR-003** Never perform AX IPC on the run-loop (UI) thread; set a per-element messaging timeout (default 100 ms); enforce a per-extraction deadline (default 400 ms) and node budget; on timeout drop the frame and count it.
- **FR-004** Resolve an adapter by `CFBundleIdentifier`; use the generic adapter when none matches.
- **FR-005** Adapters return a normalized `Extraction` (title, document, url, text, text_source, ax_health); raw AX objects never leave the adapter layer.
- **FR-006** Generic adapter: title, `AXDocument`, focused-element text via `AXSelectedText` then `AXValue`, bounded.
- **FR-007** Terminal adapter (bundle ids: `com.mitchellh.ghostty`, `com.googlecode.iterm2`, optionally `com.apple.Terminal`, and `dev.zellij.Zellij` (owner, 2026-12-26; its AX tree exposes the window title only)): selected text first, else last-N-lines (AC2.2).
- **FR-008** Browser adapter (`com.google.Chrome`, `com.apple.Safari`; other Chromium bundle ids by config): title, URL from the web area, selected text, bounded excerpt, Chromium accessibility wake, URL sanitisation (AC3.1).
- **FR-009** Text limits: excerpt <= 8 KiB (config), title <= 512 chars, URL <= 2048 chars.
- **FR-010** Compute `ax_health` in {`ok`, `partial`, `degraded`, `empty`, `timeout`} with reasons.
- **FR-011** Capture a window crop under AC4.1/AC4.2 only.
- **FR-012** Publish a raw event to JetStream with `Nats-Msg-Id = event id` (ULID) and await the publish ack.

### Privacy (capture, deterministic, never a model - D7)
- **FR-020** Suppress everything while `IsSecureEventInputEnabled()` is true (policy `strict`).
- **FR-021** Never read or forward values of `AXSecureTextField` elements.
- **FR-022** Denylist by bundle id, config file, hot-reloadable, with a safe built-in default.
- **FR-023** Scrub text, title, URL with the vendored gitleaks rule set (pinned version), plus entropy rule, before publishing. **Fail closed:** any scrubber exception or budget overrun drops the frame (text, title, document and URL) and counts `scrub_error`; if the rule set fails to load or compile, capture does not start publishing.
- **FR-024** Best-effort private-window detection for Chrome/Safari (window attributes/title markers); on uncertainty prefer suppress. Safari also fails closed on its start page and on frames with no focused window (E1 row 3.4). Detection is flagged **unverified** until E1.
- **FR-025** The password-manager clipboard types (`org.nspasteboard.ConcealedType`, `TransientType`) are recorded as a requirement for the future clipboard feature only; nothing implemented in v1.
- **FR-026** (D9) Known-apps list: one entry per bundle id with a role, a policy (`capture` or `ignore`) and the role's source (`owner`, `builtin` or `model`), in an owner-only file on this Mac.
- **FR-027** (D9, D7) An app with policy `ignore` is treated as denylisted by capture: no observer, no AX read, no event, no crop. No entry can lift the denylist (FR-022). A list that is unreadable, or was there before and is missing, stops capture at start; while running, the last good one stays in force. A new `ignore` applies to a running capture within 2 s.
- **FR-028** (D9) An app with no entry is captured and reported as new.
- **FR-029** (D9) Only the owner sets a policy. A model may suggest a role, from an app's metadata and never from captured text; its suggestion is marked `model` and never replaces an owner's role.

### Gate
- **FR-030** Durable pull consumer on the raw stream; explicit ack; idempotent by event id.
- **FR-031** Decide Drop / Aggregate / Publish via a `DecisionModel` interface whose shape mirrors Julia 1's (state + typed questions -> answers with probabilities). v1 ships `HeuristicDecisionModel`.
- **FR-032** Heuristic v1 rules: drop empty/low-information events; drop duplicates (app+window+text hash) inside the dedupe window (default 30 s); aggregate bursts for the same window into the latest event with `aggregate_count`, using a fixed window (default 5 s) that starts at the bucket's first event and does not extend on later events; classify with the label set in DESIGN section 7.
- **FR-033** On Publish: write the payload to KV (24 h TTL, key = event ULID), then publish the memo; the memo is never published before its payload exists.
- **FR-034** Re-scrub payload text (defence in depth); a payload that still matches a rule, or whose re-scrub raises, is dropped and counted as `scrub_failure`; never published.
- **FR-035** Expose decision counters and latency histograms in heartbeats.

### Contract and NATS
- **FR-040** Subjects, stream, KV, Object Store, account and permissions as specified in DESIGN section 9. Capture credentials can publish raw events and crops only, and cannot read memos, payloads, or KV. Consumer credentials can read memos, payloads and crops only: they cannot read `SEESAW_RAW` (no consumer create, message get or direct get on it) and cannot delete or modify consumers or streams.
- **FR-041** SeeSaw uses its own NATS account; existing users (anonymous clients on the shared server) keep working after the one-time migration runbook in DESIGN section 9.5.
- **FR-042** All secrets (NATS passwords) are provisioned through fnox; none in the repo or in plist files.

### Packaging
- **FR-050** `seesaw-capture` ships as a single signed `.app` bundle with a fixed bundle identifier and a stable designated requirement across rebuilds, runs as an agent (no Dock icon) under a LaunchAgent.
- **FR-051** Signing works with the local dev certificate now and with an Apple Developer ID later with a one-line identity change (grant reset on switch is expected and documented).

## 5. Non-functional requirements

### Performance **[targets, validated by benchmark increments]**
| ID | Requirement |
|----|-------------|
| NFR-P1 | Focus-settled to raw-event-published p95 <= 700 ms (200 ms debounce + <= 400 ms extraction deadline + publish). |
| NFR-P2 | Decision-to-memo p95 <= 250 ms with the heuristic gate (<= 50 ms decision, 100 ms KV+publish). Raw-event to memo adds the aggregation wait: up to 5 s for text events (FR-032), up to 6 s for a parked `visual` event. |
| NFR-P3 | Run-loop thread: any observer callback <= 5 ms; no AX call on it. |
| NFR-P4 | Capture steady-state CPU <= 3 % of one core averaged over 10 min of normal use; idle <= 0.5 %. |
| NFR-P5 | Capture RSS <= 200 MiB; gate (heuristic) RSS <= 150 MiB. |
| NFR-P6 | Event rate ceiling 2/s sustained per process (excess dropped oldest-first with a counter). |
| NFR-P7 | Scrubber: <= 25 ms for 8 KiB text on Apple Silicon (prototype measured ~6.5 ms for 5 KiB over 221 patterns, unoptimised). |
| NFR-P8 | (Later; revised v1.5, source: owner decision 2026-12-24) In `on`, the gate waits at most 1.5 s for the Julia 1 sidecar's label, and at most 2.5 s in any 30 s (the `ack_wait`), so every hold stays inside `ack_wait`. Memos feed periodic summaries, so seconds are not seen by a consumer. Was <= 40 ms (single-prompt probe, 8-25 ms warm, DESIGN research R1); live, only 50% of answers met it under load. |

### Reliability
- NFR-R1 No event loss between capture and gate for outages shorter than the raw retention (default 1 h) when NATS is up; if NATS is down, bounded loss is acceptable and counted.
- NFR-R2 Gate redelivery and capture retries produce no duplicate memos (`Nats-Msg-Id`, idempotent KV key).
- NFR-R3 Neither process can crash the shared NATS server or exceed the SeeSaw account storage quota (quota enforced server-side).

### Privacy and security
- NFR-S1 All data stays on the machine; no network egress other than loopback NATS. No telemetry.
- NFR-S2 Captured content never touches disk in capture; gate persists only to NATS (file-backed streams, 24 h payload TTL; raw stream 1 h).
- NFR-S3 NATS credentials separated per process with least privilege; credentials in fnox / Keychain, files mode 0600.
- NFR-S4 Logs contain no captured text (metadata and counts only).
- NFR-S5 Supply-chain: dependencies updated within 2 years (owner rule); each choice has a recorded alternative (DESIGN section 13).

### Maintainability / testability
- NFR-M1 TDD, outside-in: consumer-defined interfaces; all logic above the PyObjC boundary is unit-testable with fakes; integration tests run against an ephemeral `nats-server` on a random port.
- NFR-M2 Contract fixtures and schema tests are the first deliverable (PLAN C1).

## 6. Assumptions and open items for owner review
1. Bundle identifier `com.standsure.seesaw.capture` (confirmed, DECISION R4). Changing it after the first TCC grant resets the grant.
2. Signing identity: **decided (R4)**, Developer ID Application (account approved 2026-12-02), selected by `SEESAW_SIGN_IDENTITY`.
3. iTerm2 is installed (bundle id verified); Arc is out of scope (vendor shutting down).
4. Ghostty's AX text exposure is unverified (Metal renderer); US4 exists for that case. Verified first in PLAN S1/E1.
5. The raw stream retention (1 h) and 24 h KV TTL (D8) are configuration, not contract.
