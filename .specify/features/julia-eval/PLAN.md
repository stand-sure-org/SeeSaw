# Plan: J1 labelling and evaluation

**Version:** 0.10 (S4 built)
**Date:** 2026-12-18
**Changes:** v0.10: S4 built; the owner reviews once the shadow log has disagreements. v0.9: S3 built; the owner loads it. v0.8: S2b done. v0.7: S2 done. v0.6: S1 done. v0.5: PR #68 review: S1 gains the off-path worker and deadline (3 to 5), S3 the pinned download (3 to 5), S2b the contract rules; total 17. v0.4: Q9-Q12 answered (DECISION O11); S2b adds the additive `/1` fields for `on`; total 13. v0.3: owner decision O9 (DECISION v0.6): J1.3-J1.7 (collector, labelling UI, report) are superseded by the second-opinion increments S1-S4 below. v0.2: J1.1 done; J1.2 prompt variants tried, none close. v0.1: first draft.

**Status (2026-12-16):** J1.1 done (PR #66). Sibling screen done (DECISION v0.6): no model
replaces the rules. J1.3-J1.7 superseded. S1, S2 and S2b done, S3 built (2026-12-17), S4 built (2026-12-18). Next: the owner loads the
sidecar (`scripts/seesaw-agents.sh install --load --enable-capture-autostart`, since E1 passed;
then `seesaw doctor`); once disagreements are logged, `seesaw second-opinion review`, `mark`
and `summary` (DESIGN 9.6.1), then the owner decides `on`, `shadow` or `off`.

| # | Increment | Pts | Owner | Done when |
|---|---|---:|---|---|
| S1 | `SecondOpinionAnswerer` (trigger, modes; no winner) + worker with bounded queue and deadline + gate env config + heartbeat counters; `--julia` renamed `--model` | 5 | - | Unit tests with a fake model; mutation-checked; gate runs unchanged with the mode unset or `off`. With a model that blocks: `shadow` returns before the model does, `on` returns at the deadline without a second label and counts the error. Bad mode or non-loopback URL exits 2; `off` ignores both |
| S2 | Shadow log (dir 700, files 600, daily, prune) | 2 | - | Tests on a temp dir; no captured text in the log; an event decided again (failed store, or handed back at a stop) is asked twice, so the reader gives one line per raw id |
| S2b | `on` mode: additive `/1` fields (`alt_classification` on the memo, `second_opinion` on the payload), producer and open schemas regenerated; consumers told (ypka, Schaumbett) | 2 | - | Contract tests: a consumer ignoring the fields sees today's memo; `alt_classification: "brand_new"` passes the open schema and fails the producer's; `policy.alt_label` gives `other` for it and `None` when absent; `second_opinion` present when the labels agree |
| S3 | Sidecar LaunchAgent (`llama-server -m`, pinned download, alias with the revision) in `seesaw install`, which also sets the gate's mode to `shadow`; `doctor` checks it when mode is not `off` | 5 | **[OWNER]** loads it | `doctor` green with `shadow`; a file with the wrong sha256 turns `doctor` red and the sidecar does not start |
| S4 | `seesaw second-opinion review` (disagreements only) + McNemar summary | 3 | **[OWNER]** reviews | Owner flips to `on`, or keeps `shadow`/`off` |

Superseded (kept for history):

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
