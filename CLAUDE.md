# SeeSaw

Local-first macOS context-capture daemon — a replacement for the defunct Pieces OS.
SeeSaw watches what the user is doing via the macOS Accessibility (AX) API, filters
the noise, and publishes compact event memos to NATS for downstream consumers.

The primary consumer is **ypka** (sibling repo `../ypka`), a personal digital
assistant that triages events GTD-style (Do / Defer / Delegate / Drop) and does
prep work. Early planning notes call it "OnIt" — that name is retired; use **ypka**.

Status: spec settled (`.specify/features/capture-gate/`: DECISION, SPEC, DESIGN, PLAN);
implementation follows PLAN increments (S0 scaffold first). Runtime: **Python 3.13 + PyObjC**
(DECISION D1), managed with **uv**: `uv sync --group dev` (dev tools are not a default group, so the CI license
check sees only shipped dependencies), then `uv run pytest`, `uv run ruff check .`.
Structured logging: declare events once in `seesaw.log.EVENTS` (id, name, level, template),
never ad-hoc `logger.info(f"...")`.
`README.md` opens for newcomers and `docs/observability.md` lists every heartbeat field and counter: update them in
the same PR when a command, a heartbeat field or a counter changes.

## Planned Pipeline

```
SeeSaw (macOS AX + app adapters)
   │  debounced, adapter-normalized context (~200 words, not raw AX trees)
   ▼
Pre-bus filter: Julia 1 (144M ModernBERT, ONNX/CoreML, <40ms)
   │  Drop / Aggregate / Publish + event-type classification
   ▼
NATS JetStream
   ├─ KV bucket  ax_contexts/{ulid}   full payload, TTL-evicted (claim check)
   └─ subject    ax.memo.*            small memo envelope with payload_ref
   ▼
Downstream workers (off the hot path):
   ├─ EmbeddingGemma 2 (270M text / 440M +vision) → 256d MRL vectors → vector index
   ├─ GLiNER 2.5 → entity extraction (paths, tickets, URLs, people)
   └─ ypka → Julia 1 rubric triage (Do/Defer/Drop/urgency) → local SLM/LLM prep
```

Memo envelope (draft):

```json
{ "id": "01J9...", "timestamp": 1727788400, "app": "Ghostty",
  "bundle_id": "com.mitchellh.ghostty", "classification": "Code Snippet",
  "confidence": 0.94, "payload_ref": "ax_contexts/01J9..." }
```

## Design Constraints (from planning)

- **No TSDB / database in front of the bus.** Analytics (Prometheus, Postgres/JSONB
  archive) are async consumers *after* NATS.
- **Never block on AX IPC.** `AXUIElementCopyAttributeValue` is a synchronous Mach
  call. Set `AXUIElementSetMessagingTimeout(el, 0.1)`, keep AX walks off the main
  loop, fail fast and drop the frame.
- **App adapter registry keyed by `CFBundleIdentifier`**, with a `BaseAdapter` fallback:
  - *Chromium/Electron* (Chrome, Arc, Slack, VS Code): set `AXManualAccessibility`
    to wake the tree; never recurse `AXChildren` unbounded; target focused element
    / read `AXURL`; cascade `AXValue` → `AXText`.
  - *Terminals* (Ghostty, iTerm2, Terminal): prefer `AXSelectedText`; otherwise
    last N lines only, never full scrollback.
  - *IDEs* (Rider, Xcode): 150–250ms trailing debounce on focus changes; read
    `kAXDocumentAttribute` for the file path instead of walking the editor tree.
- Source document: `~/Documents/Projects/OnIt/Gemini-planning-chat.pdf`
  (model claims there — benchmarks, sizes, latencies — are unverified).

## Repo Conventions

- Never commit to `main`; branch first (enforced by the pre-commit branch guard).
- Hooks are managed by pre-commit (`.pre-commit-config.yaml`): gitleaks, branch
  guard, and the agent commit ledger (`.githooks/ledger-*.sh`). Install with all
  three hook types:
  `pre-commit install --hook-type pre-commit --hook-type post-commit --hook-type post-rewrite`
- Entire CLI hooks are chained as `.git/hooks/*.legacy` under pre-commit.
- Agent commits are recorded in `.git/agent-ledger/chains.json`; a human seals a
  chain after review with `./.githooks/ledger-seal.sh`.
- Claude commits use `--no-gpg-sign`.
- Merge agent PRs with a merge commit (not squash/rebase) so ledger commit SHAs stay valid.
- CI: `.github/workflows/merge-checks.yaml` → Oui-DELIVER `merge-checks-python-uv`
  (semgrep, gitleaks, pip-audit, outdated, licenses) plus a local `checks` job (ruff,
  pytest, shellcheck on `.githooks/` and `scripts/`), since the reusable workflow does none of those.
- Pre-commit also runs ruff through `uv run`, so the version comes from `uv.lock`.
- PR flow: pushing a branch auto-opens a **draft** PR (`auto-pr.yaml` → Oui-DELIVER
  `auto-pr.yml`, opened by `stand-sure-auto-pr[bot]`). Fill in the description, then
  `gh pr ready` — `claude-code-review.yml` skips drafts and reviews on ready_for_review.
  Merging stays with the human.
