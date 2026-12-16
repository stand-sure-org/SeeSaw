# Decision: J1, Julia 1 vs the heuristic gate on owner-labelled captures

**Version:** 0.5 (synthetic-set screen; labelling on hold)
**Date:** 2026-12-16
**Changes:** v0.5: Julia 1 screened on the synthetic set (results below, table as printed by `--julia`, with keep/drop and order flips); J1.3+ on hold for the owner's choice. v0.4: O7 accepted; O8 keep/drop with wrong drops gated. v0.3: owner answers O5-O7. v0.2: Q4 power note, Q7 options, Q8 option order. v0.1: first draft. Records owner decisions from 2026-12-16; open questions Q1-Q8.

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
| O5 | **Q6 retention:** samples stay on disk until the owner purges them; a `remindctl` reminder nudges the decision (set when the report is accepted, J1.7). |
| O6 | **Q7 anchoring:** no control arm. Labelling is a chore, and blank items make it slower; the pre-fill-source split in the report is diagnostic only. |
| O7 | **Q4 bar (owner, 2026-12-16):** 400 labels at p < 0.05 is not achievable, and p < 0.10 is iffy. Accepted reading: the heuristic is the incumbent and costs nothing to keep, so J1 is "go" only on a clear win (at n = 200 that is about 6-7 points, which does pass p < 0.05); a smaller gain is "no-go for now", and the set is kept to re-score Julia-2 or other models later. |
| O8 | **Q2 keep/drop, and drops cost more (owner, 2026-12-16).** The owner labels keep or drop only; publish and aggregate both score as keep. The two errors are not equal: a wrong keep can be found later in the memos and the gate tuned to drop more, but a wrong drop leaves nothing to see, so it cannot be corrected. Go/no-go therefore rejects any answerer that drops more owner-keep events than the heuristic; wrong keeps are reported, not gated. |

## Synthetic-set screen (J1.1, 2026-12-16)

`uv run python tests/gate/labelled_eval.py --julia http://127.0.0.1:<port>` against
`ggml-org/Julia-1-GGUF` on `llama-server` 1.1.1 (build 12977), 68 synthetic events
(65 aggregate, 3 drop). The synthetic set flatters the heuristic (its rules were written
beside it), so these are upper bounds for the heuristic, but Julia gets no such help and
still trails far behind:

| Measure | Heuristic | Julia, one order | Julia, both orders (Q8) |
|---|---:|---:|---:|
| Label | 62/68 (91.2 %) | 22/68 (32.4 %) | 27/68 (39.7 %) |
| Disposition, exact | 68/68 | 11/68 | 10/68 |
| Actionable | 63/68 | 47/68 | 44/68 |
| Keep/drop right | 68/68 | 55/68 | 62/68 |
| Wrong drops (O8) | 0 | 10 | 3 |
| Latency p50 / p95 | - | 12 / 19 ms | 25 / 37 ms |

Reversing the option order changes Julia's pick for label on 53/68 events (78 %),
disposition 21/68, actionable 13/68: the label answer is mostly position, not content.
Julia's labels collapse onto `other` (16) and `form_or_chat` (13). Prompt variants (minimal
state, `null` criteria, label asked alone, `other` undescribed) scored 15-26/68 on label;
asking keep/drop directly scored 54/68 with 12 wrong drops. Latency is fine; accuracy is not.

**Status:** a clear win (O7) on real captures is implausible from here, and O8 already fails
on the synthetic set. J1.3-J1.6 (collector, labelling, owner labels) are on hold until the
owner chooses: (a) no-go for now, keep the harness for later models; (b) screen sibling
models on the synthetic set first; (c) label anyway.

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
