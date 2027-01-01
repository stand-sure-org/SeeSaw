# Observability: SeeSaw

SeeSaw handles private context, so its telemetry has one rule above all: it reports counts, reasons and timings, and
never a window title, a URL or any captured text.

It doesn't export Prometheus or OpenTelemetry metrics. Each process publishes a JSON heartbeat on NATS and writes
structured logs, and `seesaw doctor` reads the heartbeats for you.

- **Service names:** `capture` and `gate` (the heartbeat's `proc` field)
- **Health check:** `seesaw doctor`, or `seesaw doctor --json` for a script. It exits 1 when a check fails.
- **Heartbeats:** `seesaw.ops.v1.health.capture` and `seesaw.ops.v1.health.gate`, every 30 seconds, plus one at stop
- **Log location:** `~/Library/Logs/SeeSaw/` (`capture.log`, `gate.log`) for the LaunchAgents, otherwise stderr

```mermaid
flowchart LR
    C["seesaw capture"] -->|heartbeat| N[("NATS<br/>seesaw.ops.v1.health.*")]
    G["seesaw gate"] -->|heartbeat| N
    N --> D["seesaw doctor"]
    C --> L["JSON log files"]
    G --> L
```

## Configuration

| Environment variable | Default | Purpose |
| --- | --- | --- |
| `SEESAW_CAPTURE_HEARTBEAT_S` | `30` | Seconds between capture heartbeats; also `heartbeat_s` under `[nats]` in `capture.toml` |
| `SEESAW_GATE_HEARTBEAT_S` | `30` | Seconds between gate heartbeats |
| `SEESAW_LOG_LEVEL` | `info` | `debug`, `info`, `warning` or `error`; `--log-level` wins over it |
| `SEESAW_LOG_FILE` | unset (stderr) | Absolute path of a log file that rotates by size |
| `SEESAW_LOG_MAX_BYTES` | 10 MiB | Size at which the file rotates; four older files are kept |

Heartbeats use core NATS, so one sent while the connection is down is lost and not replayed. Only the `seesaw-gate` user
may subscribe to them. Consumers such as ypka can't.

## Capture heartbeat

| Field | Meaning |
| --- | --- |
| `proc`, `status`, `version`, `ts_ms`, `uptime_s` | Which process, `running` or `stopping`, its version, the time and its uptime |
| `permission_missing` | macOS permissions missing now: `accessibility`, `screen_recording` |
| `crops_enabled` | Whether window screenshots are on |
| `outbox.text`, `outbox.visual` | Events waiting to be sent. A number that keeps growing means NATS isn't accepting them |
| `latency_ms.samples`, `.p50`, `.p95` | Time from the last focus change to the published event, over recent events |
| `counters` | Totals since the process started, below |
| `signals` | One-time notices about screenshots, such as a lost permission |

| Counter | Meaning |
| --- | --- |
| `queued`, `published` | Events captured, and events NATS accepted |
| `redactions` | Secrets removed from text |
| `denylist`, `secure_input`, `secure_field`, `private_window` | Skipped on purpose, for privacy |
| `debounced`, `background`, `unknown_app` | Skipped as noise |
| `permission_missing`, `trust_revoked`, `trust_restored` | Accessibility was missing, taken away or given back |
| `ax_timeout`, `ax_budget`, `ax_error`, `quarantine`, `quarantined` | An app didn't answer in time, or is left alone for a while because of that |
| `publish_error`, `publish_deferred`, `outbox_overflow`, `queue_overflow` | Publishing failed or fell behind. An overflow means events were lost |
| `scrub_error`, `guard_error`, `extract_error`, `capture_error` | A step failed, so the event was dropped and not sent unchecked |
| `heartbeat_error` | Heartbeats that couldn't be sent |
| `crop_*` | The same kinds of counts for screenshots, such as `crop_published` and `crop_rate_limited` |

A counter appears once it has been counted, so a missing one means zero.

## Gate heartbeat

| Field | Meaning |
| --- | --- |
| `proc`, `status`, `version`, `ts_ms`, `uptime_s` | As above |
| `handled`, `held` | Raw events processed since start, and events being held now while it decides |
| `handle_ms` | How many events took up to 5, 25, 100, 250 and 1000 ms (`le_5` to `le_1000`), or longer (`gt_1000`). Each event counts in one bucket only |
| `reconnects` | Times the NATS connection was restored |
| `counters` | Totals since the process started, below |

| Counter | Meaning |
| --- | --- |
| `published`, `republished` | Notes sent, and notes sent again after a redelivery |
| `held`, `abandoned`, `held_redelivered` | Events held back for a decision, handed back at stop, or held for too long |
| `drop_duplicate`, `drop_low_info` | Dropped as noise |
| `drop_private_window`, `scrub_failure` | Dropped for privacy. `scrub_failure` means the secret check itself failed |
| `drop_crop_missing`, `drop_max_deliver`, `poison` | Dropped because a screenshot was gone, the retries ran out, or the event was malformed |
| `retry`, `fetch_error`, `settle_error`, `tick_error`, `release_missing`, `heartbeat_error` | Something failed and was retried or skipped |
| `second_opinion_dropped`, `second_opinion_log_error` | The optional local model fell behind, or its log couldn't be written |

## Logs

One JSON object per line, with `ts_ms`, `level`, `logger`, `message`, `event_id`, `event` and the event's own fields.
Text fields are limited to 128 characters in code, so captured text can't slip in. Bundle ids do appear, so treat the logs
as private.

## Quick debug queries

```sh
# Is everything healthy? Look only at what isn't.
uv run seesaw doctor --json | jq '.checks[] | select(.status != "OK")'

# Watch the heartbeats as they arrive (the gate user's password is needed)
nats sub --user seesaw-gate --password "$SEESAW_NATS_GATE_PASSWORD" \
  --inbox-prefix _INBOX_seesaw_gate 'seesaw.ops.v1.health.>'

# Which problems does the gate log most?
jq -r 'select(.level != "INFO") | .event' ~/Library/Logs/SeeSaw/gate.log | sort | uniq -c | sort -rn
```

**LogQL**, if you ship the log files to Loki under these service names:

```logql
{service_name="seesaw-gate"} | json | level="ERROR"
```

## The short version

1. Run `seesaw doctor` first. It checks permissions, NATS, the services and both heartbeats.
2. Nothing arriving? Look at `permission_missing`, then `outbox`, then `counters.published` on each side.
3. Act on `scrub_error`, `scrub_failure` and any `_overflow`. The first two mean a privacy check failed and the event was
   dropped. An overflow means events were lost.
