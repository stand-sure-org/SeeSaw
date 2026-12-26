# Design: J1 labelling and evaluation

**Version:** 0.17 (app role and title-only replays)
**Date:** 2026-12-26
**Changes:** v0.17: 9.9, two offline replays: the app's role is not sent to the model (capture-gate PLAN A3 parked), and title-only events are still asked. v0.16: owner decision 2026-12-24: memos feed periodic summaries, so `on` waits up to 1.5 s (was 40 ms, at which only 50% of answers arrived), within a rolling budget of 2.5 s of waiting per 30 s (the `ack_wait`) so a burst cannot push a hold past `ack_wait` (9.5). Notifications are ypka's to design. v0.15: `summary` adds the share of answers inside the `on` deadline, the second label's usefulness (model right or both useful, over all marks) with a 95% Wilson interval, and marks by app; `review --shuffle` samples across bursts (9.6.1). v0.14: the shadow log showed 10 of 495 questions refused as too large (up to 2,801 tokens against a 2,048 batch); the sidecar runs at `-b 8192 -ub 8192` and the gate cuts the state to 7,168 UTF-8 bytes (sections 5 and 9.3.1). v0.13: the shadow log records each event's app process, whether its window changed, and the rules' label of the previous kept event of that process; `summary` counts how often that label matched the rules, the model and the owner's marks (9.4, 9.7). Nothing decides on it. v0.12: Gemini Decision 2 as an offline reference on the synthetic set only (`labelled_eval.py --reference gemini`, 9.8): labels 97% against Julia's 32-40%, so the label wording is not what fails; disposition is gate policy; two sharper `actionable` wordings helped the reference and hurt Julia, so `CRITERIA` is unchanged. v0.11: S4 built: `review`, `mark` and `summary` as separate commands, payloads read as seesaw-consumer, the marks file, the summary (9.6.1). v0.10: S3 built: the pinned download, the sidecar's flags and LaunchAgent, the script's options, the doctor's checks (9.3.1). v0.9: S2b built: `on` publishes the second label; the answer is checked against the contract on the worker (9.2). v0.8: S2 built: the log's keys, files, pruning and one line per event on reading (9.4), `second_opinion_log_error` (9.5), aggregated events in the review (9.6). v0.7: S1 built: dropped events are not asked (9.1), counters listed (9.5), the client ignores proxies (section 2). v0.6: PR #68 review: `shadow` runs off the gate path, `on` has a 40 ms deadline (9.5); unset means `off`, bad values exit 2 (9.2); contract rules for the second label (9.2); pinned model revision (9.3). v0.5: section 9 after O10/O11: `on` carries two labels (additive `/1` fields), default `shadow`, review best effort within the TTL, consumer-side judgement, Markov prior noted. v0.4: section 9, second opinion (O9): modes off/shadow/on, trigger, merge rules, config, shadow log, sidecar; sections 3-4 (collector, labelling) superseded. v0.3: loopback-only URL, `last_flips`, error handling (section 2, PR #66 review). v0.2: noul and option-order probe (section 2, Q8); stratified reservoir sampling with weights (3.2); reproducibility fields; McNemar power at n = 200 (6.2); control-arm option (6.3). v0.1: first draft.

## 1. Shape

```
SEESAW_RAW (1 h) ──ordered consumer──▶ seesaw j1 collect ──▶ samples.jsonl (600)
                                         │ DispositionModel(Recording(Heuristic))
                                         │   = the gate's own state + heuristic answers
                                         ▼
llama-server Julia-1 ◀──HTTP── seesaw j1 label ──▶ labels.jsonl (600)
 (owner-run sidecar)            blind pre-fill, accept/edit
                                         ▼
                                seesaw j1 report ──▶ report markdown (aggregates only)
                                seesaw j1 purge
```

Package `src/seesaw/j1/` (collect, store, label, report); `JuliaAnswerer` lives in
`src/seesaw/gate/julia.py` because it implements the gate's `Answerer` port and is the
swap-in if J1 says go. CLI: `seesaw j1 collect|label|report|purge`. Stdlib only
(`urllib.request`, `json`, `random`, `statistics`), plus the `nats` client already in use.

## 2. Julia answerer (`seesaw.gate.julia`)

- `JuliaAnswerer(url, timeout_s=2.0)`, `method = "julia-1"`. Implements `Answerer.answer`:
  renders `GateState` (section 5), POSTs `{"state": ..., "questions": ...}` to
  `{url}/v1/systemone`, maps the reply to `Answer`:
  - `choice`: `choice`, `probabilities`, `confidence` as returned.
  - `noul`: the reply carries one number, `{"type": "noul", "noul": p}`. **Probe
    2026-12-16** (Julia-1 Q8_0, Homebrew llama.cpp 1.1.1, 6 hand-written states, 3 clearly
    actionable, 3 clearly not): **without `criteria`, `noul` is meaningless** (a failing test
    0.015, a crash loop 0.003, a Wikipedia page 0.61). With `criteria: {"true": ...,
    "false": ...}` it follows the `true` text (swapping the texts flips a crash loop from
    0.997 to 0.008), so p = P(true), but 2 of 6 were still wrong in each orientation
    (Wikipedia 0.998 "must act"). So `actionable` is asked as a **`choice` between
    `action_needed` and `no_action`** with criteria text, mapped to `{"yes", "no"}`; it is
    scored, but the go/no-go does not rest on it (section 6.2).
  - **Option order matters.** The same `choice` with its two options swapped changed the
    answer on 3 of 6 states (a passing test run: `no_action` 0.98 -> `action_needed` 0.97).
    Mitigation, to be measured in J1.1 on the synthetic set (**Q8**): ask each `choice`
    question in two orders (as given, and reversed) in one request (two question keys) and
    average the probabilities. Cost: about 2x input tokens (latency measured, ~8-25 ms per
    call warm). J1.1 reports single-order vs averaged accuracy and the flip rate.
