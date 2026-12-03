# SeeSaw contracts v1

The contract pack for consumers of SeeSaw (first of all ypka): JSON Schemas (draft
2020-12) and golden fixtures. Design reference: `.specify/features/capture-gate/DESIGN.md`
section 7.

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

Nothing else: no access to `SEESAW_RAW`, no writes anywhere.

## Consuming a memo

1. Validate against `memo.v1.schema.json` (or don't; it is open, see below).
2. Skip, and log, a memo whose `schema` is not `seesaw.memo/1` or whose `event_type` you
   don't know. That is never an error.
3. Treat unknown `classification` values as `other` (likewise `content.text_source` in
   payloads). `other` is a real label for `classification`; for `text_source` it is a
   consumer-side placeholder that SeeSaw never emits, so don't expect it in the enum.
4. Fetch the full context with a KV get on `payload_ref` (`<bucket>/<key>`). **Not found is
   normal**: payloads expire after 24 h (`expires_at_ms`).
5. `related_id`, when non-null (visual memos only), names another published memo/payload;
   a not-found on it also means expiry, not a broken link.

`seesaw.contracts.policy` implements steps 2 and 3 as a reference (`should_handle`,
`label`, `normalise`).

## Versioning

- The major is in the `schema` string and in the subject token (`v1`).
- **These schemas are open:** every object allows extra properties, and every enum is
  `anyOf: [<known values>, {"type": "string"}]`. New optional fields and new enum values
  may appear within `/1`; your code must ignore what it doesn't know.
- Removing, renaming or retyping a field, or changing its meaning, is a new major,
  published on `...v2...` subjects in parallel with v1 for at least 30 days.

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
