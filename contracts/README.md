# SeeSaw contracts v1

The contract pack for consumers of SeeSaw (ypka, and Schaumbett, the local memory service): JSON Schemas (draft
2020-12), golden fixtures, a sample consumer, and the subjects and permissions a consumer
gets. Design reference: `.specify/features/capture-gate/DESIGN.md` sections 7 (contracts),
8 (the gate) and 9 (NATS).

| Path | What it is |
|------|------------|
| `*.v1.schema.json` | the open consumer schemas (below) |
| `fixtures/` | coherent raw/payload/memo triples, plus forward-compat memos |
| `consumer/sample_consumer.py` | a runnable consumer (nats-py only): fetch, hydrate, read a crop, settle |

| Contract | Schema | Where it travels |
|----------|--------|------------------|
| `seesaw.memo/1` | `memo.v1.schema.json` | subject `seesaw.memo.v1.<event_type>.<app_slug>`, stream `SEESAW_MEMOS` (24 h) |
| `seesaw.payload/1` | `payload.v1.schema.json` | KV bucket `ax_contexts`, key = memo `id` (TTL 24 h) |
| `seesaw.raw/1` | `raw-event.v1.schema.json` | subject `seesaw.raw.v1.<event_type>` (capture -> gate only; consumers never see it) |

Conventions: timestamps are integer Unix **milliseconds** UTC (`*_ms`); ids are ULIDs
(26 Crockford base32 characters, first one `0`-`7`). One ULID keys the raw event, the
payload, the crop, the memo and the `Nats-Msg-Id`.

## Connecting

Connect to `nats://127.0.0.1:4222` as user `seesaw-consumer` (password from fnox,
`SEESAW_NATS_CONSUMER_PASSWORD`) **with `inbox_prefix="_INBOX_seesaw_consumer"`**, and use
**`nc.jetstream(prefix="JS.SEESAW.API")`**. The user lives in its own account,
`SEESAW_CONSUMER`, which reaches SeeSaw's streams only through service imports (DESIGN 9.2), so
the default `$JS.API` prefix and the default `_INBOX` both fail. What the user may do (proven by
`tests/integration/test_permissions.py`):

- **bind** to the durable pull consumer `ypka` on stream `SEESAW_MEMOS`, then fetch and ack
  (`js.pull_subscribe_bind(durable="ypka", stream="SEESAW_MEMOS")`); `seesaw provision`
  creates it, and the user may not create, change or delete consumers,
- KV **get** on bucket `ax_contexts`,
- read crops with **direct gets** (`seesaw.nats.objstore.read_crop(js, crop_ref)`, or the
  same three steps in your own code); nats-py's `ObjectStore.get` is refused because it
  creates a consumer.

Nothing else: no access to `SEESAW_RAW`, no writes anywhere. It may also ask Schaumbett
("Schaumbett's service" below).

## Subjects and permissions

