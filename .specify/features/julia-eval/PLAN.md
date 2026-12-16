# Plan: J1 labelling and evaluation

**Version:** 0.2 (J1.1 done; J1.3+ on hold)
**Date:** 2026-12-16
**Changes:** v0.2: J1.1 done; J1.2 prompt variants tried, none close; J1.3-J1.7 on hold pending the owner's choice after the synthetic-set screen (DECISION v0.5). v0.1: first draft.

**Status (2026-12-16):** J1.1 done (PR #66). J1.2: prompt variants tried on the synthetic
set (DECISION, "Synthetic-set screen"); best label score 27/68 against the heuristic's 62/68,
so nothing was frozen. J1.3-J1.7 are on hold until the owner picks (a) no-go for now,
(b) screen sibling models first, or (c) label anyway.

Increments in order; each is TDD (tests first, mutation-checked), lint, full suite, one PR
or one commit on `feat/j1-labelling`. Points: Fibonacci complexity, not time.

| # | Increment | Pts | Owner | Done when |
|---|---|---:|---|---|
| J1.0 | Red team DECISION/DESIGN (agy + Claude); owner answers Q1-Q7; bump to v1.0 | 2 | **[OWNER]** answers | DECISION v1.0 |
| J1.1 | `JuliaAnswerer` + `CRITERIA` + state rendering; fake server tests; one `manual` test against real `llama-server` (noul meaning) | 3 | - | Synthetic-set score for Julia printed next to the heuristic's (`labelled_eval.py --julia URL`) |
| J1.2 | Prompt tuning on the synthetic set only; freeze, hash | 2 | - | Prompt hash recorded in DESIGN |
| J1.3 | Store (dir 700, files 600, append-only JSONL, tombstones) + collector (sampling, state via `RecordingAnswerer`, prev, resume) + `seesaw j1 collect` | 5 | - | Collector tests green; integration against ephemeral nats-server |
| J1.4 | Labelling UI (blind pre-fill, edits, skip, flag, undo, resume) + `seesaw j1 label` | 5 | - | Scripted-stdin tests green; the source never printed |
| J1.5 | Report (accuracy, confusion, keep/drop P/R, McNemar, latency, anchoring split) + `purge` | 3 | - | Report tests green on fixed label sets |
| J1.6 | Collect a working day or two; label >= 200 | - | **[OWNER]** runs `llama-server`, `collect`, labels | >= 200 labelled non-skipped samples |
| J1.7 | Report + go/no-go note in `reviews/j1-report-<date>.md`; capture-gate PLAN J1 row updated | 1 | **[OWNER]** accepts | Merged; purge per owner |

Total 21 points: 19 of build work (J1.1-J1.5, J1.7) plus 2 for J1.0, already split into increments of 5 or less. capture-gate PLAN estimated J1
at 5 with tooling unscoped; this plan supersedes that row's estimate.

Owner's sidecar for J1.6 (not a LaunchAgent; only on a "go" does one ship):
`llama-server -hf ggml-org/Julia-1-GGUF -b 2048 -ub 2048 --host 127.0.0.1 --port 8731`.