- Questions are converted from our `Question` (options tuple) to the server's
  `criteria` mapping (option -> description or null); descriptions come from a
  `CRITERIA` table in `julia.py` (section 5).
- Records `elapsed_ms` per call, `usage.input_tokens` and the reply's `model` (exposed for
  the report, not in `Answer`). Each label record also stores the prompt hash (section 5),
  the `model` string and `llama-server --version`, read once per `label` session, so a
  `brew upgrade llama.cpp` mid-run shows up as two result groups.
- The URL must be http(s) on a loopback host (`127.0.0.1`, `::1`, `localhost`); anything
  else is a `ValueError`, so captured titles, URLs and text never leave the machine
  (local-first; PR #66 review). The client uses no proxy: `urllib` otherwise honours
  `http_proxy` and the macOS proxy settings even for 127.0.0.1, and sent the text there (S1).
  `last_flips` records, per question with both orders,
  whether the reversed order picked differently (the Q8 flip rate).
- Errors (connection, timeout, HTTP error, bad JSON, missing answer, probabilities non-finite,
  outside [0, 1] or all zero) raise `JuliaError`; J1 records the failure on the sample. (The
  live gate would need a fallback; out of scope.) A malformed `usage` counts as 0 tokens,
  since it is telemetry. The one `ValueError` is a `score` question, a programmer error (J1
  asks none). `actionable` is normalised over its two options, since the server's
  probabilities need not sum to 1.

## 3. Collector (`seesaw j1 collect`) - superseded by section 9 (v0.4)

### 3.1 Reading
- Ordered (ephemeral) consumer on `SEESAW_RAW`, deliver-new by default or
  `--from-seq N`; the gate's durable is untouched. Connects as **`seesaw-gate`** with the
  password from env (`fnox exec`), never argv (**Q5**: the gate user is unrestricted in the
  SEESAW account; a dedicated read-only user is cleaner but needs a provision change and a
  new secret; proposed: reuse the gate user, local-only, owner-run).
- Runs until SIGINT/SIGTERM; prints a one-line tally every 60 s to stdout (UI output of an
  owner-run tool, like `seesaw peek`; not a log event; failures go through
  `seesaw.log.EVENTS`). Stores the last stream seq in `collect.state.json`; on restart within
  the 1 h retention it resumes from there.

### 3.2 Gate state and sampling
- Every event (sampled or not) goes through a private
  `DispositionModel(RecordingAnswerer(HeuristicAnswerer()))`, with `tick` called on event
  time. The recorder keeps the `GateState` and the answers of the last call, so a sample
  carries exactly the flags (`duplicate`, `window_changed`, `text_changed`) and heuristic
  answers the gate would compute. Known gap: the collector's model starts empty, so the
  first event per app has `window_changed = true`.
- Skipped: `visual` events (never dropped or aggregated, so nothing to judge), events with
  no text and no title (nothing to show), private-window events (should not exist; counted).
- **Q1 sampling: stratified reservoir.** Stratum = `(bundle_id, UTC hour, heuristic keep or
  drop)`. Each stratum keeps a uniform random reservoir of `--per-stratum 4` events
  (Algorithm R, seeded) and counts every event it sees (`N`). When the hour ends (or on
  shutdown, for the partial hour) the reservoir is written with `N` and `n` on each sample, so
  every sample carries weight `N / n`. Why: drops (repeats, no-change) are the bulk of the
  stream and would crowd out the rest; first-come caps would oversample the start of each
  hour; and stratifying on the heuristic's decision is only fair to the comparison if the
  report can weight back to the real stream. The report shows both the sample accuracy
  (the labelled set as is) and the stream-weighted estimate. Stops at `--target 300`
  samples (>= 200 needed; headroom for skips). Strata counts also go to
  `collect.state.json`.
- The previous event of the same `(bundle_id, pid)` is stored with each sample (title, url,
  text truncated to 1 KiB) for display (O3), whether or not it was sampled.

### 3.3 Sample record (one JSON line)
`{id, seq, ts_ms, family, event (RawEvent JSON), prev (or null), state_flags, heuristic
(answers), heuristic_decision ("drop:duplicate" | "drop:low_info" | "hold" | "publish"),
stratum, stratum_n_seen, stratum_n_sampled}`.
`family` uses the labelled-set families (terminal, browser, ide, document, chat, other) from
the adapter id and bundle tables.

## 4. Labelling (`seesaw j1 label`) - superseded by section 9.6 (v0.4)

### 4.1 What the owner answers (Q2)
- `keep` or `drop` (not publish/aggregate: the heuristic never publishes at once, and for a
  human the timing split is not judgeable). Scoring maps `publish` and `aggregate` to keep.
- `label`: one of the 8 `LABELS`.
- `actionable`: yes/no.
- `skip` (unjudgeable, e.g. truncated nonsense) and `flag` (a privacy problem: secret or
  private content got through the scrubber; reported to the owner as a capture bug, and the
  sample is excluded and purged at once).

### 4.2 Blind pre-fill (O1)
- On first sight of a sample, `label` calls Julia (if not cached), stores Julia's answers
  and latency on the label record, then picks the pre-fill source with
  `random.Random(seed)` per sample (seed from `--seed`, default from the sample id, so a
  re-run shows the same pre-fill). The source is stored, never shown.
- If Julia fails for a sample, the heuristic pre-fills it and the record says
  `julia: error` (scored as a Julia miss on every question; counted in the report).

### 4.3 Screen (line-based, stdin/stdout; testable with fakes)
```
[37/300] Ghostty (terminal) 14:02:11  dup=no window=yes text=yes
previous: "uv run pytest" | 3 passed
title: uv run pytest     url: -
--- text (12 lines) ---
FAILED tests/gate/test_model.py::test_release - AssertionError ...
---
keep: keep   label: error_output   actionable: yes
[Enter]=accept  k/d=keep/drop  1-8=label  a=toggle actionable  s=skip  f=flag  m=more  q=quit
```
- Text shown up to 30 lines / 3 KiB; `m` shows the rest. Commands combine on one line
  (`d 4 a`). Enter with no input accepts. Every answer is appended to `labels.jsonl` at once
  (crash-safe); resuming skips labelled ids. `u` undoes the last record (appends a tombstone).

## 5. Rendering the state for Julia (Q3)

`state` is a JSON object: `app`, `bundle_id`, `adapter`, `title`, `document`, `url`,
`text` (truncated to 4000 chars, about 1,000 tokens of English), `text_source`, `text_truncated`,
`duplicate_of_recent`, `window_changed`, `text_changed`. Our current `QUESTIONS`
instructions are used unchanged; `CRITERIA` gives one-line descriptions per label
(e.g. `error_output`: "a failure, error message, stack trace or failing test output").

Prompt tuning: allowed only against the synthetic set (`tests/gate/labelled/events.jsonl`),
before labelling starts; the prompt is frozen (hashed into every label record) once
labelling begins, so the owner set is a clean test set. A changed prompt after that means a
new hash and a separate result column.

## 6. Report (`seesaw j1 report`)

### 6.1 Contents
Per question, for heuristic and Julia: accuracy on labelled, non-skipped samples; by family
and by owner label; confusion matrix for `label`; keep/drop precision and recall (a wrong
drop loses context, a wrong keep adds noise, so both are shown). Julia latency p50/p95/max
and input tokens p50/p95. Paired comparison per question: McNemar exact test on the
discordant pairs. No event text, titles or URLs in the report: only counts.

### 6.2 Go/no-go (Q4, proposed; the power numbers below are for the owner's choice)
Go if, against the heuristic, Julia is **better on `label` accuracy by >= 5 points with
McNemar p < 0.05**, **no more wrong drops than the heuristic** (owner-keep events it drops; DECISION O8: a wrong drop cannot be found later, a wrong keep can; wrong keeps are reported, not gated), and
**p95 latency <= 50 ms** on this machine. Otherwise no-go; a near miss is recorded as
"re-evaluate with a newer model" (Julia-2, other `/v1/systemone` models) against the same
set. `actionable` is reported, not gated (section 2 probe).

Power at n = 200: a 5-point gap is 10 more events right for Julia than for the heuristic.
McNemar's exact test only sees discordant pairs (one right, the other wrong). With 30
discordant pairs, a 20/10 split gives p ~ 0.10; p < 0.05 needs about 21/9 at 30 or
27/13 at 40 (gaps of 12 and 14 events: 6-7 points at n = 200). So **at n = 200 only a gap
of about 6-7 points or more can pass**; a real 5-point gain needs n ~ 400. The owner chooses: label more, or
accept "label better by >= 5 points, p < 0.10" as the bar.

### 6.3 Anchoring check (Q7)
Owner agreement with each answerer is split by pre-fill source. If agreement with X is much
higher when X pre-filled, the bias is real. Halving the set to the "other source
pre-filled" half would leave about 100 samples, too few for section 6.2, so the owner
chooses (**Q7**):
- (a) the split is diagnostic only; if bias shows, label more rather than halve; or
- (b) a **control arm**: a random 15-20 % of samples are shown with no pre-fill (blank
  answers), and accuracy on that arm is the unbiased check. This extends O1, so it is the
  owner's call.

## 7. Files, privacy, retention (Q6)

- Directory `~/Library/Application Support/SeeSaw/j1/` (mode 700); files mode 600, created
  with `os.open(..., 0o600)`: `samples.jsonl`, `labels.jsonl`, `collect.state.json`.
  Samples hold scrubbed captured text, the same content as the 24 h payload KV, but on disk
  with no TTL.
- Never in the repo. `.gitignore` is not relied on: the path is outside the repo.
- `seesaw j1 purge` deletes the samples and labels after the owner accepts the report;
  `purge --flagged` runs automatically on a `flag`. Default retention: until purge (the set
  is reused for later models, DECISION "Business value"); the owner may prefer a fixed date.
- The committed report lives in `reviews/j1-report-<date>.md` here.

## 8. Testing

TDD with fakes: a fake `/v1/systemone` (stdlib `http.server` on port 0) for
`JuliaAnswerer` (mapping, noul, errors, timeouts); the collector against an in-memory list
of `RawEvent`s (sampling caps, drop share, skips, prev, state flags equal to a reference
`DispositionModel` run); the UI against scripted stdin (accept, edits, skip, flag, undo,
resume, blindness: the source never appears in output); the report on fixed label sets
(accuracy, McNemar, latency percentiles, the anchoring split). One `manual`-marked test
against a real `llama-server` confirms the noul meaning and the probe response shape.
Integration: the collector against the ephemeral nats-server harness.

## 9. Second opinion (O9-O11; v0.6)

The heuristic stays the gate. A `/v1/systemone` model is asked only where the rules are
unsure, and only ever on the label. Accuracy is judged from the consumer's side (O10):
the gate errs towards keeping, and when the two disagree it passes both labels on.

### 9.1 Shape
- `SecondOpinionAnswerer(primary, second, *, mode, below)` implements `Answerer`;
  `DispositionModel` is unchanged apart from carrying the second label. `primary` is
  `HeuristicAnswerer`, `second` a `JuliaAnswerer` (any `/v1/systemone` model) with
  `both_orders=True`, asked the `label` question alone.
- **Trigger:** the primary's `label` confidence is below `below` (default 0.7: today that is
  `other` 0.5, `prose` 0.6, `code` from text alone 0.65), and the rules do not drop the
  event: a dropped event gets no memo, so a second label has nowhere to go. Nothing else is
  ever asked (15 of 68 synthetic events; 2 more are unsure but dropped).
