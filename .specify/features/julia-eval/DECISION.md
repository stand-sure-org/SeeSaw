# Decision: J1, Julia 1 vs the heuristic gate on owner-labelled captures

**Version:** 0.2 (draft, before red team)
**Date:** 2026-12-16
**Changes:** v0.2: Q4 power note, Q7 options, Q8 option order. v0.1: first draft. Records owner decisions from 2026-12-16; open questions Q1-Q8.

## Use case

The gate answers three questions per raw event (`disposition`, `label`, `actionable`;
`src/seesaw/gate/questions.py`) with `HeuristicAnswerer`. Its only accuracy figure
(`tests/gate/labelled/REPORT.md`, 91% label accuracy) comes from 68 synthetic events written
alongside the rules, so it is an upper bound. PLAN J1 (capture-gate) asks for >= 200
owner-labelled real captures, scored for the heuristic and for Julia 1
(`ggml-org/Julia-1-GGUF` on `llama-server` `/v1/systemone`), and a go/no-go on swapping
Julia in.

## Business value

- The first real measure of the gate. ypka triages memos, so a gate that mislabels or drops
  the wrong things puts noise or gaps in front of it.
- A go/no-go on Julia with data behind it, before a sidecar LaunchAgent and model are added to
  the install.
- The labelled set outlives J1: later gate changes (rules, Julia-2, other decision models in
  llama.cpp's `/v1/systemone`: Laya, Lev, OpenJev, Kev) are scored against it.

## Owner decisions (2026-12-16)

| # | Decision |
|---|---|
| O1 | **Blind pre-fill.** Julia 1 runs before labelling. Each event's answers are pre-filled at random from the heuristic or from Julia; the source is hidden; the owner accepts or edits. |
| O2 | **Collect from `SEESAW_RAW`** (1 h retention) through a read-only ordered consumer into a local mode-600 file, capped per app per hour. |
| O3 | **Show the previous event of the same app** next to the one being labelled. |
| O4 | **Stdlib terminal UI.** No browser, no claude.ai, no new dependency. |

## Scope

In: collector, Julia answerer (HTTP client), labelling UI, report (accuracy, latency,
go/no-go note), purge. Out: wiring Julia into the live gate and the sidecar LaunchAgent
(a later increment, and only on a "go").

## Open questions (proposed answers in DESIGN; owner and red team to confirm)

- **Q1** Sampling: stratified reservoir per (app, hour, heuristic keep/drop), 4 per stratum, weighted back to the stream (DESIGN 3.2).
- **Q2** What the owner labels for `disposition`: keep/drop, not publish/aggregate (DESIGN 4.1).
- **Q3** How the event is rendered as Julia's `state`, and whether the prompt (criteria text)
  may be tuned, and on which data (DESIGN 5).
- **Q4** Go/no-go thresholds (DESIGN 6.2). At n = 200, McNemar p < 0.05 needs a gap of about
  6-7 points; a real 5-point gain needs n ~ 400. Label more, or accept p < 0.10?
- **Q5** Which NATS user the collector uses (DESIGN 3.1).
- **Q6** Where samples live, and how long (DESIGN 7).
- **Q7** Anchoring: blind pre-fill still biases toward whichever answer is shown. Diagnostic
  split only, or a 15-20 % no-pre-fill control arm (extends O1)? (DESIGN 6.3)
- **Q8** Julia's answers change with option order (probe, DESIGN 2). Average two orders per
  question (about 2x tokens), if J1.1 shows it helps on the synthetic set?
