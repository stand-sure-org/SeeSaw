# Decision: SeeSaw capture + gate (v1)

**Version:** 1.2 (Developer ID)
**Date:** 2026-12-02
**Changes:** v1.2: R4 signing is Developer ID (account approved). v1.1: Owner resolutions R1-R5 for DESIGN §15 findings F1-F3, signing, and adapters; Arc dropped from D6.

## Use Case

Replace Pieces OS (vendor shut down 2026) with a local-first context capture
pipeline. SeeSaw observes what the user is doing on macOS through the
Accessibility (AX) API and publishes compact, filtered event memos to NATS.
The primary consumer is **ypka** (sibling repo; GTD-style assistant — Do / Defer /
Delegate / Drop). "OnIt" in the planning notes is the retired name for ypka.

Source: `~/Documents/Projects/OnIt/Gemini-planning-chat.pdf`. Model claims in it
(Julia 1, GLiNER 2.5, EmbeddingGemma 2 — sizes, latencies, benchmarks,
availability) are **unverified** and must be researched before being relied on.

## Business Value

- Restores the "what was I working on" context the owner relied on in Pieces.
- Gives ypka a live, low-noise feed of actionable context.
- Everything stays on the owner's machine.

## Scope Decisions

| # | Decision | Rationale |
|---|----------|-----------|
| D1 | **Runtime: Python.** Sign with the owner's local dev cert for now; switch to an Apple Developer ID cert once the pending developer account is approved. | Owner choice. Fast prototyping, ML ecosystem. The AX permission (TCC) is tied to the code signature, so the signed capture bundle must be stable. |
| D2 | **Boundary: capture + gate, as two processes in this repo.** `seesaw-capture` (signed app, holds the AX/Screen Recording grants: adapters, debounce, privacy rules) publishes to a short-retention raw stream; `seesaw-gate` (unprivileged) consumes it, writes the full payload to KV and publishes the memo. | Keeps the TCC-granted binary small and rarely rebuilt; the gate iterates freely. The gate can start as heuristics so v1 doesn't depend on the unverified Julia 1. Avoids running inference on the capture loop's interpreter. One repo keeps the adapter-output → gate contract versioned together. |
| D3 | **Out of scope:** embeddings, vector index, search (the "memory service"), GLiNER entity extraction, ypka triage. | The memory service is its own product with consumers beyond ypka (e.g. Claude Code via MCP). Where it lives is **deferred**. |
| D4 | **NATS: the existing local nats-server** (`~/Library/LaunchAgents/anderson.nats-server.plist`, `/opt/homebrew/etc/nats.conf`, v2.15.3, JetStream 1 GB mem / 10 GB file), with a **separate SeeSaw NATS account with credentials** for its subjects and KV. | The server is currently unauthenticated on all interfaces and shared with Cygnus / presence / session streams. A separate account isolates screen context without breaking existing users. |
| D5 | **v1 capture signals:** focus + window/document context (app, title, `kAXDocumentAttribute`, `AXURL`); selected/focused text via adapters; **screenshots / window crops only when AX is degraded**. **Not in v1:** clipboard capture. | Owner choice. Crops serve as a vision fallback (e.g. Ghostty renders text via Metal); limiting them to degraded AX controls storage. |
| D6 | **v1 adapters:** generic fallback + **terminals** (Ghostty, iTerm2) + **browsers** (Chrome, Safari; other Chromium browsers by config). Rider/Xcode and Slack/Electron are later. | Owner priority. Arc dropped 2026-12-02: its vendor announced it is shutting down. |
| D7 | **Privacy rules in capture (deterministic, never a model):** skip secure text fields and anything captured while secure keyboard input is on; configurable app denylist; secret scrubbing (gitleaks-style patterns) on captured text. The password-manager clipboard rule (`org.nspasteboard.ConcealedType` / `TransientType`) is recorded for when clipboard capture is added. | Nothing sensitive may reach the bus, even with short retention. |
| D8 | **Claim-check KV retention: 24 hours.** | Lets ypka and workers hydrate payloads after sleep or time away; anything durable is copied downstream. |

## Owner Resolutions (2026-12-02, after spec review)

| # | Resolves | Resolution |
|---|----------|-----------|
| R1 | F1 (crops vs D7) | Residual risk **accepted** in the absence of data. Crops become a **user opt-in/opt-out setting** (`crops.enabled`). The default is still open. |
| R2 | F2 (NATS account migration) | SeeSaw **presumes a local NATS** that the user installs and configures. Ship setup guidance plus a sample config with the SeeSaw account; migrating an existing server is the user's own ops step (the owner is migrating their own server now). Other buses (Redpanda for Kafka users, Valkey streams) may come later. Keep the bus behind the gate/capture ports; no work on alternatives now. |
| R3 | F3 (system-wide secure input) | **Deferred.** v1 keeps the strict rule and makes the state visible; a user toggle is likely later. |
| R4 | Signing | **Developer ID Application** (Apple Developer account approved 2026-12-02; supersedes the interim `fnox-signing-cert`). No TCC grants exist yet (S1 not started), so there is nothing to re-grant. The identity is passed by SHA-1 hash from `SEESAW_SIGN_IDENTITY` (fnox), never by name: one identity can appear in several keychains, and codesign rejects an ambiguous name. Notarisation credentials also live in fnox. Bundle id **`com.standsure.seesaw.capture` confirmed** (2026-12-02). |
| R5 | F6 (acceptance installs) | iTerm2 installed (bundle id `com.googlecode.iterm2` verified). Arc removed from scope (see D6). Its successor **Dia** (diabrowser.com, Chromium-based) is a candidate via the Chromium-by-config path; it isn't installed yet and its bundle id is unverified. |

## Constraints Carried From Planning

- No TSDB or database in front of the bus; analytics are async consumers after NATS.
- AX calls are synchronous Mach IPC: per-element messaging timeout (~100 ms), never
  on the main loop, fail fast and drop the frame.
- Adapter registry keyed by `CFBundleIdentifier` with a fallback adapter; bounded
  tree walks; Chromium needs `AXManualAccessibility`; terminals prefer
  `AXSelectedText`, else last N lines only.
- Debounce focus churn (~150–250 ms trailing).

## Open Questions For Research

- Does Julia 1 exist as described (license, ONNX/CoreML build, Apple Silicon latency)?
  What heuristic gate ships first?
- Python app packaging and signing that keeps a stable TCC grant (py2app,
  Briefcase, PyInstaller + a hand-made bundle, …).
- AX access from Python: PyObjC `ApplicationServices` vs alternatives; AXObserver
  run-loop integration with asyncio and nats-py.
- Window crops: ScreenCaptureKit from Python; image size/format; KV vs Object Store.
- Memo envelope and subject naming (`seesaw.raw.>`, `seesaw.memo.>`?), KV bucket name.