- **No winner (Q10, O10).** The primary label stays `classification` everywhere, so a
  consumer that ignores the new fields sees exactly today's memo. When the model's label
  differs, it is carried alongside (9.2). `actionable` is still derived from the primary.
- **Never the disposition.** The model may not drop (O8, O10), and the screen shows Julia 1
  would turn every correct drop into a publish.

### 9.2 Modes (`SEESAW_GATE_SECOND_OPINION`) and what consumers see
- `off`: never called. **An unset variable means `off`**: the gate reads only its
  environment and cannot tell whether a sidecar is installed.
- `shadow` (the installed default, Q9): `seesaw install` writes
  `SEESAW_GATE_SECOND_OPINION=shadow` into the gate's LaunchAgent when it installs the
  sidecar (S3). Asked on trigger, off the gate path (9.5), logged (9.4); memos and payloads
  unchanged.
- `on`: as `shadow`, but the gate waits for the answer (9.5) and publishes it, additive
  within `/1` (DESIGN capture-gate 7.4, AC6.3; consumers already ignore unknown fields):
  - memo: `alt_classification`, present only when it differs from `classification`;
  - payload: `second_opinion: {label, confidence, method, scores, decision_ms}`, present
    whenever the model answered, **including when the labels agree**; absent when it was not
    asked or failed. `method` is the reply's `model` string.