What `seesaw-consumer` may publish, in the form the client sends it (the `JS.SEESAW.API.*`
subjects are imported from SeeSaw's `$JS.API.*`; DESIGN 9.2 has the account blocks). This
table is checked against `src/seesaw/nats/accounts.py` by `tests/contract/test_sample_consumer.py`.

| Subject | Used by | For |
|---------|---------|-----|
| `JS.SEESAW.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.ypka` | `sub.fetch` | pull the next memos from the durable `ypka` |
| `$JS.ACK.SEESAW_MEMOS.ypka.>` | `ack_sync`, `nak`, `in_progress`, `term` | settle a memo |
| `JS.SEESAW.API.STREAM.INFO.KV_ax_contexts` | `js.key_value("ax_contexts")` | open the payload bucket |
| `JS.SEESAW.API.DIRECT.GET.KV_ax_contexts.>` | `kv.get(key)` | read a payload |
| `JS.SEESAW.API.DIRECT.GET.OBJ_SEESAW_CROPS` | `read_crop` (meta, last by subject) | read a crop's meta |
| `JS.SEESAW.API.DIRECT.GET.OBJ_SEESAW_CROPS.>` | `read_crop` (chunks, next by subject) | read a crop's chunks |

Subscribe: only `_INBOX_seesaw_consumer.>` (replies to the requests above).

The memos themselves are published on `seesaw.memo.v1.<event_type>.<app_slug>` (stream
`SEESAW_MEMOS`, 24 h). The consumer cannot subscribe to those subjects or create a filtered
consumer: it gets every memo through the one durable, so **filter by `event_type` or `app`
in your code**. The durable is `ypka`, pull, explicit ack, `ack_wait` 30 s, `max_deliver` 5,
`max_ack_pending` 64, deliver all.

## Schaumbett (second memo consumer)

Schaumbett (sibling repo `../Schaumbett`, the local memory service; its DECISION D6) reads
the same memos through a durable of its own, so it never competes with ypka for deliveries:
each durable gets every memo. Connect as user `schaumbett` (password from fnox,
`SEESAW_NATS_SCHAUMBETT_PASSWORD`) **with `inbox_prefix="_INBOX_schaumbett"`**, and use
**`nc.jetstream(prefix="JS.SEESAW.API")`**. The user lives in its own account,
`SEESAW_SCHAUMBETT`, which also has no JetStream and reaches SeeSaw only through service
imports (DESIGN 9.2). It may:

- **bind** to the durable pull consumer `schaumbett` on stream `SEESAW_MEMOS`, then fetch
  and ack (`js.pull_subscribe_bind(durable="schaumbett", stream="SEESAW_MEMOS")`);
  `seesaw provision` creates it, and the user may not create, change or delete consumers,
- KV **get** on bucket `ax_contexts`, to hydrate each memo's `payload_ref`.

Nothing else: not ypka's durable, no crops, no access to `SEESAW_RAW`, no writes. Checked
against `src/seesaw/nats/accounts.py` by `tests/contract/test_sample_consumer.py` and proven by
`tests/integration/test_permissions.py`:

| Subject | Used by | For |
|---------|---------|-----|
| `JS.SEESAW.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett` | `sub.fetch` | pull the next memos from the durable `schaumbett` |
| `$JS.ACK.SEESAW_MEMOS.schaumbett.>` | `ack_sync`, `nak`, `in_progress`, `term` | settle a memo |
| `JS.SEESAW.API.STREAM.INFO.KV_ax_contexts` | `js.key_value("ax_contexts")` | open the payload bucket |
| `JS.SEESAW.API.DIRECT.GET.KV_ax_contexts.>` | `kv.get(key)` | read a payload |

Subscribe: only `_INBOX_schaumbett.>` (replies to the requests above), plus the service
subject in "Schaumbett's service" below.

The durable is `schaumbett`, pull, explicit ack, `ack_wait` 60 s, `max_deliver` -1
(unlimited), `max_ack_pending` 64, deliver all. **Unlike `ypka`, deliveries are not capped:**
Schaumbett naks with a backoff on transient KV or NATS errors, and a cap of 5 would let a
short outage use up every delivery and silently drop memos. So a redelivery loop is the
consumer's to break: Schaumbett **`term`s poison messages** (not a JSON object, no usable
`payload_ref`) instead of nak'ing them. Everything in "Consuming a memo" below applies as
well, except the 5-delivery limit and the 30 s `ack_wait`. When adapting
`consumer/sample_consumer.py`, drop its last-delivery `term` (`delivered >= MAX_DELIVER`):
with `MAX_DELIVER` 5 it would term a memo Schaumbett means to retry, and -1 would term every
delivery.


## Schaumbett's service (ypka asks Schaumbett)

