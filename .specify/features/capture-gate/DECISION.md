# Decision: SeeSaw capture + gate (v1)

**Version:** 1.4 (D9: role not sent)
**Date:** 2026-12-26
**Changes:** v1.4: note on D9, the role is not sent to the current model (owner, 2026-12-26). v1.3: D9 known-apps list (owner, 2026-12-25), with a note on the evidence. v1.2: R4 signing is Developer ID (account approved). v1.1: Owner resolutions R1-R5 for DESIGN §15 findings F1-F3, signing, and adapters; Arc dropped from D6.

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
| D9 | **Known-apps list: one entry per app, keyed by bundle id.** Each entry has a **role** (what the app is for), a **policy** (`capture` or `ignore`) and where the role came from (`owner`, `builtin` or `model`). `ignore` acts in capture, before any AX read, like the denylist (D7). **An app with no entry is captured** and reported as new; a setting to ignore new apps instead comes later. The built-in denylist stays separate and no entry can lift it. A local model may suggest a new app's role from its metadata, never from captured text, and **never sets the policy** (D7: privacy rules are never a model). An owner's role always wins. The role is sent to the second-opinion model only if a shadow A/B shows it helps. | Decided (owner, 2026-12-25). The owner needs to choose which sources are captured, and the second opinion gets an app's name but not its purpose. See the note on D9. |

## Owner Resolutions (2026-12-02, after spec review)

| # | Resolves | Resolution |
|---|----------|-----------|
| R1 | F1 (crops vs D7) | Residual risk **accepted** in the absence of data. Crops become a **user opt-in/opt-out setting** (`crops.enabled`). The default is still open. |
| R2 | F2 (NATS account migration) | SeeSaw **presumes a local NATS** that the user installs and configures. Ship setup guidance plus a sample config with the SeeSaw account; migrating an existing server is the user's own ops step (the owner is migrating their own server now). Other buses (Redpanda for Kafka users, Valkey streams) may come later. Keep the bus behind the gate/capture ports; no work on alternatives now. |
| R3 | F3 (system-wide secure input) | **Deferred.** v1 keeps the strict rule and makes the state visible; a user toggle is likely later. |
| R4 | Signing | **Developer ID Application** (Apple Developer account approved 2026-12-02; supersedes the interim `fnox-signing-cert`). No TCC grants exist yet (S1 not started), so there is nothing to re-grant. The identity is passed by SHA-1 hash from `SEESAW_SIGN_IDENTITY` (fnox), never by name: one identity can appear in several keychains, and codesign rejects an ambiguous name. Notarisation credentials also live in fnox. Bundle id **`com.standsure.seesaw.capture` confirmed** (2026-12-02). |
| R5 | F6 (acceptance installs) | iTerm2 installed (bundle id `com.googlecode.iterm2` verified). Arc removed from scope (see D6). Its successor **Dia** (diabrowser.com, Chromium-based) is a candidate via the Chromium-by-config path; it isn't installed yet and its bundle id is unverified. |

## Note on D9: who can name an app's role

Measured 2026-12-25 on 37 installed apps from the second-opinion log. Each model picked one role
from a fixed list, given the app's name, bundle id, declared category and document types. One run,
scored against an answer key Claude wrote, so gaps of one or two apps mean nothing.

| Source | Right | Notes |
|---|---|---|
| `LSApplicationCategoryType` | not scored | Too coarse: Typora, Snagit, Finder and Mail are all `productivity` |
| Julia 1 (the running sidecar) | 15 of 37 | Defaults to `code_editor`; wrong on 5 of 13 answers at 0.9 confidence or more |
| `llama3.2` (3B) | 27 of 37 | |
| `qwen3:4b` | 33 of 37 | |
| `qwen3:8b` | 33 of 37 | |
| `gemma4` | 32 of 37 | |

- **It is a one-off per app**, off the capture and gate paths, so a model need not stay loaded.
  Median call: 0.4 s or less once loaded.
- **A model does not reliably say "unknown".** For two invented apps, one answer in eight was
  `unknown`. So a suggestion is marked `model` until the owner confirms it.
- **Why the role may help the second opinion:** on Typora the rules said `prose` for 145 of 164
  events and the model agreed on 4 of them.
- **Risk:** if rules and model both use the role, they agree more without being more right.
  Hence the A/B, judged on the owner's marks and not on agreement.
- **Result, 2026-12-26 (owner agreed to park it):** the role is not sent to Julia 1. An offline
  replay came before the A/B and showed no clear effect outside Zellij, which the rules now label
  (julia-eval DESIGN 9.9). The role stays in the list for the owner and for a later model.

Open: the model and its runtime (Ollama is on the owner's Mac but is not a SeeSaw dependency), where
the list lives, and whether it absorbs the gate's `TERMINAL_BUNDLES` and `CHAT_BUNDLES`.

Also open (owner idea, 2026-12-25): use the files the owner saves in an app as evidence. Their
**type** needs no new access when the event already carries `window.document`, so try it first.
Their **content** is a new capture source: it can hold text that was never on screen, and may need
file permissions capture does not have. It needs its own decision, with D7's scrubbing applied.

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