- **Contract rules for both.** Absent, never null. `alt_classification` and
  `second_opinion.label` use the same extensible enum as `classification` in the open
  schemas (`anyOf: [{enum}, {type: string}]`) and the closed `Label` in the producer schema.
  The reference policy gains `alt_label(memo)`: `normalise("classification", ...)`, or
  `None` when the field is absent. (A swapped model cannot invent a label, since the client
  only picks from the options it sent; the rule is for labels added to `Label` later.)
- **A second opinion can never cost an event.** The answer is put in contract form
  (`contracts.models.SecondOpinion`) on the worker thread, so one the contract rejects counts as
  `second_opinion_error`; in a payload it would fail validation and the event would be retried
  until lost. `method` is at most 128 characters (a longer model name is cut); `decision_ms` is
  whole milliseconds. An aggregate carries the winner's opinion, like its `classification`.
- Fixtures: `contracts/fixtures/second-opinion` (labels differ) and
  `forward-compat/memo-future-alt-label.json`.
- Consumers (ypka, Schaumbett) are told before `on` ships; the open consumer schemas are
  regenerated with `uv run python -m seesaw.contracts contracts`.
- **Bad values:** an unknown mode, or, when the mode is not `off`, a URL that is not http(s)
  on loopback or a timeout out of range, is a `ConfigError`: exit 2 before connecting, as for
  every other gate setting (`gate/config.py`). Falling back to `off` would hide the typo. With
  `off` the other second-opinion settings are not read, so `off` always works.

### 9.3 Swapping the model
- The model is whatever the sidecar serves; the gate only knows the URL
  (`SEESAW_GATE_SECOND_OPINION_URL`, loopback only, default `http://127.0.0.1:8731`).
  The sidecar's model is its own setting: `SEESAW_SIDECAR_HF_REPO` (default
  `ggml-org/Julia-1-GGUF`) and `SEESAW_SIDECAR_HF_FILE` (the GGUF in it).