Schaumbett answers requests from ypka on `schaumbett.v1.>` (`search`, `get`, `around`,
`recent`; the payloads are Schaumbett's contract, its FR-064/065 and DESIGN 10.2, not
SeeSaw's). Plain request-reply between the two restricted accounts, outside `SEESAW`; declared
as `SCHAUMBETT_SERVICE` in `src/seesaw/nats/accounts.py` and proven by
`tests/integration/test_schaumbett_service.py`:

- `schaumbett` may subscribe to `schaumbett.v1.>` and has `allow_responses: true` (one reply
  to each message delivered to it);
- account `SEESAW_SCHAUMBETT` exports the service to `SEESAW_CONSUMER` only, which imports it
  with `share: true`;
- `seesaw-consumer` may publish `schaumbett.v1.>` (unmapped: no `JS.SEESAW.API` prefix), and
  gets the reply on its own inbox.

Because of `share`, each request carries the header `Nats-Request-Info`, e.g.
`{"acc":"SEESAW_CONSUMER","user":"seesaw-consumer",...}`. **The user it names is
`seesaw-consumer`**, ypka's NATS user (not "ypka"). Without `share` it would name the account
only. Nobody else reaches the service: capture is refused the publish, and the gate's account
has no import ("no responders"). Nobody but `schaumbett` may subscribe to it.
## Consuming a memo

1. Validate against `memo.v1.schema.json` (or don't; it is open, see below).
2. Skip, and log, a memo whose `schema` is not `seesaw.memo/1` or whose `event_type` you
   don't know. That is never an error.
3. Treat unknown `classification` values as `other` (likewise `content.text_source` in
   payloads). `other` is a real label for `classification`; for `text_source` it is a
   consumer-side placeholder that SeeSaw never emits, so don't expect it in the enum.
   `alt_classification` is optional: a second model's label, present only when the rules were
   unsure and the model disagreed. Neither label is marked as right. Use both, or ignore it:
   `classification` means what it always did. Absent, never null; unknown values as above, and
   if both labels then read as `other`, there is no second label (`alt_label` gives None). The
   payload's `second_opinion` has the model's name, confidence and scores, also when the
   labels agree. SeeSaw sends neither unless its owner turns that on.
4. Fetch the full context with a KV get on `payload_ref` (`<bucket>/<key>`). **Not found is
   normal**: payloads expire after 24 h (`expires_at_ms`).
5. `related_id`, when non-null (visual memos only), names another published memo/payload;
   a not-found on it also means expiry, not a broken link.

### Expiry

- `expires_at_ms` (on the memo and the payload, always equal) is capture time + 24 h.
- The KV entry's TTL (24 h) runs from the gate's put, a little after capture, so a payload
  can still be found shortly after `expires_at_ms`. Use it if it is there.
- A payload can also go **before** `expires_at_ms`: the bucket is capped at 512 MiB and drops
  the oldest entries when full. The sample reports not-found as `expired` (at or after
  `expires_at_ms`) or `missing` (before it). Both are normal: work from the memo alone.
- Crops (`crop.ref`) expire the same way (Object Store TTL 24 h); `read_crop` returns None.

### Ack, redelivery and shutdown

- **Ack after handling**, including when the payload is not found (retrying cannot bring it
  back). The sample uses `ack_sync`, so a lost ack raises instead of passing silently.
- **Redelivery happens.** A memo not acked within `ack_wait` (30 s), nak'd, or in flight when
  your process died comes back with `msg.metadata.num_delivered` > 1. Make the handler
  idempotent on the memo `id`. SeeSaw itself publishes each id at most once (`Nats-Msg-Id`
  within a 1 h duplicate window). That does not dedupe content: if the gate crashes right
  after an aggregate's memo, the rest of the burst can come back as a second memo under
  another id (a known gap, DESIGN 8 "Still open" (1), pinned by a test).
- **Long work:** `ack_wait` (30 s) runs from the fetch, for every memo in the batch. The
  sample's `run` sends `in_progress` to each memo still waiting in a batch before the next
  one is handled, so a batch only has to beat one handler's time (the default batch is 4).
  A handler whose own work may outlast 30 s calls `await h.progress()` (the delivery's
  `in_progress`) at least every 30 s. Otherwise the memo is redelivered while still in
  hand, possibly to another worker, and each lapse uses one of the 5 deliveries.
- **Failures:** nak with a delay (the sample uses 5 s). After 5 deliveries the server stops
  redelivering; the sample terms the last one and logs the loss. A message that is not a
  JSON object, or a v1 memo without a usable `payload_ref`, is a poison message: `term` it,
  never nak it into a loop. Memos you skip (another major, unknown `event_type`) are acked.
- **Shutdown: flush, then close. Never `drain()`** a connection holding a pull subscription.
  nats-py's drain waits for a join that pull subscriptions never complete, so it always runs
  into its 30 s timeout, and deliveries made during that stall are never read (DESIGN 8,
  "Gate service as built"). An unread delivery after a prompt close simply comes back after
  `ack_wait`.

## Sample consumer

`consumer/sample_consumer.py` depends on nats-py only, so it can be copied as is. Run it
against a provisioned server:

```bash
fnox exec -- python contracts/consumer/sample_consumer.py   # SEESAW_NATS_URL optional
```

| Function | Does |
|----------|------|
| `connect(url, password, **options)` | connects as `seesaw-consumer` with its inbox prefix |
| `open_memos(nc)` | API prefix `JS.SEESAW.API`, binds the durable `ypka`, opens `ax_contexts` |
| `hydrate(kv, memo)` | the payload by `payload_ref` plus `expires_at_ms`; status `ok` / `expired` / `missing`; `h.progress()` extends the ack deadline |
| `process(msg, kv, handler)` | decode, filter (`should_handle`), hydrate, call the handler, settle |
| `run(memos, handler, stop=...)` | fetch (4 at a time) and process until `stop` is set, keeping waiting memos alive |
| `read_crop(js, ref)` | a crop by direct gets, size and SHA-256 checked; None when expired |
| `close(nc)` | flush and close, never drain |

It restates SeeSaw's names and the v1 policy (`should_handle`, `label`, `alt_label`) instead of importing
`seesaw`; SeeSaw's tests check them against the source of truth, and
`tests/integration/test_h1_handoff.py` runs it against a real gate on an ephemeral
nats-server: raw events in, memo received, payload and expiry hydrated, crop read, every memo
acked; plus TTL eviction, deleted payloads, nak/abandon redelivery and poison messages.

`seesaw.contracts.policy` implements steps 2 and 3 as a reference (`should_handle`,
`label`, `normalise`).

## Versioning

- The major is in the `schema` string and in the subject token (`v1`).
- **These schemas are open:** every object allows extra properties, and every enum is
  `anyOf: [<known values>, {"type": "string"}]`. New optional fields and new enum values
  may appear within `/1`; your code must ignore what it doesn't know.
- Removing, renaming or retyping a field, or changing its meaning, is a new major,
  published on `...v2...` subjects in parallel with v1 for at least 30 days.
- **A new memo major goes on the same stream:** `seesaw.memo.v2.>` is added to `SEESAW_MEMOS`
  as a second subject next to `seesaw.memo.v1.>` (never widened to `seesaw.memo.>`). The
  durables `ypka` and `schaumbett` filter nothing, so both receive both majors through the
  same binding; ack the memos of a major you skip (as in "Consuming a memo"). Nothing else
  changes for a consumer: same user, permissions and durable.

## Fixtures (the contract-test pack)

`fixtures/<scenario>/{raw,payload,memo}.json` are coherent triples: same id, the memo's
`payload_ref` names the payload, and the visual ones link through `related_id`.

| Scenario | What it shows |
|----------|---------------|
| `typical` | Browser page excerpt (`web_page`) |
| `truncated` | Terminal tail clipped to the last lines (`truncated: true`, `error_output`) |
| `redacted` | Selected terminal text with a secret replaced by `[REDACTED:github-pat]` |
| `aggregate` | IDE edits collapsed into one memo (`aggregate_count: 3`) |
| `degraded-text` | Title-only `focus` event from a terminal whose AX exposes no text (`degraded`) |
| `crop` | Crop-only `visual` event for the same window, related to `degraded-text` |
| `empty-text` | Title-only `focus` event from a canvas web page (AX `empty`) |
| `visual-related` | Crop-only `visual` event for the same page, related to `empty-text` |
| `visual-unrelated` | Crop-only `visual` event with `related_id: null` |

`fixtures/forward-compat/` holds memos a v1 consumer must tolerate: one with an unknown
top-level field and `classification: "future_label"`, one with an unknown `event_type`.
Both are valid against the published schema; SeeSaw itself never produces them.

## Where these files come from

The strict producer schemas (closed objects and enums, plus producer-only rules such as
"`related_id` only on visual events") live in `src/seesaw/contracts/schemas/` and are the
source of truth. The files here are derived from them:

```bash
uv run python -m seesaw.contracts contracts
```

`tests/contract/` fails if the published schemas drift from the producer ones, and checks
every fixture against the producer schema, the consumer schema and the Pydantic models.
