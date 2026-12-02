# Brief: add a SeeSaw account to the local NATS server

**For:** an agent working in `/Volumes/Repos/SeeSaw` with the owner present.
**Date:** 2026-12-02
**Scope:** reconfigure the owner's local `nats-server` only. Do not write SeeSaw code,
do not create SeeSaw streams, do not commit or push.

## Why

SeeSaw is a macOS context-capture daemon. It will publish what is on the owner's screen
(window titles, URLs, selected text, terminal output, occasional window screenshots) to
NATS JetStream. Today the local server:

- has **no authentication** and no `host` binding, so it listens on all interfaces;
- runs everything in the **default global account (`$G`)**, shared with unrelated
  projects (Cygnus, home presence, Claude session registry, …).

Any client on the LAN, and every existing project, could therefore read screen context.
The decision (SeeSaw `DECISION.md` D4) is to give SeeSaw its **own NATS account with
per-process credentials and a storage quota**, while **existing anonymous clients keep
working unchanged**.

Background, if needed: `.specify/features/capture-gate/DESIGN.md` §9 (NATS design; §9.2 was
tested on a throw-away server) and `DECISION.md` (D4, R2).

## Current state (re-verify before changing anything)

- Server: nats-server 2.15.3, started by LaunchAgent
  `~/Library/LaunchAgents/anderson.nats-server.plist` (label `anderson.nats-server`),
  config `/opt/homebrew/etc/nats.conf`:
  ```
  port: 4222
  http_port: 8222
  jetstream { store_dir: /opt/homebrew/var/nats/jetstream, max_memory_store: 1GB, max_file_store: 10GB }
  ```
- JetStream data for the global account: `/opt/homebrew/var/nats/jetstream/jetstream/$G`.
- As of the design research: 13 streams, ~169 consumers, 3 anonymous connections.
  Counts will have drifted; take a fresh inventory.

## Desired end state

1. **Two accounts** in `nats.conf`:
   - `LEGACY`: JetStream enabled, one user `legacy` with no password, and
     `no_auth_user: legacy`, so **every existing anonymous client lands here unchanged**.
     `$G` cannot be declared (it is reserved). Without `no_auth_user`, adding any
     `accounts {}` block makes anonymous clients fail with "Authorization Violation".
   - `SEESAW`: JetStream limits `max_file: 2GB, max_mem: 0, max_streams: 8,
     max_consumers: 32`, with three password users:

   ```
   no_auth_user: legacy
   accounts {
     LEGACY {
       jetstream: enabled
       users: [ { user: legacy } ]
     }
     SEESAW {
       jetstream: { max_file: 2GB, max_mem: 0, max_streams: 8, max_consumers: 32 }
       users: [
         { user: seesaw-capture, password: "<bcrypt>", permissions: {
             publish:   { allow: [ "seesaw.raw.>", "seesaw.ops.v1.health.capture",
                                   "$O.SEESAW_CROPS.>",
                                   "$JS.API.STREAM.INFO.OBJ_SEESAW_CROPS",
                                   "$JS.API.STREAM.MSG.GET.OBJ_SEESAW_CROPS",
                                   "$JS.API.DIRECT.GET.OBJ_SEESAW_CROPS.>" ] }
             subscribe: { allow: [ "_INBOX.>" ] } } }
         { user: seesaw-gate,     password: "<bcrypt>" }
         { user: seesaw-consumer, password: "<bcrypt>", permissions: { ... } }
         # The consumer permission block above was applied 2026-12-02 with a coarse starter set
         # ($JS.API.CONSUMER.>, ...). PR #4 review: that lets the consumer read SEESAW_RAW and delete
         # the gate's durable. The stream-scoped replacement is in DESIGN.md §9.2; apply it to the
         # live server only after PLAN N1 proves it (no SeeSaw streams exist yet, so nothing is exposed).
       ]
     }
   }
   ```
   Keep the existing `port`, `http_port` and `jetstream {}` block as they are.

2. **Existing data lives under the `LEGACY` account.** The JetStream directory
   `.../jetstream/jetstream/$G` is renamed to `.../jetstream/jetstream/LEGACY`. A config
   reload does **not** move it; the server must be stopped for the rename.

