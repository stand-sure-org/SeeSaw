# Decision: J1, Julia 1 vs the heuristic gate on owner-labelled captures

**Version:** 0.8 (questions closed)
**Date:** 2026-12-17
**Changes:** v0.8: Q9-Q12 written out, every question given a status (PR #68 review). v0.7: O10 (accuracy is judged from the consumer's side; under-dropping is fine; two labels instead of a winner) and O11 (Q9-Q12 answered). v0.6: sibling models screened (Laya, Lev, OpenJev, Kev-4B); owner decision O9: the heuristic stays primary, a swappable model gives an optional second opinion (default Julia 1), with a config switch; labelling (J1.3-J1.6) replaced by the second-opinion increments (PLAN v0.3). v0.5: Julia 1 screened on the synthetic set (results below, table as printed by `--julia`, with keep/drop and order flips); J1.3+ on hold for the owner's choice. v0.4: O7 accepted; O8 keep/drop with wrong drops gated. v0.3: owner answers O5-O7. v0.2: Q4 power note, Q7 options, Q8 option order. v0.1: first draft. Records owner decisions from 2026-12-16; open questions Q1-Q8.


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
| O9 | **Rules first, second opinion optional (owner, 2026-12-16).** After the sibling screen: a 2.8 GB model at ~0.5 s per event on a Mac without CUDA is the wrong trade. The heuristic stays the gate. A model gives a second opinion when the rules are unsure; Julia 1 is the default for speed and footprint. A config entry turns the second opinion off, and the model is swappable by config, since whatever is picked now will be overtaken within months. |
| O10 | **Judge from the consumer's side (owner, 2026-12-16).** Accuracy that matters is what ypka and Schaumbett can use. Presumptions: (1) under-dropping is compensated for in the consumer, so the gate errs towards keeping; (2) decision-model precision and recall will disappoint on the data we have, so the gate **tolerates two labels**: when the rules and the model disagree, the memo carries both and the consumer decides. Later idea: the previous event from the same source as an interpretive signal for the next (a Markov-chain prior). |
| O11 | **Q9-Q12 (owner, 2026-12-16).** Q9: default `shadow`. Q10: both, not a winner (O10). Q11: best effort, review within the payload TTL; lengthen the decay if that proves too short. Q12: no owner opinion needed; 30 days. |

## Synthetic-set screen (J1.1, 2026-12-16)

`uv run python tests/gate/labelled_eval.py --julia http://127.0.0.1:<port>` (the flag is now `--model`) against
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

**Status (v0.5):** a clear win (O7) on real captures is implausible for Julia 1, and O8 already
fails on the synthetic set.

## Sibling screen (2026-12-16)

The same llama.cpp change serves four more decision models. Same harness, same 68 events;
bar for labelling: label >= 55/68 and 0 wrong drops. Best of one or both orders shown.

| Model | Size (GGUF) | Label | Keep/drop | Wrong drops | Order flips (label) | p50 (one order) |
|---|---:|---:|---:|---:|---:|---:|
| heuristic-v1 | - | 62/68 | 68/68 | 0 | - | < 1 ms |
| Julia 1 | 160 MB Q8_0 | 27/68 | 62/68 | 3 | 78 % | 12 ms |
| Laya | 429 MB Q8_0 | 32/68 | 40/68 | 25 | 24 % | 32 ms |
| Lev | 2.8 GB Q4_K_M | 63/68 | 64/68 | 1 | 0 % | 463 ms |
| Kev-4B | 2.8 GB Q4_K_M | 61/68 | 62/68 | 3 | 7 % | 326 ms |
| OpenJev | 18 GB Q4_K_M (+ vision) | 65/68 | 64/68 | 1 | 3 % | 1.6 s |

None meets the bar. Lev and OpenJev beat the rules on labels but each drops one event the
owner would keep (Lev drops `gh-actions-fail`, a failing CI run), and both break NFR-P8
(<= 40 ms) by 10-40x. OpenJev needed a 30 s client timeout.

**Second-opinion check (Julia 1, both orders).** On the 15 events where the rules' label
confidence is < 0.7, the rules are right on all 15 and Julia on 7; on the 3 events the rules
drop (all correct), Julia says publish on all 3. On this set a second opinion can only lose.
The set flatters the rules (written beside them), so real captures may differ: that is what
shadow mode (DESIGN 9) measures.

**Status (v0.6):** no-go on replacing the rules (O9). Next: the second opinion, DESIGN 9.

## Scope

In (v0.6): Julia answerer (HTTP client, done), synthetic-set harness (done), second opinion in
the live gate (DESIGN 9): config, shadow log, sidecar LaunchAgent. Out: the labelling
collector and UI (J1.3-J1.4; superseded by shadow mode plus reviewing disagreements only).

## Questions (all closed)

- **Q1** How events are sampled for labelling. *Moot: collector superseded (O9).*
- **Q2** What the owner labels for `disposition`. *Answered: O8, keep/drop.*
- **Q3** How the event is rendered as Julia's `state`, and whether the prompt may be tuned.
  *Closed in J1.1/J1.2: DESIGN 5 as built; tuned on the synthetic set only, no variant came close.*
- **Q4** Go/no-go thresholds. *Answered: O7.*
- **Q5** Which NATS user the collector uses. *Moot: collector superseded (O9).*
- **Q6** Where samples live, and how long. *Answered: O5; moot since O9 (no samples are collected).*
- **Q7** A control arm against pre-fill anchoring? *Answered: O6, none; moot since O9.*
- **Q8** Average two option orders per question? *Closed by the screen: yes. Julia's label goes from
  22/68 to 27/68 and wrong drops from 10 to 3, so the second opinion asks both orders (DESIGN 9.1).*
- **Q9** Default mode once the sidecar is installed, `shadow` or `on`? *Answered: O11, `shadow`.*
- **Q10** When the rules and the model disagree, which label wins? *Answered: O10/O11, neither; both
  are carried.*
- **Q11** Reviewing disagreements needs the text, which expires with the payload: review within
  the TTL, or store the text of disagreements? *Answered: O11, within the TTL, best effort.*
- **Q12** How long is the shadow log kept? *Answered: O11, 30 days.*
