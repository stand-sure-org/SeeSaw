# SeeSaw

**Give your own tools a memory of what you were doing, without sending your screen anywhere.**

Yesterday afternoon you had the right terminal, the right page and the right pull request open. This morning you have to
piece it together again. Tools that remember for you usually record the whole screen, slow the Mac down or upload what
they see.

SeeSaw is a small macOS daemon that watches which app, window and text you are working with. It removes secrets, drops
the noise, and puts a short note on a message bus on your own Mac. Notes expire after 24 hours. Your tools read them and
decide what is worth keeping.

- **It stays on your Mac.** SeeSaw refuses any NATS address that isn't on this machine. There is no account and no cloud.
- **It looks away when it should.** Password fields, secure keyboard input, private browser windows (recognized by their
  English titles) and the apps you list are skipped. What is left is checked against secret patterns before it is published.
- **It doesn't freeze your apps.** Each Accessibility call gives up after 0.1 seconds, off the main loop. If an
  app is slow to answer, SeeSaw skips that capture and moves on.
- **Anything can read it.** Notes follow versioned JSON Schemas, with fixtures and a sample consumer in
  [`contracts/`](contracts/README.md). [ypka](https://github.com/stand-sure-org/ypka), a personal assistant, is the first
  reader.

> **Status: early.** SeeSaw runs from a source checkout. There is no packaged release, and installing it as a background
> service needs your own Apple signing identity. The [project page](https://standsure.io/seesaw.html) has the short tour.

## Get started in three steps

You need macOS, [uv](https://docs.astral.sh/uv/) and Python 3.13. Steps 2 and 3 also need a local
[NATS server](https://docs.nats.io/running-a-nats-service/introduction) with JetStream.

### 1. See what it sees

```sh
git clone https://github.com/stand-sure-org/SeeSaw.git
cd SeeSaw && uv sync
uv run seesaw peek
```

Switch to another app within three seconds. `peek` captures it once, through the same filters as the real daemon, and
prints the result. It never publishes, so this is the safe way to judge what SeeSaw would share. The first time, macOS
asks you to allow Accessibility for your terminal.

### 2. Prepare the bus

SeeSaw gets its own NATS account, so your other NATS clients can't read your context.

```sh
uv run seesaw account-config   # prints the account block for your nats-server.conf
uv run seesaw provision        # creates the streams, the 24-hour store and the consumers
```

`provision` and `gate` log in with `SEESAW_NATS_GATE_PASSWORD`, and `capture` with `SEESAW_NATS_CAPTURE_PASSWORD`.
[fnox](https://fnox.jdx.dev) can supply both. [Adding the account to a shared server](docs/ops/nats-seesaw-account-brief.md)
covers a server that other projects use.

### 3. Run it

```sh
uv run seesaw init-config      # writes capture.toml with the defaults; screenshots are off
uv run seesaw gate             # one terminal: filters raw events and publishes notes
uv run seesaw capture          # another terminal: watches the active app
uv run seesaw doctor           # checks signing, permissions, NATS, the services and the config
```

To keep it running in the background, build the signed app with `scripts/build-capture-app.sh` and install the
LaunchAgents with `scripts/seesaw-agents.sh install`. Both scripts explain themselves at the top.

## How it works

```mermaid
flowchart LR
    A["Active app"] -->|Accessibility| C["seesaw capture<br/>adapters, privacy rules, secret scrubbing"]
    C -->|raw events| N1[("NATS<br/>SEESAW_RAW")]
    N1 --> G["seesaw gate<br/>scrubs again, drops noise, classifies"]
    G -->|full payload, 24 h| K[("ax_contexts")]
    G -->|short note, 24 h| M[("SEESAW_MEMOS")]
    M --> R["ypka and other readers"]
    K --> R
```

Capture and gate are two processes. Only capture holds the macOS permissions, so it stays small and rarely changes. The
gate does the deciding and needs no macOS permissions.

- **Adapters** know how to read each kind of app: terminals (Ghostty, iTerm2, Terminal), browsers (Chrome, Safari and other
  Chromium browsers) and a generic fallback.
- **Window screenshots** are off. If you turn them on, they are taken only when an app gives Accessibility nothing useful.
- **A reader** gets a note with the app, the kind of event and a reference. It fetches the full payload by that reference
  while it lasts.

## Choose what it may see

`capture.toml` lives in `~/Library/Application Support/SeeSaw/`. It can add apps to the built-in denylist but never
remove one.

```sh
uv run seesaw apps new         # apps it has seen that you haven't described yet
uv run seesaw apps set com.example.app --policy ignore
```

## Is it healthy?

Both processes send a heartbeat every 30 seconds with counts of what they captured, dropped and why, and never any
captured text. `seesaw doctor` reads them for you. [Observability](docs/observability.md) lists every field.

## Working on SeeSaw

```sh
uv sync --group dev
uv run pytest
uv run ruff check .
```

[`CLAUDE.md`](CLAUDE.md) has the conventions, and `.specify/features/capture-gate/` has the decisions, spec and design.

## License

[Apache-2.0](LICENSE)