3. **Secrets:** bcrypt hashes (from `nats server passwd`) go in `nats.conf`; plaintexts are
   stored with fnox as `SEESAW_NATS_CAPTURE_PASSWORD`, `SEESAW_NATS_GATE_PASSWORD` and
   `SEESAW_NATS_CONSUMER_PASSWORD`. Never write a plaintext password into `nats.conf`, a log,
   this repo, or your report. **This repo is public.** If `fnox set` creates or edits a
   `fnox.toml` inside it, do not commit that file; tell the owner where the secrets landed.

4. **Everything that worked before still works:** the same streams and KV buckets are
   visible to an anonymous client, and the known clients reconnect.

**Not part of this change:** the `host` binding stays as it is unless the owner says
otherwise. Binding to `127.0.0.1` is recommended for privacy, but it could break clients on
other machines. Ask the owner, and check `connz` for non-local client IPs first.

## Owner's operating notes

- Validate every config edit with `nats-server -t -c <file>` before using it.
- `nats-server --signal reload` applies config changes in place, but the `$G` → `LEGACY`
  directory rename needs a stop/start.
- **Consumers generally do not survive stream moves**, though they may not fail outright
  during a restart. Inventory every consumer before the change. Afterwards, report which
  ones are missing or reset rather than trying to recreate them; their owning clients
  normally recreate durable consumers when they reconnect.

## Procedure

1. **Inventory** (save it for the report): `curl -s 127.0.0.1:8222/jsz?accounts=true&streams=true&consumers=true`,
   `curl -s 127.0.0.1:8222/connz`, `nats stream ls`, `nats kv ls`. Record stream names,
   message counts, consumer names (durable or ephemeral) per stream, and connected client
   names and IPs.
2. **Rehearse** on a copy first. Copy `/opt/homebrew/var/nats/jetstream` to a scratch
   directory, write a test config with `store_dir` pointing at the copy, on another port
   (e.g. 14222, http 18222), and do the rename there. Start it, compare the inventory and
   test the permissions (step 6). Stop it and delete the scratch copy afterwards.
3. **Back up:** stop the live server (`launchctl bootout gui/$(id -u)/anderson.nats-server`),
   copy `/opt/homebrew/var/nats/jetstream` to a dated backup, and copy `nats.conf` to
   `nats.conf.bak-<date>`.
4. **Apply:** generate the three hashes, store the plaintexts in fnox, edit `nats.conf`,
   run `nats-server -t -c /opt/homebrew/etc/nats.conf`, then rename `$G` → `LEGACY`.
5. **Start:** `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/anderson.nats-server.plist`.
6. **Verify:**
   - Anonymous: `nats stream ls` / `nats kv ls` match the inventory, and the known clients
     reconnect (`connz`).
   - `seesaw-gate`: `nats account info` reports the `SEESAW` account with a 2 GB file limit.
   - `seesaw-capture`: `nats pub seesaw.raw.v1.test x` is allowed, and
     `nats sub 'seesaw.memo.>'` gets a permissions violation.
   - `seesaw-consumer`: `nats sub 'seesaw.memo.>'` is allowed, and
     `nats pub seesaw.raw.v1.test x` gets a permissions violation.
   - Anonymous `nats sub 'seesaw.>'` sees nothing published by SeeSaw users (account isolation).
7. **Rollback** (if any verification fails and the cause isn't obvious): stop, restore
   `nats.conf.bak-<date>`, rename `LEGACY` back to `$G` (or restore the backup directory),
   start, and re-check the inventory.

**Fallback the owner may choose instead:** a second, dedicated `nats-server` for SeeSaw on
`127.0.0.1:4223` with its own `store_dir` and auth, leaving the existing server untouched
(DESIGN §9.4 option B).

## Report

Write the report **outside this repo**: it is public, and the report maps the owner's machine
(paths, processes, key locations). Ask the owner where it should go. Include:
- before/after inventory (streams, message counts, consumers, clients);
- consumers lost or reset, by name and owning stream;
- the final `nats.conf` with password hashes replaced by `<bcrypt>`;
- where the fnox secrets were stored;
- verification results, the host-binding decision, and anything surprising.