- **Pinned.** `llama-server -hf` has no revision option and follows the repo's latest push, so
  the sidecar does not use it. `seesaw install` resolves the repo to a commit, downloads the
  file at that commit, and records repo, file, commit and sha256 in a lock file beside it
  (the shipped default has its commit and sha256 in the source; for another repo they are
  recorded on first install). The sidecar starts as `llama-server -m <local file>` only if the
  sha256 matches; `doctor` is red if it does not. Weights change only by re-running install.
- The sidecar passes `--alias <repo>@<commit, 12 chars>`. `/v1/systemone` returns the alias as
  the reply's `model` (checked 2026-12-17 on 1.1.1), which is logged with every opinion (and is
  `second_opinion.method` in `on`), so a swap or a new revision shows up in the data.
- **Swap check:** `labelled_eval.py --model URL` (renamed from `--julia`) before switching;
  the `CRITERIA` text was written for Julia and may need retuning.

#### 9.3.1 The sidecar as built (S3, 2026-12-17)
- There is no `seesaw install` command: installing is `scripts/seesaw-agents.sh install`, which
  the owner runs. "`seesaw install`" in this document means that script.
- **Default model** (`seesaw.sidecar.model.DEFAULT`): `ggml-org/Julia-1-GGUF`, file
  `Julia-1-Q8_0.gguf` (168,166,400 bytes), commit `28ada03933a77bd332c197dc86fc2cb24e43b8f9`,
  sha256 `ff6cbbe856f1810a8b171528ea908d3b43b5742e73f0698689467559078f347d`.
- **`seesaw sidecar fetch`** (run by the script from the gate's venv) installs into
  `~/Library/Application Support/SeeSaw/models/` (dir 700, files 600): the file as
  `<name>-<commit12>.gguf`, and `sidecar.lock.json` (repo, file, commit, sha256, size).
  - Which model: `SEESAW_SIDECAR_HF_REPO` / `SEESAW_SIDECAR_HF_FILE`, else the lock's, else the
    default. So a plain re-install keeps a swapped model; to go back, set the repo to the
    default's. A repo other than the default needs its file named too.
  - The default always follows the pin in the source. Another model's commit and sha256 are
    asked from the Hugging Face API once, **before** the download, then kept by the lock. To
    move it to its repo's latest commit, delete the lock file and install with both variables.
  - The download goes to a `.part` file beside its destination, stops at the expected size, and
    is renamed into place only when size and sha256 match; the lock is written after that. https
    only, on every redirect. Nothing is downloaded when the file already matches. An earlier
    model's file is left on disk.
  - A damaged lock is an error, not a missing one: the default would replace the owner's choice.
- **`seesaw sidecar run`** (the LaunchAgent's program) reads only the lock, never the two
  variables. It checks the sha256 (about 0.3 s), then `exec`s `llama-server -m <file> --alias
  <repo>@<commit12> -b 8192 -ub 8192 --host 127.0.0.1 --port 8731 --cors-origins localhost -lv 1
  --no-slots --no-ui --offline`, without any inherited `LLAMA_*` or `HF_*` variable (each option
  can also come from `LLAMA_ARG_*`). On a mismatch it exits 1 without starting the server.
  - **Privacy flags, checked on 1.1.1:** by default every web page may call the server, and
    `/slots` is on. With these flags a foreign origin gets 403 and `/slots` 501. At log
    level 2 the warning for a malformed request quotes a piece of it; level 1 does not, and
    still shows a failed start (e.g. the port is taken).
  - **Limit (v0.14):** an encoder reads each sequence (the state plus one question) in one
    micro-batch, so the server refuses (500) a sequence longer than `-ub`. At 2048 that cost 10
    of 495 questions (2%); 4,000 characters were measured at 2,265 tokens (code), 3,884 (hex)
    and 8,549 (CJK), so characters do not bound tokens. Now `-b`/`-ub` equal the model's
    context (8,192), and `render_state` cuts the state as sent to `STATE_BYTES_MAX` = 7,168
    UTF-8 bytes. The tokenizer is byte-level BPE, so tokens <= bytes, and about 1,000 tokens
    are left for a question. Over budget, title and document are cut to 512 bytes and the URL to
    1,024, then the text's tail (which sets `text_truncated`), then the window fields again.
    ASCII text of 4,000 characters is never cut. Measured on this M5 Max: worst cases 0.6-0.9
    s for all six sequences idle, 2.2-2.9 s under load (load average 7), so the call timeout is 5 s
    (was 2 s); about 900 MB resident against 180 MB.
- **LaunchAgent** `com.standsure.seesaw.sidecar`: no fnox, no environment, RunAtLoad,
  `KeepAlive {Crashed: true}`, so a wrong hash, a missing `llama-server` or a taken port stays
  stopped instead of restarting every 10 s. `llama-server` is an absolute path in the plist
  (`--llama-server`, default `/opt/homebrew/bin/llama-server`; launchd's PATH has no Homebrew).
  - **To check before `on`:** `ProcessType Background` lets macOS throttle the server, and the
    8.8 ms p50 (9.5) was measured from a terminal. Compare it with `ms` in the shadow log; if it
    is much higher, try `ProcessType Standard`.
- **The script** installs the sidecar by default (Q9), before the gate, and gives the gate's plist
  `SEESAW_GATE_SECOND_OPINION=shadow`. As before, nothing is loaded without `--load`.
  - `--no-second-opinion` installs no sidecar, leaves the mode unset (`off`), and stops and
    removes an earlier sidecar. While one is loaded that needs `--load`, else exit 2 with
    nothing changed: the loaded gate would keep asking it.
  - A failed fetch does not stop the install, which may already have stopped the gate. The rest
    is installed and the script exits 1. The mode is `off` if no sidecar was installed before;
    otherwise the sidecar keeps its model. A first install without `llama-server` ends the same
    way (no download, `off`, exit 1); with a sidecar installed it is only a warning.
  - `uninstall` and `status` cover the third agent; `uninstall` keeps the model.
- **`doctor`** reads the mode and URL from the installed gate plist, as the gate would
  (`second_opinion.mode`). When the mode is not `off`: `launchd.sidecar` (loaded and running; a
  missing `llama-server` is named first), `sidecar.model` (the file matches its lock) and
  `sidecar.server` (`GET /v1/models` on the gate's URL gives the locked alias). `off` with a
  sidecar still installed is a WARN.

### 9.4 Shadow log
- `seesaw.gate.second_log.OpinionLog`: one JSON line per question asked, in
  `~/Library/Application Support/SeeSaw/second-opinion/YYYY-MM-DD.jsonl` (UTC date of writing;
  dir 700, files 600). **No captured text.**
- Keys, all always present: `raw_id`, `ts_ms` (when written), `bundle_id`, `mode`,
  `rules_label`, `rules_confidence`, `model_label`, `model_confidence`, `probabilities`,
  `model`, `ms`, `agree`, `late`, `error`, `pid`, `window_changed`, `prev_label`, `prev_ms`.
  Without an answer the model's keys and `agree` are null. Lines written before v0.13 lack the
  last four; readers treat a missing key as unknown. `error` is exception type names only (`JuliaError/TimeoutError`), since a message can
  repeat what the server sent. `late` (`on` only): the gate had stopped waiting; a late answer is
  still logged, with its true latency.
- **One event can have several lines.** It is decided and asked again after a failed store, and
  after every gate stop that hands held events back, then by another process. So nothing is
  deduplicated on writing: `second_log.read` returns one line per raw id, the last with a model
  label, else the last. Lines that do not parse are skipped. Use `read`, not the raw files.
- Retention 30 days (Q12), by the date in the file name: pruned at gate start **in every mode**,
  so `off` does not keep old logs for good, and with the first line of each day, since a gate can
  run for weeks. A gate that runs for weeks in `off` prunes at its next start.
- A log that cannot be written costs `second_opinion_log_error`; a prune that fails logs
  event 3028. Neither stops the gate.

### 9.5 Latency and failure
- **`shadow` never delays the gate.** `decide` returns the rules' answer at once and puts the
  state and the rules' label on a bounded in-memory queue (32). One worker thread asks the
  model (2 s timeout) and writes the log line. A full queue drops the new item and counts
  `second_opinion_dropped`; items left at shutdown are discarded, and the stop does not wait
  for a call in flight. The longer timeout is
  deliberate: the log records the true latency, so a slow model is measured, not just
  reported as failed.
- **`on` waits, up to a deadline:** `SEESAW_GATE_SECOND_OPINION_TIMEOUT_MS`, default 1500, at
  most 2500 (NFR-P8, revised v0.16; was 40). The deadline bounds the whole call; `urllib`'s
  timeout is per socket operation, so the gate waits on the worker's result instead. Memos feed periodic summaries, so a wait of
  seconds costs nothing a consumer sees; at 40 ms only 50% of live answers arrived in time
  (p50 40 ms, p95 393 ms under load). The bound that matters is `ack_wait` (30 s): the gate
  handles one message at a time, so back-to-back waits in a burst delay the tick that
  releases held events. Hence a **wait budget**: at most 2.5 s of waiting in any 30 s, as long as
  `ack_wait` so it bounds all waiting during one hold (`WAIT_BUDGET_S`, `BUDGET_WINDOW_S`); an event past it keeps the rules' label alone and
  counts as `second_opinion_dropped`. `check_timing` counts the budget, not one deadline:
  with the default NATS timeouts the longest hold is 6 s + 0.25 s + 4 x 5 s + 1 s = 27.25 s,
  leaving 2.75 s. Notifications that must be fast are ypka's to design (the rules' label is
  there at once). If the worker is still busy with an earlier
  call, the event is not asked, and that counts as `second_opinion_dropped`. Julia 1, label alone in both orders:
  p50 8.8 ms, max 10.7 ms (68 synthetic events). A model slower than the deadline (Lev,
  Kev-4B, OpenJev) is only usable in `shadow` unless the owner raises it.
- On a timeout or `JuliaError` the rules' answer stands alone, `second_opinion_error` counts in
  the gate heartbeat, and the log records the failure.
- Heartbeat counters: `second_opinion_asked`, `second_opinion_differed`,
  `second_opinion_error`, `second_opinion_dropped`, `second_opinion_log_error`.

### 9.6 Deciding `shadow` -> `on` (replaces sections 3-4)
- The question is whether a second label helps the consumer, not which label is "true".
  `seesaw second-opinion review` lists disagreements from the log and shows each event's
  text from the payload KV **while it lives** (best effort, Q11; lengthen the TTL if too
  few survive), and the owner marks: rules right / model right / both useful / neither.
- Aggregated events have one payload, stored under the winner's raw id, so a logged event that
  was not the winner has no text of its own to show. S4 says so and skips it.
- McNemar on rules-right vs model-right uses only these discordant events; "both useful"
  is the case for `on` even without a winner.

#### 9.6.1 The review as built (S4, 2026-12-18)
- **Three commands, no prompts**, so each step runs from anywhere, one `!` line at a time:
  - `seesaw second-opinion review [--all] [--limit N] [--url URL]`: unmarked disagreements
    (`agree` false and a model label), oldest first, at most 20. Each shows the raw id, the
    bundle, both labels with their confidences, the window's title, document and URL, how many
    events an aggregate stands for, up to 600 characters of text, and the command that marks it.
    Captured text is cleaned before printing: no control characters reach the terminal.
  - `seesaw second-opinion mark RAW_ID rules|model|both|neither`: refused (exit 2) unless the
    id is a disagreement in the log.
  - `seesaw second-opinion summary`: events asked, answered, failed, late; agreement; latency
    p50/p95/max against Julia 1's 8.8 ms; the five commonest `rules -> model` pairs; marks by
    verdict; exact two-sided McNemar on rules right vs model right, flagged as too few to decide
    under 10. "Both useful" is reported beside it, outside the test.
- **Payloads are read as `seesaw-consumer`**, whose rights on the KV are direct gets only; not
  the gate, which holds the whole account. Its password comes from the environment, else
  `fnox get SEESAW_NATS_CONSUMER_PASSWORD`; the URL follows the doctor's rule (`--url`, then
  `SEESAW_NATS_URL`, then capture.toml; loopback only). With nothing to review it does not
  connect. A connection failure prints the exception type only (exit 1); no password exits 3.
- **No text, not offered.** A line older than the payload TTL (24 h) is not asked for. A missing
  key inside the TTL is counted as "not stored under its own id" (the folded event of an
  aggregate, or deleted); an unparsable payload as "unreadable". The log cannot tell these
  apart, so none of them is offered for marking.
- **Marks:** `second-opinion/marks.jsonl` (dir 700, file 600, no symlink): raw id, verdict, both
  labels, time; never text. A later mark for the same event replaces the earlier one on
  reading. The name is not a daily file's, so the 30-day prune keeps it, and the summary counts
  verdicts whose log lines have gone.

- **The case for `on`, measured (v0.15).** McNemar counts only the marks where one side was
  right, and so says nothing about `both`. `summary` therefore also prints:
  - the second label's usefulness, (model right + both useful) over all marks, with a 95%
    Wilson interval (15 marks on 2026-12-24: 9, 60%, CI 36-80%). This is a share of
    *disagreements*; of all answered events it is about that times the disagreement rate;
  - the share of answered calls inside the `on` deadline: 50% at 40 ms on 2026-12-24, which is
    why v0.16 raised it to 1.5 s. It is a ceiling, since in `on` time queued behind another
    call counts too, and a useful label that misses the deadline is not published;
  - marks by app, because captures come in bursts: 3 of the first 5 "rules right" were one
    app, and marks in one burst are not independent.
  `review --shuffle` lists the disagreements that still have text in random order, so one
  session samples across apps. Log order stays the default, because neighbouring events can
  help in judging one.

### 9.7 Later (not in S1-S4)
- **Markov prior (O10):** the previous event from the same source (bundle, window) as a
  signal for the next: e.g. pass the previous label into the model's `state`, or let the
  rules keep a label when the window is unchanged. Measure in shadow first.
- **Measuring it (v0.13, built).** The source is the app process (`bundle_id`, `pid`), the
  gate's own unit for `window_changed`; no title is hashed or logged, since a hash of a
  guessable title is the title. For every event the rules do not drop, `SecondOpinionAnswerer`
  remembers its rules label (in memory, the last `PREV_MAX` = 64 processes). A logged question
  carries the previous one's label (`prev_label`), the gap (`prev_ms`), and `window_changed`.
  An event decided again keeps its own previous. `seesaw second-opinion summary` splits by
  same window / window changed and counts previous = rules, previous = model, and, on marked
  disagreements with a single right label, previous right against rules right and model
  right. Counts, not rates: the log only holds the events the rules were unsure of.
- **Where a prior may help, and where not.** Labels within an unchanged window, and the tie
  when the rules and the model disagree. Never `disposition` (policy, 68/68 by rules) and not
  `actionable`: what matters there is change, a new message in the same window, which a
  same-as-before prior pushes against.

### 9.8 Offline reference: Gemini Decision 2 (2026-12-18)
- **Why:** to tell whether Julia's misses come from our questions and criteria or from the model.
  Gemini Decision 2 takes the same request shape as Julia 1 (state plus typed questions, back
  come probabilities), so the same `QUESTIONS` and `CRITERIA` go to both.
- **Privacy:** it is never part of the gate, and `julia.check_url` (loopback only) is
  untouched. The client is `tests/gate/gemini_reference.py` (dev only, stdlib HTTP, no SDK, no proxy).
  It renders the state it would send and fingerprints every event-derived field in it
  (`SENT_FIELDS`: app, bundle id, adapter, title, document, URL, text, text source). Before
  building a request it refuses any state whose fingerprint is not a row of
  `labelled/events.jsonl`, so captured text, or a synthetic row with a real app, cannot be sent
  through it (PR #80 review). A test checks that
  no module under `src/seesaw` names the endpoint. The key is
  `SEESAW_GOOGLE_AI_STUDIO_API_KEY` (fnox, environment only), sent in a header, never echoed.
  The free tier was used: Google may use free-tier inputs, which is acceptable only because they
  are synthetic.
- **Run:** `fnox exec -- uv run python tests/gate/labelled_eval.py --reference gemini`.
- **Results** (68 synthetic events, first-seen state):

  | Answerer | Label | Disposition | Wrong drops | Actionable | p50 ms |
  |---|---:|---:|---:|---:|---:|
  | heuristic-v1 | 62 (91.2%) | 68 | 0 | 63 (92.6%) | - |
  | Julia 1, one order | 22 (32.4%) | 11 | 10 | 47 (69.1%) | 26 |
  | Julia 1, both orders | 27 (39.7%) | 10 | 3 | 44 (64.7%) | 65 |
  | Gemini Decision 2 | 66 (97.1%) | 45-50 | 2-3 | 58-60 (85-88%) | ~250 |

  Gemini's label confidence is well calibrated (expected calibration error about 0.075, 5
  bins). The API sorts option keys itself, so the order probe (Q8) does not apply to it. Julia's
  reversed order changes 78% of its label picks.
- **Reading:**
  - **Label:** the wording is adequate; Julia's failure is capacity and order bias. A better
    label needs a bigger local model, the Markov prior (9.7), or the rules.
  - **Disposition:** publish vs aggregate is the gate's policy, not something the content
    shows. No model is asked to carry it.
  - **Actionable:** the reference reads incoming chats as not actionable and the user's own
    notes, to-do lists and read mail as actionable, the opposite of the set. Two sharper wordings
    were tried:
    - "someone or something is waiting on the user: ..." moved Gemini to 62/68 and Julia to 18 and 22;
    - "someone is waiting on the user, or something failed" moved Gemini to 60 and Julia to 39
      and 20.

    Wording tuned on a frontier model does not transfer to a 144M one, so `CRITERIA` is
    unchanged. Any later wording change must be measured on Julia, not only on the reference.
    The second opinion asks only `label`, so `actionable` does not affect the shadow log.

### 9.9 Two offline replays (2026-12-26)
Stored payloads were sent again to the local sidecar, `label` alone in both orders, with one thing
changed at a time. Only counts were printed. **"Changed" is not "better":** no live event here was
marked. The payload does not store `duplicate` or `text_changed`, so the replayed state is close to
the original, not equal.

**The app's role (capture-gate D9, PLAN A3).** 94 events, 7 apps, at most 40 per app, 70 of them with
no text. Labels changed against the same event without a role:

| Where the role goes | Real role | Two neutral roles | Wrong role |
|---|---:|---:|---:|
| A field in `state` | 23 | 23, 26 | 21 |
| A sentence in the question | 27 | 16, 14 | 14 |
| ... Zellij only (40) | 12 | 3, 3 | 4 |
| ... other apps (54) | 15 | 13, 11 | 10 |

- The neutral roles were "software application" and "general purpose program"; the wrong one was
  "spreadsheet".
- As a field, a role that says nothing changes as many labels as the real one. In the question the
  real role stands out mostly on Zellij, which the rules now label themselves.
- **Outcome: the role is not sent, and A3 is parked.** Try again if the model is swapped (9.3).

**Is a title enough?** The rules say `other` when an event has almost no text, so the shadow log
splits on it. Zellij is left out below. The 75 replayed events are a separate, later sample from the
94 above: every asked event of the previous 23.5 hours whose payload was still stored, at most 40
per app and kind.

| | Almost no text | With text |
|---|---:|---:|
| Shadow log: answered | 427 | 678 |
| Shadow log: model differs from the rules | 121 (28%) | 669 (99%) |
| Replay: events | 42 | 33 |
| Replay: model says `other` | 39 | 12 |
| Replay: a neutral sentence before the question changes the label | 3, 2 | 10, 12 |
| Replay: the two option orders disagree | 37 | 23 |

- With only a title the model mostly says `other`, as the rules do. That adds nothing, but it is
  not a wild guess either: a neutral sentence rarely moves it. The swaying is in events with text.
- On the synthetic set (68 events, right answers known) the model has 27 right with everything, 17
  with the text removed, and 7 with the title, document and URL removed too. So a title does tell
  it something, and the text tells it more. The rules have 62 right.
- Only 4 of the 121 title-only disagreements are marked: rules 3, both 1.
- **Outcome: nothing changes.** Skipping these events would drop 121 of 840 disagreements (14%; the 840
  are the table's 121 and 669 plus 50 from Zellij), and four marks cannot show whether that loses anything useful.
- **Limits.** The replay is small, comes from one day and covers few apps (7 for the
  events with almost no text, 3 for those with text). Its title-only
  events differed from the rules less often (3 of 42) than the log's did.
