# Design: SeeSaw capture + gate (v1)

**Version:** 1.70 (Chrome apps without a window title)
**Date:** 2026-12-30
**Changes:** v1.70: an installed Chrome app may refuse its window title and is captured all the same (owner, 2026-12-30; section 4). v1.69: the browser excerpt leaves out navigation landmarks, unless the page has no other text (owner, 2026-12-30; section 4). v1.68: sites installed as Chrome apps get Chrome's adapter, and Google Password Manager's app is denied by default (owner, 2026-12-30; sections 4 and 5). v1.67: `com.anthropic.aibo.macOS` (Claude Duet) joins the chat bundles (owner, 2026-12-27; section 8). v1.66: section 5.2, the role is not sent to the second opinion (from julia-eval DESIGN 0.17, 9.9). v1.65: the terminal tail squeezes padding before the caps; Zellij's AX tree recorded. v1.64: an app that comes to the front and is not in capture's list is added then. v1.63: the capture bundle's minimum is macOS 15.0, was 14.0. v1.62: `seesaw apps` as built; test 18 waits for a model suggester. v1.61: section 5.2 as built for A1: which keys are required, the id rule, the limits, event 4048. v1.60: section 5.2, the known-apps list (from DECISION 1.3 D9, SPEC 1.7 FR-026 to FR-029); not built. v1.59: `dev.zellij.Zellij` is a terminal in capture and gate (owner, 2026-12-26; section 4, Terminal adapter as built). v1.58: a NATS outage logs its first error, one line a minute, and a summary on reconnect (issue #59; section 3, New log events). v1.57: the gate compares terminal titles without their leading spinner glyph (issue #61, owner decision 2026-12-26; section 8, Bucket key). v1.56: Schaumbett FR-064/065 (its DESIGN 10.2 and 13, dependency A; owner-approved request 2026-12-18): `schaumbett` may subscribe to `schaumbett.v1.>` and has `allow_responses`; `SEESAW_SCHAUMBETT` exports that service to `SEESAW_CONSUMER`, which imports it with `share: true` so `Nats-Request-Info` names the user `seesaw-consumer`; `seesaw-consumer` may publish `schaumbett.v1.>` (9.2, `SCHAUMBETT_SERVICE`, `tests/integration/test_schaumbett_service.py`). `allow_responses` would let a lone ack pass without the `$JS.ACK` entry, so the Schaumbett flow now settles in two steps (`in_progress`, then ack), which still needs it. Contract README: a memo v2 goes on `SEESAW_MEMOS` next to v1 (dependency B). v1.55: J1 S3: `seesaw-agents.sh` also installs `com.standsure.seesaw.sidecar`, the optional second opinion's model server, and `doctor` checks it (section 10; details in julia-eval DESIGN 9.3.1). v1.54: Schaumbett (sibling repo, local memory service; its DECISION D6, owner 2026-12-16) gets its own NATS user `schaumbett` in account `SEESAW_SCHAUMBETT` and its own durable `schaumbett` on `SEESAW_MEMOS`, created by `seesaw provision`: bind/fetch/ack on that durable plus KV gets on `ax_contexts`, nothing else (9.1, 9.2). The durable has unlimited `max_deliver` and a 60 s `ack_wait`, since Schaumbett naks with backoff on transient errors and terms poison messages itself. v1.53: E1 P3 (owner decision 2026-12-15): Xcode was in no route list (it was not installed when K9a verified bundle ids), so it fell to `generic` with the unknown-browser guard, and a frame with a web view in Xcode was dropped as `unsupported_browser`. `com.apple.dt.Xcode` (stable since Xcode 4; betas share it) is now routed like the JetBrains IDEs: `generic` without the guard (Section 4). v1.52: E1 row 3.4 (owner decision 2026-12-15): on macOS 27 a Safari private window's start page is titled plain "Start Page" and carries no marker, so it published metadata-only events (title, no URL, no text), and frames with no focused window were published empty. The Safari adapter now fails closed on both: a whole title equal to "Start Page" (case and surrounding space ignored; `SAFARI_FAIL_CLOSED_TITLES`) and a frame with no focused window are private (reasons `private_fail_closed` and `no_window`; Section 3 steps 1 and 3). Start pages carry nothing worth capturing, so normal windows lose nothing. Known limit: English only; a localized start-page title is not matched. Chromium is unchanged. v1.51: E1 row 1.1 (owner decision 2026-12-15): apps send AX notifications while in the background (Activity Monitor refreshed its table every ~1 s; Chrome and other web views move focus inside a page), and capture observes every running app, so those were read, scrubbed and published. The service now tracks the frontmost pid from `NSWorkspaceDidActivateApplicationNotification` (`activate`) and a start-up seed (`front`, from `NSWorkspace.frontmostApplication`, no event), kept outside the drop-oldest signal queue so a storm from a busy app cannot evict a switch (PR #54 review); other apps' signals, and bursts whose app lost the front before they were due, are dropped and counted `background`. Until the front app is known (the seed failed), signals pass as before. Section 3. v1.50: issue #48 (owner rule 2026-12-11): arguments win, then the environment, then the config file, for every setting, in every command. `seesaw.settings.resolve_nats_url` (in the shape of `resolve_level`) is the one URL resolver: `--url`, then `SEESAW_NATS_URL` (empty counts as unset), then `[nats] url`, then the default; only the winning layer is checked, an error names it, and no value is echoed. The URL rule (`check_nats_url`) moved to `seesaw.settings`, shared by gate and capture. Capture now reads `SEESAW_NATS_URL` and `SEESAW_CAPTURE_HEARTBEAT_S` (over `[nats] heartbeat_s`); provision no longer merges the argument and environment layers in argparse; the gate and provision now check an environment URL by the loopback rule. Section 11, "Settings precedence". v1.49: issue #44 (K9 red team, agy; owner decisions 2026-12-11, provisional until E1). (1) `generic-web` has no private-window check, and an owner override can route a browser-like app to it: it now gets no crops (`browser_unverified`, as `browser`/`safari`), and `seesaw doctor` WARNs (`config.generic_web`) naming each bundle an override routes to it. Text from those apps is still captured and scrubbed: an owner-accepted risk. (2) A reload applies only the denylist, but logged "reloaded" for any edit: it now also logs, by key name only, the settings that differ from those in force since start and need a restart (`capture_reload_needs_restart`, 4045). `crops.enabled` going from true to false applies live as a one-way kill switch (`CropService.switch_off`, `capture_crops_switched_off`, 4046): no new request is taken or tried, and held crops are dropped before their put (`crop_disabled`); on again needs a restart. (3) The watcher's stat and read run in a worker thread (`asyncio.to_thread`), never on the loop. PR #52 review: `crops.enabled = true` again after the switch is logged as needing a restart; a test pins every `CaptureSettings` field to `restart_keys` or to the live/not-in-file set; and the service makes no window lookup for an adapter in `UNVERIFIED_ADAPTERS`, nor once crops are switched off (`build_live` wires `CropService.locate_while_enabled` as `window_of`). Section 3, "Denylist hot reload"; section 6, (g) and (h). v1.48: issue #43 (K9 red team, agy): a crop identified its window by title only, which passes for two untitled windows (common for the degraded windows crops exist for) or two windows of one app with one title, and nothing re-checked the window after the capture. Now `CaptureService(window_of=...)` resolves the focused window's `CGWindowID` in the request's own frame (after the guard after the extraction, so a slow lookup never starves that guard; only for a frame that will ask for a crop, and only wired when crops are enabled), and `CropRequest.window_id` carries it. The crop worker requires the same id before the capture (`window_changed`; none on either side → `no_window`) and again after it, on a fresh frame with a fresh extraction that must not be private (`private_window`), so a window swapped or turned private during the capture is discarded before encoding. The title stays as a second check. Section 6, "Who asks", "`CropRequest`" and the crop conditions. v1.47: issue #42 (PR #50): a hot reload also reaches events already held in an outbox through a NATS outage. Both flush loops check the live denylist again for each item just before it goes out: `CaptureService.flush` drops a held text event of a now-denylisted app (`denylist`), and `CropService.flush` drops a held crop before its put and publish (`crop_denylist`; a read that raises is up, counted `crop_guard_error`). A denied head is popped, so it never blocks the items behind it. Residual: a crop whose put was acked before the reload stays in the Object Store until its TTL, referenced by no event, because the store port has no delete. Section 3, "Denylist hot reload", and section 6, "Flush (asyncio thread)". v1.46: K9b exit criterion met: `seesaw doctor` ok (18 OK, the "E1 pending" WARN) on the owner machine. In section 10, "Packaging and ops as built": the build script runs `briefcase build` before `package` (PR #46: `package` skips the build once the `.app` exists, so the stub binary was never renamed and codesign failed). The bundle's `requires` is a placeholder that fails a hand-run Briefcase without the network. `install --app` refuses without `--load` while capture is loaded. The gate venv is on a uv-managed Python 3.13, and a venv on another interpreter is recreated (refused without `--load` while the gate is loaded). The log level is `--log-level`, then `SEESAW_LOG_LEVEL`, then `[log] level` (capture only), then INFO. The same order for every setting is issue #48. A LaunchAgent `LSUIElement` app gets no Accessibility prompt, so the owner adds it by hand. v1.45: K9b built (section 10, "Packaging and ops as built"; PR #41): capture fetches its password with a bounded `fnox get`, `--wait-for-nats`, exit codes 0/1/2/3, the Briefcase bundle and build script, the capture LaunchAgent (no autostart until E1; `KeepAlive {Crashed: true}` only after), in-process log rotation, the install script, and `seesaw doctor` (never publishes; TCC only from the capture heartbeat). The exit criterion waits for the owner. v1.44: K9a built (section 3, "Capture process as built"; PRs #38, #39, #40). Capture config, the in-memory outage buffer (pop only on ack), `JsRawPublisher` with `Nats-Msg-Id`, the capture heartbeat with level-triggered `permission_missing` and the new `redactions` counter (AC7.2), crops wired into `build_live` behind `crops.enabled` (still false), and `run_capture`: rules before connect, reconnect forever, a retry on reconnect and on every heartbeat tick, the add-only denylist hot reload, and a bounded stop with a `stopping` beat. The PLAN exit criterion is met against an ephemeral server: across a server restart each raw id becomes exactly one memo from the real gate. v1.43: issues #31 and #33. Only a preflight that answers false, or a capture that answers -3801, is a missing Screen Recording grant. A preflight that raises suppresses that one request (`crop_guard_error`), and shareable content that is `None` with no error is a capture error (`crop_capture_error`). Neither turns crops off or sends `permission_missing`. v1.42: issue #32. The crop worker now re-checks the live denylist (b) after the capture, as well as (c), (d) and (e), so a hot reload during a capture of up to 1.5 s discards the image before encoding (`crop_denylist`). v1.41: the owner approved all nine K8 decisions (section 6 "Crops as built"), provisionally: alternatives are weighed once the software runs. Review nits are issues #31-#33. v1.40: the K8 live crop passed on the owner's Mac (section 6 "Crops as built"). The check now brings TextEdit to the front first: a window opened with `open -g` is a ~110x113 pt placeholder that was never shown, and ScreenCaptureKit refuses it with -3811 under every filter. v1.39: K8 built (section 6 "Crops as built"). The service asks a `CropSink` for a crop only after a `degraded`/`empty` frame's text event is queued, so a dropped frame never asks and a crop never delays text. A crop thread (`CropService`, `CropWorker`) re-checks every AC4.1 condition at capture time, each with its own counter, fail closed, and (c), (d) and (e) again after the capture. ScreenCaptureKit captures the one window matched through `_AXUIElementGetWindow` (fallback: the pid's only on-screen window). ImageIO encodes it within 1600 px and 1 MiB. The JPEG is put in `SEESAW_CROPS` before the `visual` event is published. A missing Screen Recording grant turns crops off and gives one `permission_missing` health signal for K9. Browser frames get no crop until E1 (K4 decision 10). `crops.enabled` ships `false`. New dependencies: `pyobjc-framework-screencapturekit` and `-quartz` 13.1 (macOS only, MIT). v1.38: the owner's live K7 runs passed (the `ax_live` suite; `k7_guards.py password`: 20 of 20 frames suppressed, 8 as `secure_input` and 12 as `secure_field`; Secure Keyboard Entry, toggled in Ghostty, suppressed every frame while on). Issue #28's first acceptance run moved Finder and Activity Monitor from `ax_error` to `unsupported_browser`, not to published: the window web-area scan hit its caps inside tables and outlines, and Reminders hit a fast child-list error inside its outline, with no web area in any of them. Owner decision (2026-12-09, provisional): the scan does not descend into `AXTable`, `AXOutline` or `AXList` (section 4 "Issue #28 as built"). The accepted risk is a web area inside an unfocused collection cell. `k6_bench.py observe` prints each frame's outcome per bundle id. v1.37: section 4 "K7 as built" records K7. A new module, `seesaw.capture.guards`, holds both real guards, and `peek`, `k6_bench` and the live tests now use it. `CarbonSecureInput` calls `IsSecureEventInputEnabled()` through ctypes. Carbon is loaded when the guard is made, never at import. A failed load or a failed call makes every check raise, and the service counts a raise as up (`secure_input` + `guard_error`). The answer is never cached. `kCGSSessionSecureInputPID` is read only for the log (events 4018/4019, on a change), and no decision depends on it. `focus_is_secure` reads only the focus (role and subrole first, through the frame's fresh reader). A focus that gets no answer is secure, and the service counts that drop by cause, never as `secure_field`. The live password-field test is unskipped: a throw-away window with a real `NSSecureTextField` (`scripts/secure_field_window.py`), read through a recording PyObjC API. `scripts/k7_guards.py` shows the suppression and the counters for a password field and for Terminal's Secure Keyboard Entry. The live run awaits the owner. Issue #28 (a separate commit; section 4 "Issue #28 as built"): a fast -25200/-25202 on the subrole of a node that cannot take text input, and is not a web area, leaves the subrole out. Children and the focus count, parents do not. The same holds for an optional attribute read with the new `AxNode.optional_attr`, which the generic adapter uses for the window title, the document and its text. The role read, the parent chain, any `AXChildren` error and a text-input role's subrole still fail closed. Such a drop counts as `ax_error`, never `secure_field`. The browser adapter's title and private-marker reads stay strict. One accepted residual risk is named. v1.36: PR #27 review, the same misclassification as v1.35, for observer attach. Before, any add error other than subscribed, unsupported or -25211 got the full backoff and then `observer_timeout`, which quarantined the pid. Every 30 s the attach failed again and the app was quarantined again, so its `activate` frames were nearly all dropped. Now only -25204 uses the full backoff and gives up as `observer_timeout`. Any other error (-25200, -25202, a bridge exception) is retried once (`AttachPolicy.error_retries`) and then gives up as `observer_error`, with the code logged (event 4014). `observer_failed` quarantines only `observer_timeout` and `observer_overrun`. `observer_error` and `observer_create` are counted under their own names, and the pid is left unobserved but not quarantined: its `activate` frames still flow, and a frame that meets the error drops as `ax_error`. The pid is attached again only on a relaunch or a trust restore, never in a loop. `k6_bench.py observe` also tallies observer give-ups per bundle id. v1.35: data revisit of the provisional K6 quarantine decision, from the owner's `k6_bench.py observe` run (120 s, 19 apps). It quarantined healthy apps 8 times (Finder 3x, System Settings, Activity Monitor, a Chrome PWA 3x) and dropped 428 frames as `quarantined`. The verified cause is a fast AX error, not a big tree. One node's `AXSubrole` (or a PWA's `AXTitle`) answered `kAXErrorFailure` (-25200), or a child list answered `kAXErrorInvalidUIElement` (-25202), in under 1 ms. The reader turned that into `TIMED_OUT`, the generic adapter's web-area scan then reported health `timeout`, and that struck. The reader now records why each `TIMED_OUT` happened (`call_timeout`, `deadline`, `node_budget`, `ax_error`) and counts slow calls (>= `slow_call_s`, 50 ms). A frame strikes only when unresponsive: a -25204, or the deadline reached with a slow call. A big tree read quickly drops as `ax_budget`, and an AX error drops as `ax_error`; neither strikes, and both still drop the frame (fail closed). Each such drop logs event 4017 `capture_no_answer` (metadata only), and `k6_bench.py observe` prints a per-bundle summary. The 2-strike rule and the 30 s quarantine are kept. Routing Chromium PWAs to the browser adapter is deferred to E1/K9 and needs an owner privacy decision. v1.34: K6 live-revoke fix. Two owner probes in a running process showed `AXIsProcessTrusted()` stays True through a revoke and a restore, while real AX reads answer -25211 at once and recover within about 1 s. Trust is now read from the API: the reader flags -25211 as `api_disabled` (not a timeout, so no `ax_timeout` and no quarantine); such a frame drops as `permission_missing` and revokes; an observer add answering -25211 revokes; a bounded probe read (`axreader.probe_trust`, `AXRole`, 0.1 s) checks every 5 s while trusted and every 1 s while revoked. The hint is believed only when it says False. Peek exits 3 on -25211. The `ax_timeout`/quarantine decision is owner-confirmed (provisional). v1.33: section 4 "Workers and quarantine as built" records K6. Threads: the run-loop thread (NSApplication accessory, NSWorkspace, one `AXObserver` per pid made there), one `ax-worker` (observer subscribe/retry, `step`), and an asyncio thread fed by `call_soon_threadsafe` that flushes to an injected `RawPublisher`. Live finding: `AXObserverAddNotification`/`RemoveNotification` honour the per-element messaging timeout (about 103 ms at 0.1 s on a stopped app; 1.5 s with none set) and release the GIL while blocked, so they run on the worker with the timeout set first, stop at the first -25204, back off (0.25/0.5/1 s) and then quarantine. **Decision (owner to confirm):** a frame is `ax_timeout` when its extraction health is `timeout` (was published) or when a secure-field guard is up only because its own reads timed out (was `secure_field`); both are dropped as before. Two consecutive `ax_timeout` frames, or an attach that gives up, quarantine the pid for 30 s. Trust revoke detaches everything without IPC and never quarantines; restore re-attaches without a restart. Measured: run-loop callback body p99 0.015 ms idle and 0.009 ms with the worker scrubbing (lateness p95 0.52/0.99 ms, max 1.97 ms); settled-to-published p95 213 ms on a private TextEdit. `seesaw peek` (dev) captures the frontmost app once and cannot publish by construction. v1.32: section 4 "Real AX reader as built", PR #25 review round 1. A frame now has one AX time budget. Before, each AX use built a reader with its own 400 ms deadline, so a slow but not hung app (about 90 ms a call) held the worker for about 940 ms plus prepare. `AxFrames` starts a frame per capture; every reader in it stops at the frame start + `deadline_s`, and only the secure-field guard after the extraction may use `guard_reserve_s` (0.15 s), so a frame holds the worker for 0.55 s at most and a greedy extraction cannot starve that guard. `CaptureService(frames=...)` replaces `frame_reader`, and a new `AxFrame` port is added. v1.31: section 4 "Real AX reader as built" records K5. `BoundedAxReader` (`src/seesaw/capture/axreader.py`) implements the `AxReader`/`AxNode` ports over a small `AxApi` port; `PyObjCAxApi` (`pyobjc_ax.py`, PyObjC imported lazily) implements that. One reader per AX use: a 0.1 s messaging timeout set before every call (shrunk to the time left), a 400 ms deadline and a 1024-node budget per reader. Past either, every call is `TIMED_OUT` with no IPC, never `None`, so the generic adapter's "no web area" proof fails closed. Only `kAXErrorNoValue`/`AttributeUnsupported` mean absent; every other error and any bridge exception is `TIMED_OUT`. Role and subrole are read when a node is made; a secure node answers structural attributes only and its value never crosses IPC. Live findings on TextEdit: a ranged `AXChildren` read on a leaf answers `kAXErrorIllegalArgument` (confirmed by a zero count), `AXUIElementCopyMultipleAttributeValues` ignores the messaging timeout (1.5 s on a stopped app; not used), and `CFGetTypeID(NULL)` crashes the process. `CaptureService` takes an optional `frame_reader` factory. `pyobjc-framework-applicationservices` 13.1 is a dependency on macOS only. JetBrains DataSpell routes to `generic`. v1.30: the unknown-browser guard also scans the focused window's subtree for an `AXWebArea` with the bounded walk, so an address-bar focus or no focus is caught. Any timeout before the check is proven, and a scan that hits a cap, drops the frame with no title or document. Unrouted native apps with large windows are dropped as a result (accepted trade-off). VS Code and Antigravity IDE route to `generic-web`, and JetBrains IDEs route to an explicitly routed `generic` without the guard. v1.29: the generic adapter's web-area guard fails closed. A parent chain that does not provably end at the window, the application or a node with no parent counts as a web area: one longer than `max_depth`, a cycle, an `AXParent` timeout, or a parent that is not a node. The frame is dropped as `unsupported_browser` with no title or document. v1.28: section 4 "Browser adapter as built" > "External review" records the PR #24 review round 1 fixes. `sanitize_urls_in_text` peels trailing punctuation off a word before matching, so `admin:pw@host,` and `(localhost/x?k=v)` are still reduced; a `user:pass@` whose host does not parse loses the userinfo anyway (fail closed). More browsers are routed (Chromium, Thorium, Vivaldi snapshot) or denylisted (Tor Browser, Mullvad, LibreWolf, Waterfox, Floorp, DuckDuckGo, Opera, Sidekick, Dia). The generic adapter drops a focused element inside an `AXWebArea` as `unsupported_browser` unless the app is routed to the new opt-in adapter `generic-web`. v1.27: privacy hardening from an external review of K4 (2026-12-07). Section 5.1: five new scrubber rules (`seesaw-cli-secret-flag`, `seesaw-cookie-header`, `seesaw-session-id`, `seesaw-pin`, `seesaw-base64-secret`) and `passphrase`/`api-key` in the assignment keys; the rules version is now `seesaw-2`. Section 4 "Browser adapter as built": `sanitize_urls_in_text` reduces scheme-less `localhost`, IPv4 and bracketed-IPv6 URLs and scheme-less userinfo, and `mailto:`/`tel:`/`sms:` words keep only the scheme; Chrome, Edge and Brave release channels and Safari Technology Preview are routed; browsers with no adapter (Firefox, Zen, Orion, Arc) are on the default denylist; E1 private-window verification is a hard gate before unattended capture. Section 5: the default denylist gains the system authentication prompts and KeePassXC. Section 3: an adapter failure logs a bounded bundle id; the gate keeps `text.chars` in step after re-scrubbing. New "Guards K5-K8 must keep". v1.26: section 4 "Browser adapter as built" records the PR #23 review fixes. Edge, Brave and Vivaldi now route to the `browser` adapter by default, so their private windows are detected; Arc stays out (D6). The Chromium title markers gain `inprivate`, `private window`, `private tab`, and `private` as the title's last word after a separator; E1 must confirm them. A scheme-less `host.tld?query` or `host.tld#fragment` with no `/` is now reduced too. v1.25: section 4 "Browser adapter as built" records K4. `BrowserAdapter` serves Chrome as id `browser` (Chromium family: it wakes the tree with one `AXManualAccessibility` write per pid launch, and config overrides give it to other Chromium browsers) and Safari as id `safari` (no wake); the gate treats both ids as browsers. The private-window check (title marker word, or a marker in `AXIdentifier`; a marker attribute that timed out counts as private) runs before any URL or text read, and a private extraction carries nothing. The URL comes from the web area's `AXURL`, else the window's `AXDocument`, which is never published as the document. Text is the selection, else an excerpt of the page's static text in document order: at most 8 KiB, always a prefix of the page, cut before a private-key marker. A new `privacy.url.display_url` reduces a URL to the page's shape and fails closed. The builder now applies it to every adapter's `url`, and to URL-shaped words in titles and documents (section 5). Port change: `AxReader.set_attr` may return `TIMED_OUT`. v1.24: section 4, K3 review round 2. The private-key guard now matches markers across the cut, so a cut inside a BEGIN or END marker (for example on the space in `BEGIN RSA`, on a one-line env dump) is still seen. v1.23: section 4 "Terminal adapter as built" records the PR #22 review fixes. A tail that would start inside a private-key block fails closed in the adapter: the block's remainder through its END line is dropped, or the whole text if no END is kept (`private_key_cut`). The scrubber gains the mirror rule `seesaw-private-key-tail` for a block whose BEGIN line is missing. A byte cut that lands on whitespace keeps the newest line. v1.22: section 4 "Terminal adapter as built" records K3. `TerminalAdapter` (id `terminal`, version `1.0.0`) serves Ghostty, iTerm2 and Terminal, and `default_registry()` routes the three bundle ids to one instance. Text is `AXSelectedText` first (the buffer is then not read), else the newest lines of `AXValue` then `AXText`: at most 60 lines and 8 KiB of UTF-8, never the full scrollback. A terminal with no usable text is `degraded`, even with no title (AC2.3), so the crop fallback applies. The window and focus resolution moved into `base.resolve_focus`, shared with the generic adapter, which is otherwise unchanged. The builder now clips a `terminal_tail` from the front, so text that scrubbing lengthened keeps its newest bytes. Golden extractions are data in `tests/capture/golden/terminal/`. v1.21: section 4 "Generic adapter and registry as built" records the PR #21 review fixes. The first `TIMED_OUT` anywhere in an extraction ends its AX calls: no `AXDocument` after an `AXTitle` timeout, no `focused_element` after `window_timeout`, no fall-through in the text cascade. So one extraction costs at most one messaging timeout. Override keys that differ only in case or whitespace are rejected like duplicate routes. v1.20: section 4 "Generic adapter and registry as built" records K2. The capture ports gain a `TIMED_OUT` sentinel: `AxNode.attr`/`children` and `AxReader.focused_window`/`focused_element` return it when the app did not answer, so an adapter can tell a hung app from an absent attribute and report `ax_health` (`None` alone could not). `AppAdapter` is unchanged: `bundle_ids` stays off the port, and the registry takes an explicit bundle id -> adapter mapping. The generic adapter cascades `AXSelectedText` -> `AXValue` -> `AXText`, walks the window breadth-first within node, depth and fan-out caps when no focused element is reported (stopping at the first timeout), never reads secure fields, and maps its findings to `ax_health` by a fixed table. v1.19: section 3 "Capture core as built" records the PR #20 review fixes. A guard predicate that raises counts as up: the frame drops under the guard's own reason, and `guard_error` is counted too. Any other exception in a frame counts as `capture_error`, so every burst popped from the debouncer is processed or counted and `step()` never raises. `on_launch` for a pid that is still tracked terminates it first. The denylist keeps a precomputed casefolded set. v1.18: section 3 records the capture core as built (K1). `CaptureService` runs against its own ports (`AxReader`, `AppAdapter`, `ObserverHost`, `RawPublisher`, `Scrubber`, `Clock`, and the injected secure-input and secure-field predicates) with fakes only. The per-pid debouncer is pure and runs on monotonic time. The signal queue and the outbox are bounded, drop the oldest item and count separately (`queue_overflow`, `outbox_overflow`). The denylist is in `seesaw.privacy.denylist` and can be hot-reloaded. The builder scrubs and then clips, and fails closed on any scrubber error or non-UTF-8 text. Event ids are stdlib ULIDs, and `Extraction` gains a `private` flag. v1.17: section 7.5 records the PR #19 review fixes. The handler can extend its ack deadline with `h.progress()` (the delivery's `in_progress`). `run` fetches 4 memos at a time, and before each memo is handled it sends `in_progress` to the memos still waiting in the batch. A boolean `expires_at_ms` is now poison. The objstore tests run against both crop readers. v1.16: section 7.5 records the consumer hand-off as built (H1). The contract pack in `contracts/` gains a sample consumer, `contracts/consumer/sample_consumer.py` (nats-py only). It fetches from the durable `ypka`, hydrates the payload and its expiry, reads crops with direct gets, and settles each delivery. The README gains the consumer's subjects and permissions table and its expiry, ack, redelivery and shutdown rules. The rules: not-found is `expired` or `missing` and is acked; a poison message is terminated; a failed handler is nak'd; the last delivery is terminated; the connection is closed, never drained. A real round trip runs on an ephemeral server: provision, the real gate, raw events in, and the sample consumer as `seesaw-consumer`. Copying the pack into ypka is left to the owner. v1.15: section 8 records the gate service as built (G4). It covers the nats-py adapters (the bound durable, `ack_sync`, KV create-if-absent, and crops via direct gets plus the JPEG header, with an unusable crop treated as missing). One task runs fetch, handle, tick and heartbeat. Shutdown runs a final tick, naks held events and closes. The gate never drains a pull-subscription connection: nats-py's drain stalls 30 s on a pull subscription. Review round 1: the loop ticks between messages; `check_timing` counts one handle's blocking requests, and the request timeout is capped at 5 s; the fetch floor is 150 ms. Config is environment-only with a hold-vs-`ack_wait` check. Heartbeats carry counters and a handle-latency histogram. A LaunchAgent template is added. The end-to-end tests (100 events, forced restart, the `related_id` redelivery) run against the scaled topology, and the open gaps are re-recorded. v1.14: section 5.1, CI now runs the cross-check against a pinned, checksum-verified gitleaks 8.30.1, and fails if it is missing; the mutation evidence is corrected. v1.13: section 5.1 records the PR #16 review fixes. A finding that overlaps a marker is clipped around it, not dropped. Only markers with an id the scrubber can emit are protected. URL userinfo runs to the last `@`. Quoted `KEY="a b c"` values are redacted whole. The budget is checked after the rule loop and the merge too. The cross-check now checks every character of each gitleaks match by span, and runs only against gitleaks 8.30.1. v1.12: section 5.1 records the scrubber as built (G3). It covers the gitleaks v8.30.1 semantics adopted (read from its source) and what is redacted (the whole match for gitleaks rules). It also covers SeeSaw's extra rules, idempotent re-scrubbing, fail-closed paths, the binary cross-check and known limits. The rules are vendored inside the package (`src/seesaw/privacy/vendor/gitleaks/`), not in a top-level `vendor/`, so they ship in the wheel and the app bundle. v1.11: section 8 records the heuristic model as built (G2): `DispositionModel` owns buckets, dedupe and the disposition map and asks a Julia-shaped `Answerer` three questions; `HeuristicAnswerer` holds the rules. It also records the bucket key, the duplicate-before-low-info reason, a redelivered id skipping the drop rules, and the word-bounded error regex; the labelled set and its report live in `tests/gate/labelled/`. v1.10: section 8 records the gate core as built: decision-level `DecisionModel` port (`decide` -> publish/drop/hold, `tick` -> releases), the stored payload is checked before deciding (a redelivery is never re-decided), memo built only from payload bytes, hold/release acking, settling rules and counters, `CropInspector` port, preview rule. v1.9: section 9.5 records the live switch to the v1.8 account layout (needs a stop/start, not a reload; about 3 s with `kickstart -k`; `nats.conf` mode 600); `seesaw provision` now repairs `allow_direct` on `OBJ_SEESAW_CROPS`, which crop reads depend on; `read_crop` refuses objects over 16 MiB. v1.8: section 9.2 carries the account layout and permission sets proven in N1, generated from `src/seesaw/nats/accounts.py` (`seesaw account-config`): capture and the consumer move into their own import-only accounts (refines D4: publish permissions never check the reply-to, so inside one account any allowed request could write its response into a stream), with JetStream API prefix `JS.SEESAW.API`; per-user inbox prefixes replace the shared `_INBOX.>` (which let any account user overhear other users' replies); only `seesaw-gate` creates consumers (`seesaw provision` pre-creates ypka's durable; a consumer-create chooses a deliver subject, which can inject into streams); ypka reads crops with direct gets; the consumer set is minimal (each entry needed by a tested flow). v1.7: section 7 records how C1 realised the contracts: strict producer schemas in `src/seesaw/contracts/schemas/` are the source of truth, the open consumer schemas in `contracts/` are derived from them, ULID pattern pinned (the `01JEXAMPLE...` ids below are illustrative only; `L` is not Crockford base32). v1.6: section 10.1 records spike S1 results (a)-(e): Developer ID grants survive rebuilds and LaunchAgent launch; Briefcase `build`/`run` are ad-hoc, so the signed dev loop is `package -i`; library validation passes with no relaxing entitlements; AX note on reading the focused app via `NSWorkspace` rather than the system-wide element. v1.5: aggregation is a fixed 5 s window from the bucket's first event; gate resolves `related_id` to a published memo id or null (issue #6) via a bounded disposition map with a pending state (V parked until its bucket flushes, max 6 s); `related_id` added to memo and payload `lineage`; memo built from the stored payload on redelivery. v1.4: signing identity is Developer ID via `SEESAW_SIGN_IDENTITY` (R4); S1 verifies deep-signing under one Team ID plus notarisation, with `disable-library-validation` only as a fallback. v1.3 (+re-review): `visual` crop events exempt from low-info drop/dedupe/aggregation and linked via `related_id`; counter names unified (`secure_input`, `scrub_error`). Stream-scoped consumer permissions (no SEESAW_RAW access); AXObserver registration moved to the worker with a timeout; privacy checks before and after extraction; memo duplicate_window >= raw max_age; open consumer schemas; non-blocking crops as follow-up `visual` events; crops default off; scrubber fails closed; bounded deque; bundle id confirmed. v1.2: Live NATS migration done (summary in §9.5; full report kept private): secrets in global fnox config, binding unchanged, http bind syntax, consumer survival results. v1.1: §15 resolutions R1-R5, Arc dropped, iTerm2 verified, signing `fnox-signing-cert`.

Implements `SPEC.md` under decisions D1-D8 (`DECISION.md`). Research was done on 2026-12-02 on the owner's machine
(Apple M5 Max, macOS 27.2.1 with the 26.x SDK headers, Python 3.13, nats-server 2.15.3). Empirical results below were
reproduced locally with throw-away servers on other ports; the live server was only read via its monitoring port.

## 1. Architecture

```
 macOS AX (AXObserver, per app)           ScreenCaptureKit (window crop, degraded AX only)
        |                                         |
  [ seesaw-capture.app  -- signed, TCC-granted, LSUIElement agent ]
   run-loop thread -> signal queue -> AX worker(s) -> privacy -> publisher (asyncio thread)
        |  raw event JSON            crop JPEG
        v                               v
  JetStream stream SEESAW_RAW     Object Store SEESAW_CROPS  (24 h TTL)
  seesaw.raw.v1.<event_type>       (crop_ref)
   (retention 1 h)
        |
  [ seesaw-gate -- plain Python, unprivileged ]
   pull consumer -> scrub again -> DecisionModel (heuristic v1; Julia 1 later)
        |  Drop | Aggregate | Publish
        +--> KV ax_contexts/<ulid>  (24 h TTL)  full payload
        +--> stream SEESAW_MEMOS  seesaw.memo.v1.<event_type>.<app_slug>   compact memo
                                         |
                                   ypka / other consumers (read-only)
```

Everything runs in the single `SEESAW` NATS account on the existing local server (D4).

## 2. Components and repository layout

One repo, one Python package `seesaw`, two entry points. Interfaces are defined by the consumer (outside-in; ISP):
the capture pipeline defines `AxReader`, `AppAdapter`, `RawPublisher`, `CropStore`; the gate defines `RawSource`,
`PayloadStore`, `MemoPublisher`, `DecisionModel`. Adapters to PyObjC/NATS implement them at the edge.

```
contracts/                    open consumer JSON Schemas + golden fixtures + README (the ypka pack)
  raw-event.v1.schema.json  payload.v1.schema.json  memo.v1.schema.json  fixtures/
src/seesaw/
  contracts/   strict producer schemas (schemas/*.producer.json, source of truth), Pydantic
               models, the consumer-schema deriver, reference consumer policy
  privacy/     scrubber (gitleaks rules + RE2), denylist, secure-input policy, url sanitiser
  capture/     service.py (pipeline), debounce.py, adapters/{base,generic,terminal,browser}.py,
               ax/{reader_pyobjc,observer,secure}.py, crop/{sck,encode}.py
  gate/        service.py, decision/{base,heuristic,julia_stub}.py, classify.py
  nats/        provisioning, publisher, consumer, kv, objstore (nats-py edge adapters)
  cli/         seesaw doctor | provision | allowlist ...
packaging/     briefcase config, entitlements, LaunchAgent templates
tests/         unit (fakes), contract, integration (ephemeral nats-server), manual-owner
src/seesaw/privacy/vendor/gitleaks/  gitleaks.toml pinned v8.30.1 (MIT) + LICENSE + README; scripts/update-gitleaks.sh
```

### Dependencies (all verified on PyPI 2026-12-02; owner rule: nothing unmaintained > 2 years)

| Package | Version / date | Use |
|---------|----------------|-----|
| pyobjc-core, -framework-ApplicationServices, -Cocoa, -Quartz, -ScreenCaptureKit | 13.1 / 2026-11-24 | AX, run loop, crops, ImageIO |
| nats-py | 2.17.0 / 2026-11-17 | JetStream, KV, Object Store |
| google-re2 | 1.1.20251105 | RE2 engine: compiles all 221 vendored gitleaks regexes (Python `re` fails on 25 of 221) |
| python-ulid | 4.2.0 / 2026-11-17 | Event ids (`ulid-py` rejected: last release 2020) |
| pydantic | 2.14.4 / 2026-11-19 | Typed models + JSON Schema export (alt: msgspec 0.23.0, 2026-11-28) |
| orjson | 3.13.0 / 2026-10-07 | Fast JSON |
| briefcase | 0.4.7 / 2026-10-27 | Packaging (section 10) |
| dev: pytest, pytest-asyncio 1.5.0, hypothesis 6.170.x, jsonschema 4.26.0 | current | TDD |

Rejected for age/fit: `nkeys` 0.2.1 (2024-09, needed by nats-py NKey auth), `detect-secrets` (last release 2024-05; repo idle since 2026-04), `truffleHog3` (2024-05), `scrubadub` 2.0.1 (2023-09), `ggshield` (cloud-backed, violates local-first).

## 3. Process and threading model (capture)

Constraints: AX calls are synchronous Mach IPC and may block for seconds on a hung app; `NSWorkspace`
launch/terminate notifications and AXObserver run-loop sources are serviced by a CFRunLoop; nats-py needs asyncio.

```
Thread A  "runloop" (process primary thread)   NSApplication (activation policy: accessory) + CFRunLoop
          - NSWorkspace did-launch/terminate/activate notifications
          - one AXObserver per pid: AXObserverCreate + CFRunLoopAddSource(runloop, AXObserverGetRunLoopSource)
            only (no IPC). AXObserverAddNotification/RemoveNotification are Mach IPC to the target app
            and run on Thread B (see Rules).
          - callback body: push AxSignal(pid, notification, ts) to a bounded `collections.deque(maxlen=N)` (drop-oldest is native;
            a `threading.Condition` wakes the worker; overflow counted as `queue_overflow`); return. <= 5 ms.
Thread B  "ax-worker" (1, optionally 2)          never touches the run loop
          - coalesces signals per pid (trailing debounce 200 ms, max-wait 1 s)
          - runs adapter.extract() through AxReader (per-element timeout 0.1 s via
            AXUIElementSetMessagingTimeout, node budget, 400 ms deadline)
          - privacy BEFORE extract: denylist + secure input (no AX reads for denylisted pids or under secure input)
          - privacy AFTER extract: re-check secure input, element guard, private window, scrub (fail closed)
          - builds RawEvent; if a crop is due, enqueues a crop request to Thread E and does NOT wait
          - hands off with loop.call_soon_threadsafe(publish_queue.put_nowait, ...) (bounded; drop-oldest)
Thread C  "asyncio"                              nats-py client; publishes, awaits acks, heartbeats
Thread D  ScreenCaptureKit completion queue      callback hands the CGImage to Thread E
Thread E  "crop" (1)                            bounded request queue (drop-oldest); re-checks crop preconditions,
          captures via SCK (<= 1.5 s), encodes JPEG, Object Store put, then publishes a follow-up
          `visual` raw event (own ULID, same window, `crop_ref`, `related_id` = the text event's ULID). Crop latency is excluded from the
          extraction deadline and NFR-P1; the text event is never delayed by a crop.
```

Rules:
- A hung app can only stall Thread B's current item; the deadline abandons the frame. If the AX call itself exceeds the deadline the worker marks that pid `quarantined` for 30 s (counts a `ax_timeout`). A second worker thread (config) removes head-of-line blocking if measurement shows the need. *As built (K6):* two consecutive `ax_timeout` frames or an observer attach that gives up quarantine the pid; see section 4 "Workers and quarantine as built".
- Only `AXObserverCreate` and adding its run-loop source happen on the run-loop thread. `AXObserverAddNotification`/`RemoveNotification` are worker work items preceded by `AXUIElementSetMessagingTimeout(app_el, 0.1)`; on timeout retry with backoff and quarantine the pid (launching apps are often unresponsive). No observer is attached to denylisted bundle ids (detach on denylist hot-reload). Callbacks never call AX attributes.
- Bounded queues everywhere; overflow = drop oldest + counter. No unbounded buffering of captured content.

**Capture core as built (K1, 2026-12-07; `src/seesaw/capture/`, pure code, no PyObjC).**
- **Ports** (`ports.py`, owned by capture, ISP): `AxReader`/`AxNode` as in section 4 (budgets come with K5), `AppAdapter` (`prepare` once per pid, `extract`), an `AdapterResolver` (bundle id -> adapter, K2's registry), `ObserverHost` (`attach`/`detach`), `RawPublisher` (`publish(subject, data, msg_id)`, as the gate's `MemoPublisher`), `Scrubber`, `Clock`, `SecureInput = () -> bool`, `SecureField = (reader, pid) -> bool` and `IdFactory = ts_ms -> ULID`. `Scrubber` and `Clock` repeat the gate's shapes on purpose: each consumer owns its own view. `Extraction` gains `private: bool` (FR-024 result from the browser adapter), `reasons` and `nodes_visited`.
- **Service API** (`service.py`). `signal(pid, notification)` is the only run-loop-thread call: it stamps monotonic time and pushes to the bounded signal queue. `on_launch`, `on_terminate`, `set_denylist`, `step` and `next_due_ms` run on the worker. `flush(publisher)` runs on the asyncio side and only pops the outbox. K6 provides the threads and the wake-up; K1 calls these directly.
- **Debounce** (`debounce.py`): a burst fires at `min(first + 1000, last + 200)` ms. The next signal after a fire opens a new burst, so a churning app yields about one event a second. `debounced_from` is the number of signals in the burst, and `debounced` counts the coalesced extras. The event type is taken from the burst: any focus/activation/title signal gives `focus`; otherwise a selection change gives `selection`; anything else gives `content`.
- **Privacy order per frame.** Before extraction: denylist, then secure input, then `prepare` (once per pid), then the secure field. After extraction: secure field, private window, then scrub and build, then secure input again as the very last step before the outbox. Every drop counts its reason. The denylist comes before secure input here (section 5 lists secure input first). Neither check touches the reader, so the order changes only which counter a frame lands in. A denylisted app gets no observer at launch. Its signals (NSWorkspace activation still arrives) are counted under `denylist` at drain and never reach the debouncer. A hot reload detaches newly denylisted apps, forgets their pending bursts and re-attaches apps that were removed from the list. Under secure input the reader is not called at all. Matching is case-insensitive against a casefolded set that is computed once per `Denylist`; a reload builds a new one. An app with an empty bundle id counts as denylisted (fail closed). `on_launch` for a pid that is still tracked, after a missed terminate or a recycled pid, runs `on_terminate` first. That detaches the old observer and forgets the old app's pending burst, so the burst can't fire as the new app.
- **Builder** (`build.py`): the URL goes through `sanitize_url`, then every field is scrubbed, then clipped to the FR-009 limits: title 512 chars, document 1024, URL 2048, text 8 KiB by UTF-8 bytes, which sets `truncated`. Clipping first could cut a secret below every rule's match and leave its prefix behind (tested). Redactions are summed across fields. Fail closed: a scrubber exception, a sanitiser exception, or scrubber output that is not strict UTF-8 (a lone surrogate, even from a pass-through scrubber) gives `scrub_error`. A document that fails to encode or validate against `RawEvent` gives `invalid_event`, for example a lone surrogate in the app name or an unknown `ax.health`.
- **Bounded queues** (`queues.py`): a lock-guarded `deque(maxlen)` that checks `len == maxlen` before it appends, because the deque drops silently, and keeps a running overflow total. There are two queues. The signal queue (default 1024) counts `queue_overflow`; the outbox (default 256) counts `outbox_overflow`, so `queue_overflow == 100` after N+100 pushes stays unambiguous. A failed publish counts `publish_error` and drops the event (no retry buffer; K9 decides reconnect behaviour).
- **Failures never escape `step()`.** Every burst popped from the debouncer is either processed or counted. A guard predicate that raises (an AX timeout in K7's secure-field check, a failed ctypes call) counts as up, so the frame fails closed: it drops under that guard's reason (`secure_input` or `secure_field`), and `guard_error` is counted with a `capture_extract_failed` line (`stage` is the guard name). Any other unexpected exception in a frame gives `capture_error`, and the remaining due bursts still run (review round 1). An adapter or resolver that raises gives `extract_error` and a `capture_extract_failed` log line with the error type only. `None` gives `no_extraction`. An observer `attach`/`detach` that raises gives `observer_error`. Log events 4001-4005 carry pids, bundle ids, reasons and error type names only (NFR-S4). A signal for a pid that is not running counts `unknown_app`.
- **Ids** (`ids.py`): a 48-bit ms time plus 80 random bits from `secrets`, Crockford-encoded, about 10 lines of stdlib. This avoids adding `python-ulid` (section 2) in K1. Ids are unique but not monotonic within one millisecond, which nothing relies on.
- **Tests** (`tests/capture/`, `tests/privacy/test_denylist.py`) cover debounce (single, burst, churn capped at max-wait, independent pids, a Hypothesis churn property: every signal fires exactly once, exactly at its deadline), the denylist with zero reader calls and no observer, the K1 review tests (secure input flipping during `extract()`; N+100 pushes keeps N, drops the oldest, `queue_overflow == 100`), and the G3/K1 tests (a raising scrubber on any field gives zero events and `scrub_error` + 1; a lone surrogate is never published, with both the real and a pass-through scrubber). Two Hypothesis "nothing leaks" properties run with the real scrubber. (1) A planted secret of any kind in any field never appears in any decoded string of the published JSON, or in a log message or field value. The values are searched after decoding: the wire bytes escape newlines, so a search of the raw bytes could never find the multi-line private-key block. Pinned examples cover that block. (2) Any combination of guards (secure input or secure field before or during extraction, private window, denylisted) publishes nothing. Mutation checks: removing the final secure-input check fails both the flip test and property (2); bypassing the scrubber fails property (1).
- **Left for later increments:** the extraction deadline, node budget, `ax_timeout` and quarantine (K5/K6); threads, the run-loop callback and the worker wake-up (K6); real secure-input and secure-field predicates (K7); crop requests (K8); config loading, heartbeats and the NATS publisher with reconnect (K9).

**Alternative evaluated:** a single thread running a CFRunLoop-backed asyncio loop (`rubicon-objc` 0.6.0, 2026-11-16, maintained) with nats-py on it, and AX work on a thread pool. Rejected for v1: couples nats-py to a less common event-loop implementation, makes shutdown/ordering subtler, and gains nothing since AX work must leave that loop anyway. Revisit if the 3-thread bridge shows latency or complexity problems.

PyObjC specifics verified present on 13.1: `AXObserverCreate`, `AXObserverAddNotification`, `AXObserverGetRunLoopSource`, `AXUIElementSetMessagingTimeout`, `AXIsProcessTrustedWithOptions`, `AXUIElementCopyElementAtPosition`, `AXObserverCreateWithInfoCallback`; `_AXUIElementGetWindow` (private SPI, AX element -> CGWindowID, used to match crops) is reachable via `ctypes` from the ApplicationServices dylib (verified `True`). Notifications observed per app: `AXFocusedWindowChanged`, `AXFocusedUIElementChanged`, `AXTitleChanged`, `AXSelectedTextChanged`, `AXValueChanged` (rate-limited), `AXWindowCreated`; plus `NSWorkspaceDidActivateApplicationNotification`. Only the frontmost app is captured (v1.51): the latest activation, or the start-up seed, names it; other apps' notifications are counted `background` and never read.

The **gate** is a plain asyncio process (no PyObjC): pull consumer loop, bounded concurrency (default 4), heuristics are synchronous and cheap.

**Capture process as built (K9a, 2026-12-10; PRs #38, #39, #40).** `seesaw capture` runs end to end. The owner's K9a decisions (PLAN v1.26) are provisional until the software runs.
- **Config** (`capture/config.py`, slice A). `~/Library/Application Support/SeeSaw/capture.toml`. The file must be owned by the user, mode 600, and at most 64 KiB. An unknown key or an out-of-range value exits 2 and names the key, never the value. Limits can only be lowered. Browser private-window markers can only be added; markers that start or end with punctuation still match. Overrides cannot re-route a built-in browser (Chrome, Safari and the other built-ins), because their adapter holds their private-window markers. The NATS URL must be a loopback IP (`127.0.0.1` or `::1`; `localhost` is refused, NFR-S1). The password comes only from `SEESAW_NATS_CAPTURE_PASSWORD`. Typora routes to `generic-web`.
- **Outage buffer** (slice B). Both outboxes drain by peek, publish, then an identity-checked `pop_if`. An event leaves only after its ack. If a push overflows and evicts the head while its publish awaits the ack, nothing is popped, so the next, unpublished event is never lost. `PublishDeferred` keeps the event at the head and ends the round (`publish_deferred`, `crop_publish_deferred`; events 4030, 4031). Any other exception is permanent: that event is counted (`publish_error`, `crop_store_error`, `crop_publish_error`) and dropped. The buffer is the existing bounded, drop-oldest outbox in memory only (256 text, 8 visual; NFR-S2). Latency is sampled only on an ack.
- **Crops wait for text.** A `visual` event goes out only while the text outbox is empty (`TextPending`, read live before each visual event). A crop put that was already acked is not repeated on retry. A transient failure in the crop store's bind or put defers the crop (owner decision 6: crops are kept through an outage like text).
- **`JsRawPublisher`** (`seesaw/nats/publish.py`). An acked publish to `SEESAW_RAW` with `Nats-Msg-Id` set to the event id. It runs on the capture account's JetStream prefix (`JS.SEESAW.API`). Transient failures: timeouts, no responders, no stream response, connection closed, reconnecting, draining or stale, outbound buffer full, no servers, and JetStream 503. The broad `nats.errors.Error` is never transient, because `APIError` subclasses it. A deferral carries only the cause's type name. nats-py may still send a request it buffered while reconnecting after our timeout has fired, so a retry can repeat it. Inside the 2-minute duplicate window the stream keeps one copy; past it, the gate's id dedupe (AC7.4) absorbs it.
- **Capture heartbeat** (`capture/heartbeat.py`, `seesaw.ops.v1.health.capture`, core NATS). The payload has `proc`, `status`, `version`, `ts_ms`, `uptime_s`, `permission_missing`, `crops_enabled`, `outbox{text,visual}`, `latency_ms{samples,p50,p95}` (nearest rank), `counters` (service and crop worker merged, crop keys prefixed `crop_`, plus `heartbeat_error`) and `signals`. `permission_missing` is level-triggered: it lists `accessibility` and `screen_recording` on every beat, as an empty list when nothing is missing. One-off crop health signals (AC4.3, at most 16) are kept until the sink accepts a beat that carries them. With core NATS, accepted means buffered, not delivered, so `permission_missing` is the durable signal. **`redactions`** (AC7.2) counts scrubber hits when the event is queued. Beats are sent at start, every `nats.heartbeat_s`, and once with `stopping`. A failed beat is counted and logged (event 4032).
- **Start-up order** (`capture/app.py::run_capture`):
  - (a) The scrubber rules, the denylist and the adapter registry. A `RulesError` or a corrupt rule file exits 1 before any connection.
  - (b) Connect as `seesaw-capture` through the shared `seesaw.nats.client.connect`: 2 attempts at start, then reconnect forever.
  - (c) JetStream with the capture API prefix, then `JsRawPublisher` and the object-store crop store.
  - (d) The live capture (`build_live`).
  - (e) The heartbeat (`CoreHealth(nc, HEALTH_CAPTURE)`).
  - (f) The denylist hot reload.
  - (g) Signal handlers, then the run loop.
  `run_capture` owns the asyncio `LoopThread`, because nats-py binds to the loop it connects on. `build_live(loop_thread=...)` never stops a loop it did not create. The edge factories are `CaptureDeps` fields with real defaults, so tests pass fakes. PyObjC is imported only inside the default live builder.
- **Exit codes.**
  - 2: a `ConfigError`.
  - 1: any start-up failure. Stderr gets `cannot start (<TypeName>)`, never the message.
  - 0: a clean stop.
  - 1: a stop that overruns `shutdown_timeout_s` (10 s, `capture_shutdown_timeout`), or a run that failed.
  The K9b LaunchAgent's `ExitTimeOut` must exceed 10 s plus worker joins (about 5 s).
- **Retry after an outage.** nats-py's `reconnected_cb` and every heartbeat tick call `AsyncBridge.notify()`, so an event kept through an outage goes out once the connection is back, even on an idle desktop.
- **Stop** (SIGTERM, SIGINT). The `signal.signal` handlers run on the run-loop thread and only set the stop event. `CFRunLoopRun.run` returns within one 0.25 s slice. Then, in order:
  - The producers stop (watcher, AX worker, crop worker).
  - One final flush round runs, bounded at 3 s. Events still left are logged (`capture_flush_incomplete`) and lost, since the buffer is memory only.
  - The `stopping` beat is sent.
  - `nc.flush()`, then `close()`.
  - The loop thread stops.
- **Denylist hot reload.** `DenylistWatcher` polls the config file every 2 s (mtime, size, inode, ctime). On a change it calls `reload_denylist(path, last_applied)`, which only adds: the result is the last applied denylist plus the new entries. It applies the result on the AX worker with `service.set_denylist`. A file that is bad or missing keeps the last good denylist. The first check runs as soon as the watcher starts and always reloads, so an entry added while capture was starting (between the CLI's `load()` and the watcher) is applied at once (PR #40 review). A reload also reaches events already held through a NATS outage (issue #42): `flush` checks the live denylist again for each held text event just before it publishes it, and drops one of a now-denylisted app (`denylist`) without blocking the events behind it. Issue #44: the watcher's stat and read run in a worker thread (`asyncio.to_thread`), so a slow path never stalls heartbeats or flushes. Only the denylist applies live: on a valid reload the watcher also compares the file with the settings in force since start (`config.restart_keys`) and logs the keys that need a restart, by name only (`capture_reload_needs_restart`). One exception, in the fail-closed direction only: `crops.enabled` true at start and false now calls `CropService.switch_off` once (`capture_crops_switched_off`): no request is taken or tried, held crops are dropped before their put (`crop_disabled`), and the heartbeat reports crops disabled. Turning crops on still needs a restart.
- **Crops in `build_live`.** Crops are built only when `crops.enabled` is true (it ships false), after `accessory_app()`, because ScreenCaptureKit and CoreGraphics need NSApplication initialised first. The crop worker reads the service's live denylist and uses the same registry. When crops are off, neither `pyobjc_crops`, ScreenCaptureKit nor Quartz is imported. A subprocess test with stand-in PyObjC modules proves this, and it runs on CI.
- **New log events:**
  - 4030 to 4032: deferral and heartbeat events.
  - 4033: tick hook failed.
  - 4034 to 4042: `capture_started`, `stopping`, `stopped`, `shutdown_timeout`, `failed`, `nats_error`, `disconnected`, `reconnected`, `flush_incomplete`.
  - **A NATS outage** (issue #59, capture and gate, `seesaw/nats/client.py`). nats-py reports an error for each failed attempt, every 2 s. The same error type is logged at most once a minute (`ERROR_REPEAT_S`); its next line says how many were held back (`repeats`). A different error is logged at once. `reconnected` gives `outage_s` and `attempts`, and the next outage logs its first error again. `on_error` still sees every error.
- **Exit criterion (PLAN K9a), met on an ephemeral nats-server** (`tests/integration/test_capture_e2e.py`). The real gate runs alongside `run_capture`. The server stops while an event is held, and only the reconnect notify can send it. The test checks that the stream holds exactly the 3 raw ids, and that each one becomes exactly one memo (memo id = raw id, `aggregate_count == 1`), checked again two windows later. A process test confirms that SIGTERM gives a `stopping` beat and exit 0. A rules file that does not load exits 1 before connecting. The real `seesaw capture` with real AX is a live test: `SEESAW_LIVE_CAPTURE=1 uv run pytest --ax-live -m ax_live -k live_seesaw_capture`.
- **Left open:**
  - There is no attempt cap. A permanent failure that shows up only as a timeout blocks the head until an overflow evicts it.
  - The signal-to-run-loop path is covered only by the live test.
  - K9b: `seesaw doctor`, the bundle, the plists, and the `fnox get` password step.

## 4. Adapter interface

Defined by the capture pipeline (consumer), implemented per app family. Adapters never see raw `AXUIElement`;
they see an `AxReader` facade with timeouts/budgets already applied, so adapters are pure logic testable with fake trees.

```python
class AxNode(Protocol):                       # read-only, bounded, timeout-aware
    role: str | None;  subrole: str | None
    def attr(self, name: str) -> object | None          # None on timeout/unsupported (never raises)
    def optional_attr(self, name: str) -> object | None # issue #28: a fast error on a node that may publish -> None
    def children(self, limit: int) -> Sequence["AxNode"]
    is_secure: bool                                    # role/subrole AXSecureTextField

class AxReader(Protocol):
    def app(self, pid: int) -> AxNode
    def focused_window(self, pid: int) -> AxNode | None
    def focused_element(self, pid: int) -> AxNode | None
    def set_attr(self, node: AxNode, name: str, value: object) -> bool | TimedOut   # AXManualAccessibility (K4)
    budget: Budget                                     # remaining nodes / deadline

class AppAdapter(Protocol):
    adapter_id: str;  version: str;  bundle_ids: frozenset[str]
    def prepare(self, reader: AxReader, pid: int) -> None      # idempotent, once per pid (Chromium wake)
    def extract(self, reader: AxReader, pid: int) -> Extraction | None

@dataclass(frozen=True)
class Extraction:
    title: str | None; document: str | None; url: str | None
    text: str | None; text_source: Literal["selected_text","focused_value","terminal_tail","web_excerpt","none"]
    truncated: bool; ax_health: AxHealth            # ok|partial|degraded|empty|timeout + reasons
```

Registry: `dict[bundle_id, AppAdapter]` built from adapter `bundle_ids` plus config overrides; unknown bundle -> `GenericAdapter`.

| Adapter | Bundle ids | Strategy |
|---------|-----------|----------|
| Generic | (fallback) | title (`AXTitle`), `AXDocument`, focused element `AXSelectedText` -> `AXValue`, bounded |
| Terminal | `com.mitchellh.ghostty` (installed: 1.4.0), `com.googlecode.iterm2` (installed; verified), `com.apple.Terminal` | `AXSelectedText`; else focused text area `AXValue` -> last 60 lines / 8 KiB; empty -> `ax_health=degraded` -> crop |
| Browser | `com.google.Chrome` (installed: 158), `com.apple.Safari` (installed: 27.2) | `prepare`: set `AXManualAccessibility=true` on the app element for Chromium (avoids `AXEnhancedUserInterface`, which disturbs window management); focused window title; `AXURL` from the `AXWebArea`; selected text; bounded excerpt; URL sanitised; private-window skip |

Arc is out of scope (vendor shutting down, DECISION D6). Other Chromium browsers can be added by bundle id in config; Dia (Arc's successor, Chromium-based) is the first candidate once installed (bundle id unverified).

**Generic adapter and registry as built (K2, 2026-12-07; `src/seesaw/capture/adapters/`, pure code, fake trees only).**
- **Port change (why).** `AxNode.attr` returned `None` both for "unsupported" and for "timed out", and `focused_window`/`focused_element` returned `None` both for "nothing focused" and for "app hung", so FR-010's `timeout` health could not be computed. `ports.py` now has a `TIMED_OUT` sentinel (an enum singleton) that `attr`, `children`, `focused_window` and `focused_element` may return. It is a return value, not a counter on the reader, so two workers sharing one reader cannot mix up timeouts. `attr` still never raises. **K5 obligation:** the real reader returns `TIMED_OUT` for messaging-timeout and `kAXErrorCannotComplete` results on every one of those calls. **K7 obligation:** the secure-field predicate treats `TIMED_OUT` from `focused_element` as secure (fail closed) explicitly, not by an accidental `AttributeError`. `AppAdapter` is unchanged; the service never needs `bundle_ids`, so the registry takes the mapping instead (ISP). The extraction-wide `budget` (node budget and 400 ms deadline) stays with K5 and is not on the port yet.
- **Registry** (`registry.py`, an `AdapterResolver`): `AdapterRegistry(fallback, routes={bundle_id: adapter}, overrides={bundle_id: adapter_id})`. Lookups are casefolded and stripped, like the denylist; an empty or unknown bundle id gets the fallback. Overrides (owner config, e.g. another Chromium browser -> `browser`, or a bundle -> `generic` to opt out) win over built-in routes. Build-time errors: a duplicate bundle id after casefolding (in the routes, or between two override keys), an empty bundle id, two different adapters with one id, an override naming an unknown adapter id. `routes` is a read-only snapshot for `seesaw doctor`. Log event 4006 `capture_adapters_registered` carries counts and the fallback id only. `default_registry()` had no routes in K2; K3 added the terminals (below), K4 adds the browsers.
- **Generic adapter** (`generic.py`, id `generic`, version `1.0.0`). `prepare` makes no reader calls. Title and `AXDocument` come from the focused window. Text comes from the focused element by `AXSelectedText` -> `AXValue` -> `AXText` (`selected_text`, then `focused_value`); a blank or non-`str` value falls through (a timed-out one ends the cascade), so no raw AX object, number or bytes can leave the adapter. If no focused element is reported, a bounded walk below the window looks for the node with `AXFocused == True`. **The first `TIMED_OUT` anywhere ends the extraction's AX calls** (review round 1). After an `AXTitle` timeout `AXDocument` is not read; after `window_timeout` `focused_element` is not called; a timeout in the text cascade does not fall through to the next attribute. One extraction therefore costs at most one 0.1 s messaging timeout, which matters until K5's 400 ms deadline exists. The result is `partial` or `timeout` by the table below. Secure fields are never read: `is_secure`, or role or subrole `AXSecureTextField`, is checked by the adapter itself as well as by K5's reader (FR-021, defence in depth); such a node gives no text and reason `secure_field` (the K1 guard then drops the frame).
- **Bounded walk** (`base.py`): breadth-first, no recursion, `root` not counted. Caps (`WalkLimits`, all >= 1): `max_nodes` 200 below the window, `max_depth` 32, `max_children` 64 per node. It asks `children(max_children + 1)` and slices with `islice` anyway (a hostile reader may ignore `limit`), so one extra child tells it there were more. Hitting a cap notes `node_budget`, `depth_limit` or `fanout_limit`. Every read in the walk goes through the same probe as the rest of the extraction, so a timed-out `AXFocused` is `attr_timeout`, not "not focused". The first timeout (`attr_timeout` or `children_timeout`) stops the walk: the app is not answering, and with the real reader each further read could cost another 0.1 s of a 400 ms deadline. `nodes_visited` = window + focused element + walked nodes, so it is at most `max_nodes + 2`. Cycles terminate on the node cap (real AX wrappers are new objects per read, so identity dedupe would not help).
- **Text cap.** The builder already scrubs and then clips to 8 KiB (section 3); the adapter does not pre-clip near that. It caps a value at `max_text_chars` = 64 KiB (8x FR-009), keeping the head cut at the last whitespace, so a whitespace-free token is never split (tested with a planted token straddling the cut). A secret that contains spaces (a quoted `KEY="a b c"`) can still be cut; the scrubber's rules then see only its head. A value with no whitespace inside the cap is dropped (`text_unbounded`, fail closed); a cut one is `truncated` with `text_clipped`. A multi-megabyte value would otherwise blow the scrubber's 200 ms budget and always drop as `scrub_error`.
- **Health table** (FR-010; drives K8's crop trigger, every row tested):

  | Any read timed out | Text | Title or document | Walk hit a cap | `ax_health` |
  |---|---|---|---|---|
  | yes | any | any | any | `partial` if anything came back, else `timeout` |
  | no | yes | any | any | `ok` |
  | no | no | any | yes | `partial` |
  | no | no | yes | no | `degraded` (reason `no_text`) |
  | no | no | no | no | `empty` |

  Reasons are short tokens (`window_timeout`, `focus_timeout`, `attr_timeout`, `children_timeout`, `node_budget`, `depth_limit`, `fanout_limit`, `no_focus`, `no_text`, `secure_field`, `text_clipped`, `text_unbounded`), deduplicated in order and capped at 16, the raw schema's limit, so a tree full of timeouts cannot turn into `invalid_event`.
- **Tests** (`tests/capture/test_generic_adapter.py`, `test_registry.py`, fakes in `ax_fakes.py`): the cascade, non-`str` values, secure nodes read zero times even though the fake would answer, every health row, and hostile trees built lazily: a chain 10x deeper than the recursion limit, a node claiming 10^9 children, a tree of 10^6-wide nodes, a cycle, child lists and attributes that time out, a 1.5 MB value, a 200 KB value with no whitespace. A Hypothesis property over seeded random hostile trees (half of them with no focused element, so the walk runs) checks that every extraction is bounded, schema-valid and never raises, that at most one `TIMED_OUT` is served per extraction, and that whenever one was served the health is `partial` or `timeout`: no path may swallow a timeout. A tree that times out on every attribute costs exactly two calls (`focused_window`, then `AXTitle`). An end-to-end test runs the real registry and generic adapter inside K1's `CaptureService` and publishes a `RawEvent`-valid event. Mutation checks: dropping the adapter's own secure check, the fan-out slice, the depth cap, the `timeout` row, reading `AXFocused` around the probe (also fails the property), calling `focused_element` after a timeout, or falling through the cascade after a timeout each fails a test; dropping the node cap makes the cyclic test run forever.
- **Owner decisions.** (1) A generic app with a title but no text is `degraded`, so with `crops.enabled` it is a crop candidate (Preview, canvases); the alternative is `ok` (no crop). (2) The 64 KiB adapter text cap, and dropping an unbroken value over it rather than cutting it.
- **Deferred.** FR-003's "on timeout drop the frame and count `ax_timeout`" and the 30 s quarantine stay with K5/K6: today a `timeout` extraction is published with `ax.health = "timeout"`. The extraction-wide node budget and 400 ms deadline (`AxReader.budget`, DESIGN 4 sketch) are K5's. Browser routes are K4 (terminal routes: K3, below). Loading `overrides` from config is K9.

**Terminal adapter as built (K3, 2026-12-07; `src/seesaw/capture/adapters/terminal.py`, pure code, fake trees only).**
- **Routes.** `TERMINAL_BUNDLE_IDS` = `com.mitchellh.ghostty`, `com.googlecode.iterm2`, `com.apple.Terminal`. `default_registry()` maps all three to one `TerminalAdapter` (the registry rejects two adapter objects with one id). `dev.zellij.Zellij`, Zellij's own macOS app, was added on 2026-12-26 (owner): it fell to `generic` and the gate labelled it `other`. Over the 24 h before, its 208 memos had a title and no text; its AX tree, recorded the same day (0.46.1), is a window, its buttons and a title, with the window itself focused, so the adapter gets the title and never any terminal text. The gate's `TERMINAL_BUNDLES` holds the same four, and a test compares the two. An override can still send one of them to `generic`.
- **Shared focus resolution.** Window title, `AXDocument` and the focused element (the reader's, else the bounded walk for `AXFocused`) moved from the generic adapter into `base.resolve_focus`, with the same timeout rules: the first `TIMED_OUT` anywhere ends the extraction's AX calls. The K2 assertions are unchanged over the refactor (`hostile_tree` moved to `ax_fakes`; the `default_registry` routes assertion now lists the terminals).
- **Text.** The secure check comes first (`secure_field`, nothing read). Then `AXSelectedText`: a non-blank string is the text (`selected_text`), kept by its head with the generic 64 KiB `clip_text` rule, and `AXValue` is never read (AC2.1). A blank or non-`str` selection falls through to the buffer, `AXValue` then `AXText` (`terminal_tail`). A timeout anywhere in that cascade ends it, with no fall-through.
- **Tail** (`base.clip_tail`, `TailLimits(max_lines=60, max_bytes=8192)`, AC2.2). Trailing blank rows (the empty screen below the prompt) are trimmed first and do not count as truncation. Only a window of the last `4 * (max_bytes + 1)` characters is split into lines, so a multi-megabyte scrollback is sliced once, never split whole. **Padding (2026-12-26):** blanks at row ends go and a longer run of spaces becomes 16 (`squeeze_padding`), which is not truncation. Zellij in Ghostty pads each pane to its width: two mostly empty panes gave 8,038 characters, 178 of them not spaces, cut off at 35 rows. The factor 4 fits 60 rows of 546 columns. A squeezed window can fit both caps, so if it starts inside a token its first line is dropped. Side-by-side panes still share their rows. Then the newest 60 lines are kept, then whole leading lines are dropped until the text is at most 8 KiB of UTF-8 (bytes, not characters). If the newest line alone is over the cap, it is cut at whitespace keeping the end, so a token is never split (a straddling secret leaves neither prefix nor suffix). With no whitespace to cut at, the text is dropped (`text_unbounded`, the K2 owner rule). Any cut sets `truncated` and notes `text_clipped`. A Hypothesis property checks that every tail is a suffix of the trimmed, squeezed buffer, starts after whitespace, has at most 60 lines and 8 KiB, and is `truncated` exactly when something was cut.
- **Builder.** `build_raw_event` clips text to 8 KiB after scrubbing. For `terminal_tail` it now keeps the last 8 KiB rather than the first, so a tail that a redaction marker lengthened loses its oldest bytes, not its newest. Other sources keep their head, as before.
- **Health.** The generic table applies, with one row changed (`health_of(..., blank_is_degraded=True)`): no timeout, no text and no cap hit is `degraded` (reason `no_text`) even with no title, document or window, never `empty`. AC2.3: a terminal without usable text (Ghostty draws with Metal) is the crop fallback's case. Timeouts stay `partial`/`timeout`, a walk cap without text stays `partial`.
- **Tests** (`tests/capture/test_terminal_adapter.py`; fixtures `tests/capture/golden/terminal/*.json`, loaded by `ax_fakes.spec_node`). Fourteen golden extractions are data: a fake tree (large buffers described by a line generator, not stored) plus the whole expected `Extraction`, and attributes that must stay unread. They cover all four bundle ids, resolved through `default_registry()`: a selection with a 200-line buffer left unread, 10,000 lines of scrollback, a short buffer padded with 40 blank rows, Ghostty exposing no text, nothing exposed at all, a non-`str` value, 60 long ASCII lines over 8 KiB, 60 lines of 3-byte characters (under 8 K characters but over 8 KiB), an unbroken newest line, a secure field, a selection timeout, focus found by the walk, and a window timeout. Unit tests pin 60 vs 61 lines, exactly 8192 bytes, CRLF, blank buffers, a 2,000,000-line buffer, and a secret straddling the byte cut. The K2 hostile-tree property (moved to `ax_fakes.hostile_tree`) runs against the terminal adapter with buffer-sized junk values. End to end, the real registry in K1's `CaptureService` publishes a `RawEvent`-valid Ghostty event with `adapter` `terminal@1.0.0`, source `terminal_tail`, the newest 60 lines and `truncated: true`. Mutation checks: each of these fails a test: 61 lines, counting characters instead of bytes, skipping the blank-row trim, a window factor of 1 (a CRLF buffer then keeps a mid-line head), never cutting a partial head, no line cap, keeping an unbroken line, tailing with the head clip, `empty` for a blank terminal, dropping the secure check, falling through after a selection or buffer timeout, reading the buffer before the selection, the builder keeping a tail's head, and an empty terminal route table.
- **Review round 1 (PR #22): private keys at the cut.** Cutting a buffer from the front can drop a key's `-----BEGIN ... PRIVATE KEY-----` line and keep its body. The scrubber's block rule is anchored on BEGIN, and the high-entropy fallback splits base64 lines at `/`, so key fragments would have been published. Two guards now apply:
  - **Adapter, fail closed** (`base._outside_key_block`, called by `clip_tail` on every tail, cut or not). It looks at the text before the tail's start: the dropped part of the window plus up to `KEY_LOOKBACK_CHARS` = 64 KiB of the buffer before it. If the last PEM marker there is a BEGIN, the tail starts inside an open block. Everything up to and including the first END line in the kept text is dropped. With no END kept (the key is still printing, or longer than the tail), the whole text is dropped. A kept text whose first marker is an END line (scrollback evicted BEGIN) is treated the same way. A complete BEGIN..END block inside the tail is left to the scrubber. Reason `private_key_cut`; the result is `truncated`. A block longer than the 64 KiB lookback could be missed here, so the scrubber is the second line.
  - **Scrubber, defence in depth** (`seesaw-private-key-tail`, keyword `-----end`): `\A(?s:.)*?-----END[ A-Z0-9]*PRIVATE KEY(?: BLOCK)?-----` redacts from the start of the text through an END line. RE2 has no lookahead, so a `check` rejects any match that contains a BEGIN line (the block rule covers those), and the text before a complete block is not swallowed. It over-redacts on purpose: everything before an orphan END line goes. The old block rule's `\z` alternative covers the other case, a head clip that lost END.
  - **Round 2: a cut inside a marker.** The markers were matched in `before` and the kept text separately. A cut inside a marker therefore split it so that neither half matched; the case is a key printed on one line with spaces for newlines, cut on the space in `BEGIN RSA`. Then an open block went unseen, and neither scrubber rule could match. The guard now scans `before + text`. A marker that starts before the cut counts as before it. If it straddles the cut, the kept text starts after it (`private_key_cut`), and the open-block rule then drops the rest when no END follows. Tests cut at every offset across the BEGIN marker, with and without END (nothing survives), and inside the END marker (only the text after it is kept). Mutation checks: scanning `before` alone, skipping the straddle trim, and ignoring a straddling marker each fail a test.
  - **Nit.** A byte cut counts as clean when the byte before it is whitespace **or** the kept text starts with whitespace. The newest line is then kept, minus its leading blank, instead of being dropped up to the first newline.
  - **Tests.** Unit tests: a tail starting mid-key with the END kept, an open block with no END, BEGIN only in the 64 KiB lookback (a 400-line key), an orphan END at the buffer start, a complete block left alone, and a block that ended before the cut. A Hypothesis property runs the real `GitleaksScrubber` inside `CaptureService` with `default_registry()`: `cat id_rsa` of an 80-line key (RSA, OPENSSH, EC or bare, with or without END), then 0-70 commands, so the 60-line window starts anywhere in the body. No 16-character run of a body line may reach the published event. Scrubber tests: an orphan block is redacted and counted, and the prompt before a whole block is kept. Key material is built from fragments (`planted.private_key_block(rng, lines, algo)`). Mutation checks: each fails a test when the adapter guard is off, the open-block state is ignored, the lookback slice is dropped, an orphan END is kept, an open block without END is kept, the nit is reverted, the scrubber check is dropped, or its keyword is wrong.
- **Owner decisions (from K2).** A title with no text is `degraded` (crop candidate). A value over the cap with no whitespace is dropped rather than cut (here: the newest line over 8 KiB).
- **K3 choices (owner to confirm).** (1) A terminal with nothing at all, not even a window, is `degraded` rather than `empty`, reading AC2.3 literally. (2) A long selection keeps its head (the user chose it; the builder clips it to 8 KiB), while a buffer keeps its end. (3) The builder (K1 code) clips a `terminal_tail` from the front.
- **Deferred.** "Never full scrollback" holds for what leaves the adapter; the `AXValue` read itself still returns the whole buffer over IPC. A ranged read (`AXNumberOfCharacters` + the parameterised `AXStringForRange`) would bound the IPC too, but needs a port change; it is K5's to evaluate against the real terminals. Whether Ghostty and iTerm2 expose `AXSelectedText`/`AXValue` at all is E1's to verify. K8: a terminal's `degraded` frame can arrive with no window, so the crop path must treat "no window to match" as a normal skip. Loading `overrides` from config stays with K9.

**Browser adapter as built (K4, 2026-12-07; `src/seesaw/capture/adapters/browser.py`, `src/seesaw/privacy/url.py`, pure code, fake trees only).**
- **Routes and ids.** `default_registry()` maps `com.google.Chrome`, `com.microsoft.edgemac`, `com.brave.Browser` and `com.vivaldi.Vivaldi` (`CHROMIUM_BUNDLE_IDS`; the three others added in review round 1, because unrouted they fell to the generic adapter with no private-window check, and config overrides only arrive with K9; Arc stays out per D6) to `chromium_adapter()` (id `browser`, `wake=True`) and `com.apple.Safari` to `safari_adapter()` (id `safari`, `wake=False`), both `BrowserAdapter` version `1.0.0`. `prepare` gets only a pid, so the two families need two instances, and the registry rejects two adapters with one id. `browser` stays the Chromium id, so an override such as `{"company.thebrowser.dia": "browser"}` gives another Chromium browser the wake; an override to `generic` opts a browser out. The gate's heuristic now counts both ids as browsers (`gate.heuristic.BROWSER_ADAPTERS`); the labelled set and the contract fixtures are unchanged.
- **Chrome apps (v1.68; owner, 2026-12-30).** A site installed as an app has the bundle id `com.google.Chrome.app.` plus 32 letters from a to p, and runs in Chrome. The registry gives it Chrome's adapter, and like Chrome it cannot be re-routed by an override. Before, it fell to the generic adapter, whose unknown-browser guard dropped its pages. Their windows answer -25200 for `AXTitle`, so every frame still dropped. Since v1.70 (owner, 2026-12-30) that error is left out for these apps only, and the page's own title is used. The private-window check then has no window title to read, but the page's title gets the same check, the owner's own words included, before the URL is read; these memos carry `browser@1.0.0-app`, so they can be told from Chrome's, while the id keeps the browser rules for crops and the gate; a window title that can be read is still checked, and an error on the marker attribute still counts as private. Verified on the live Agent Gemini app: title, URL and about 3 KB of text in 64 ms, with the wake sent to the app's own process.
- **Port change (why).** `AxReader.set_attr` returns `bool | TIMED_OUT`, so the wake can tell a hung app from a refusal. **K5 obligations:** return `TIMED_OUT` for a messaging timeout on the write; return `AXURL` (a `CFURLRef`, per `AXAttributeConstants.h`) as its `absoluteString` `str`. The adapter ignores any non-`str` URL and falls back to `AXDocument`.
- **Wake (AC3.4).** `prepare` makes exactly one call, `set_attr(app, "AXManualAccessibility", True)`, on the application element. It never writes `AXEnhancedUserInterface`, and Safari's `prepare` makes no reader calls. The outcome (`ok`, `refused`, `timeout`) is logged as event 4007 `capture_browser_wake` (pid, adapter id, outcome). It never raises and is not retried. The service already calls `prepare` once per pid launch and again after a relaunch; the adapter keeps no per-pid state, because pids are reused. A failed wake leaves the tree asleep: frames come out `degraded` (title, no web area), and the crop path applies.
- **Read order; the first `TIMED_OUT` ends all reads** (the K2 rule):
  1. **Window.** A timeout gives `timeout`. None gives `empty` (`no_window`), and nothing more is read. Safari (`no_window_is_private`, v1.52): None is `private=True` (reason `no_window`), and the service drops it as `private_window`.
  2. **`AXTitle`.** A timeout gives `timeout` and is not private: nothing has been read, so nothing can leak, and K5/K6 see the hang as a timeout.
  3. **Private check (FR-024, best effort, unverified until E1).** It matches either:
     - Safari only, checked first: the whole title, stripped and lower-cased, equal to an entry of `SAFARI_FAIL_CLOSED_TITLES` (`start page`). English only (v1.52); a localized start-page title is not matched;
     - a title marker word, case-insensitive and word-bounded: Chromium `incognito` (Chrome), `inprivate` (Edge), `private browsing`, `private window`, `private tab` (Brave, Vivaldi); Safari `private browsing`;
     - Chromium only, `private` as the title's **last word after a separator** (`-`, an en or em dash, `|`, `:` or `(`): `Page - Private`, `Page (Private)`. Word-bounded `private` anywhere would suppress "Private equity" or "private key rotation" pages; tests pin both the forms that trigger and those that must not. E1 must confirm what Edge, Brave and Vivaldi actually put in a private window's title;
     - or a marker substring in each configured window attribute: default `AXIdentifier`, markers `incognito` and `private`.

     A match is reason `private_marker`, except the Safari whole-title match, which is `private_fail_closed` so E1 can tell the fallback from a real marker hit. A marker attribute that times out with the title in hand is `private_unknown` ("on uncertainty prefer suppress"). Either way the extraction is `private=True` with no title, URL, text or document, and nothing more is read: no `focused_element`, no URL, no walk. The service drops it as `private_window`, before any crop.
  4. **Focused element, then the `AXWebArea`.** The focused element is used if it is the web area. Otherwise the bounded BFS `walk` below the window finds it (the shallowest one is the top document). With none, the reason is `no_web_area`.
  5. **URL.** The web area's `AXURL`, else the window's `AXDocument` (Safari), through `display_url`; an unparseable one is dropped (`url_dropped`). `document` is always None: a browser's `AXDocument` is the page URL and would bypass URL sanitising. A generic-routed browser's `AXDocument` is covered by the builder pass below.
  6. **Text.** A secure focused element gives no text at all, not even an excerpt (`secure_field`; the K1 guard drops the frame). Otherwise `AXSelectedText` of the focused element, then of the web area, kept by its head with the 64 KiB `clip_text` rule (`selected_text`). A timeout does not fall through. Otherwise the excerpt (`web_excerpt`). A focused field's `AXValue` is never read.
  7. **URLs in the text (advisor review).** URL-shaped words in the selection and the excerpt go through `sanitize_urls_in_text` too. Cmd-L focuses the address field with the whole URL selected (with `?code=`, `#access_token=`, userinfo), and focusing it is a capture trigger. Settings pages show webhook URLs. The builder only scrubs body text, so without this a short OAuth code or a lowercase token would have been published.
- **Excerpt (AC3.2).**
  - **Walk.** An iterative depth-first walk of the web area in document order (no recursion; `WalkLimits` caps: 200 nodes, depth 32, 64 children). It reads `AXValue` of `AXStaticText` nodes only and does not descend into them. Editable roles (`AXTextField`, `AXTextArea`, `AXComboBox`, `AXSearchField`) and secure nodes are skipped unread, leaving one line break: typed values are the user's, not the page's.
  - **Menus (v1.69; owner, 2026-12-30).** Navigation landmarks (subrole `AXLandmarkNavigation`) are not descended into and leave one line break. On Gemini's agent page they held 327 of 637 nodes and came first, so the excerpt held only the chat list. Starting at the main landmark would not have helped: there it contains the menus. If the walk ends without a timeout and without text, a second walk of the same size reads the menus too, so a page that is only a menu keeps its text.
  - **Joining.** Pieces are joined with nothing between them. Chrome's text runs carry their own spaces, and a token that markup split over two nodes is whole again for the scrubber. A newline join would break `KEY=value` and gitleaks rules. The cost is that block boundaries run together ("RoutingThe App Router").
  - **Always a prefix.** The first cap (`fanout_limit` via a stop marker pushed where the cut children would have come, `depth_limit`, `node_budget`), timeout or the 8 KiB byte limit ends the excerpt. So it is always a whole-word prefix of the page (less its menus and fields, each a line break), never a page with any other hole in it. If the end cut through a word, the word is dropped (it may be a token's head). With no whitespace to cut at, the excerpt is dropped (`text_unbounded`, the K2 owner rule). Each piece is sliced to the bytes still needed, so a huge node is never copied whole.
  - **Private keys.** A key marker found with whitespace ignored (`(BEGIN|END)[A-Z0-9]*PRIVATEKEY` over the text with spaces removed) cuts the excerpt (`private_key_cut`): before a BEGIN everything after is dropped, and an orphan END drops everything up to it. This is the K3 round-2 lesson in page form: markup can split a marker anywhere, and then the scrubber's BEGIN-anchored rules never match.
- **Health.** The generic table: title or URL but no text is `degraded` (owner decision); a private extraction is `empty` or `timeout`, and is dropped anyway.
- **`display_url` (fails closed to None):**
  - **`http`/`https`** are parsed as WHATWG does: backslashes count as slashes, missing or extra slashes are skipped, and userinfo runs to the last `@`. The host must be a plain hostname or IPv6 literal, else None. The host is lowercased.
  - **`file` and `chrome`** keep their path too.
  - **Path.** For each segment:
    - `;params` are dropped, raw and decoded;
    - the segment is percent-decoded up to 3 rounds, and if it is still encoded the whole path becomes `/`;
    - it is cut at a decoded `?` or `#`, and the rest of the path goes;
    - control and format characters (zero-width, bidi) are removed and whitespace re-encoded;
    - an *opaque* segment becomes `{token}`: one with a run of 20+ ASCII letters and digits that holds both.

    Then the userinfo rule is run over the decoded path, for nested URLs such as `redirect/https%3A%2F%2Fbob%3Apw%40evil`.
  - **Query.** Keys only: they must start with a letter, be at most 32 characters, be decoded and not opaque; at most 16.
  - **Fragment.** Always dropped.
  - **Other schemes.**
    - `data:` keeps a short `type/subtype` media type only, and never reads its body (so a 1 MB `data:` URL costs nothing).
    - `blob:` keeps its http(s) origin; `view-source:` keeps the display form of the http(s) URL inside it (one level).
    - `about:` keeps a plain page name.
    - Every other scheme (`javascript:`, `mailto:`, `ftp:`, extension URLs, unknown) keeps the scheme only.
  - Input over 64 KiB (other than `data:`) is dropped. Idempotent, and `sanitize_url` leaves its output unchanged (property-tested).
- **Builder choke point (advisor review).** `build_raw_event` applies `display_url` and then `sanitize_url` to every adapter's `url`, and `sanitize_urls_in_text` to every title and document. That covers:
  - a browser routed to the generic adapter (Brave, Edge or Firefox without an override), which publishes the page URL as `AXDocument`;
  - an untitled Chrome page, which is titled with its URL (`api.example.com/v1?api_key=...`);
  - `curl https://...?token=` in a terminal title.

  A scheme-less host ends at the first `/`, `?` or `#`, so `curl example.com?token=x` and `example.com#k=v` are reduced (review round 1); a word whose `?` or `#` is followed by nothing alphanumeric (`Did you try example.com?`) is prose and kept. Dotted words that are not hosts (`e.g.?`, `1.2?beta`) are left alone.

  `sanitize_urls_in_text` works word by word with anchored matches, so it is linear on a hostile 64 KiB title (tested). It finds a scheme URL inside a word (`(https://`, `url=data:`), and a scheme-less `host.tld/path`. A scheme-less word keeps its case when nothing was removed. Body text is only scrubbed, as before. A lone surrogate in any field still drops the frame (`scrub_error`), now checked before the URL passes.
- **Tests** (`tests/capture/test_browser_adapter.py`, `tests/privacy/test_url.py`, fixtures `tests/capture/golden/browser/*.json`):
  - **Golden extractions.** Sixteen (three private windows in Edge, Brave and Vivaldi added in review round 1), as data, across both bundle ids: a selection, an excerpt found by the walk, Safari's `AXDocument` fallback with planted userinfo, query and fragment tokens, an Incognito title (prefix and suffix), a Safari private identifier, a marker attribute timeout, a window timeout, an asleep tree, a secure field, a `data:` URL, an untitled page titled with its URL, and an excerpt skipping a card-number field and a password field. Secret-shaped values in fixtures are `{"planted": name, "seed": n}` specs built at runtime (`ax_fakes.spec_value`), never literals.
  - **Wake.** One write on the app element; the outcome is logged; through `CaptureService`, three bursts give one write and a relaunch gives a second; Safari gets none.
  - **Private.** Reader calls are exactly `focused_window` and `AXTitle` (plus the marker attribute) and nothing else; end to end, no event is published and `private_window` is counted.
  - **URL tokens end to end.** Every planter in `planted.PLANTERS` is placed in seven URL positions (query, fragment, bare query, userinfo, `;param`, `data:` body, `view-source:`), as both the URL and the title. It runs through `CaptureService` with the real `GitleaksScrubber`, and no 12-char run of the secret, raw, percent-encoded or JSON-escaped, may appear in the event. Path tokens (GitHub PAT, high-entropy, JWT, hex), raw and fully percent-encoded, publish as `{token}`.
  - **Keys.** End to end: a key split across two nodes at every offset of its BEGIN marker (property), one node per key line, a key longer than 8 KiB, a fan-out cap landing mid-key, and a BEGIN line hidden in a skipped field (orphan END). No 16-char run of a body line is published. A unit test pins the orphan-END branch.
  - **Address bar.** Every planter is placed in a selected URL in a Chrome or Safari address field: query, fragment, userinfo, scheme-less, and a path token. It runs end to end with the real scrubber, and no 12-char run may be published; the field's `AXValue` is never read. Prose around a URL in an excerpt or a selection is kept.
  - **Properties.** The excerpt is a whole-word prefix of the page in document order (random trees with random caps) and never contains a field's value. The K2 hostile-tree property runs with web areas, static text and fields: bounded (at most 2 x 200 + 2 nodes), never raises, at most one `TIMED_OUT` served, a timeout always surfaces as `partial`/`timeout`, a private extraction carries nothing, and no URL keeps a fragment or userinfo. `display_url` and `sanitize_urls_in_text` are idempotent.
  - **Mutation checks.** Each of these fails a test (39 in all):
    - Private check: reading the URL before the private check; a marker timeout not counting as private; no title marker.
    - `display_url`: an unknown scheme keeping its contents; userinfo stopping at the first `@`; no decoded `?`/`#` cut; no decode bound; one decode round; dropping either `;param` strip; no opaque-segment rule; keeping format characters; loose query keys; a loose `data:` media type; nested userinfo kept.
    - Builder: no title/document pass; no `display_url` on the URL.
    - Adapter: no title pass; no URL pass on the selection or on the excerpt; the excerpt skipping ahead after a cap; keeping the cut word; no key guard; keeping the text before an orphan END; reading fields; reading a secure element; falling through after a selection timeout; publishing `AXDocument` as the document; no byte cap (multibyte page).
    - Wake: waking twice; writing `AXEnhancedUserInterface`.
    - Review round 1: Edge, Brave and Vivaldi unrouted; no `inprivate` or `private window` marker; no suffix marker; the suffix not anchored at the title's end; `private` matched anywhere; the scheme-less host ending at `/` only; no sentence guard for a trailing `?`.
- **Owner decisions (K4 choices to confirm).**
  1. Two ids, `browser` (Chromium, wakes) and `safari`.
  2. The default private markers above. "Incognito" as a word in any Chrome page title suppresses the frame (over-suppression, by FR-024's "prefer suppress").
  3. A marker attribute timeout is private; a window or title timeout is a plain timeout.
  4. Opaque path segments become `{token}`: commit SHAs and document ids in paths are lost; UUIDs and numeric ids are kept.
  5. The excerpt joins text runs with nothing between them, so blocks run together, for the scrubber's sake.
  6. A page showing a private key loses everything from the BEGIN marker on.
  7. A failed wake is not retried.
  8. The builder rewrites URL-shaped words in every adapter's title and document.
  9. URL-shaped words in a browser's selection and excerpt are reduced too (a selected URL keeps no query values).
  10. **K8 crops.** Browser frames are often `degraded` (an asleep tree or a failed wake, or a page with no text), so they are crop candidates. Pixels cannot be scrubbed and private-window detection is unverified until E1. Recommendation: K8 skips crops for the `browser` and `safari` adapters until E1 confirms the markers.
- **Known limits.**
  - A token shaped like a UUID, or in a host label (tunnel hostnames), survives `display_url`; the scrubber may still catch it.
  - A key body shown without its markers is left to the scrubber's high-entropy rule.
  - Browsers without a route and not on the default denylist (any other Chromium browser, such as Dia or a Vivaldi snapshot) fall to the generic adapter, with no private-window detection. The owner should add overrides for other installed Chromium browsers (K9 loads them from config). Firefox, Zen, Orion and Arc are denylisted instead (see "External review" below).
  - A contenteditable region exposed with a role outside `FIELD_ROLES` (an `AXGroup` compose body, say) has its typed text read into the excerpt.
- **Deferred.**
  - The per-host query allowlist (AC3.1 "may") and loading markers, overrides and limits from config: K9.
  - Wake retry or backoff: K6 (quarantine).
  - A whole-document text read (`AXStringForTextMarkerRange`) instead of walking static text: K5 to evaluate.
  - E1 must verify:
    - which title and attribute markers Chrome, Edge, Brave, Vivaldi and Safari actually expose for private windows (Safari may expose none);
    - that `AXURL` and `AXSelectedText` are exposed on the web area;
    - that `AXManualAccessibility` wakes Chrome 158 without side effects;
    - that the 200-node walk reaches the web area past a large tab strip;
    - which roles Chrome and Safari expose for editable regions, contenteditable included.
- **External review (2026-12-07).**
  - **Release channels routed.** `CHROMIUM_BUNDLE_IDS` adds `com.google.Chrome.beta`, `.dev` and `.canary`, `com.microsoft.edgemac.Beta`, `.Dev` and `.Canary`, and `com.brave.Browser.beta` and `.nightly`; `SAFARI_BUNDLE_IDS` adds `com.apple.SafariTechnologyPreview`. Unrouted, they fell to the generic adapter with no private-window check. Lookups are case-insensitive, so the channel suffix's case does not matter. The golden set still covers the stable ids only.
  - **Browsers with no adapter fail closed.** `org.mozilla.firefox`, `org.mozilla.firefoxdeveloperedition`, `org.mozilla.nightly`, `app.zen-browser.zen`, `com.kagi.kagimacOS` (Orion) and `company.thebrowser.Browser` (Arc, D6) are on the **default denylist**, so they produce nothing rather than generic-adapter frames with no private-window check. **Overriding is not possible today:** the denylist runs before the adapter registry, and the owner's file can only add to the default. Capturing one of them later takes a code change: an adapter for it, or moving these ids from the default denylist into a separate "unsupported browser" set that owner config may lift (a K9 decision).
  - **Scheme-less URLs in text.** `sanitize_urls_in_text` now also reduces `localhost[:port]`, IPv4 `a.b.c.d[:port]` and bracketed IPv6 `[…:…][:port]` followed by `/`, `?` or `#`, and drops scheme-less userinfo to the last `@` (`user:pass@host/…`, `TOKEN@github.com/org`). With no path, a userinfo holding a `:` is still dropped (`user:pw@10.0.0.5`), since an email address cannot have one; `alice@example.com` is kept, and so is a bare `TOKEN@host` with no path (the scrubber's rules are left to catch the token). A bracketed host that `display_url` cannot parse (an IPv6 zone id) loses the word (fail closed). `mailto:`, `tel:`, `sms:`, `callto:`, `facetime:`, `facetime-audio:`, `sip:` and `sips:` words keep only the scheme, a finite list, never any `word:`; a word with nothing to remove (`Mailto:` in prose) is kept as written. Bare IPv6 is not taken, so times and ratios (`10:30`, `10:30/11:30`, `16:9`, `3:16/17`), CIDR `10.0.0.0/8`, scp-style `git@github.com:org/repo.git` and `Note:`/`TODO:` are kept, all tested. The word pass stays linear: string splits plus one anchored `fullmatch` per word.
  - **PR #24 review round 1 (2026-12-08).**
    - *Trailing punctuation.* A word's trailing `,.;:!?)]}'">` is peeled off before matching and put back after, so `ssh admin:pw@db.example.com,`, `(admin:pw@host)`, `admin:pw@10.0.0.1.` and `<mailto:a@b>` are reduced (they passed through whole before). A `]` closing an IPv6 bracket in the word and a `)` closing a `(` inside the URL (`Foo_(bar)`) stay with it. **Fail closed:** a `user:pass@` followed by anything alphanumeric loses the userinfo and any query or fragment even when the host does not parse (`admin:pw@db_host!`). Prose such as `10:30@home` becomes `home`, which is accepted. Hypothesis covers 9 URL shapes × 7 wrappers × trailing punctuation.
    - *More browsers.* These are routed to `browser` because they keep Chromium's private-window titles: `org.chromium.Chromium` (Ungoogled Chromium uses the same id), `org.chromium.Thorium` and `com.vivaldi.Vivaldi.snapshot`. These are added to the default denylist: Tor Browser (`org.torproject.torbrowser`, where every window is private), Mullvad Browser, LibreWolf, Waterfox, Floorp (Firefox engine), DuckDuckGo (WebKit, without Safari's marker), and Opera, Opera GX, Opera beta and developer, Sidekick and Dia (Chromium builds with no known private marker). Only Dia's id was read from an installed `Info.plist`. The others are the publishers' documented or commonly reported ids, and alternates are listed where builds differ. E1 confirms the ids together with the markers.
    - *Defence in depth for browsers on neither list.* Before any text read, the generic adapter checks the focused element and its `AXParent` chain, up to `max_depth` hops and stopping at the window, for an `AXWebArea`. If it finds one, the extraction carries nothing and is flagged `unsupported_browser`, and the service drops and counts it. A secure field is not touched, not even for its parent. **Fail closed (review round 2):** "not in a web area" needs proof, a chain that ends at the window, the application or a node with no parent. A chain longer than `max_depth` (deep SPA DOMs nest past 32 levels), a cycle, an `AXParent` timeout at any hop, or a parent that is not a node all count as a web area. The frame then carries no title or document either, since a private window's title is what the guard protects. It is dropped as `unsupported_browser` (health `timeout` when a read timed out). A native app whose focused element sits more than 32 levels below its window would be dropped too, which is accepted. **Trade-off:** Electron apps (Slack, VS Code, Discord) show web areas too, so they are dropped from now on. The owner opts an app back in with a registry override to the new adapter id `generic-web`, which is the generic adapter with this check off (`AdapterRegistry(extra=...)` makes it nameable). The check costs one `AXParent` read per ancestor.
    - **The focused window too (review round 3).** Focus in an address bar (`AXTextField` > `AXToolbar` > `AXWindow`), or nothing focused, never passes a web area on the parent chain. So after the chain check, the generic adapter also runs the same bounded breadth-first walk (`max_nodes`, `max_depth`, `max_children`) below the focused window, and stops at the first `AXWebArea`. "No web page" needs proof: the walk must cover the whole subtree. A web area found, a cap hit (`node_budget`, `depth_limit`, `fanout_limit`) or a timeout during the walk all drop the frame as `unsupported_browser`. So does any timeout before the check, including in the window title, `AXDocument` or `focused_element` reads, because the title and document would otherwise be published unchecked. A dropped frame carries no title, document, URL or text. The `unsupported_browser` counter therefore also counts hung apps and windows too large to prove (K6: a frame whose health is `timeout` now counts as `ax_timeout` instead; still dropped). **Cost:** up to `max_nodes` more nodes per extraction. In the no-focus case, the focus walk and the scan each visit up to `max_nodes`, so up to twice as many in all. **Over-blocking (accepted, owner to review):** the default `max_nodes` is 200, and real native windows (Finder, Mail, Pages) very likely have more AX nodes than that, so an unrouted native app with a large window will routinely be dropped. This was not measured on live trees; the fakes only pin the rule. Small native windows that the walk covers are still read. The owner's options: route known native apps explicitly (in use for the JetBrains IDEs and, since v1.53, Xcode; see below); give the scan a larger budget of its own (not implemented); or accept the drops for the rest.
    - **Routed editors (owner decision, PR #24).** An explicitly routed app never meets the guard, which only unrouted apps get:
      - `generic-web` (Electron editors, web-aware, no private windows): `com.microsoft.VSCode` (not verified on a local install) and `com.google.antigravity-ide` (verified from its `Info.plist`).
      - `generic` without the guard (native IDEs: JetBrains and Xcode, not browsers; their AX trees are too large for the scan): `com.jetbrains.rider`, `.goland`, `.pycharm`, `.WebStorm`, `.datagrip`, `.rustrover`, `.dataspell` (verified from their `Info.plist`; DataSpell added in K5, owner decision); `com.jetbrains.pycharm.ce`, `.intellij`, `.intellij.ce`, `.CLion` (well-known ids, not verified). Xcode, `com.apple.dt.Xcode` (verified from `/Applications/Xcode.app`'s `Info.plist`; added v1.53 after E1 P3).
      - The registry lets a routed adapter share the fallback's id, so `generic` names the routed one. A config override to `generic` is therefore an explicit route without the guard; the fallback for unrouted apps keeps it.
      - Slack and Discord stay unrouted, so the guard drops them. Dia stays on the default denylist.
  - **E1 private-window verification is a HARD GATE before unattended capture.** Until E1 has checked, on the real Chrome, Safari, Edge, Brave and Vivaldi (and the routed channels where installed), what a private window exposes in `AXTitle`, in `AXIdentifier` and in its toolbar, the capture LaunchAgent must not be left running unattended; the E1 checklist records the result. The title markers are guesses from documentation and the K4 review. **Safari's title marker may disappear after the start page:** a private window's title can carry the marker only on its start page and become the plain page title once a site loads, so E1 must test after navigation, not just on the empty window, and if no stable marker is found Safari needs another signal (window attribute or toolbar element) or Safari capture stays off.

### Guards K5-K8 must keep (external review 2026-12-07)

The fakes enforce these today; the real implementations must keep them, and each increment's tests must pin them:

- **K5 (real `AxReader`):** check the secure role and subrole (`AXSecureTextField`) **before** reading `AXValue` or `AXSelectedText` on an element. Never read a value and then discard it: the read alone has moved the secret into this process (and into any crash report or log on an exception path).
- **K7 (secure field):** a focused element whose role or subrole read comes back `TIMED_OUT` counts as **secure**: the guard is up and the frame drops, as a raising predicate already does (fail closed). *Amended by K6 (owner-confirmed 2026-12-08, provisional):* such a drop is counted as `ax_timeout`, not `secure_field`, because no secure field was seen; it is still dropped.
- **K8 (crops):** crops stay **disabled by default** (`crops.enabled=false`) until E1 has verified, live, that crops are suppressed for denylisted apps, private windows, secure input and secure fields. Pixels cannot be scrubbed, so these are the only protection a crop has.

**Real AX reader as built (K5, 2026-12-08; `src/seesaw/capture/axreader.py`, `src/seesaw/capture/pyobjc_ax.py`).**
- **Layers.** `BoundedAxReader` implements the `AxReader`/`AxNode` ports over `AxApi`, the six HIServices calls it needs: `application`, `set_timeout`, `copy`, `copy_range`, `count` and `write`. `PyObjCAxApi` implements `AxApi` and is the only module that touches PyObjC. It imports `ApplicationServices` and `Foundation` when it is constructed, never at module import, so Linux CI collects and runs everything else (tested: importing both modules loads no `objc`). The reader's guards run in CI over `tests/capture/fake_ax_api.py`, a recording fake of `AxApi` with fake time.
- **Ports.** The budget is not on `AxReader` (the DESIGN 4 sketch had `budget: Budget`). A reader *is* a budget: its deadline starts when it is made, and its node count is its own.
- **One AX budget per frame (PR #25 review round 1).** Each AX use in a frame gets its own reader: `prepare`, the secure-field guard before the extraction, `extract`, and the guard after. A spent extraction therefore cannot make the guard after it fail closed for no reason. The readers do not get a fresh 400 ms each, though: a slow but not hung app (about 90 ms a call) would then hold the worker for about 940 ms plus prepare (NFR-P1, FR-003).
  - A new port, `ports.AxFrame`, has one method, `reader(closing=False)`. `CaptureService(frames=...)` takes `AxFrames = () -> AxFrame` (this replaces v1.31's `frame_reader`) and starts one frame per capture, after the denylist and secure-input checks.
  - `axreader.AxFrames(api, limits)` implements it. Every reader of a frame stops at `min(its own start + deadline_s, frame start + deadline_s)`. The *closing* reader, which only the guard after the extraction gets, stops at frame start + `deadline_s` + `guard_reserve_s` instead.
  - So a frame holds the worker for at most `deadline_s + guard_reserve_s` = 0.55 s. Prepare, the guard before and the extraction share 0.4 s, and the 0.15 s reserve is kept for the guard after. A guard that runs out answers `TIMED_OUT`, and K7's predicate counts that as secure.
  - Tests over `AxFrames` with fake time:
    - An app answering every call in 90 ms holds the worker for exactly 0.55 s. The guard after gets the focus but runs out on the role read, so the frame is dropped as `secure_field`; the test allows "dropped, or published as `timeout` after both guards ran". An app that slow is therefore dropped every time, failing closed; K6 decides its quarantine. *K6:* the test now pins one outcome, dropped as `ax_timeout`, and two such frames quarantine the app.
    - An extraction that reads until its reader stops answering still leaves the guard after enough time to read the focus, and the frame is published.
    - With `guard_reserve_s=0` the same guard is starved, answers `TIMED_OUT`, and the frame is dropped as `secure_field`.
    - A recording frame shows the four readers are distinct and come from one frame, and that only the last one is `closing`.
  - Mutation checks: each of these fails a test (6 more):
    - no reserve for the closing reader;
    - frame readers not capped by the frame;
    - the reader ignoring `deadline_at`;
    - the guard after not closing;
    - a new frame per use;
    - `frames` ignored.
  - The fake API now also times out a call that is slower than its messaging timeout, as HIServices does.
  - K6 passes `pyobjc_ax.ax_frames()`.
- **Limits** (`ReaderLimits`): `timeout_s` 0.1, `deadline_s` 0.4, `max_nodes` 1024, `min_timeout_s` 0.01, `guard_reserve_s` 0.15.
  - The node budget is a backstop. The adapters' walks stop at 200 nodes each, and the largest frame (the focus walk plus the unknown-browser scan plus a parent chain) stays under about 440, or 640 on a browser page whose text is all in menus.
  - The app node is free; every other node made (focused window or element, element-valued attribute, child) counts.
- **Messaging timeout.** Before every IPC call, `AXUIElementSetMessagingTimeout(element, min(0.1, time left))` is set on the element the call goes to. Children are fresh refs, so setting it once per app would not cover them. With less than 10 ms left the call is not made: a timeout of 0 means "the system default" (6 s).
- **Deadline and node budget fail closed.** Past either, every call answers `TIMED_OUT` with no IPC; children beyond the budget do too. It is never `None` or `()`. The generic adapter reads "no parent", "no children" and a covered subtree as *proof* that a frame is not a web page, so an exhausted reader that answered "absent" would publish an unchecked title. Exhaustion is logged once per reader as event 4008 `capture_ax_exhausted` (pid, reason, nodes, elapsed ms).
- **Error mapping.** Only `kAXErrorNoValue` (-25212), `kAXErrorAttributeUnsupported` (-25205) and `kAXErrorParameterizedAttributeUnsupported` (-25213) mean absent: `None`, or a leaf for children. Everything else is `TIMED_OUT`, read as "no trustworthy answer", and logged as event 4009 `capture_ax_error` at debug (call, attribute name, code, exception type). That covers `kAXErrorCannotComplete` (-25204, the messaging timeout), `InvalidUIElement`, `Failure`, `APIDisabled` (trust revoked; K6 handles revoke and restore) and any exception from the bridge. Nothing raises. A write answers `True`, `TIMED_OUT` for -25204, and `False` otherwise.
- **Children** are read with `AXUIElementCopyAttributeValues(el, "AXChildren", 0, limit)`, so a node claiming 10^9 children sends at most `limit` refs over IPC, and the result is sliced again. **Live finding:** on a leaf, HIServices answers that ranged read with `kAXErrorIllegalArgument` (-25201), not an empty array. It counts as a leaf only if `AXUIElementGetAttributeValueCount` then answers 0; any other count or error is `TIMED_OUT`. Before this fix, every TextEdit frame was dropped as `unsupported_browser`.
- **Secure nodes** (Guards K5-K8: role and subrole before any value read). A node is made only after its `AXRole` and `AXSubrole` reads. If either does not answer, the call that would have produced the node (`focused_*`, `children` or an element-valued `attr`) answers `TIMED_OUT`. So `role`, `subrole` and `is_secure` are always known, and doubt never becomes "not secure". On a node whose role or subrole is `AXSecureTextField`:
  - only `AXRole`, `AXSubrole`, `AXRoleDescription`, `AXParent`, `AXWindow`, `AXTopLevelUIElement`, `AXFocused` and `AXEnabled` are read (deny by default);
  - every other attribute, `AXValue` and `AXSelectedText` included, is `None` with no IPC, so the secret never enters this process;
  - `children` is `()` and writes are refused.

  The recording fake proves the call sequence on a secure element is exactly `AXRole`, `AXSubrole`, and that every value read anywhere comes after both. The role is read once per node, not again before each value read; a role change inside one 400 ms frame is not covered. `AXUIElementCopyMultipleAttributeValues` would read both in one call, but it ignores the messaging timeout: it blocked 1.5 s on a stopped app.
- **Values** come out as plain Python; nothing PyObjC leaves `pyobjc_ax`:
  - `NSString` becomes `str`, `CFBoolean` `bool`, `NSNumber` `int`/`float`;
  - `CFURL` (`AXURL`) becomes its `absoluteString` as a `str`;
  - `AXUIElementRef` becomes an opaque `ElementRef`, which the reader wraps as a node;
  - anything else (`AXValueRef` points and ranges, arrays, dictionaries, attributed strings) becomes `None`.

  TextEdit's `AXDocument` is already a `str` (a `file://` URL), and `AXFocused` a `bool`, so the focus walk's `is True` matches. **Live finding:** `CFGetTypeID(NULL)` (and any AX call on a NULL ref) crashes the interpreter. A `None` ref is never passed to an AX call: `PyObjCAxApi` answers `kAXErrorIllegalArgument`, and the reader refuses it first.
- **Focused app** (S1 finding): reads start at `AXUIElementCreateApplication(pid)`, never the system-wide element. The pid comes from NSWorkspace (K6).
- **Tests** (all but `ax_live` run in CI):
  - `tests/capture/test_ax_reader.py` over the fake API covers the reads, the error mapping, the secure gate and its call order, a role or subrole timeout, timeouts set before every call and shrunk to the deadline, no call under the 10 ms floor, no IPC after the deadline or budget, the leaf rule, ranged and capped children, and writes. End to end through the real adapters: TextEdit-shaped reads, the focus walk, a secure focus, a web area found by the scan, a hung app (`timeout` within 0.4 + 0.1 s), a slow app (deadline: dropped as `unsupported_browser`) and a node budget smaller than the window (dropped too). A Hypothesis property runs hostile low-level trees (cycles, random errors, hung elements and attributes, raising calls, secure elements, slow calls) through the generic, terminal and browser adapters. Each run must stay bounded (fake time at most 0.5 s, nodes at most the budget), never raise, never request a value of a secure element, and read role and subrole before any value.
  - **The contract suite** (`tests/capture/test_ax_reader_contract.py`) is one set of tests run against three readers:
    - `port_fake`, the `FakeAxReader` the adapter tests use;
    - `reader_fake_api`, the real reader over the fake API;
    - `reader_pyobjc_live`, the real reader over PyObjC against a private TextEdit, marked `ax_live`.

    The tests: app role, title and document as plain `str`, the focused text, a missing attribute as `None`, `AXFocused` as `True`, children within the limit, the generic adapter reading the app `ok` end to end, a hung app answering `TIMED_OUT` within bounds and recovering, and a secure value never requested. Two contracts do not apply to the port fake, which is hostile on purpose (it ignores `limit` and does not protect secure nodes); they are skipped there with that reason. The live secure case needs a password field and is K7's manual check.
  - `tests/capture/test_pyobjc_ax.py` covers the conversions on any Mac (Foundation objects built locally, no grant needed) and the lazy import everywhere.
- **Live run (done when).** Live tests are opt-in: `--ax-live` registers them, and without it, on Linux, or without `AXIsProcessTrusted()` they are skipped with the steps to take. Nothing calls the prompting `AXIsProcessTrustedWithOptions`. Run on the owner's Mac (macOS 27, the terminal holding Accessibility) with `uv run pytest --ax-live -m ax_live`: 9 passed, 1 skipped (the secure field, K7).
  - **Hung-app simulation:** the test's own TextEdit, opened with `open -n -g` on a temp file, is `SIGSTOP`ped. Every call then answers -25204 after about 100 ms (measured 101-105 ms), so `focused_window` is `TIMED_OUT` and a whole generic extraction ends in about 103 ms with `timeout`. After `SIGCONT` it reads again.
  - **Normal frame:** a TextEdit frame through the generic adapter (with the unknown-browser scan) costs 2.9 ms p50 (13.9 ms max) and 19 nodes.
  - **Launching:** a TextEdit spawned as a child of a sandboxed shell never answers AX (-25204 at once), and LaunchServices launches fail inside the agent's command sandbox. The live tests therefore launch through `open -n` and must run from a normal terminal. A TextEdit the owner already has open is never touched.
- **Mutation checks.** Each of these fails a test (22 in all):
  - secure gate: dropping the value gate; allowing `AXValue` on secure nodes; walking a secure node's children; writing to a secure node; reading a role or subrole timeout as `None`; checking the role but not the subrole;
  - errors: -25204 as `None`; other errors as `None`; a bridge exception as `None`; a non-leaf children error as `()`; a focus error as `None`;
  - timeouts: no per-call timeout; a timeout not shrunk to the deadline; no deadline; a 0 floor instead of 10 ms; an exhausted reader still calling;
  - budget and children: a budget overrun as `()`; no per-node cap; -25201 always a leaf; children not sliced to `limit`;
  - service: one reader for the whole frame.
- **Ranged terminal read: not done.** `AXNumberOfCharacters` + `AXStringForRange` would bound a terminal's `AXValue` over IPC. It needs a parameterised read on the `AxNode` port, and that ripples into every fake and the secure gate. It did not fit cleanly, so terminals still read the whole `AXValue` and clip in the adapter (K3). Also left for later: an `AXStringForTextMarkerRange` whole-page read (K4 deferral).
- **Left to K6 (done, see "Workers and quarantine as built"):** FR-003's "drop the frame and count `ax_timeout`", the 30 s quarantine of a pid, threads, and passing `ax_frames()` to the service. K6 can read `reader.exhausted` and the extraction's `timeout` health for that. **Left to K7 (done, see "K7 as built"):** the real secure-field predicate, which gets a fresh reader per check and treats a `TIMED_OUT` focus, role or subrole as secure, plus a live password-field check.
- **Dependency.** `pyobjc-framework-applicationservices>=13.1,<14; sys_platform == 'darwin'` is the latest release (13.1, 2026-11-24). It pulls in `pyobjc-core`, `-cocoa`, `-quartz` and `-coretext`, all 13.1 and all MIT (read from the installed metadata). Linux CI skips them through the marker.

**Workers and quarantine as built (K6, 2026-12-08; `src/seesaw/capture/observer.py`, `runtime.py`, `pyobjc_runloop.py`, `peek.py`).**
- **Modules.**
  - `observer.AxObserverHost` implements the `ObserverHost` port over three ports it owns (ISP):
    - `NotifyApi`: `application`, `set_timeout`, `add_notification`, `remove_notification`. `PyObjCAxApi` and the recording fake implement it next to the reader's `AxApi`. The reader's port stays as it was, because the reader does not observe.
    - `ObserverFactory`: `create`/`destroy`, on the run-loop thread, no IPC.
    - `RunLoop.perform` and `Scheduler.submit`.
  - `runtime` has the `Worker` thread, `AsyncBridge`, `LoopThread`, `SystemClock` and `CaptureRuntime`, which holds the run-loop thread's entry points.
  - `pyobjc_runloop` has the PyObjC edges:
    - `CFRunLoopRun`, which does `CFRunLoopPerformBlock` + `CFRunLoopWakeUp`;
    - `PyObjCObserverFactory`;
    - `WorkspaceWatcher`, for NSWorkspace launch, terminate and activate of regular apps;
    - `accessory_app()`, which sets the NSApplication accessory policy;
    - `build_live(publisher_factory, ...)`, which wires `CaptureService(frames=pyobjc_ax.ax_frames(), trusted=pyobjc_ax.is_trusted)` to an **injected** `RawPublisher`. K9 passes the NATS one; K6 builds none.
  - PyObjC is imported lazily, as in K5.
- **Threads as built.**
  - **Run-loop thread** (the process's first thread). The NSWorkspace blocks and the AXObserver callback only hand off, through `CaptureRuntime.app_launched`/`app_terminated` (a worker item) or `ax_notification`/`app_activated` (`service.signal`, a bounded push, then `Event.set`). They make no AX call, take no lock that the worker holds for long, log nothing and never raise; `contextlib.suppress` sits around each body.
  - **Apps found late (2026-12-26).** `app_activated` also submits the app itself (`service.on_front`) when it is regular, has finished launching and has not ended (a starting app is added by its did-launch). If capture does not know that pid, or knows it as another bundle id, the app is added as at launch and captured, and `capture_app_found_late` (4050) is logged (not for a denylisted app). Before this, an app missing from the list stayed `unknown_app` until capture restarted: Zellij's app was running, regular and in front, and none of its switches were captured. Why it was missing is not known; the log event shows how often it happens.
  - **`ax-worker`**:
    - runs the submitted items: launch, front app, terminate, observer subscribe and retry;
    - then runs `service.step()`;
    - then calls `bridge.notify()` if events were queued;
    - waits on the `Event` until the next debounce deadline, quarantine end, scheduled item or trust poll (1 s).
  - **`asyncio` thread**: `AsyncBridge.notify` runs `loop.call_soon_threadsafe`. One flush task at a time drains the outbox to the injected publisher, and a notify during a flush makes it go round once more.
  - One worker only. A second one (DESIGN 3) is not needed so far, because a hung app costs a frame about 0.1 s and a quarantine stops repeats.
  - `CFRunLoopPerformBlock` needs a plain function: PyObjC refuses a `functools.partial`, a live finding.
- **Observer attach.**
  - `attach` (worker) asks the run loop to create the observer: `AXObserverCreate` plus the source in the common modes. The run loop hands it back as a worker item, which subscribes `NOTIFICATIONS` one at a time.
  - Each `AXObserverAddNotification` is preceded by `AXUIElementSetMessagingTimeout(app, 0.1)` on that exact element.
  - Error map:
    - 0 and -25209 (already registered) mean subscribed, so a retry is idempotent;
    - -25207/-25208 (unsupported) skip that notification;
    - -25211 (API disabled) gives up at once and goes to the trust path;
    - -25204 is retried after each backoff, then gives up as `observer_timeout`;
    - any other error (-25200, -25202, a bridge exception) is an app that answered, not a hung one. It is retried once and then gives up as `observer_error`; see "Observer errors" below (v1.36).
  - The first failure stops that pid's loop, so a hung app costs one 0.1 s call, not six. Retries come after 0.25, 0.5 and 1.0 s; launching apps are often unresponsive. After the last retry the host gives up, and `service.observer_failed` quarantines the pid (`observer_timeout`). The pid is attached again when the quarantine ends.
  - `detach` removes each notification, with the timeout set first, and stops at the first -25204. `detach(pid, gone=True)`, for a terminated app or a revoked grant, makes no IPC. Destroying the observer happens on the run loop. A detach before creation completes is caught by a generation number.
- **Observer errors (v1.36, PR #27 review).** This is v1.35's rule ("only an unresponsive app earns a strike") applied to attach.
  - **Unresponsive:** -25204, or a call that overran its timeout. These alone quarantine (`observer_timeout`, `observer_overrun`).
  - **Any other add error** (-25200 `kAXErrorFailure`, -25202 `kAXErrorInvalidUIElement`, a bridge exception) means the app answered.
    - **Retry policy:** one retry, after the first backoff (0.25 s), because -25202 is common while an app is still launching. Then the host gives up with `observer_error`, logging the code (event 4014).
    - Errors and timeouts share the backoff schedule. A -25204 followed by an error still gets the error its single retry, and never more retries than `backoff_s` holds.
  - **The service** counts `observer_error` (and `observer_create`) under their own names and does **not** quarantine. The pid stays unobserved: AX notifications are lost, but NSWorkspace `activate` signals still make frames, and the reader's `ax_error` path classifies any trouble in them.
  - It is attached again only when the app relaunches (a new pid) or trust is restored. There is no timer, so an app that always errors is never retried in a loop.
  - **Before v1.36,** such an app got the full backoff, then `observer_timeout`, then a quarantine, then a re-attach when the quarantine ended, then the same failure. It was almost never captured and was logged as hung.
  - **Tests:**
    - `test_observer.py`: -25200 or -25202 on every add gives `observer_error` after exactly one retry and never retries again; a bridge exception; a -25202 that clears on the retry attaches; `error_retries=0`; timeouts then an error.
    - `test_quarantine.py`: `observer_error` is counted, not quarantined, and a following `activate` publishes; it is not attached again until trust is restored; `observer_create` is not quarantined; `observer_overrun` is.
    - The all-(-25204) test still quarantines.
  - **Mutation checks:** 11, all killed. They cover the -25204 test, the retry bound and its `and`/`or`, the error-attempt count, the reason, the default of 1, the quarantine filter and its set, and the counter name.
- **Live finding: AddNotification honours the messaging timeout** (macOS 27, a `SIGSTOP`ped TextEdit of the test's own):
  - With a 0.1 s timeout, `AXObserverAddNotification` answered -25204 after 102-104 ms. A 0.5 s timeout gave about 500 ms, and 1.0 s about 1003 ms.
  - `AXObserverRemoveNotification` of a registered notification behaves the same: 102-107 ms at 0.1 s.
  - A fresh element with no timeout set waited **1.5 s**, not 6 s.
  - After the app terminated, both answer -25204 at once. Removing a notification that was never added answers -25210 at once.
  - A double add answers -25209. TextEdit accepted an unknown notification name with 0.
  - **The GIL is released during the blocked call:** a thread ticking every 1 ms saw gaps of 1.33 ms at most over a 309 ms block.
  - So, unlike `AXUIElementCopyMultipleAttributeValues` (K5), no separate thread or deadline is needed around the call. As a margin, a call that runs more than `overrun_s` (0.5 s) past its timeout is given up on at once with no retry (`observer_overrun`); the fake 2 s test below pins that.
- **`ax_timeout` and quarantine (the K6 decision; owner-confirmed 2026-12-08, provisional: to be revisited with data once the software runs, including an automated red-team pass):**
  - **(b) Which counter.** A frame lands in `ax_timeout` (FR-003: dropped and counted) when either:
    1. the extraction came back with health `timeout`, so nothing trustworthy was read. Before K6 such a frame was published with `ax.health = "timeout"`; the generic adapter's "no proof it is not a web page" drop with health `timeout` was counted as `unsupported_browser`. Or:
    2. a secure-field guard was up **only because its own reads got no answer**, that is, `AxFrame.timeouts` rose during that guard. Before K6 that counted as `secure_field`.

    The frame is dropped exactly as before in both cases, so nothing new is published; only the counter changes. `secure_field` now means a secure field was actually seen; that is the number K7's manual check reads. A guard that *raises* still counts as its own reason plus `guard_error`. A `partial` extraction (some text, some timeouts, both guards answered) is still published.
  - **(a) What quarantines.** Two consecutive `ax_timeout` frames for a pid (`CaptureConfig.quarantine_after`) quarantine it for 30 s (`quarantine_s`). Any frame in which the app answered resets the count: published, a real secure field, private, and so on. So does an observer attach that gives up after its retries.
    - During a quarantine the pid's signals are counted `quarantined` at drain and never reach the debouncer: no frame and no reader call.
    - When it ends, the pid is attached again if needed and the count starts afresh. `quarantine` counts quarantines.
    - Why two and not one: a single timeout is often a launch or an indexing pause, and 30 s of blindness for one slow moment is too much. Why quarantine at all: a slow app (90 ms a call) holds the worker 0.55 s a frame, and a hung app 0.1 s a frame, for frames that are dropped anyway. Two strikes bound that waste at about 1.1 s per 30 s per app.
    - A hung `AXDocument` that blocks the web-area proof also quarantines, because such a frame can never be published, so nothing is lost.
  - **(c) The tightened test.** `test_a_slow_app_holds_the_worker_for_one_frame_budget_at_most` used to allow "dropped, or published as `timeout`". It now pins one outcome: dropped, `ax_timeout == 1`, `secure_field == 0`, not yet quarantined. `test_a_starved_guard_after_fails_closed` now expects `ax_timeout`, not `secure_field`, and `test_registry.py::test_parent_timeout_in_an_unknown_app_publishes_nothing_and_is_counted` expects `ax_timeout`, not `unsupported_browser` (still nothing published). `tests/capture/test_quarantine.py` pins one counter for each shape:
    - a hung app at the guard before, in about 0.1 s;
    - a real secure field (`secure_field`, no strike);
    - a `timeout` extraction;
    - a hung `AXDocument`;
    - a `partial` extraction (published, resets);
    - a slow app (quarantined after two);
    - a revoked grant (`permission_missing`, never `ax_timeout`).
  - **Amends Guards K5-K8 (K7):** a `TIMED_OUT` focus, role or subrole still counts as secure and the frame is still dropped, fail closed. It is now *counted* as `ax_timeout`. Since v1.35 it is counted by its cause, as in (d): `ax_timeout` only if the app was unresponsive, otherwise `ax_budget` or `ax_error`.
  - **(d) Data revisit (owner `k6_bench.py observe` run, 2026-12-08, 120 s, 19 apps): what counts as a strike is corrected; the 2-strike rule and the 30 s quarantine are kept.**
    - **The run.**
      - Callback body: p99 0.023 ms, max 0.073 ms.
      - Settled to published: p95 245 ms (n=162).
      - Counters: `debounced` 741, `ax_timeout` 17, `queued` 162, `published` 162, `unsupported_browser` 3, `quarantine` 8, `quarantined` 428.
      - The quarantined pids were Finder (3x), System Settings, Activity Monitor and the Chrome PWA `com.google.Chrome.app.elaofidhnjoejcebffgfmpicgbdhdgcp` (3x). None of them was hung, and 428 frames were lost in two minutes.
      - The live revoke test passed in the same session: the revoke was seen after 2.0 s, and restore and re-attach took 8.0 s.
    - **Hypothesis checked and rejected.** The suspicion was that node-budget exhaustion in big windows struck. A read-only live sweep disproved it. The sweep ran one frame per regular app through the real reader, adapters and guards, recording every AX call's error code and duration, but no values. No reader was exhausted, no call took more than 19 ms, and nothing was slow.
    - **The verified cause.** Every healthy app that dropped as `ax_timeout` got one fast AX error during the generic adapter's web-area scan (DESIGN v1.30):

      | App | Call | Error |
      |---|---|---|
      | Finder, Mail, Reminders, one other native app | `AXSubrole` of one node | -25200 `kAXErrorFailure` |
      | The Chrome PWA | `AXTitle` | -25200 `kAXErrorFailure` |
      | System Settings | `AXChildren` | -25202 `kAXErrorInvalidUIElement` (an element that went away) |

      The chain:
      1. The reader maps every error but "absent" to `TIMED_OUT` (K5, correct: fail closed). A node whose subrole read fails is never handed out, so the whole child list becomes `TIMED_OUT`.
      2. The scan reports `children_timeout`, and the extraction's health becomes `timeout`.
      3. The service checked health `timeout` before `unsupported_browser`, so the frame was `ax_timeout`, and a strike.

      Activity Monitor did not reproduce: it had no focused window during the sweep. The sweep was one frame per app.
    - **The rule now.**
      - Each `TIMED_OUT` records its cause on the reader:
        - `call_timeout`: -25204, the app did not answer in time, writes included;
        - `deadline`;
        - `node_budget`;
        - `ax_error`: any other error code, a bridge exception, a null ref or a failed `set_timeout`. The first code is kept.
      - Every call that takes `ReaderLimits.slow_call_s` (50 ms) or more is counted as slow. Healthy calls took under 1 ms, and about 15 ms for an app's first call.
      - `AxFrame.trouble` (`axreader.trouble_of`) sums a frame's readers into one `AxTrouble`. `unresponsive` is True only for a `call_timeout`, or a `deadline` with at least one slow call.
      - The service drops such a frame under one of three counters:
        - `ax_timeout`: unresponsive, a strike;
        - `ax_budget`: `deadline` with only fast calls, or `node_budget`. A big tree read quickly: no strike;
        - `ax_error`: an app that answered with an error: no strike.

        `ax_budget` and `ax_error` reset the strike count, like any frame in which the app answered.
      - The same classification applies when a secure-field guard is up only because its reads got no answer. The starved guard after a greedy extraction of fast calls is now `ax_budget`; with 60 ms calls it is `ax_timeout`.
      - Without frames (a single plain reader, tests only), the cause is unknown, and the frame stays `ax_timeout`.
      - A -25211 frame is still `permission_missing` and logs no cause.
    - **Nothing new is published.** *(Superseded in part by issue #28, see "Issue #28 as built": a fast error on an optional attribute of a node that may publish is now left out.)* -25200 and -25202 are not made "absent", because `is_secure` and the web-area proof depend on `AXSubrole` failing closed. Every frame dropped before is still dropped. Only the counter, and whether it strikes, changed.
    - **The adapter's own walk cap** (`WalkLimits`) was never a timeout. A scan that hits it is still `unsupported_browser` (v1.30), with no strike: two Electron apps in the sweep. Only the reader's 1024-node budget reaches `TIMED_OUT`, and during the web-area scan that is now `ax_budget`. Both are pinned by tests.
    - **Event 4017 `capture_no_answer`** (INFO) is logged for every `ax_timeout`, `ax_budget` and `ax_error` drop. Its fields are the pid, the bundle id, the counter, the reason (`call_timeout`/`deadline`/`node_budget`/`ax_error`), `nodes_visited` (nodes the frame's readers made), `slow_calls` and the AX error `code`. It carries no attribute value, title or text. `k6_bench.py observe` tallies these lines and prints, per bundle id, the counter, reason, code and the most nodes seen, so the next run shows which apps are slow, which are big and which answer errors.
    - **Chrome PWAs** (`com.google.Chrome.app.*`) fall to the generic adapter: the web-area scan finds the page and the frame drops (`unsupported_browser`, or `ax_error` as here). They stayed unrouted until v1.68 (section 4, "Chrome apps"). At the time: routing Chromium PWAs to the browser adapter by bundle-id prefix is deferred to E1/K9. It needs an owner privacy decision: a PWA is a web page that the private-window check was not designed for.
    - **Tests.**
      - `test_quarantine.py`:
        - the Finder shape (`ax_error`, never quarantined with `quarantine_after=1`, nothing published);
        - an element that went away;
        - the web-area scan hitting the reader budget (`ax_budget`) and the adapter cap (`unsupported_browser`);
        - a big tree that runs out the deadline with fast calls (`ax_budget`);
        - an `ax_error` resetting the strikes;
        - the 4017 line's exact fields, with no text;
        - a -25211 frame logging no cause.
      - `test_ax_reader.py`: each cause, the slow-call boundary at exactly 50 ms, the first code kept, `trouble_of`'s precedence and sums, and the `slow_call_s` limits.
      - `test_capture_service.py`: both starved-guard shapes.
      - `test_k6_bench.py`: the per-bundle tally.
    - **Mutation checks:** 27 more, all killed. They cover the precedence branches, the unresponsive flags, the `>=` boundary, the `-25204` test, the first-code rule, the cause recording in `_exhaust`/`_arm`/`_timed_out`, sum versus max, the `slow_call_s` validation, the counter mapping, both service call sites, the log fields and the -25211 skip.
- **Live finding: `AXIsProcessTrusted()` goes stale in a running process; real AX calls do not** (owner probes in Ghostty, 2026-12-08). Each second a probe called `AXIsProcessTrusted()` and made one real `AXUIElementCopyAttributeValue(frontmost app, AXFocusedWindow)` with a 0.1 s timeout.
  - Run 1: the grant was switched off at 13:44:24. The real read went from 0 to -25211 (`kAXErrorAPIDisabled`) at once and stayed there. `AXIsProcessTrusted()` stayed True.
  - Run 2: off at 13:45:50 (-25211 at once), on again at 13:45:52 (0 again within about 1 s, same process, no restart). `AXIsProcessTrusted()` was True before, during and after.
  - So the trust API is stale in both directions, and real AX calls track the grant live in both directions. The first K6 build polled only `AXIsProcessTrusted()`, so the live revoke test never saw the revoke. Worse, the reader mapped -25211 to `TIMED_OUT`, so a revoke would have become `ax_timeout` strikes and quarantines.
- **Trust revoke and restore (AC7.5), as fixed.**
  - **The hint.** `CaptureService(trusted=...)` reads `AXIsProcessTrusted()` (about 7 us) at the start of every `step` and before each frame's first AX call. Only its False is believed (startup, a terminal with no grant); a True proves nothing.
  - **-25211 is its own signal, not a timeout.** The reader sets `api_disabled`, stops making IPC (exhausted as `api_disabled`), and still answers `TIMED_OUT` to the adapters, so they fail closed. `AxFrame.api_disabled` reports it. The service checks it before any other classification: such a frame is dropped as `permission_missing` (even if it would have been published), the service revokes, and nothing counts as `ax_timeout` or strikes. An observer add answering -25211 (`observer_failed(pid, "api_disabled")`) revokes too, with no quarantine.
  - **The probe.** `axreader.probe_trust(api, pid)` makes one `AXRole` read on the app element with a 0.1 s timeout: -25211 is `revoked`; 0, absent or -25204 (the call reached the app) is `trusted`; anything else, a pid <= 0, a null ref or an exception is `unknown`. A null ref is never passed to the API. It runs on the worker, against a tracked app that is not denylisted, nameless or quarantined (in turn), every `trust_check_s` (5 s) while trusted, so an idle desktop still notices a revoke, and every `trust_probe_s` (1 s) while revoked, to see the restore. With no target it falls back to the hint.
  - **On revoke:** every observer is detached with `gone=True` (no IPC), pending bursts are forgotten, signals count `permission_missing`, frames make no AX call, nothing attaches, `trust_revoked` is counted and event 4012 is logged with the source (`hint` or `api`).
  - **On restore:** quarantines and strikes are cleared, every tracked app that is not denylisted is attached again, and `trust_restored` is counted. No restart is needed.
  - A hint that raises counts as revoked. Peek exits 3 ("not trusted") when a frame drops as `permission_missing`, so a stale True still gives the grant steps.
  - Tests (`test_quarantine.py`): with the hint stuck at True and the API answering -25211, frames are `permission_missing`, never `ax_timeout`, nothing is quarantined even with `quarantine_after=1`, and observers are detached without IPC; when the API answers again, the probe restores and capture resumes; the probe is rate-limited and bounded to 0.1 s; an idle service notices a revoke through the probe; the probe never targets a denylisted app; an observer add answering -25211 revokes without quarantine; a False hint is still believed. Reader tests pin the flag, the stop and `probe_trust`'s mapping. A frame that saw -25211 is never published, even when its extraction came back fine. Mutation checks (6 more, 30 in K6): -25211 mapped to a plain timeout; the frame flag ignored on a drop; the frame flag ignored on success; the probe's "revoked" ignored; the probe not rate-limited; an observer -25211 quarantining.
  - The live test (`SEESAW_LIVE_REVOKE=1`) now wires the real probe, so it sees the toggles through AX reads; it still needs the owner at System Settings.
  - Publishing `permission_missing` on the heartbeat subject is K9's (AC7.2); K6 counts and logs it.
- **Run-loop callback latency (NFR-P3, <= 5 ms), measured on the owner's Mac (M5 Max, macOS 27.2.1) at the default GIL switch interval of 5 ms.** "Body" is the time from the callback's entry to its return. "Lateness" is the time from the scheduled fire to entry, which includes the wait for the GIL. "Busy" means the worker is scrubbing 8 KiB in a loop with the real scrubber, about 5 ms a run.

  | Harness | Worker | Body p99 | Body max | Lateness p95 | Lateness max |
  |---|---|---|---|---|---|
  | Real CFRunLoop, one-shot timer every 2 ms (`scripts/k6_bench.py callback`), n of about 1300 per phase | idle | 0.015 ms | 0.033 ms | 0.52 ms | 0.54 ms |
  | Same | busy | 0.009 ms | 0.022 ms | 0.99 ms | 1.97 ms |
  | In-process stand-in thread (`tests/capture/test_runtime.py`) | idle | 0.021 ms | 0.065 ms | 0.49 ms | 0.51 ms |
  | Same | busy | 0.016 ms | 0.051 ms | 0.86 ms | 1.69 ms |
  | Same | blocked 2 s in add | 0.017 ms | 0.076 ms | 0.49 ms | 0.52 ms |

  - With real AX callbacks from the private TextEdit (`ax_live`), the body maximum was 0.041 ms.
  - The trap that the 5 ms budget equals the switch interval does not bite: the scrubber (google-re2) lets the waiting thread in well within it. So `sys.setswitchinterval` is left alone.
  - CI asserts the body on p99 <= 5 ms and the median lateness <= 5 ms. Stricter bounds would flake on shared runners.
  - Still for E1 (manual): launch Xcode and record the stall histogram.
- **Settled-to-published latency (NFR-P1 p95 <= 700 ms).** Measured with `scripts/k6_bench.py textedit --edits 40`: a private TextEdit observed through the full real pipeline (generic adapter, both guards, scrubber), with 40 `AXValue` writes over AX. Result: **p50 209 ms, p95 213 ms, max 235 ms** (the 200 ms trailing debounce plus capture).
  - Measured from the burst's last signal ("settled") to the publisher's return. The publisher was a counting one, so a NATS ack (K9) is not included.
  - These are `AXValueChanged` bursts, not app-switch focus changes; the owner's `observe` run covers real use.
  - `CaptureService.latency_ms()` keeps the last 1024 values for heartbeats (K9).
- **`seesaw peek`** (dev only, `src/seesaw/capture/peek.py`, registered under `seesaw` in `[project.scripts]`).
  - Waits `--delay` (default 3 s), spinning the run loop so NSWorkspace stays current, then captures the frontmost regular app once through the whole pipeline, with `CaptureConfig(trailing_ms=1)` and no observer.
  - It prints the raw event as JSON, or `{"dropped": [reasons]}`.
  - **It cannot publish by construction:** no `RawPublisher`, NATS client, asyncio thread or `flush` exists on its path, and the event leaves through `service.take_outbox()`.
  - `test_peek_cannot_publish_or_write_by_construction` runs `seesaw peek` in a fresh `python -B` under an audit hook. It asserts no socket was created or connected, no file was opened for writing, nothing was renamed or removed, no subprocess was started, and neither `nats` nor `seesaw.nats` was imported. A static test checks that the module names none of these.
  - Untrusted gives exit 3 with the grant steps and no AX call; a drop gives 4; no frontmost app gives 1.
  - **Guards:** the real K7 ones (`seesaw.capture.guards`, see "K7 as built"). Until K7 they were interim copies of the same shape in `peek.py`.
  - Live against a private TextEdit: passed.
- **Tests.**
  - `test_observer.py`, 16 tests, on fake time: run-loop creation versus worker IPC, the timeout before every add, stop at the first timeout, backoff then give up, retry recovery, -25209, -25207, -25211, a 2 s overrun, create failure, detach orderings, and the service quarantining and re-attaching.
  - `test_quarantine.py`, 20 tests: the counters, quarantine, trust and latency.
  - `test_runtime.py`, 10 tests on real threads:
    - **the PLAN's K6 review test.** A fake `add_notification` sleeping 2 s and ignoring its timeout runs on `ax-worker`, while the run loop creates the observer. About 1000 callback ticks during the block stay at p99 <= 5 ms, and the pid ends `observer_overrun`, then quarantined.
    - the realistic case: -25204 after 0.1 s, then backoff, then quarantine;
    - busy-worker latency;
    - publish from the `asyncio` thread;
    - revoke and restore over the threads;
    - a terminate with no IPC.
  - `test_peek.py`, 10 tests, including `app_info` (NSRunningApplication to `AppInfo`: regular apps only, a missing bundle id becomes `""`, which the denylist treats as denied).
  - `test_runtime_live.py` (`ax_live`):
    - attach plus `AXValueChanged` published, with fake and real pipelines;
    - a stopped app quarantined in about 620 ms with 2 retries and the observer released;
    - peek of a private TextEdit;
    - `WorkspaceWatcher` seeing the private TextEdit's launch and terminate (it records only, attaches nothing);
    - the revoke/restore test, opt-in with `SEESAW_LIVE_REVOKE=1`.
  - `uv run pytest --ax-live -m ax_live` on the owner's Mac, run by the agent: 14 passed, 2 skipped (K7's password field, and the owner's revoke step).
- **Mutation checks.** Each of these fails a test (24):
  - guard timeout not counted as `ax_timeout`;
  - `timeout` extraction published;
  - no quarantine on strikes;
  - strikes never reset;
  - a strike without the trust check;
  - quarantined signals still debounced;
  - revoke not detaching;
  - no frame-level trust check;
  - observer failure quarantined while untrusted;
  - lift not re-attaching;
  - frame timeouts always 0;
  - a hung add not stopping at the first timeout;
  - no timeout before an add;
  - overrun not detected;
  - -25211 retried;
  - -25209 as failure;
  - -25207 as failure;
  - remove IPC to a terminated app;
  - subscribe on the run-loop thread;
  - the callback letting exceptions out;
  - the callback not waking the worker;
  - peek writing a file;
  - peek importing `nats`;
  - peek skipping the trust check.
- **Snapshots from other threads.** `counters()`, `observed()` and `quarantined()` copy with `dict.copy()`/`set.copy()`, which are atomic under the GIL, so a heartbeat (K9, asyncio thread) cannot hit "changed size during iteration" while the worker adds a key. The lazy-import test now also covers `pyobjc_runloop`, `observer`, `runtime`, `peek` and the CLI.
- **Not run by the agent:** `accessory_app()` and `build_live()` attach to every regular app, so they only run in the owner's `observe`/`revoke` runs.
- **Awaiting the owner:**
  - the live revoke/restore, with `SEESAW_LIVE_REVOKE=1 uv run pytest --ax-live -m ax_live -s -k revoke`, or `scripts/k6_bench.py revoke`, toggling the grant;
  - an `observe` run during normal use, for focus-to-raw on real app switches and the AX callback body under real load;
- **Left for later:** K9 adds the NATS publisher, `seesaw capture`, the heartbeat counters and the LaunchAgent; E1 records the Xcode stall histogram.

**K7 as built (2026-12-09; `src/seesaw/capture/guards.py`).**
- **Module.** `seesaw.capture.guards` holds both real guards, which are the predicates `CaptureService` takes (`ports.SecureInput`, `ports.SecureField`).
  - `peek`, `scripts/k6_bench.py` (`live_guards()`) and the live tests use them.
  - `build_live` still takes them as arguments; K9 passes them.
  - Peek's interim copies are gone. `peek.capture_service(deps)` is the no-publish pipeline that peek and the manual script share.
- **Secure input: `CarbonSecureInput`.**
  - It calls `IsSecureEventInputEnabled()` from `Carbon.framework` through ctypes (`restype c_bool`, no arguments).
  - The library is loaded when the guard is made, never at import. `ctypes` itself is imported then too.
  - A failed load does not raise from the constructor, so `build_live` and peek still start. The guard logs event 4020 `capture_secure_input_unavailable` (ERROR, the exception type only), keeps the error, and every call raises `SecureInputUnavailable`.
  - A call that raises, or that answers anything but a `bool`, raises too.
  - The service counts a raise as up: the frame drops as `secure_input`, `guard_error` is counted, and no AX call is made (the guard runs before the frame starts). So a Mac where the call cannot be made captures nothing, rather than capturing blind.
  - The answer is never cached: each check calls the function again. The check runs twice per frame, before the frame and as the last step.
- **`kCGSSessionSecureInputPID`, diagnostics only.**
  - `secure_input_holder()` reads it from `CGSessionCopyCurrentDictionary()`, importing Quartz lazily. It never raises, and it answers `None` for anything that is not a positive int.
  - The guard calls it only on an off-to-on change, and logs event 4018 `capture_secure_input_on` (holder pid). An on-to-off change logs 4019 `capture_secure_input_off`.
  - So a Terminal with Secure Keyboard Entry on all day logs once, not once a frame.
  - No guard decision reads it. A holder that raises or answers junk changes nothing, and a test pins that.
  - Whether macOS 27 still exposes the key is not verified; `scripts/k7_guards.py` prints it.
- **Secure field: `focus_is_secure(reader, pid)`.**
  - It reads only `focused_element`. The real reader reads the element's `AXRole` and `AXSubrole` before handing it out (K5), so the call sequence on a password field is exactly `AXFocusedUIElement` (the app), then `AXRole`, `AXSubrole` (the field). No value is requested.
  - It is secure if the role or subrole is `AXSecureTextField` (`adapters.base.is_secure`), or if the focus got no answer (`TIMED_OUT`, which the reader also answers when the focus's role or subrole read fails).
  - No focus is not secure.
  - The reader is the one the service passes: a fresh reader from the frame for each check. Only the check after the extraction gets the closing reserve (K5, PR #25).
- **Counting (the K6 amendment, unchanged code).**
  - A guard that is up only because its own reads got no answer is dropped and counted by cause: `ax_timeout` if the app was unresponsive (a strike), `ax_budget` (deadline or node budget with fast calls), or `ax_error` (an AX error the app answered with).
  - `secure_field` counts only secure fields actually seen.
  - The K6 suite (`test_quarantine.py`) now runs on the real predicate instead of a K7-shaped stand-in.
- **Tests.**
  - `tests/capture/test_guards.py` (33): the load happens once, at construction; every call asks again; a failed load raises on every call and logs 4020; a failed call, and a non-`bool` answer, raise; a raising guard drops as `secure_input` + `guard_error` with no AX call; an "on" drops with no AX call; the holder is read only on an off-to-on change, and a bad holder never changes the answer; on a Mac the real function loads and answers a `bool`.
    - In a subprocess, with `ctypes.CDLL` replaced by something that exits, importing `guards` and `peek` succeeds and imports no PyObjC module.
    - Through the real service over the recording fake API: a password field is `secure_field` with no strike; a hung focus, role or subrole is `ax_timeout`; a fast -25200/-25202 on a focused `AXTextField`'s role or subrole is `ax_error` (dropped, never `secure_field`); a guard out of frame time with fast calls is `ax_budget`; a focus that turns into a password field before the guard after drops the frame. In every case no `AXValue`, `AXSelectedText` or `AXText` call was made.
  - The lazy-import test in `test_pyobjc_ax.py` also covers `guards` and checks that `Quartz` is not imported.
- **The live witness (`ax_live`, for the owner to run).**
  - `scripts/secure_field_window.py` opens a throw-away window titled "SeeSaw K7 probe". Its first responder is an `NSSecureTextField` holding a synthetic value made at run time. It prints its pid, and quits by itself after `--seconds`.
  - `ax_live.password_window()` starts it and waits until the real reader sees the focus as secure. If the reader never does, it raises with the steps, so the test cannot pass vacuously.
  - `test_ax_reader_contract.py::test_secure_value_is_never_requested[reader_pyobjc_live]` is no longer skipped. It reads through `ax_live.RecordingApi`, which wraps the real `PyObjCAxApi` and records the attribute name of every call to an element other than the app (live refs cannot be compared, but the app's ref is the reader's cached one). It asserts the recorded names are exactly `AXRole`, `AXSubrole`.
  - `test_runtime_live.py::test_live_password_field_is_suppressed_and_its_value_never_requested` runs the real predicate, then two peek frames of the window as `dev.seesaw.k7-probe`:
    - with secure input held off, the frame is dropped as exactly `secure_field`;
    - with the real secure-input guard, it is dropped as `secure_input` or `secure_field`.

    No value attribute is requested in either.
- **Manual script (`scripts/k7_guards.py`).** It captures one frame a second through peek's no-publish pipeline with the real guards, and prints per frame:
  - the app and pid;
  - `IsSecureEventInputEnabled`, and the holder pid;
  - `focus_is_secure`;
  - the drop reasons.

  At the end it prints the counters and PASS or FAIL. It never prints captured content.
  - `password`: the probe window. Every frame must drop: `secure_input` while the field is key in the active app (AppKit turns secure input on), else `secure_field`.
  - The verdict counts only frames where a guard condition held (secure input on, or the focus seen as secure). A probe frame captured before the field takes focus is shown but is not a leak, since it holds no secret. If no frame had a guard up, the verdict is INCONCLUSIVE (exit 1), never PASS.
  - `secure-input`: the frontmost app. With Terminal > Secure Keyboard Entry on and Terminal in front, every frame must drop as `secure_input`.
- **Mutation checks.** Each of these fails a test (5):
  - the answer cached after the first call;
  - a failed load answering False;
  - a non-`bool` answer accepted;
  - a `TIMED_OUT` focus not counted as secure;
  - a secure role (not subrole) not counted as secure.
- **Not run by the agent:** the `ax_live` tests and the manual script. They need a normal terminal holding Accessibility, a window on screen, and, for the second mode, the owner's Terminal setting.

**Issue #28 as built (K7, 2026-12-09; owner decision 2026-12-08, provisional).** Which fast AX errors still fail closed. The owner's `observe` run found that Finder, Activity Monitor and Reminders published nothing (230 `ax_error` drops against 73 published frames). One node's `AXSubrole`, or a Chrome PWA window's `AXTitle`, answered -25200 in under 1 ms, and the generic adapter's web-area proof failed closed on it.
- **The rule (as decided).**
  - **May publish.** This covers a node whose `AXRole` read succeeded, whose role is not `AXWebArea`, and whose role cannot take text input (`axreader.may_omit`). On such a node, a -25200 or -25202 on an optional attribute leaves just that attribute out.
  - **Still fails closed (the frame is dropped):**
    - an error on the `AXRole` read;
    - an error anywhere on the parent chain;
    - **any** `AXChildren` error, on any role;
    - an `AXSubrole` error on a text-input role (`AXTextField`, `AXTextArea`, `AXComboBox`, `AXSearchField`). The node is never handed out, so its value is never read.
- **Counter resolution.** The issue says a text-input subrole error drops "as `secure_field` (counted by cause, as amended in K6)". The K6 amendment governs: the frame is dropped, but it is **not** counted as `secure_field`, because no secure field was seen.
  - A fast -25200/-25202 counts as `ax_error`, with no strike.
  - A timeout counts as `ax_timeout` (unresponsive, a strike) or `ax_budget`.

  The same applies wherever the node is met: as the focus (at the secure-field guard) or in the web-area scan.
- **Where it lives.**
  - **Subrole at node creation (`BoundedAxReader._make`).** A child, or a node from `AXFocusedUIElement`/`AXFocusedWindow` (`LENIENT_LINKS`), whose subrole read answers -25200/-25202 is handed out with `subrole=None`, when `may_omit(role)` holds. Every other error, and every other role (text input, `AXWebArea`, or a role that is not a known string), is `TIMED_OUT` as before.
  - **Parents are made strictly.** A node reached through `AXParent`, or any other element-valued attribute, is never lenient. So the same `AXGroup` with a failing subrole may publish as a child in the window scan, yet drops the frame when it sits on the focus's parent chain.
  - **Optional attributes (`AxNode.optional_attr`, a port addition).** It answers `None` for -25200/-25202 on a `may_omit` node. Everywhere else it is `attr`, and it never applies to `STRICT_ATTRIBUTES`: `AXRole`, `AXChildren`, `AXParent`, both focus attributes, `AXWindow`, `AXTopLevelUIElement` and `AXMainWindow`. `attr` itself is unchanged and strict, so leniency is opt-in by the caller. An omitted attribute is logged (event 4009, debug) and is not a frame trouble.
  - **Who opts in.**
    - `base.resolve_focus` reads the window's `AXTitle` and `AXDocument` this way, through `Probe.text(..., optional=True)`. That serves the generic, generic-web and terminal adapters.
    - The generic adapter reads its text cascade (`AXSelectedText`, `AXValue`, `AXText`) this way.
    - The port fake's `optional_attr` is `attr`, since it has no AX errors.
- **Decisions the issue did not cover (provisional, for the owner's review).**
  - **The browser adapter stays strict.** Its window `AXTitle` and the private-marker attributes (`AXIdentifier`) are read with `attr`. In Chrome or Safari, a -25200 on the title still drops the frame (`ax_error`), and one on a marker attribute still counts as private (`private_window`). Leaving them out would let a private window whose title cannot be read publish its URL and text. The decision is about the generic web-area guard and does not mention browsers.
  - **The app's focus attributes stay strict.** A -25200 on `AXFocusedUIElement` is not "no focus". The secure-field guard counts it as secure, and the frame drops as `ax_error`.
  - **The focused element is lenient, its ancestors are not.** "The parent chain" is read as the nodes reached through `AXParent`. The focused element itself, like a child, may lose its subrole when `may_omit(role)` holds.
  - **The text-input list is the decision's four roles.** `AXSecureTextField` as a *role* is secure whatever the subrole.
- **Accepted residual risk (named, provisional).** A node with a role that cannot take text input (for example `AXButton`) but an `AXSecureTextField` subrole, whose subrole read answers -25200/-25202, is now handed out as not secure. Its value may then be read. The Hypothesis property over hostile trees now draws `AXRole`/`AXSubrole` errors too, and exempts exactly this shape (`_accepted_risk`). Every other secure node, a text-input role with a failing subrole included, must still never have a value requested.
  - The property draws only real errors for those two reads, because an "absent" answer (-25212/-25205) for a role or subrole is taken at its word (K5, unchanged). A node whose role read answers "no value" is not known to be secure, and the property found that a fake node holding `AXSecureTextField` behind such an answer had its value read. That is K5's mapping, not new in #28, and is left as is.
- **Tests (`tests/capture/test_ax_error_rules.py`, 146 cases).** All run the real reader over the recording fake API, and the pipeline cases go through the real service and registry.
  - **Reader:**
    - a subrole error on `AXStaticText`, `AXCell`, `AXRow`, `AXButton`, `AXOutline`, `AXImage` or `AXGroup` leaves the subrole out, with no trouble recorded;
    - `optional_attr` leaves out `AXTitle`, `AXDescription`, `AXHelp` and `AXValue`, while `attr` stays `TIMED_OUT`;
    - text-input, `AXWebArea` and unknown roles fail closed, and only `AXRole`, `AXSubrole` are read on them;
    - only -25200/-25202 are left out (-25204 and -25201 are not);
    - role errors, any `AXChildren` error, parents made strictly, and the focus attributes are pinned.
  - **Pipeline:**
    - the Finder shape (`AXStaticText`, `AXCell`, `AXRow`) now publishes title and text;
    - a window `AXTitle` error publishes without the title;
    - an `AXGroup` with a failing `AXChildren` is dropped (`ax_error`, not quarantined);
    - a text-input role with a failing subrole is dropped as `ax_error`, never `secure_field`, as a child and as the focus, with no `AXValue`/`AXSelectedText` call;
    - a role error is dropped;
    - an error on the path to an `AXWebArea` is dropped (the parent's `AXParent`, the parent's or the web area's subrole, the focus's `AXParent`, the scroll area's `AXChildren`);
    - an error on the parent chain drops a frame the window scan alone would pass;
    - **the Mail-shaped window** drops as `unsupported_browser`, with `ax_error` 0, the body never read, and only `AXRole`, `AXSubrole` read on the web area. It has a mailbox outline whose rows answer -25200 for `AXSubrole`, and a message pane `AXWebArea` under `AXScrollArea`/`AXGroup`;
    - the PWA shape (window `AXTitle` -25200, a web area) drops as `unsupported_browser`, not `ax_error`;
    - Chrome with an unreadable title (`ax_error`) or marker (`private_window`) publishes nothing and reads no `AXURL`;
    - a focus-attribute error drops as `ax_error`.
  - **Retargeted.** Four K6 tests used a subrole -25200 on an `AXButton` to pin `ax_error` and its log line. That shape now publishes, so they use an `AXTextField`, which still fails closed: `test_quarantine.py` (`_finder_like`, the strike reset and the 4017 fields) and `test_k6_bench.py`.
- **Mutation checks (`PYTHONDONTWRITEBYTECODE=1`, no pytest cache), one or more per rule. 14, all killed:**
  - the role read made omittable;
  - a parent made leniently;
  - `AXParent` read as optional in the generic chain walk. It first survived, because the window scan still found the web area; the "parent chain drops a frame the scan would pass" test was added, and it is killed;
  - an `AXChildren` fast error read as a leaf;
  - text-input roles lenient;
  - `AXWebArea` lenient;
  - unknown roles lenient;
  - -25204 made omittable;
  - the focus attributes optional;
  - `optional_attr` ignoring the node's role;
  - the browser title optional;
  - the browser private marker optional;
  - no subrole leniency at all (the loosening itself);
  - the generic title not optional (the PWA case).
- **Acceptance (owner, `scripts/k6_bench.py observe`, 2026-12-09).** First live run: the Chrome PWA (`com.google.Chrome.app.*`) dropped as `unsupported_browser` (124) as intended, and `ax_error` was gone. Finder (363) and Activity Monitor (113) dropped as `unsupported_browser` too, not published: with the fast errors tolerated, the window web-area scan now ran to its caps. A live diagnostic (roles and reasons only) found no `AXWebArea` in any of the three windows. Finder hit `node_budget` (206 against 200; 248 nodes in all, mostly table rows, cells and static text). Activity Monitor hit `fanout_limit` and `node_budget` (one `AXOutline` with 741 rows; 12,876 nodes, 11,857 of them cell text fields). Reminders hit `children_timeout` within 11-31 ms: a fast `AXChildren` failure inside its outline, which the rule above fails closed. `observe` now prints every frame's outcome per bundle id (`OutcomeTally`), so acceptance can see "published", not only "stopped dropping".
- **Collections are not scanned (owner decision 2026-12-09, provisional).** The generic adapter's window scan for a web area (`search(..., prune=COLLECTION_ROLES)`) visits but does not descend into `AXTable`, `AXOutline` or `AXList`; their subtrees count as covered. Measured live with the real code: Finder 82 nodes, Activity Monitor 48, Reminders 35, all proven page-free in 3-8 ms (before: 206/205/119 nodes and dropped); the Chrome PWA is still found. The focus walk is not pruned, and neither is the parent chain from the focus, so a focus inside a web area in a cell still drops. This supersedes in part the v1.30 trade-off ("unrouted native apps with large windows are dropped") for windows whose bulk is a collection; a large non-collection container still fails closed. **Accepted residual risk:** a web area inside an *unfocused* collection cell is not found, and the frame may publish the window title and the focused element's text. Tests in `tests/capture/test_generic_adapter.py` ("collections are not scanned"): a collection over the caps or with an unreadable child list publishes; a focus inside a web area in a cell drops; a web area beside a collection (`AXGroup`, `AXScrollArea`, `AXSplitGroup`) drops; the accepted risk is pinned; `search` still matches a pruned node. Mutation checks, 4, all killed: no pruning; pruning every node; containers pruned too; a pruned node not matched.

## 5. Privacy pipeline (capture; deterministic; D7)

Order, short-circuiting; each stage is independently unit-tested with a "nothing leaks" property test (hypothesis). Stages 1-2 run **before** extraction (no AX reads for denylisted apps or under secure input); stage 1 runs **again after** extraction, immediately before publish and before any crop, because secure input can turn on during the up-to-400 ms extraction:

1. **Secure input**: `IsSecureEventInputEnabled()` (Carbon HIToolbox, called via `ctypes`; verified callable, returns `False` now). Policy `strict` (default): if true -> drop frame, count drop reason `secure_input`. When secure input is active the session dictionary also contains `kCGSSessionSecureInputPID` (key observed only while active; undocumented) - recorded for diagnostics only. A `frontmost_only` policy is a possible future relaxation, not v1 (see F3).
2. **Denylist** by bundle id (default: `com.apple.keychainaccess`, `com.apple.Passwords`, `com.1password.1password`, `com.agilebits.onepassword7`, `com.bitwarden.desktop`, `org.keepassxc.keepassxc`, Google Password Manager's Chrome app, `com.apple.loginwindow`, `com.apple.ScreenSaver.Engine`, the system authentication prompts `com.apple.SecurityAgent`, `com.apple.CoreAuthenticationUI` and `com.apple.LocalAuthentication.UIAgent`, and the browsers with no adapter, listed in section 4 "Browser adapter as built"; owner file adds more, never removes). 1Password's browser-helper bundle ids were not added: a web search of 1Password's support site and community (2026-12-07) found no page stating the helper's bundle id, only its native-messaging manifest name, and the brief ruled out downloading the app to read it. Left to the owner. Match -> no event at all.
3. **Element guard**: focused element `AXSecureTextField` (subrole) -> drop frame; never read its value; no crop. Adapters cannot read `.attr("AXValue")` from `is_secure` nodes (enforced in `AxNode`).
4. **Private window guard** (browsers; FR-024), best-effort. Detected by the browser adapter before any URL or text read (section 4 "Browser adapter as built"); the service drops the frame as `private_window`.
5. **Scrub** text, title, document, URL with `Scrubber` (section 5.1). URL first: `display_url` then `sanitize_url` (userinfo, query values, fragment, `;params`, opaque path segments, `data:` bodies and unknown schemes' contents go; an unparseable URL is left out). Title and document first: every URL-shaped word goes through `display_url` (K4). Body text is only scrubbed.
6. **Crop guard**: see section 6.

### 5.1 Scrubber

- **Fail closed:** any scrubber exception (e.g. invalid UTF-8 / lone surrogates from AX strings), budget overrun, or a rule set that fails to load/compile drops the frame (text, title, document and URL) and counts `scrub_error`. Capture refuses to start publishing if the rules do not compile. The gate's re-scrub behaves the same (error -> drop + `scrub_failure`, never publish).
- Vendor `gitleaks.toml` pinned at **v8.30.1** (MIT; 222 rules, 221 with a regex), keep LICENSE/attribution; an update script re-vendors and re-runs tests. Compile with **google-re2** (all 221 compiled in a local test; Python `re` fails on 25 because Go/RE2 syntax differs). Honour each rule's `keywords` as a cheap prefilter, apply Shannon-entropy thresholds where the rule defines them, apply `allowlists` where defined. Replacement `[REDACTED:<rule_id>]`.
- Additional deterministic rules: PEM/OpenSSH private-key blocks, JWT shape, `Authorization:`/`Bearer` headers, `KEY=value` pairs where the key name matches `(?i)(secret|token|passwd|password|pass_?phrase|api[-_]?key)`, URL userinfo, long high-entropy tokens (entropy >= 4.0 and length >= 24); since `seesaw-2`, space-separated secret flags, Cookie headers, session ids, PINs and bare base64 secrets (as built, below).
- Prototype: 221 compiled patterns over 4.8 KB text scanned in 6.5 ms (no prefilter); with keyword prefilter expected well under the 25 ms budget.
- **As built (G3, `src/seesaw/privacy/`).**
  - **Rules.** `rules.py` loads the vendored file and compiles all 221 regex rules with RE2. The path-only `pkcs12-file` rule is skipped. Any parse or compile failure raises `RulesError`, and so does an allowlist with no checks. The vendored file is unmodified: commit `83d9cd6`, from the local pre-commit checkout of tag v8.30.1.
  - **Semantics** follow gitleaks' source:
    - A rule runs only if one of its keywords occurs in the lowercased text.
    - The secret is `secretGroup` if set, else the first non-empty capture group, else the match.
    - A finding is skipped when its entropy is ≤ the rule's threshold. Entropy is computed per character over the UTF-8 byte length.
    - The global allowlist is checked first, then the rule's. An allowlist is OR (regex on the secret, match or line; or a stopword in the secret) unless the rule says AND.
    - There is no file path or commit to match. An OR allowlist ignores paths and commits; an AND allowlist that lists them never allows. So `github-pat`'s path-only allowlist can't allow every token (tested).
    - A rule with both `path` and `regex` still applies its regex.
  - **Not carried over** from gitleaks: decoding passes (base64, hex, percent), and the `gitleaks:allow` marker, which captured text could use to switch redaction off.
  - **What is redacted.** For gitleaks rules, the *whole match*, trimmed of quotes and whitespace, is redacted. The secret group is used only for the entropy and allowlist checks. Many gitleaks rules capture for repetition (`([a-z0-9]{4}-){3}`), so their "secret" can be a 5-character fragment of a Teams webhook URL; redacting only that fragment left the URL visible (found by the cross-check).
  - **SeeSaw's own rules** (`seesaw-*`, which redact only their secret group):
    - private-key blocks, including a block whose END line was cut off;
    - JWTs;
    - `Authorization`/`Bearer` values;
    - `KEY=value` assignments where the key name contains secret, token, passwd, password, passphrase, pass_phrase, apikey, api_key or api-key. A quoted value is taken whole, spaces included, up to its closing quote or the end of the line, so `password = "correct horse battery staple"` loses every word (found in review);
    - key-shaped high-entropy tokens: 24+ chars, entropy > 4.0, and upper, lower and digit (or upper and digit at 32+ chars). Hex digests (maximum entropy 4.0), UUIDs, ULIDs and lowercase URL slugs are kept, and tests cover each.
    - *Added after the external review of 2026-12-07 (rules version `seesaw-2`; each reproduced first as a leak, tests in `tests/privacy/test_scrubber_hardening.py`, and each rule removed in turn fails them):*
    - `seesaw-cli-secret-flag`: a space-separated long flag, `--password VALUE` and `--passwd`, `--passphrase`, `--token`, `--secret`, `--api-key`/`--apikey`/`--api_key`, with any prefix (`--access-token`, `--client-secret`, `--db-password`); `%20` as the separator too, for the same flag inside a URL path. The `=` form was already the assignment rule's, except `--passphrase=`, now covered. The value must not start with `-` (`--with-token --hostname` is two flags), and a bare value stops at `--`, so `A=--password B` loses both values; a password containing `--` keeps its tail past it. Over-redaction accepted (fail closed): help text such as `--token TOKEN` loses `TOKEN`. **`-p` is not covered** (decision): it is "port", "parents" or "pattern" far more often than "password", and the glued `mysql -pSECRET` form has no boundary to anchor on; the high-entropy rule still catches a long glued value.
    - `seesaw-cookie-header`: the whole value of a `Cookie:` or `Set-Cookie:` header to the end of the line, names as well as values (RE2 cannot capture each pair, and a cookie name can carry an id too). It needs an `=` in the value, so `cookie: none` in prose is kept. In a one-line `curl -H 'Cookie: …' URL`, the URL after the header goes too.
    - `seesaw-session-id`: `session_id`, `sessionid`, `session-id`, `sessid`, `PHPSESSID`, `JSESSIONID` (any prefix) and the whole word `sid`, then `=` or `:`, then 16+ hex or base64 characters. Hex is under the high-entropy rule's threshold, which is why this needs its own rule. `sid: 12`, `inside=…` and `consider=…` are kept.
    - `seesaw-pin`: its own narrow rule, not a key in the assignment rule, whose key may sit inside a word (`spinning=`, `mapping:`, `typing:`, `opinion=` would all have fired). The whole word `pin`, `pin_code`, `pincode` or `pin-code`, then 4-12 digits only. `pin=1.2.3`, `pin==1.0` and `pinned=` are kept; a 4-digit year after `pin:` is redacted.
    - `seesaw-base64-secret`: bare standard base64 that the high-entropy rule, which splits at `/`, redacted only in pieces (reproduced: fragments of a 40-character AWS-secret-shaped value survived). The regex `[A-Za-z0-9/+]{32,}={0,2}` only marks a candidate run. A locator (`_base64_windows`, the scrubber's one rule with a locator) picks the spans to redact from it: 40-character windows that start at the run's start or after a `/` and end at its end or before a `/`, so a key glued into a path or next to another token is found, and the longest `=`-padded tail that passes, tried from the run's start and after each of its last six slashes, so a directory in front of a base64 file name stays. **Narrow on purpose:** a span needs upper, lower and a digit or `+`, and entropy above 4.3 for the 40-character form or 4.0 for the padded form. It needs at most 4 slashes for the 40-character form, or `2 + len/32` for the padded one. Under 45% of its characters may sit in runs of 3+ lowercase letters (`_wordy`), and no segment may be a 2+ digit number. A window glued to more text may also have no segment that is a word (`[A-Z]?[a-z]{4,}`). Linear: one 40-character check per slash, at most seven tail checks.
      **Measured trade-off (2026-12-07):** of about 700,000 real file paths from system and developer directories, **0** lose a 40-character window (before the word checks, 1,030 did: `7/include/llvm/Support/UnicodeCharRanges`, `abstract/2018/EnumerableOwnPropertyNames`, `backup/<ULID>/chunks`, tested). Base64-named files in local log stores are redacted (they are base64; the rule cannot tell them from secrets), their directories kept. **Misses:** 0.8% of random 40-character keys (14,435 sampled) and 0.1% of random padded values fall outside the shape, for example a segment that reads as a word. Those keys are left to the high-entropy rule's pieces. The test planters draw from the covered shape only (`planted._in_covered_shape`), so the property tests are deterministic, and this miss rate is the documented limit.

    They use their own anchored allowlist (exactly `true`, `false`, `null` and similar placeholders, `$VAR`, `${VAR}`, `{{ }}`, `<…>`, `***`). gitleaks' global allowlist has an unanchored alternative, `(?i)^true|false|null$`, which matches `false` anywhere and would let `password=…false…` through (found in review).
  - **Contract checks** (tested): every id the scrubber can emit (232 since `seesaw-2`) is a valid `Redaction.rule`, so a redaction can never fail payload validation and turn into retries. No contract fixture's title, document, URL or text changes under the real scrubber, so G4's re-scrub keeps the golden pack golden.
  - **URL userinfo** is removed outright (`url-userinfo` counted), never replaced by a marker, so a URL stays parseable. It runs to the *last* `@` before `/`, `?` or `#`, as browsers (WHATWG) split it, so a password containing `@` leaves no tail and a re-scrub finds nothing more (found in review). `url.sanitize_url` (for capture) also keeps identifier-like query keys of `key=value` parts, drops their values, bare parts (`?<token>`) and the fragment. It is string-based, because `urllib` raises on malformed netlocs.
  - **Merging and idempotency.** Overlapping findings merge into one region, named after the earliest finding, then the longest, then gitleaks over `seesaw-*`, and counted once. An existing marker is copied through, but only `[REDACTED:<id>]` with an id this scrubber can emit (every rule id plus `url-userinfo`, compiled per instance): `[REDACTED:<token>]` in captured text is not a marker, and the token in it is found. A finding whose secret lies wholly inside markers is ignored; one that only overlaps a marker is clipped to the pieces outside it (each trimmed of delimiters), so a cut-off private-key block that runs into an earlier marker is still redacted around it. So re-scrubbing returns the same text and no counts; the gate re-scrubs capture's output and merges the counts (property-tested, including `token=[REDACTED:…]` and secrets placed next to markers). Both were found in review.
  - **Fail closed.** A lone surrogate raises `UnicodeEncodeError`. Exceeding the 200 ms per-call budget raises `ScrubBudgetExceeded`. The budget is checked before each rule, after the rule loop and after merging (tested with an injected clock). The target is ≤ 25 ms per 8 KiB, tested on keyword-saturated text.
  - **Cross-check** (`scripts/gitleaks_crosscheck.py`, run by pytest only when `gitleaks version` reports 8.30.1, the vendored version; other versions report rules we do not vendor. The script exits 2 without checking otherwise. CI installs gitleaks 8.30.1 in the `checks` job of `merge-checks.yaml`, checksum verified, and there the test fails rather than skips if the pinned binary is missing):
    - The corpus is the planted secrets plus samples generated from each rule's own regex. That covers the 196 rules Python's `re` can parse; the other 25 use RE2-only syntax and are covered by the compile test.
    - No character of anything the gitleaks binary reports may survive. `GitleaksScrubber.redaction_spans` exposes the merged spans `scrub` replaces, and every non-delimiter character of every occurrence of each gitleaks match must lie inside one. Checking only that the full match string was gone passed partial redactions (found in review). If userinfo removal changed the sample so the match no longer occurs, the check falls back to the output: no 6-character window of the match or secret may remain outside markers. A mutation that halves the merged redaction spans is reported (22 misses, exit 1). Halving one rule's spans (`github-pat`) is not, because other rules still cover the same tokens, so nothing leaks. Locally, with `--per-rule 10`, 2183 samples gave 919 findings across 164 rules, all checked by span, with 0 misses.
    - The corpus exists only in a temporary directory, and the tests build planted secrets from fragments at runtime, so the public repo holds no secret-shaped literals.
  - **Known limit:** two secrets glued into one token with no separator can survive. gitleaks misses them as well: no rule boundary, and the pair's entropy is under the threshold.
- **Alternatives**: `detect-secrets` (stale, plugin model heavier), `truffleHog3` (stale), `ggshield` (cloud), shelling to the `gitleaks` binary per event (process spawn cost ~tens of ms, no entropy hook; already installed for pre-commit - kept as a *CI cross-check* only). Recommendation: vendored gitleaks rules + RE2.

### 5.2 Known apps (D9, FR-026 to FR-029; built: the list in capture (A1) and `seesaw apps` (A2))

**In one line:** an `ignore` entry becomes a denylist entry when capture reads the file, so every existing denylist check covers it and there is no second check to forget.

**File.** `known-apps.toml` next to `capture.toml` in `support_dir()`, mode 600, read with the same rules (regular file, own uid, no group or other access). It is a separate file because a command writes it, while the owner edits `capture.toml` by hand. The repo is public, so the owner's list is never committed.

```toml
version = 1                 # missing means 1; any other value is an error that names it

[apps."com.example.notes"]
role = "note taking"        # 1 to 60 characters, one line
policy = "capture"          # or "ignore"
source = "owner"            # or "builtin", "model"
```

`policy` is required; `role` is optional and `source` defaults to `owner`. A bundle id is 1 to 255 letters, digits, dots, hyphens or underscores. An unknown key, policy or source is an error, and so are two ids that differ only in case, more than 1,024 apps, a file over 256 KiB and a symlink. `seesaw.privacy.known_apps` holds the parser, the read, the marker and the `KnownApps` value; it imports neither PyObjC nor NATS.

The file sits beside whichever config file capture was given (`--config`). `seesaw peek` does not read it, as it does not read `capture.toml`: it prints one frame to the owner's terminal and publishes nothing.

**Where it acts.** Only in `seesaw-capture`. The gate is the wrong place: it runs after the AX read.
- `CaptureSettings.denylist()` stays built-in plus `[denylist] extra`. The effective denylist, `CaptureSettings.effective_denylist()`, is that `.with_extra(known.ignored)`. Attach, signal, frame, trust probe, held events and crops already check it. `Denylist` strips and casefolds both sides, so an `ignore` entry matches whatever case macOS reports.
- **Precedence:** the denylist wins. An entry with `policy = "capture"` for a denylisted app changes nothing, and `seesaw apps` says so.
- **Start:** a list that never existed means no entries. A list that existed and is gone stops capture with exit 2, naming the path and how to reset. The marker is an empty `known-apps.seen` beside it, created if absent by capture after a good read and by `set` after its rename. Marker and lock are mode 600. It is not the lock file, which exists before the first write. To drop the list on purpose, delete both. If the whole support directory is lost the marker goes too; `capture.toml` is lost with it, and that case is not covered. A file that does not parse stops capture with exit 2 and the reason: a `ConfigError`, the same path as a bad `capture.toml`. launchd restarts capture only after a crash, so neither case loops. Starting without it would capture the apps the owner chose to ignore.
- **Reload:** `DenylistWatcher` polls this file too, separately, so a bad `capture.toml` never holds back a new `ignore`. A good read, at start or by reload, logs `capture_known_apps_loaded` (4048) with counts only. As for the denylist (owner decision 2026-12-10), a reload only adds: a new `ignore` applies within 2 s through `set_denylist` on the AX worker, which detaches an app already observed. Frames still waiting are dropped by the guard, and held events at flush. **Accepted gap:** until the next poll, up to 2 s, a newly ignored app can still be captured; `set` says so. Changing `ignore` to `capture` waits for a restart. A bad or missing file keeps what is in force.

**New apps (FR-028).** The first time in a run that capture publishes an event for an app with no entry, it logs `capture_new_app` (4047) with the bundle id, once per app. Bundle ids are already in this log and are not captured text. No new file is kept.

**Command.** `seesaw apps` (`src/seesaw/apps.py`), with `--config` for another `capture.toml`. Exit 2 on any error:
- `list`: entries, with a mark where the denylist overrides one;
- `new`: ids from `capture_new_app` lines in `capture.log` and its rotated files, less those with an entry now. Each id must pass the parser's id rule, or it is skipped;
- `set <bundle-id> [--role TEXT] [--policy capture|ignore]`: writes a temporary file and renames it, so capture never reads half a file. The id and role are checked by the parser's own rules first (one line, no control characters), and strings are written escaped, never pasted into a template. The new text is parsed again and must equal the intended entries before the rename. A bad value exits 2 and leaves the file unchanged. The whole read, check, write and rename holds an exclusive `flock` on `known-apps.lock` beside it, so two runs cannot drop each other's entry. An id that differs only in case from an entry updates that entry. `source` becomes `owner` when a role is given. For a denylisted id it writes the entry and says it has no effect. For a new `ignore` it says a running capture applies it within 2 s, and that events already published stay until they expire. For `ignore` to `capture` it says a restart is needed. It refuses to start a new list where one existed and is gone. It rewrites the whole file, so comments added by hand are lost, and the header says so.

**Not in this design.**
- **Sending the role to the second-opinion model. Parked 2026-12-26:** in an offline replay a role that says nothing changed about as many labels as the real one, outside Zellij (julia-eval DESIGN 9.9). If the model is swapped and this is tried again, it waits for the shadow A/B in D9, judged on the owner's marks (increment A3). The role does not enter the raw event, memo or payload; if it ever does, it is an optional field under 7.4 with a contract change. The gate asks the second opinion and may not read the list (test 14), so **A3 has no route for the role yet**. A3 starts with a design change that picks one and updates test 14 to match; it is not left to the implementer.
- **Model suggestions.** `model` is a legal source so a later suggester needs no format change. The model and its runtime are still open (note on D9).
- **`TERMINAL_BUNDLES`, `CHAT_BUNDLES` and the adapter routes** stay in code. They select behaviour that has tests, and an owner's free-text role should not switch adapters.

**Tests that must exist** (from the review of PR #88):
1. With an `ignore` entry, the adapter and the reader are never called for that id, and no observer is attached.
2. A denylisted id stays blocked when its entry says `capture`.
3. Adding `ignore` while events are held drops them at flush (issue #42's rule).
4. A bad file stops the start, and keeps the last good list while running.
5. `set` during a reload never exposes a partial file, and the file, the lock and the marker are 600 from their creation.
6. `capture_new_app` appears once per app and run, and never for a denylisted or ignored one. A frame dropped by the scrubber does not count: the app is reported at its first published event.
7. An `ignore` entry for `com.Example.Notes` blocks `com.example.notes`: the same assertions as test 1.
8. `set` with a quote, a backslash or an emoji in the role round-trips. With a newline, or a quote in the id, it exits 2 and the file's bytes do not change.
9. `version = 2` stops the start with a message naming the version; a file with no version parses as 1.
10. Two `set` runs at once for different ids leave both entries.
11. `set com.Example.Notes` on a file holding `com.example.notes` updates it: still one entry.
12. An app already observed, with a debounced frame, a queued frame and a held event, gets an `ignore` by reload: its observer is removed, and there are no further reader calls and no event.
13. At start, a file with mode 0644, a symlink, a foreign owner and a FIFO each exit 2. So do an unknown key, policy or source, and two ids differing only in case. The message names the key, never the role.
14. `seesaw.gate` never imports the known-apps module, and no `RawEvent`, memo or payload schema has a `role` field.
15. A list read on an earlier run and now absent exits 2 and names the path. With neither list nor marker, capture starts with no entries. A crash after the lock is made and before the first rename does not block a start.
16. `set --policy ignore` prints the 2 s notice. A signal after the next poll makes no reader call.
17. A log line whose id breaks the id rule is not listed by `new`.
18. An entry from `model` never changes the role of an `owner` entry, and never sets or changes any policy (FR-029). A last-writer-wins merge must fail this test. (Due with the first code that writes a `model` entry. `set` is the only writer today, and it writes for the owner.)

## 6. Window crops (degraded AX only; D5)

- API: **ScreenCaptureKit** `SCScreenshotManager.captureImage(contentFilter:configuration:)` (macOS 14.0+; PyObjC wrapper present, `hasattr` verified). Filter: `SCContentFilter(desktopIndependentWindow:)` for the focused window only; `showsCursor=false`; target size scaled so long edge <= 1600 px.
- **Rejected:** `CGWindowListCreateImage`. The installed SDK header marks it `SCREEN_CAPTURE_OBSOLETE(10.5, 14.0, 15.0)` (deprecated 14.0, obsoleted 15.0). The PyObjC symbol still exists, but depending on an obsoleted API on macOS 27 is a known future break and it triggers the same permission anyway.
- Window matching: AX focused window -> `CGWindowID` via `_AXUIElementGetWindow` -> `SCShareableContent` window with the same `windowID`. Fallback: match pid + title + frame from `CGWindowListCopyWindowInfo` (not obsoleted). `SCShareableContent` enumeration is expensive; cache 2 s.
- Encode with ImageIO (`CGImageDestination`, `public.jpeg`, quality 0.7) - no Pillow dependency. Expected 100-400 KiB; hard cap 1 MiB (re-encode at lower quality, else drop).
- **Storage:** JetStream **Object Store** `SEESAW_CROPS`. Measured: KV rejects a 2 MiB value (`MaxPayloadError`, server `max_payload` 1 MiB); Object Store stored 3 MiB in 24 chunks. Crops are written by capture directly (capture then needs no KV rights); raw event/payload/memo carry `crop_ref = "obj://SEESAW_CROPS/<ulid>.jpg"`. Bucket TTL 24 h = D8; `max_bytes` 512 MiB.
- `crops.enabled` (R1, user opt-in/out) **defaults to `false`** (fail closed) until the owner sets the default; `seesaw doctor` shows it.
- Rate limit 1 crop / 5 s / app; never when crops are disabled, secure input is on, secure element focused, denylisted, private window, or permission absent. Thread E re-checks these immediately before capture.
- Permission UX **[unverified]**: ScreenCaptureKit users on recent macOS get periodic re-consent prompts for Screen Recording; the exact cadence on macOS 27 was not measured. Design response: detect failure (`SCShareableContent` error / empty content), disable crops, publish `permission_missing` once, keep text capture. Measure in PLAN E1.
- **Privacy gap (F1):** scrubbing cannot cover pixels. See "Findings that challenge decisions".

**Crops as built (K8, 2026-12-09; `src/seesaw/capture/crops.py`, `pyobjc_crops.py`, `runtime.py`, `src/seesaw/nats/cropstore.py`). Live crop passed 2026-12-10. `crops.enabled` ships `false` and stays so until E1.**
- **K8 decisions (owner-approved 2026-12-10, provisional: revisit with data once the software runs, with a red team).** (1) No crops for the `browser` and `safari` adapters until E1 (`browser_unverified`). (2) The app is re-extracted fresh before each crop (`window_changed`). (3) Requests older than 3 s are dropped; the crop queue holds 4. (4) The rate slot is spent on each attempt, not only on success. (5) Losing Screen Recording disables crops until restart (`permission_missing`, one `HealthSignal` for K9). (6) Window-match fallback: the pid's only on-screen window; with two or more, no crop. (7) JPEG ladder: quality 0.7, 0.55, 0.4 at a long edge of 1600, 1200, 800 px. (8) `CropConfig(enabled=False, min_interval_s=5.0)`. (9) Section 15 F1's "default open" is superseded. Review nits #31, #32 and #33 are fixed (v1.42, v1.43).
- **Who asks (the service seam).** `CaptureService(crops=...)` takes a `CropSink` (`ports.CropSink = CropRequest -> None`). It is called only on the success path of `step()`, after the text event is in the outbox, and only when the frame's health is `degraded` or `empty` (AC4.1 (a)). So a frame dropped for any reason never asks: `secure_input`, `secure_field`, `denylist`, `private_window`, `unsupported_browser`, `ax_timeout`/`ax_budget`/`ax_error`, `quarantined`, `permission_missing`, `scrub_error`, `extract_error`, `no_extraction` (one test each). A sink that raises counts `crop_request_error` and never touches the text event. Without a sink there is no crop path (peek has none). With `window_of` (issue #43; wired only when crops are enabled, so crops off costs the text path nothing), a frame that will ask resolves the focused window's `CGWindowID` in the same frame, after the guard after the extraction and the private drops (PR #51 review). The lookup reads no content, and its `CGWindowListCopyWindowInfo` call has no AX messaging timeout and is not on the frame's budget: before the guard, a slow one could starve the guard's reserve, so the guard answered `TIMED_OUT` (secure) and the text event was dropped. After the guard, a spent deadline only means no id, so no crop. An unresolved window or a timed-out read gives `window_id = None` (so no crop); a locator that raises counts `crop_request_error`, and the text event is untouched.
- **`CropRequest`** is metadata plus the queued text event: pid, bundle id, adapter id, health, `private`, the extraction's unscrubbed title (memory only, never logged; a second check that the focus is still on the same window), the window's `CGWindowID` (`window_id`, the identity, issue #43), the text event's id and its scrubbed bytes, and the request time.
- **Thread E, `CropService` + `runtime.CropWorker` (thread `crop`).** `request` (worker) is a bounded drop-oldest push (4, `crop_queue_overflow`) plus an `Event`. Disabled, or a Screen Recording grant already known to be missing, is counted and not queued. `run_once` (crop thread) takes one request and re-checks every AC4.1 condition at capture time, cheapest first; each has its own counter `crop_<reason>`:
  - (g) `crops.enabled` → `disabled` (at request time too; a reload after queueing is honoured);
  - (a) the request's health → `not_degraded`;
  - (h) a private request → `private_window`; the `browser`, `safari` or `generic-web` adapter → `browser_unverified` (K4 owner decision 10, provisional: no browser crops until E1 verifies the private markers; issue #44: `generic-web` has no private-window check at all, and an override can route a browser-like app to it);
  - older than 3 s → `stale`;
  - (b) the service's **current** denylist (a getter, so a hot reload applies to queued requests) → `denylist`;
  - (e) `CGPreflightScreenCaptureAccess()` → `permission_missing`;
  - (f) one attempt per bundle id per `min_interval_s` (5 s) → `rate_limited`;
  - (c) secure input → `secure_input`;
  - (d) the secure-field guard, on a fresh AX frame → `secure_field`;
  - a fresh extraction by the app's adapter on that frame: `private` or `unsupported_browser` → `private_window` (h); health not `degraded`/`empty` → `not_degraded` (a); a different window title → `window_changed`; an adapter that raises → `extract_error`;
  - the window match → `no_window` if not certain or if the request has no `window_id`; a different id from the request's → `window_changed` (issue #43: a title is no identity, since degraded windows often have none and two windows of one app can share one);
  - then the rate slot is spent (so a failing capture is not hammered), the capture runs (`capture_timeout`, `capture_error`, `no_window` if ScreenCaptureKit has no such window for that pid), and **(b), (c), (d) and (e) are checked again** on a fresh frame with the closing reserve, because the capture can take 1.5 s. On that fresh frame the window is checked again too (issue #43), in DESIGN 5's order and with a fresh reader for each AX use (a reader's node budget is its own): the secure field first (`secure_field`), then a fresh extraction that must not be `private` or `unsupported_browser` (`private_window`; an adapter that raises → `extract_error`), and the focused window must still have the request's id (`window_changed`, or `no_window`). If any is up the image is dropped before it is encoded.
  - A guard that raises is up (fail closed) and also counts `crop_guard_error`; a raising preflight suppresses that request as `guard_error` but is not a missing grant (issue #33): crops stay on and no `permission_missing` goes out. Shareable content that is `None` with no error is a capture error, not a missing grant (issue #31). Any other exception is `crop_error`. Log events 4021-4026 carry pids, bundle ids, reasons, ids, sizes and error type names only.
- **Encoding (AC4.2).** Quality 0.7, 0.55, 0.4 at a long edge of 1600 px, then the same at 1200 and 800, until the JPEG is ≤ 1 MiB, else `too_large`. An encoder answer wider than the edge asked for is `too_large` too (fail closed). Measured with the real encoder on 3200×2000 random noise (JPEG's worst case): 0.7 is over 1 MiB, 0.55 gives about 800 KB at 1600×1000.
- **The visual event** (`build_visual_event`) is the text event's scrubbed JSON with its own ULID and time, `event_type` `visual`, `text: null`, `crop_ref` `obj://SEESAW_CROPS/<own id>.jpg` and `related_id` = the text event's id, validated against `RawEvent`. No new AX read goes into it. The text event keeps `crop_ref: null`.
- **Flush (asyncio thread).** `AsyncBridge(crops=..., store=...)` flushes text events first, then each crop: the Object Store put must succeed before the visual event is published, so the gate never sees a `crop_ref` that does not exist; a failed put publishes nothing (`crop_store_error`); a failed publish counts `crop_publish_error`. Each held crop is checked against the live denylist again before its put (issue #42): a crop of a now-denylisted app is dropped (`crop_denylist`; a read that raises is up and also counts `crop_guard_error`). A crop whose put was acked before the reload is not published, but stays in the Object Store until its TTL, since the store port has no delete.
- **AC4.3.** A preflight that says no, or a capture that answers `SCStreamErrorUserDeclined` (-3801), turns crops off for the life of the process (`CropService.permission_missing`), logs event 4024 once, and queues one `HealthSignal("permission_missing", "screen_recording")` for K9's heartbeat (`take_health_signals()`). The counter is `crop_permission_missing`, not `permission_missing`, which already means the Accessibility grant. Text capture is not touched. *Provisional:* no re-enable without a restart (macOS asks for one after a Screen Recording grant anyway, and the preflight may be stale in a running process, as `AXIsProcessTrusted()` is).
- **Real adapters (`pyobjc_crops.py`, imported lazily; the lazy-import test now covers `crops` and `pyobjc_crops` and forbids `ScreenCaptureKit`).**
  - `screen_recording_granted()`: `CGPreflightScreenCaptureAccess()`. `CGRequestScreenCaptureAccess` is never called.
  - `AxWindowLocator`: the AX focused window's ref → `_AXUIElementGetWindow` through ctypes (`raw.__c_void_p__()`, verified live on a private TextEdit: the id equals `kCGWindowNumber`). The id must be one of the pid's on-screen, layer-0 windows from `CGWindowListCopyWindowInfo`. Without the SPI, or when it fails, the fallback takes the pid's only such window; none or several is no match. Titles are not used (`kCGWindowName` needs the grant). *Provisional.*
  - `SCKWindowCapture`: `SCShareableContent` (on-screen windows, cached 2 s; called only after the preflight said granted, since enumerating without the grant can prompt) → the `SCWindow` with that id, which must belong to the same pid → `SCContentFilter(desktopIndependentWindow:)` (never a display) → `SCStreamConfiguration` sized in pixels (`pointPixelScale`) to a long edge ≤ 1600, `showsCursor` false → `SCScreenshotManager.captureImage`. The completion (Thread D) is waited for at most 1.5 s in all; a late one is dropped. -3801 raises `ScreenRecordingDenied`.
  - `ImageIOJpeg`: `CGImageDestination` `public.jpeg`, `kCGImageDestinationLossyCompressionQuality`, and `kCGImageDestinationImageMaxPixelSize` only for an image larger than the edge (found in test: ImageIO scales a smaller one **up** to it). Width and height are read back from the JPEG's SOF header (`seesaw.gate.jpeg`).
  - `ObjectStoreCropStore` (`seesaw.nats.cropstore`): `object_store(SEESAW_CROPS).put(<id>.jpg)` as `seesaw-capture`; the 24 h TTL is the provisioned bucket's (D8). Capture never creates the bucket.
- **Dependencies.** `pyobjc-framework-screencapturekit>=13.1,<14` (pulls in `-coremedia` 13.1) and `pyobjc-framework-quartz>=13.1,<14` (already installed through `-applicationservices`, now declared because it is imported directly), both `sys_platform == 'darwin'`, all MIT (read from the installed metadata).
- **Config.** `CropConfig(enabled=False, min_interval_s=5.0)`, and `CaptureConfig.crops` carries it for K9 to load. The other limits (`CropLimits`: 1600 px, 1 MiB, the quality and edge ladder, queue 4, outbox 8, 3 s staleness) are fixed, not owner config.
- **Tests.**
  - `tests/capture/test_crops.py` (51): one test per AC4.1 negative condition and per suppression reason, each asserting **zero calls on the capture port** (no pixels entered the process), not only that nothing was published; (c) and (d) turning on during the capture discard the image before encoding; AC4.3 once and no re-enable; the rate limit per app and the slot spent by a failed capture; the encoding ladder; queue overflow; put-before-publish and a failed put; no title or pixels in any log record; and the Hypothesis property "no crop unless (a)-(h) all hold" (300 examples plus the all-allowed one), drawing each condition, the browser adapter, the window match and a raising guard.
  - `test_crop_requests.py` (19): the service seam above.
  - `test_crop_runtime.py` (3, real threads): **the PLAN's K8 review test.** Degraded Ghostty and Chrome focus frames are interleaved 300 ms apart while a fake capture takes 1.5 s on the `crop` thread; both Chrome events are published within 200 + 400 ms of their signals, before the capture returns; the crop then arrives as one visual event with `related_id` = the first Ghostty text event (the second Ghostty request is rate limited); with the default config the capture port is never called; the capture runs on the `crop` thread.
  - `test_pyobjc_crops.py` (22): the locator's rules on fakes; the ScreenCaptureKit wrapper on a fake namespace (only the matching window of the same pid, sized in pixels, never scaled up, no cursor, -3801, other errors, a timeout and a late completion); on a Mac the preflight answers a bool, and the real encoder caps the edge, never upscales, and fits noise under 1 MiB through the crop policy.
  - `tests/integration/test_crop_store.py` (ephemeral nats-server): as `seesaw-capture`, `flush` through the real store and a JetStream publisher; the crop reads back with direct gets, the gate's `ObjectStoreCrops` describes it as 1600×1000 with the right size, the bucket's `max_age` is 24 h, the visual event names it, and there is no permission violation. Without the bucket the put fails and no visual event is published.
  - `test_crop_live.py` (`ax_live`, plus `SEESAW_LIVE_CROP=1`, skipped without Screen Recording): the owner's live crop, below.
- **Mutation checks** (`PYTHONDONTWRITEBYTECODE=1`, `__pycache__` cleared before each, no pytest cache, one mutant at a time). 31, all killed: (a) the request's health, the capture-time health, the service asking for healthy frames; (b) the denylist check, and the denylist read once and cached (first survived; killed by "read again for every crop"); (c) and (d) before and after the capture (4); (e) the preflight, a denied capture not disabling crops, and the health signal not once (first survived: the flag already stops a second call; killed by a direct test); (f) the rate limit, the slot not spent, one limit for all apps; (g) at request time and at capture time; (h) a private request, the browser adapters, the extraction's `private`, its `unsupported_browser`; the window-changed, no-window and stale checks; a raising guard or preflight read as down; the size and edge caps; a failed put still publishing; the service asking before the outbox push; a sink error escaping.
- **Verified by the agent, read-only (no capture):** the SPI window id on a private TextEdit, and `scripts/k8_crop.py`'s default-config half on a private TextEdit: an empty document's frame is `degraded`, the request counts `crop_disabled`, and the capture port is never called.
- **Live crop, passed 2026-12-10** (Screen Recording granted to Ghostty): `uv run python scripts/k8_crop.py` and `SEESAW_LIVE_CROP=1 uv run pytest --ax-live -m ax_live -k crop -s` both PASS. The default config makes 0 capture calls (`crop_disabled`). With `enabled=True` there is one crop of the TextEdit window, matched by `_AXUIElementGetWindow` even with a second, restored TextEdit window on screen: about 45 KB, 1284x828, quality 0.7, captured in about 130 ms. It produced one visual event whose `related_id` is the text event. The JPEG was inspected and shows only the empty probe window.
  - **Harness fix.** Both checks activate TextEdit (`bring_to_front`) and wait until its focused window is at least 200 pt on each side. A window opened with `open -g` that was never shown (~110x113 pt) gets ScreenCaptureKit -3811 under the window and the display filters alike, while other apps' windows capture. In the daemon a crop follows a real activation, so no code change is needed. Such a window would count `crop_capture_error`, not `crop_permission_missing`, so it cannot disable crops. `NSWorkspace.frontmostApplication` and `isActive` are not used: without a main loop they are cached and go stale.
  - **First attempt, 2026-12-09.** Every capture failed with -3811, including display filters and Apple's `screencapture -l`, though the preflight said granted. The failure cleared after a reboot; the cause is not confirmed. If it recurs, the system side is suspect (WindowServer or replayd), not SeeSaw.
  - **Note for K9.** In a bare Python process, `SCContentFilter.contentRect()` and `SCDisplay.frame()` abort on `CGS_REQUIRE_INIT` unless `NSApplication.sharedApplication()` runs first. The K6 run-loop thread already does this; K9's startup must keep it before any crop.
- **Not done here:** heartbeats and publishing the health signal, config loading and the real JetStream publisher (K9); live suppression on real apps and the default for `crops.enabled` (E1). `build_live` does not wire crops yet; K9 passes the `CropService` and the store.

## 7. Contracts (versioned)

Authoritative artifacts: JSON Schemas (draft 2020-12), golden fixtures, Pydantic models validated
against them in CI. The strict producer schemas in `src/seesaw/contracts/schemas/` are the source of truth;
the open consumer schemas in `contracts/` are generated from them (`uv run python -m seesaw.contracts contracts`)
and a test fails on drift. ULID pattern: `^[0-7][0-9A-HJKMNP-TV-Z]{25}$` (the example ids below are
illustrative and not valid ULIDs; the fixtures use real ones). Identifiers: `seesaw.raw/1`, `seesaw.payload/1`, `seesaw.memo/1`. All timestamps integer
Unix **milliseconds** UTC (`ts_ms`). IDs are ULIDs (26 chars, time-sortable); the same ULID keys raw event,
KV payload, crop, memo, `Nats-Msg-Id`.

### 7.1 Raw event (capture -> gate) `seesaw.raw/1`

Subject `seesaw.raw.v1.<event_type>`; `event_type` in {`focus`, `selection`, `content`, `visual`}.

```json
{ "schema": "seesaw.raw/1", "id": "01JEXAMPLE0000000000000000", "ts_ms": 1764668400123,
  "event_type": "content",
  "app": { "bundle_id": "com.mitchellh.ghostty", "name": "Ghostty", "pid": 4242 },
  "window": { "title": "npm test", "document": null, "url": null, "private": false },
  "adapter": { "id": "terminal", "version": "1.0.0" },
  "text": { "value": "FAIL src/auth.test.ts ...", "source": "terminal_tail", "truncated": true, "chars": 1830 },
  "ax": { "health": "ok", "reasons": [], "elapsed_ms": 61, "nodes_visited": 14 },
  "crop_ref": null,
  "privacy": { "secure_input": false, "redactions": [ { "rule": "github-pat", "count": 1 } ],
               "scrubber": "gitleaks-8.30.1+seesaw-2" },
  "capture": { "version": "0.1.0", "debounced_from": 3 } }
```

`text` may be null (only title/URL known, or crop-only). `window.private=true` events are never published (field exists for gate defence).

### 7.2 Payload (gate -> KV `ax_contexts/<ulid>`) `seesaw.payload/1`

Value is UTF-8 JSON <= 64 KiB (well under the 1 MiB KV limit; gate truncates excerpt further if needed).

```json
{ "schema": "seesaw.payload/1", "id": "01JEXAMPLE0000000000000000", "ts_ms": 1764668400123,
  "event_type": "content",
  "source": { "app": "Ghostty", "bundle_id": "com.mitchellh.ghostty", "adapter": "terminal@1.0.0" },
  "window": { "title": "npm test", "document": null, "url": null },
  "content": { "text": "FAIL src/auth.test.ts ...", "text_source": "terminal_tail", "truncated": true, "word_count": 212 },
  "crop": null,
  "classification": { "label": "error_output", "confidence": 0.94, "method": "heuristic-v1",
                      "scores": { "error_output": 0.94, "code": 0.03, "prose": 0.02, "other": 0.01 } },
  "gate": { "decision": "publish", "aggregate_count": 1, "decision_ms": 3 },
  "privacy": { "redactions": [ { "rule": "github-pat", "count": 1 } ], "scrubber": "gitleaks-8.30.1+seesaw-2" },
  "lineage": { "raw_stream": "SEESAW_RAW", "raw_seq": 1821, "raw_id": "01JEXAMPLE0000000000000000", "related_id": null },
  "expires_at_ms": 1764754800123 }
```

`crop` when present: `{ "ref": "obj://SEESAW_CROPS/<ulid>.jpg", "mime": "image/jpeg", "width": 1600, "height": 900, "bytes": 212345 }`.

`second_opinion` (optional, absent rather than null; additive within `/1`) is what a second model answered where the rules were unsure, also when the labels agree: `{ "label": "form_or_chat", "confidence": 0.81, "method": "ggml-org/Julia-1-GGUF@0123456789ab", "scores": { ... }, "decision_ms": 9 }`. Only the gate's `on` mode adds it (julia-eval DESIGN 9.2).

### 7.3 Memo (gate -> consumers) `seesaw.memo/1`

Subject `seesaw.memo.v1.<event_type>.<app_slug>` (`app_slug` = last bundle-id token, lowercase `[a-z0-9-]`, else `unknown`). Core-NATS consumers can filter by wildcard; JetStream stream `SEESAW_MEMOS` retains 24 h.

```json
{ "schema": "seesaw.memo/1", "id": "01JEXAMPLE0000000000000000", "ts_ms": 1764668400456,
  "event_type": "content", "app": "Ghostty", "bundle_id": "com.mitchellh.ghostty",
  "classification": "error_output", "confidence": 0.94,
  "preview": "FAIL src/auth.test.ts Expected 200 received 500",
  "aggregate_count": 1, "has_crop": false, "related_id": null,
  "payload_ref": "ax_contexts/01JEXAMPLE0000000000000000", "payload_bytes": 2310,
  "expires_at_ms": 1764754800123,
  "gate": { "method": "heuristic-v1", "decision": "publish" } }
```

Field rules: `preview` <= 160 chars, already scrubbed, may be null; `related_id` (optional, nullable ULID string) mirrors the payload's `lineage.related_id` and is non-null only on `visual` memos (additive within `/1`, see 7.4); `alt_classification` (optional, absent rather than null; additive within `/1`) is a second model's label, present only when it differs from `classification`; `confidence` in [0,1]; `payload_ref` = `<bucket>/<key>` (consumers use KV get on bucket `ax_contexts`); `classification` enum below; `event_type` enum above.

Classification labels v1 (known values; extensible within `/1`, see 7.4): `error_output`, `code`, `terminal_output`, `web_page`, `prose`, `form_or_chat`, `visual_only`, `other`.

### 7.4 Versioning policy
- Major in the `schema` string and in the subject token (`v1`). Consumers must ignore unknown fields and treat unknown `classification`/`text_source`/`health` values as `other`. An unknown `event_type` (also a subject token) is logged and skipped by consumers, never treated as an error.
- **Two schema flavours.** The consumer-facing schemas published in `contracts/` are **open**: `additionalProperties: true` on every object, and extensible enums expressed as `{"anyOf":[{"enum":[...known]},{"type":"string"}]}`. A separate strict *producer* schema (closed objects and enums) is used only by SeeSaw's own tests; producer strictness also lives in the Pydantic models. This is what makes additive changes non-breaking for ypka.
- Additive optional fields: allowed within the major. Removing/renaming/retyping, or changing semantics of a field: new major, published on `...v2...` subjects in parallel for >= 30 days.
- Schemas are the source of truth; the models are tested against them, and `contracts/fixtures` are published as the contract-test pack for ypka.
- Expired payload: a KV get returns not-found; this is a normal outcome (D8).
- `related_id` (memo top-level and payload `lineage.related_id`, always equal), when non-null, always names a **published** memo/payload id (never a dropped raw event), so a not-found on it means expiry, not a broken link.

### 7.5 Consumer hand-off as built (H1)

The pack for ypka is `contracts/`: the open schemas, the fixtures, `README.md` (subjects and
permissions, the consumer policy, and the expiry, ack, redelivery and shutdown rules), and
`consumer/sample_consumer.py`. Nothing was copied into `../ypka`, which has no code yet;
copying the pack is an owner decision.

- **Sample consumer** (nats-py only, no `seesaw` import, so it can be copied as is). It
  restates the names it needs (user, inbox prefix, `JS.SEESAW.API`, stream, durable, bucket)
  and the v1 policy. `tests/contract/test_sample_consumer.py` checks them against
  `accounts.CONSUMER`, `TOPOLOGY` and `seesaw.contracts.policy` on every fixture. It also checks
  that the module imports only the standard library and `nats`, and that the README's
  permissions table equals the consumer's permission set.
- **Hydrate.** A KV get on `payload_ref`; a `payload_ref` that is malformed or names another
  bucket is refused. `expires_at_ms` comes from the memo, and the payload carries the same
  value. The statuses:
  - `ok`: the payload was found. It is used even after `expires_at_ms`, since the KV TTL runs
    from the gate's put, slightly after capture.
  - `expired`: not found, at or after `expires_at_ms`.
  - `missing`: not found before `expires_at_ms`. This means early eviction (the bucket's
    512 MiB discard-old) or a deletion.

  nats-py raises `KeyNotFoundError` for an absent key and `KeyDeletedError` for a deleted one,
  both `NotFoundError`; both are caught.
- **Settling** (`process`), one outcome per delivery:
  - skipped (another major, or an unknown `event_type`): ack;
  - poison (not a JSON object, or no usable `payload_ref`): term;
  - handled, whatever the payload status: `ack_sync`;
  - the KV read or the handler raises: nak with 5 s;
  - the same on delivery `max_deliver` (5): term, logged as lost.

  Unknown labels read as `other`. The handler must be idempotent on the memo id. A
  non-integer `expires_at_ms`, including a boolean (Python's `bool` is an `int`), is poison.
- **Ack deadline** (review round 1). `ack_wait` starts for every memo of a batch when the
  fetch returns. A memo whose deadline lapses while it waits is redelivered on the next
  pull, possibly to another worker on the same durable, and the lapse uses one of its 5
  deliveries.
  - `run` fetches `DEFAULT_BATCH` = 4 at a time. Before each memo is handled, it sends
    `in_progress` to that memo and every one waiting behind it, so a batch only has to
    beat one handler's time.
  - `Hydrated.progress` is the delivery's `in_progress`, for a handler whose own work may
    outlast 30 s.
  - Tested with a second worker polling the same durable while the first handles a batch
    slowly (2 s `ack_wait`, 4 memos, 1.2-3 s each). Without the refresh, the second worker
    receives a memo with `num_delivered` 2; with it, nothing.
- **Crops** are read with the same direct-get algorithm as `seesaw.nats.objstore.read_object`
  (meta last-by-subject, chunks next-by-subject, size and SHA-256 checked, 16 MiB cap). The
  round trip checks that both readers return the same bytes. `tests/integration/test_objstore.py`
  runs every read case against both readers (review round 1): missing or deleted objects,
  small and empty ones, size, digest and malformed-digest mismatches, an object over the cap,
  chunks beyond the declared size, an overwritten object, chunks expiring mid-read (None),
  bad references, and no consumer created.
- **Shutdown**: flush, then close; never `drain()` (section 8, "Gate service as built").
- **Round trip** (`tests/integration/test_h1_handoff.py`, ephemeral nats-server):
  - The setup is `provision`, the real gate (nats-py adapters, heuristic model, scrubber,
    `GateRunner`, scaled timing), and a text event plus a related crop event published as
    `seesaw-capture`.
  - The sample's own `connect`/`open_memos`/`run` receive both memos as `seesaw-consumer`.
    They hydrate each payload with `expires_at_ms` == capture time + 24 h on the memo and the
    payload, and read the crop. Both memos are acked (ypka's durable: 0 pending, 0
    ack-pending), with no permission violations.
  - A 2 s payload TTL gives a real eviction: a fresh event reads `missing`, a day-old one
    `expired`, and both are acked. A deleted key and an absent key read as not found.
  - A nak'd memo and one left unsettled after `in_progress` both come back with
    `num_delivered` 2. A poison message is terminated and does not come back.

## 8. Gate and the Julia-shaped decision interface

Defined by the gate's pipeline (consumer-set interface), deliberately mirroring Julia 1's native API (state + typed
questions -> answers with probabilities) so a model backend is a drop-in:

```python
class Question(TypedDict): type: Literal["choice","score","noul"]; instructions: str; criteria: ...
class DecisionModel(Protocol):
    def decide(self, state: GateState, questions: Mapping[str, Question]) -> Mapping[str, Answer]
    # Answer: {"choice": id, "probabilities": {...}, "confidence": float} / score / noul probability
```

The gate asks three questions per event: `disposition` (choice: `publish|aggregate|drop`), `label` (choice over the classification set), `actionable` (noul). `HeuristicDecisionModel` answers them with rules and returns the same shape (probabilities from rule weights). A `JuliaDecisionModel` (HTTP to a `llama-server` `/v1/systemone` sidecar) is a later, separate increment and must beat the heuristic on the owner-labelled evaluation set (PLAN J1) before replacing it.

**`visual` events (crops):** never dropped as low-information, never deduped against text events, and never aggregated into (or replacing) a text event. Each publishes its own memo labelled `visual_only` with `has_crop: true`, and its payload carries `lineage.related_id`. The gate **resolves** the raw `related_id` before publishing, through an in-memory **disposition map** keyed by raw event id:
- Entry states: `pending(bucket)` while the text event sits in an open aggregation bucket; then exactly one **terminal** state: `published(memo_id)` (published itself, deduped into an earlier memo, or flushed as part of an aggregate, whose memo id is the id of the bucket's latest event), or `dropped`. Only a terminal state resolves `related_id`.
- If V refers to a `pending` entry, V is **parked** (left unacked; the gate keeps consuming, within `max_ack_pending` 64) until that bucket flushes, then resolved to the flushed memo id. Because buckets are fixed windows (see Heuristic v1), a bucket closes at most 5 s after its first event, so the wait is capped at 6 s (window + 1 s); on timeout `related_id` is `null`.
- `dropped`, unknown (e.g. after a gate restart) or evicted ids resolve to `null`.
- Bounds: entry TTL 60 s (dedupe 30 s + crop-latency margin) and at most 4096 entries, evicting the oldest first.

`related_id` appears in both the payload (`lineage.related_id`) and the memo (top-level `related_id`), always with the same value (see the idempotence rule in the flow below). Volume is bounded upstream by the capture crop rate limit (1 per 5 s per app), not by gate dedupe. The raw event field `related_id` (optional, nullable) is an additive change within `seesaw.raw/1` (§7.4).

**Heuristic v1 (non-`visual` events):** drop if no text and no URL/document/title delta, or text < 12 chars after trimming, or the window title is empty and text unchanged; dedupe on SHA-256 of (bundle, title, url, text) for 30 s; aggregate: events for the same (bundle, window) collapse to the latest with `aggregate_count` in a **fixed** window: the bucket opens on its first event and closes 5 s later, whatever arrives meanwhile (not sliding, so memo latency is bounded at 5 s and a steady burst yields at most one memo per 5 s); the next event opens a new bucket; labels by rules: terminal + error regexes (`error|Traceback|FAIL|panic|exception|exit code [1-9]`) -> `error_output`; terminal otherwise `terminal_output`; document/title extension or code-like punctuation density -> `code`; browser -> `web_page` (or `form_or_chat` for known chat hosts via config); crop only -> `visual_only`; else `prose`/`other`. Confidence = rule strength (0.5-0.95). Flow per message: validate schema -> re-scrub -> decide -> (publish) KV put with key=id (create-or-ignore -> idempotent) -> memo publish with `Nats-Msg-Id=id` -> ack raw. **Resolution is idempotent per id:** if the KV create reports that the key already exists (a redelivery after a failed memo publish), the memo is built from the **stored** payload (including `lineage.related_id`), never from a fresh decision, so a redelivery after a restart or map expiry cannot make memo and payload disagree. Failure before memo publish -> nak with delay; max_deliver 5 then drop with counter.

**Gate core as built (G1, `src/seesaw/gate/`).** The gate defines its ports (`ports.py`): `Delivery` (data, stream seq, delivery count; ack/nak/term), `PayloadStore` (get, create-if-absent), `MemoPublisher` (publish with `Nats-Msg-Id`), `Scrubber`, `CropInspector` and `Clock`. Its `DecisionModel` port is decision-level: `decide(event, now) -> Publish | Drop | Hold` and `tick(now) -> [Release]`; the Julia-shaped questions above sit behind it (G2). Refinements to the flow:
- **Stored payload first.** The gate looks up `ax_contexts/<id>` *before* re-scrubbing and deciding. If the payload exists (redelivery after a failed memo publish or a lost ack), the memo is rebuilt from the stored bytes, published and the raw acked; the model is not consulted again. Otherwise a stateful model would dedupe the redelivered event against itself and drop it, leaving a payload with no memo. If `create` finds the key anyway (a racing writer), the stored payload wins.
- **The memo is built only from payload bytes** (`memo_from_payload`), on first delivery and on redelivery, so memo and payload cannot disagree. Memo `ts_ms` is the publish time; payload `expires_at_ms` is the raw `ts_ms` + 24 h; `payload_bytes` is the length of the compact UTF-8 JSON; `preview` is the content text with whitespace collapsed, cut at the last word boundary within 160 chars (null without text). The C1 fixture pack is the gate's golden output.
- **Hold and release.** The gate owns every ack. `Hold` leaves the delivery unacked (aggregation buckets, parked `visual` events); a redelivery of a held event replaces its handle without a new decision. A `Release` names the winner and every held id: the gate stores the winner's payload, publishes its memo, then acks all of them. If storing fails it acks none and retries each (nak, or terminate on the last delivery). If storing succeeded but the memo publish fails, it acks the non-winners and retries only the winner, whose redelivery republishes from the stored payload (which carries `aggregate_count`); retrying the non-winners would decide them again and publish a second memo for the same burst. A failing model `tick` is counted (`tick_error`) and held events stay held. Re-scrubbed window fields are clamped to their limits (title/document 1024, URL 2048) after redaction, so a longer marker is not mistaken for a scrub failure. Holding instead of acking means a gate crash loses no aggregate: the server redelivers. After a restart a bucket can re-form with a different latest event, so an aggregate's memo id can differ from the one a crashed gate would have used (G4).
- **Settling:** invalid JSON or schema -> `term` + `poison`; `window.private` -> ack + `drop_private_window`; re-scrub error -> ack + `scrub_failure`; model `Drop(reason)` -> ack + `drop_<reason>`; a `visual` event whose crop no longer exists -> ack + `drop_crop_missing`; any other failure -> nak 2 s + `retry`, or `term` + `drop_max_deliver` on delivery 5; a failed ack/nak/term itself -> `settle_error` (never raised; the server redelivers, and a stored payload is republished rather than re-decided); a held event redelivered (its hold outlived `ack_wait`) -> `held_redelivered`. Log fields carry ids, counts and exception type names only. `handle` and `tick` run from one task, one call at a time: two in-flight deliveries of one id would both reach `decide`. Known gap for G4: if the ack of a non-winner in an aggregate is lost, its redelivery has no stored payload and is decided again, so it can yield an extra memo (same family as buckets re-forming after a restart).
- **Crop metadata.** The raw event carries only `crop_ref`, but the payload's `crop` needs mime, size and dimensions, so the gate asks a `CropInspector`; G4 implements it on the Object Store (object meta and the JPEG header).

**Heuristic model as built (G2, `src/seesaw/gate/{questions,heuristic,model}.py`).**
- **Two layers.** `DispositionModel` implements the G1 port and owns all state. For each event it builds a `GateState` (the event plus `duplicate`, `window_changed`, `text_changed`) and asks an `Answerer` the three `QUESTIONS` (`disposition`, `label`, `actionable`); answers have Julia's shape (choice, per-option probabilities, confidence). `HeuristicAnswerer` is pure: rules only, no clock, no state. A Julia answerer (J1) would render the same state as text and ask the same questions. `actionable` has no contract field yet; it is scored in the labelled report only.
- **Time** comes only from the `now_ms` the gate passes to `decide`/`tick`; hashing is SHA-256; releases are ordered by bucket creation. Same inputs give the same releases.
- **Bucket key** `(bundle_id, pid, window title)`: a title change starts a new bucket. Last-seen state for the "no delta" rules is kept per `(bundle_id, pid)`.
  - **Terminal title spinners** (issue #61). For terminals, the title in the bucket key, the dedupe hash and the "no delta" rule has its leading spinner glyph and the space after it removed (`SPINNER_RE`: Braille dots, `◐◑◒◓`, `·✢✳✶✻✽`). Otherwise each spinner frame was a new window. The event and the memo keep the title as captured, so the memo shows the winner's glyph. `🔔` is kept, because it asks for attention. A glyph with no words after it, or not at the start, is part of the title. Over the 24 h to 2026-12-26 Ghostty made 814 of 1,422 memos, and 368 of its title changes were glyph only; replaying those payloads through 5 s windows and the 30 s dedupe gave 641 memos against 778. The rest are real changes of the text on screen. Capture still sends each change as a raw event.
- **Rule order.** A visual event is always published, whatever the answerer says. A text event is checked as follows:
  1. A **duplicate** of a kept event is dropped as `duplicate`. Dedupe hashes (bundle, title, url, text), holds for 30 s from the first sighting and is not refreshed. This reason wins even when the repeat is also low-information (AC1.4).
  2. It is dropped as `low_info` if it has no text and no title, document or URL change, or its text is under 12 chars after trimming, or its title is empty and its text is unchanged.
  3. Otherwise it joins its bucket (`Hold`). An `aggregate` answer always does this; a `publish` answer (unused by the heuristic, available to J1) publishes it at once.
- **A redelivered id the model already knows** (pending or published) skips the drop rules and rejoins a bucket. Only a failed store leads to such a redelivery, because the gate finds any stored payload first. Without this it would be dropped as a duplicate of itself.
  - A member of a failed release rejoins a **pinned** bucket, keyed by the winner that release promised. Fresh events can't join it, and the promised winner wins again, whatever order the redeliveries arrive in.
  - This matters because a `visual` event decided in the gap may already name that winner.
- **Releases.** The winner is the bucket's latest event and `aggregate_count` is the number of held ids. The classification is the winner's. A dropped duplicate never appears in `held_ids`. A parked `visual` event gets its own release (count 1) once its related entry is terminal, or with `related_id: null` after 6 s.
- **Disposition map** entries are `pending`, `published(memo id)`, `dropped` or `alias(raw id)` for a duplicate. An alias resolves through the original to its bucket's winner, and never through a second alias. A `related_id` therefore never names a dropped or non-winning raw id. The map is bounded at 4096 entries and 60 s; dedupe at 4096 entries and 30 s; last-seen at 1024 app processes (LRU).
- **URLs** that `urlsplit` rejects are treated as having no host and no path. Two examples are a scrubbed `https://[REDACTED:rule]@host/` and a lone `[`. A redaction must not turn into retries and a `drop_max_deliver`.
- **Labels**, in order:
  1. Terminal (adapter `terminal` or a known terminal bundle): `error_output` if the error regex matches, else `terminal_output`.
  2. A code-file extension on the document or on the title gives `code`. For browsers the title is not checked, since a page title such as "Next.js docs" is prose. The URL path is checked instead, but only on code hosts (GitHub, GitLab, Bitbucket and similar): elsewhere `viewtopic.php` is a page.
  3. A chat bundle, or a URL on a configured chat host or its subdomain (not a substring match): `form_or_chat`. Claude Duet (`com.anthropic.aibo.macOS`) is one since v1.67: unlisted, it was labelled `prose` or `other` and made 504 of the 840 second-opinion disagreements logged by 2026-12-26.
  4. Browser: `web_page`.
  5. Punctuation density of at least 0.08 over 40 chars or more: `code`.
  6. Three or more words: `prose`.
  7. Otherwise `other`.

  The error regex extends DESIGN's list with case-sensitive `FAILED` and `npm ERR!`. `error` and `exception` must end a word (so `AssertionError` matches and `errors.log` does not), and `FAIL` and `Traceback` are case-sensitive. The regex has no nested quantifiers.
- **Evaluation.**
  - `tests/gate/labelled/events.jsonl` holds 68 synthetic events across six app families. `REPORT.md` is generated from it, and a test fails if the report is stale.
  - Label accuracy is 62/68. The six misses are cases where the rules are known to fail, kept in the set on purpose: a CrashLoopBackOff with no error keyword, vim editing a `.py` file, an Xcode build error in a `.swift` window, a failed CI log in a browser, and Gmail and Jira forms.
  - The set was written alongside the rules, so these numbers are an upper bound; J1's owner-labelled captures are the real measure.
  - `decide` p95 is well under 5 ms, including on 16 KiB pathological text on both the terminal and the generic path.
  - Every contract fixture's memo label matches what the heuristic gives for its raw event (tested), so ypka's pack shows labels the real gate produces.
- **For G4.**
  - Wall-clock `now_ms` going backwards would only delay bucket closes. Bucket and park deadlines are well inside `ack_wait` (30 s).
  - Known gap: a `visual` event can be resolved while its related release has failed. This happens when a parked release succeeds in the same `tick`, or when a visual is decided before the redelivery. The V memo then names a winner that isn't yet published. The winner's redelivery publishes it, because pinned buckets keep it the winner. If the winner reaches `max_deliver` instead, the 7.4 rule that `related_id` names a published id is broken.

**Gate service as built (G4, `src/seesaw/gate/{nats_ports,runner,config,app,jpeg}.py`, `seesaw gate`).**
- **Adapters** (`nats_ports.py`) fit the G1 ports unchanged, all as `seesaw-gate`.
  - `nats_ports()` checks that the durable `seesaw-gate` and the KV bucket exist. If not, it raises `GateNotProvisionedError` and `seesaw gate` exits 1 with "run seesaw provision". It then **binds** the durable (`pull_subscribe_bind`), so the gate never creates or changes a consumer.
  - `Delivery`: ack is `ack_sync`, so a lost ack is seen as `settle_error`. Nak carries the delay; nak 0 sends a plain NAK. Term is term.
  - `PayloadStore`: `kv.create` returns False on `KeyWrongLastSequenceError` (the key exists). `get` treats a deleted or purged key as absent.
  - `MemoPublisher`: an acked publish to `SEESAW_MEMOS` with `Nats-Msg-Id`. A duplicate ack counts as success.
  - `CropInspector`: reads the object with direct gets (`read_object`, no consumer), takes `bytes` from its length, and width and height from the first JPEG SOFn header (`jpeg.py`).
    - A crop that is gone is None.
    - So is one that can never become usable: not a JPEG, over 16 MiB, or failing its size or digest check. These are logged as `gate_crop_unusable` and the gate drops the event as `drop_crop_missing` at once, rather than after 5 deliveries. **Decision for the owner.**
    - Transport errors still raise, and the gate retries.
- **One task** (`runner.py`, `GateRunner`). The tick does not get its own task, because `GateService` must see `handle` and `tick` one at a time. The loop goes: tick if due, heartbeat if due, fetch, handle the whole batch.
  - The fetch timeout is the time to the next tick, floored at 150 ms. The floor keeps the loop from spinning and keeps a pull request's `expires` positive, even with a client that deducts 100 ms (nats-py 2.17 deducts 100 µs).
  - The loop also ticks **between messages** of a batch when a tick is due (review round 1), so a slow batch (a stalled NATS) delays the tick by at most one `handle`, not the whole batch. A bucket closes at most one tick (250 ms) plus one `handle` late.
  - A fetch timeout counts as idle. A failed fetch, including a `FetchDisconnectedError`, is counted as `fetch_error` and followed by a 1 s back-off.
  - The runner defines its own two ports: `RawSource.fetch(batch, timeout)` and `HealthSink.publish`.
- **Ack timing.** Unchanged from G1: the payload is stored, then the memo published, then the raw delivery acked. A crash between the memo and the ack is safe for as long as memo `duplicate_window` >= raw `max_age`. The redelivery finds the stored payload, republishes with the same `Nats-Msg-Id`, and the server drops the duplicate (tested).
- **Shutdown** (SIGTERM/SIGINT, `stop()`), in order:
  1. Finish the batch in hand.
  2. Run one final `tick`, so buckets already past their close are published, not handed back.
  3. `GateService.abandon_held()` naks every held event with no delay, so the next gate gets them at once instead of after `ack_wait`. They are counted as `abandoned`.
  4. Send a `stopping` heartbeat.
  5. Flush (at most 5 s) and **close**. The loop's stop is bounded by `SEESAW_GATE_SHUTDOWN_S` (default 10 s, max 15 s); the plist's `ExitTimeOut` is 30 s, which covers both (tested).
  - **Never `drain()`** a connection holding a pull subscription. nats-py's drain waits for a pending-queue join that pull subscriptions never complete, so it always hits its 30 s timeout. Meanwhile the open connection keeps pull requests alive on the server.
  - Observed (not a theory): during that stall, an event nak'd just before the stop was redelivered into the draining subscription and never read. Under the scaled test topology (raw `max_age` 20 s) it then aged out of the stream. The server advisory was `MSG_TERMINATED`, "Unacknowledged message was deleted"; it was not a max-deliveries advisory.
  - With the default 1 h `max_age` this would be a 30 s stall past the shutdown bound, not a loss. Closing promptly avoids it: an unread delivery just waits for `ack_wait`.
- **Config** (`config.py`) comes from the environment only, checked before anything connects; a bad value exits 2 and the message names the variable, never its value.
  - `SEESAW_NATS_URL` (default `nats://127.0.0.1:4222`, or `--url`) and `SEESAW_NATS_GATE_PASSWORD` (from `fnox exec`; `repr=False`).
  - `SEESAW_GATE_TICK_S` 0.25 (0.01-1), `SEESAW_GATE_HEARTBEAT_S` 30, `SEESAW_GATE_FETCH_BATCH` 16 (at most `max_ack_pending`), `SEESAW_GATE_SHUTDOWN_S` 10 (max 15), `SEESAW_GATE_REQUEST_TIMEOUT_S` 5 (0.1-5).
  - `SEESAW_GATE_SECOND_OPINION` (`off`, the default; `shadow`; `on`), with `SEESAW_GATE_SECOND_OPINION_URL` (loopback only, `http://127.0.0.1:8731`) and `SEESAW_GATE_SECOND_OPINION_TIMEOUT_MS` 40 (1-500): a model's label on the side; see julia-eval DESIGN 9.
  - `check_timing` requires max(window, park) + tick + 4 x `request_timeout_s` + the second opinion's timeout (`on` only) + 1 s <= `ack_wait`. Otherwise a held event would be redelivered while still held.
    - The 4 x term is one `handle`'s blocking requests: KV get, KV create, memo publish, ack (review round 1). The defaults give 6 + 0.25 + 20 + 1 = 27.25 s against the 30 s `ack_wait`, so the request timeout is capped at 5 s.
    - Not covered: a `visual` event's crop read (a few direct gets) and the acks inside a large release. While NATS answers these take milliseconds. Under a full stall the held events could still outlive `ack_wait`; they are then redelivered (`held_redelivered`), not lost.
  - The initial connect fails fast (2 attempts; launchd restarts the gate). Once connected, reconnects are unlimited, since a NATS restart took 68 s in 9.5. NATS errors are logged by exception type only.
- **Heartbeat** on `seesaw.ops.v1.health.gate` (core NATS; every 30 s, plus one at start and one at stop). It holds metadata only: `proc`, `status` (`running`/`stopping`), `version`, `ts_ms`, `uptime_s`, `handled`, `held`, `reconnects`, `counters` (the gate's, the loop's: `fetch_error`, `heartbeat_error`, and the second opinion's: `second_opinion_*`) and `handle_ms`.
  - `handle_ms` is a cumulative histogram of whole-`handle` latency: `le_5`, `le_25`, `le_100`, `le_250`, `le_1000`, `gt_1000`.
  - Per-event model `decision_ms` stays in each payload. A separate decide-latency histogram is deferred.
- **LaunchAgent** `packaging/launchd/com.standsure.seesaw.gate.plist.template` is a template only; K9 installs it.
  - `fnox exec -- seesaw gate`; no secret in the plist.
  - `KeepAlive {SuccessfulExit: false}` restarts it only after a failure; `ThrottleInterval` is 10 s and `ExitTimeOut` 30 s.
  - Logs go to `@LOG_DIR@/gate.log` as one JSON line per event. The structured events are 3001-3028.
- **End to end** (`tests/integration/test_gate_e2e.py`, ephemeral nats-server). Raw events are published as `seesaw-capture`, and memos and payloads are read back as `seesaw-consumer`. The expected output is an oracle: the same raw docs through the in-memory gate with the same `ModelConfig`.
  - The timing is scaled: `ack_wait` 6 s, window 1 s, park 2 s, tick 50 ms, request timeout 0.5 s, raw `max_age` 20 s, memo `duplicate_window` 20 s. A test asserts `check_timing` and the ordering: ack_wait < old memo window (7 s) < downtime (8 s) < raw max_age <= memo duplicate_window.
  - **100 raw events**: 35 single-window events, 4 bursts of 5, 20 duplicates, 19 low-information events, 1 private window, and 5 crops related to text events. They give the oracle's 44 memos and payloads: `visual_only` with `has_crop`, and `related_id` resolved to T in both the memo and `lineage`.
  - **Forced restart**: the gate dies after the memo publish and before the ack, stays down 8 s, and a new gate starts. The result is the same 44 memos, one per id. A control run with the old, shorter memo window publishes the victim twice.
  - **`related_id` redelivery**: V's memo publish fails after its KV put, and a fresh gate (empty map) republishes V from the stored payload with `related_id` == T.
  - `seesaw gate` runs as a process: SIGTERM hands held events back, exit 0, and the restart publishes them well inside `ack_wait`. No captured text and no password reach the log.
- **Still open** (re-recorded from the G1 and G2 "For G4" notes):
  - (1) **A crash after an aggregate's memo** leaves the non-winners unacked. After the restart they form a new bucket and publish a second memo for the burst under another id: still one memo per id, but two memos for the burst. A test pins this behaviour, so a fix will flip it. The lost-ack variant from G1 behaves the same way.
  - (2) **Buckets can re-form after a restart** with another latest event.
  - (3) **A `visual` resolved while its related release has failed** (G2 note above).
  - (4) **A `visual` parked when the gate stops**, whose T was already published and acked, comes back with `related_id: null`, because the new gate's map is empty.
  - (5) **Each handed-back hold uses one of the 5 deliveries**, so a crash loop could exhaust `max_deliver`.

## 9. NATS design

### 9.1 Subjects, stream, KV, Object Store (all in account `SEESAW`)

| Item | Name | Config |
|------|------|--------|
| Raw stream | `SEESAW_RAW` subjects `seesaw.raw.v1.>` | file, limits retention, `max_age` 1 h, `max_bytes` 256 MiB, discard old, `duplicate_window` 2 m, 1 replica |
| Memo consumers | durable `ypka` on `SEESAW_MEMOS`; durable `schaumbett` on `SEESAW_MEMOS` | `ypka`: pull, explicit ack, `ack_wait` 30 s, `max_deliver` 5, `max_ack_pending` 64, deliver all. `schaumbett`: the same but `ack_wait` 60 s and `max_deliver` -1 (unlimited; Schaumbett naks with backoff on transient errors and terms poison messages itself). Both created by `seesaw provision` (9.2). |
| Gate consumer | durable `seesaw-gate` on `SEESAW_RAW` | pull, explicit ack, `ack_wait` 30 s, `max_deliver` 5, `max_ack_pending` 64 |
| Payload KV | bucket `ax_contexts` | file, `history` 1, `ttl` 24 h, `max_bytes` 512 MiB (value limit 1 MiB server-wide; payloads <= 64 KiB) |
| Crops | Object Store `SEESAW_CROPS` | file, `ttl` 24 h, `max_bytes` 512 MiB |
| Memo stream | `SEESAW_MEMOS` subjects `seesaw.memo.v1.>` | file, limits, `max_age` 24 h, `max_bytes` 64 MiB, **`duplicate_window` 1 h**, 1 replica. Invariant: memo `duplicate_window` >= raw `max_age`, so a raw event redelivered after any gate outage within raw retention cannot produce a second memo. |
| Heartbeats | `seesaw.ops.v1.health.capture`, `...gate` | core NATS (no JetStream), every 30 s |

Account JetStream quota must cover the sum of the `max_bytes` (256 + 512 + 512 + 64 = 1344 MiB) plus overhead: **`max_file: 2GB`**. A throw-away server proved the quota is enforced: asking for 500 MiB of KV in a 200 MiB account fails with `insufficient storage resources available (10047)`. The server-wide `max_file_store` is 10 GB; the live server currently uses ~0.77 MB across 13 unbounded streams, so 2 GB leaves ample headroom and caps SeeSaw. `max_mem: 0` (no memory storage), `max_streams: 8`, `max_consumers: 32`.

Stream/KV/Object Store provisioning is done by `seesaw provision` (idempotent create-or-update) using the gate/admin credentials, not by the capture process.

### 9.2 Account and users (verified on a throw-away server; nats-server 2.15.3)

Existing (live) state read from `http://127.0.0.1:8222`: one account `$G`, 13 file streams (`THOUGHT_TRIGGERS`, `KV_HOME_STATE`, `PRESENCE_SIGNALS`, `AGENT_CHAT`, `cygnus-gossip`, `cygnus-inbox`, `cygnus-anamnesis`, `CLAUDE_SESSIONS`, `PRESENCE`, `KV_SESSION_REGISTRY`, `seshat-smoke`, `PRESENCE_DEDUPED`, `cygnus-telemetry`), 169 consumers, 3 anonymous connections, JetStream store at `/opt/homebrew/var/nats/jetstream/jetstream/$G`. All streams are unbounded (`max_bytes -1`).

Configuration (fragment of `/opt/homebrew/etc/nats.conf`; passwords are bcrypt hashes from `nats server passwd`, plaintext in fnox). The SeeSaw account blocks are **generated** by `seesaw account-config` from `src/seesaw/nats/accounts.py` and proven by `tests/integration/` (PLAN N1); `tests/test_nats_accounts.py` fails if the copy below drifts from the code. Live state: the migration on 2026-12-02 applied the earlier single-account starter block; switching the live server to this layout is the owner step in PLAN N1.

```
no_auth_user: legacy
accounts {
  LEGACY {                       # existing anonymous users land here, unchanged behaviour
    jetstream: enabled
    users: [ { user: legacy } ]
  }
  SEESAW {
    jetstream: { max_file: 2GB, max_mem: 0, max_streams: 8, max_consumers: 32 }
    users: [
      { user: "seesaw-gate", password: "<bcrypt hash of SEESAW_NATS_GATE_PASSWORD>" }
    ]
    exports: [
      { service: "seesaw.raw.v1.>", accounts: [ SEESAW_CAPTURE ] }
      { service: "seesaw.ops.v1.health.capture", accounts: [ SEESAW_CAPTURE ] }
      { service: "$O.SEESAW_CROPS.>", accounts: [ SEESAW_CAPTURE ] }
      { service: "$JS.API.STREAM.INFO.OBJ_SEESAW_CROPS", accounts: [ SEESAW_CAPTURE ] }
      { service: "$JS.API.STREAM.MSG.GET.OBJ_SEESAW_CROPS", accounts: [ SEESAW_CAPTURE ] }
      { service: "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.ypka", accounts: [ SEESAW_CONSUMER ], response_type: stream }
      { service: "$JS.ACK.SEESAW_MEMOS.ypka.>", accounts: [ SEESAW_CONSUMER ] }
      { service: "$JS.API.STREAM.INFO.KV_ax_contexts", accounts: [ SEESAW_CONSUMER, SEESAW_SCHAUMBETT ] }
      { service: "$JS.API.DIRECT.GET.KV_ax_contexts.>", accounts: [ SEESAW_CONSUMER, SEESAW_SCHAUMBETT ] }
      { service: "$JS.API.DIRECT.GET.OBJ_SEESAW_CROPS", accounts: [ SEESAW_CONSUMER ] }
      { service: "$JS.API.DIRECT.GET.OBJ_SEESAW_CROPS.>", accounts: [ SEESAW_CONSUMER ] }
      { service: "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett", accounts: [ SEESAW_SCHAUMBETT ], response_type: stream }
      { service: "$JS.ACK.SEESAW_MEMOS.schaumbett.>", accounts: [ SEESAW_SCHAUMBETT ] }
    ]
  }
  SEESAW_CAPTURE {
    users: [
      { user: "seesaw-capture", password: "<bcrypt hash of SEESAW_NATS_CAPTURE_PASSWORD>", permissions: {
          publish: { allow: [
            "seesaw.raw.v1.>"
            "seesaw.ops.v1.health.capture"
            "$O.SEESAW_CROPS.>"
            "JS.SEESAW.API.STREAM.INFO.OBJ_SEESAW_CROPS"
            "JS.SEESAW.API.STREAM.MSG.GET.OBJ_SEESAW_CROPS"
          ] }
          subscribe: { allow: [ "_INBOX_seesaw_capture.>" ] }
      } }
    ]
    imports: [
      { service: { account: SEESAW, subject: "seesaw.raw.v1.>" } }
      { service: { account: SEESAW, subject: "seesaw.ops.v1.health.capture" } }
      { service: { account: SEESAW, subject: "$O.SEESAW_CROPS.>" } }
      { service: { account: SEESAW, subject: "$JS.API.STREAM.INFO.OBJ_SEESAW_CROPS" }, to: "JS.SEESAW.API.STREAM.INFO.OBJ_SEESAW_CROPS" }
      { service: { account: SEESAW, subject: "$JS.API.STREAM.MSG.GET.OBJ_SEESAW_CROPS" }, to: "JS.SEESAW.API.STREAM.MSG.GET.OBJ_SEESAW_CROPS" }
    ]
  }
  SEESAW_CONSUMER {
    users: [
      { user: "seesaw-consumer", password: "<bcrypt hash of SEESAW_NATS_CONSUMER_PASSWORD>", permissions: {
          publish: { allow: [
            "JS.SEESAW.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.ypka"
            "$JS.ACK.SEESAW_MEMOS.ypka.>"
            "JS.SEESAW.API.STREAM.INFO.KV_ax_contexts"
            "JS.SEESAW.API.DIRECT.GET.KV_ax_contexts.>"
            "JS.SEESAW.API.DIRECT.GET.OBJ_SEESAW_CROPS"
            "JS.SEESAW.API.DIRECT.GET.OBJ_SEESAW_CROPS.>"
            "schaumbett.v1.>"
          ] }
          subscribe: { allow: [ "_INBOX_seesaw_consumer.>" ] }
      } }
    ]
    imports: [
      { service: { account: SEESAW, subject: "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.ypka" }, to: "JS.SEESAW.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.ypka" }
      { service: { account: SEESAW, subject: "$JS.ACK.SEESAW_MEMOS.ypka.>" } }
      { service: { account: SEESAW, subject: "$JS.API.STREAM.INFO.KV_ax_contexts" }, to: "JS.SEESAW.API.STREAM.INFO.KV_ax_contexts" }
      { service: { account: SEESAW, subject: "$JS.API.DIRECT.GET.KV_ax_contexts.>" }, to: "JS.SEESAW.API.DIRECT.GET.KV_ax_contexts.>" }
      { service: { account: SEESAW, subject: "$JS.API.DIRECT.GET.OBJ_SEESAW_CROPS" }, to: "JS.SEESAW.API.DIRECT.GET.OBJ_SEESAW_CROPS" }
      { service: { account: SEESAW, subject: "$JS.API.DIRECT.GET.OBJ_SEESAW_CROPS.>" }, to: "JS.SEESAW.API.DIRECT.GET.OBJ_SEESAW_CROPS.>" }
      { service: { account: SEESAW_SCHAUMBETT, subject: "schaumbett.v1.>" }, share: true }
    ]
  }
  SEESAW_SCHAUMBETT {
    users: [
      { user: "schaumbett", password: "<bcrypt hash of SEESAW_NATS_SCHAUMBETT_PASSWORD>", permissions: {
          publish: { allow: [
            "JS.SEESAW.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett"
            "$JS.ACK.SEESAW_MEMOS.schaumbett.>"
            "JS.SEESAW.API.STREAM.INFO.KV_ax_contexts"
            "JS.SEESAW.API.DIRECT.GET.KV_ax_contexts.>"
          ] }
          subscribe: { allow: [
            "_INBOX_schaumbett.>"
            "schaumbett.v1.>"
          ] }
          allow_responses: true
      } }
    ]
    exports: [
      { service: "schaumbett.v1.>", accounts: [ SEESAW_CONSUMER ] }
    ]
    imports: [
      { service: { account: SEESAW, subject: "$JS.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett" }, to: "JS.SEESAW.API.CONSUMER.MSG.NEXT.SEESAW_MEMOS.schaumbett" }
      { service: { account: SEESAW, subject: "$JS.ACK.SEESAW_MEMOS.schaumbett.>" } }
      { service: { account: SEESAW, subject: "$JS.API.STREAM.INFO.KV_ax_contexts" }, to: "JS.SEESAW.API.STREAM.INFO.KV_ax_contexts" }
      { service: { account: SEESAW, subject: "$JS.API.DIRECT.GET.KV_ax_contexts.>" }, to: "JS.SEESAW.API.DIRECT.GET.KV_ax_contexts.>" }
    ]
  }
}
```

**One JetStream account plus one account per restricted user (refines D4).** All JetStream data stays in account `SEESAW` on the existing server, and its only user is `seesaw-gate` (account-wide; it provisions). `seesaw-capture`, `seesaw-consumer` and `schaumbett` each live in their own account (`SEESAW_CAPTURE`, `SEESAW_CONSUMER`, `SEESAW_SCHAUMBETT`) **without JetStream**, and reach `SEESAW` only through service imports of exactly their permitted subjects; each export names exactly the accounts that import it (only the two KV exports are shared, by `SEESAW_CONSUMER` and `SEESAW_SCHAUMBETT`). Why: publish permissions check the subject but **never the reply-to**. In one account, any allowed request (a memo fetch, a KV get, even `STREAM.INFO`) sent with a reply such as `seesaw.raw.v1.x` makes the server write its response into that stream: N1 measured 7 messages per round landing in each of `SEESAW_RAW` and `SEESAW_MEMOS`, from the consumer and from capture, with no listener needed. Subject permissions cannot close that. Responses to an imported service always go back to the importer's account, where no stream exists.

Clients in the importing accounts use the JetStream API prefix **`JS.SEESAW.API`** (`nc.jetstream(prefix="JS.SEESAW.API")`): an account without JetStream answers `$JS.API.*` itself ("JetStream not enabled", 10039), so the imports map `$JS.API.<x>` to `JS.SEESAW.API.<x>`. Stream subjects (`seesaw.raw.v1.>`, `$O.SEESAW_CROPS.>`, `$JS.ACK.SEESAW_MEMOS.ypka.>`, `$JS.ACK.SEESAW_MEMOS.schaumbett.>`) are imported unmapped. Each pull export (`CONSUMER.MSG.NEXT`) has `response_type: stream`, since one fetch returns several messages.

**One service between restricted accounts: Schaumbett answers ypka** (Schaumbett FR-064/065). `schaumbett.v1.>` is plain request-reply, outside `SEESAW` and JetStream, declared as `SCHAUMBETT_SERVICE` and rendered above: `schaumbett` subscribes to it and has `allow_responses: true` (one reply per delivered message); `SEESAW_SCHAUMBETT` exports it to `SEESAW_CONSUMER` only; that import has `share: true`, so the server's `Nats-Request-Info` header carries the requesting user (`seesaw-consumer`), not only its account, and Schaumbett checks it. `seesaw-consumer` publishes the subject unmapped. Proven in `tests/integration/test_schaumbett_service.py`: the request is answered and the header names the user; dropping `share`, the responder's subscribe, `allow_responses`, the import or the publish entry each breaks it in its own way; capture is refused, the gate's account has no route, and only `schaumbett` may subscribe. Side effect measured: `allow_responses` also lets `schaumbett` answer its own memo deliveries once, so a lone ack would pass without `$JS.ACK.SEESAW_MEMOS.schaumbett.>`; a second settle (`in_progress`, then ack) does not, so the entry stays and the minimality flow settles in two steps.

Each restricted user also connects with its **own inbox prefix** (`inbox_prefix=` in nats-py) and may subscribe only below it (defence in depth; inside the starter's single account, the shared `_INBOX.>` let any user overhear replies meant for others).

**Only `seesaw-gate` creates consumers.** A consumer-create request chooses the deliver subject, and a push consumer whose deliver subject is a stream's subject copies messages into that stream whenever any client has interest there (N1 measured 131 crop/memo messages landing in `SEESAW_RAW` from one such consumer while a plain `nats sub` listened). So `seesaw provision` also creates ypka's durable pull consumer `ypka` on `SEESAW_MEMOS` (`ack_wait` 30 s, `max_deliver` 5, `max_ack_pending` 64), ypka binds to it (`pull_subscribe_bind`), and reads crops with direct gets (`seesaw.nats.objstore.read_crop`: meta by last-by-subject, chunks by next-by-subject, size + SHA-256 checked, objects over 16 MiB refused before reading; `seesaw provision` keeps `allow_direct` on the bucket) instead of nats-py's `ObjectStore.get`, which creates an ordered push consumer. Likewise `seesaw provision` creates Schaumbett's durable `schaumbett` on `SEESAW_MEMOS` (`ack_wait` 60 s, `max_deliver` -1, `max_ack_pending` 64; Schaumbett DECISION D6). The `schaumbett` user binds to it and does KV gets on `ax_contexts` to hydrate `payload_ref`, and nothing else: no crops, no access to ypka's durable (proven in `tests/integration/test_permissions.py` like the other users). The two durables are independent: each gets every memo.

Verified results on the throw-away server:
- Adding any `accounts{}` block with users makes the previously anonymous default account reject unauthenticated clients ("Authorization Violation"); `$G` cannot be declared (reserved). So `no_auth_user` mapped to a `LEGACY` account is required to keep anonymous users.
- With `LEGACY`, existing streams/KV only reappear after the JetStream directory `.../jetstream/$G` is moved to `.../jetstream/LEGACY` (a config reload does not do it). After the move, an anonymous client saw the original stream and KV bucket intact.
- `seesaw-capture` (permission block above): JetStream publish to `seesaw.raw.v1.*` acked; Object Store put of 2 MiB succeeded; reading the KV bucket, subscribing to `seesaw.memo.>` and publishing to `seesaw.memo.v1.*` all produced *permissions violation* errors. A consumer user without `$KV.>` publish rights could not write to the KV bucket.
- **Proven in N1** (`tests/integration/`, ephemeral nats-server 2.15.3 + nats-py 2.17.0, provisioned topology):
  - *Flows* (through the imports, API prefix `JS.SEESAW.API`). capture: JetStream publish of a raw event (acked), crop put, own heartbeat. ypka: bind to the provisioned durable `ypka` (fetch + ack), KV get, crop read with direct gets (1 MiB + 7 bytes, 9 chunks); a fetch held open 6 s still receives a memo published 2 s in.
  - *Minimality.* Removing any single entry (allow entry and its import together) breaks that user's flow. Dropped from the starter block: every consumer create/info form (consumers are provisioned; `pull_subscribe_bind` does not ask for info), `STREAM.INFO.SEESAW_MEMOS`, `subscribe seesaw.memo.>`, `STREAM.MSG.GET` on the KV (the bucket is provisioned with direct get), and everything nats-py's `ObjectStore.get` needed (`STREAM.INFO`/`MSG.GET`/consumer create/`$JS.FC` on crops); with nats-py's reader, large objects also stalled forever when `$JS.FC` was missing.
  - *Denials,* each paired with the same request answered for `seesaw-gate`, and each tried in both the `$JS.API` and the local `JS.SEESAW.API` form: the consumer cannot create a consumer on, msg-get or direct-get from `SEESAW_RAW`, or delete `seesaw-gate`; cannot create a consumer on any stream in any form (named, bare, `DURABLE`), or delete `ypka`; cannot publish memos, put KV values, purge crops, or msg-get the KV. Capture cannot get KV values, publish memos, touch `SEESAW_RAW` beyond publishing, purge crops, or publish the gate heartbeat. Neither can subscribe to raw, memo, KV or crop subjects, `_INBOX.>`, or another user's inbox, nor call `account_info` (no JetStream of their own).
  - *Reply-subject injection.* Every allowed API request, sent with replies set to stream subjects and to every subject the user's own account imports, changes neither `SEESAW_RAW` nor `SEESAW_MEMOS` (the server also refuses a reply equal to an imported subject). Control: the same requests sent from inside `SEESAW` do inject. Mutation check: moving `seesaw-consumer` back into `SEESAW` fails the test.
  - *Push deliveries.* With a listener on raw and memo subjects, the consumer's create attempts are refused and the stream counts do not move; the same push consumer created by the gate (control) does inject into `SEESAW_RAW`. A cycle into the consumer's own stream is refused by the server (10081). Forty crop reads by the consumer create no consumers.
  - *Quota.* The full topology (1344 MiB) provisions inside `max_file: 2GB`; one more 1 GiB stream fails with 10047; memory storage is refused (`max_mem: 0`).
  - *Gotcha.* An empty `allow` list means *no restriction* to nats-server; the renderer emits `deny: [">"]` for an empty set.
- Pre-existing consumers (169) moving with the directory is expected but was only verified for stream and KV presence, not for consumer state. The rehearsal step must compare counts.

Credential mechanism options evaluated:
| Option | Verdict |
|--------|---------|
| user + bcrypt password in server config, plaintext in fnox | **Recommended.** Simple, supported by nats-py, no extra dependency, per-process users. |
| NKey auth | Rejected: needs `nkeys` (0.2.1, Sep 2024: red flag, >2 y). |
| JWT/operator mode `.creds` | Rejected for v1: operator mode applies server-wide and would force every existing anonymous client to change - violates "existing users unaffected". |

Secrets (**live since 2026-12-02**): `SEESAW_NATS_CAPTURE_PASSWORD`, `SEESAW_NATS_GATE_PASSWORD`, `SEESAW_NATS_CONSUMER_PASSWORD`, and (added 2026-12-16, set by the owner when the `SEESAW_SCHAUMBETT` account goes live) `SEESAW_NATS_SCHAUMBETT_PASSWORD`, in the **global** fnox config `~/.config/fnox/config.toml` (age provider). Global, not repo-local: `/Volumes/Repos` is a separate volume, so fnox in the repo never walks up to `~/fnox.toml`; LaunchAgents don't run from the repo; and the repo is public. Original note: The capture LaunchAgent starts a tiny launcher that resolves secrets via fnox into the environment of the bundle executable (no secret in plist). Because the bundle is the TCC subject, the launcher must `exec` the bundle executable (not spawn it from a wrapper that becomes the responsible process); verified in packaging spike S1.

### 9.3 Binding and exposure
The live server listens on all interfaces without auth. The SeeSaw account is authenticated, but credentials cross the network in cleartext if the port is reachable. Recommend (owner decision, not required by SeeSaw) `host: 127.0.0.1`; this may affect other machines that use the server today. **Owner decision (2026-12-02): binding left unchanged.** All clients were loopback-only at migration time, so tightening later is low-risk: `host: 127.0.0.1` plus `http: "127.0.0.1:8222"` (nats-server 2.15.3 rejects `http_host`). SeeSaw clients connect to `127.0.0.1` explicitly (not `localhost`).

### 9.4 Alternatives for isolation
| Option | Pros | Cons |
|--------|------|------|
| **A. Account `SEESAW` on the existing server (D4)**, plus import-only accounts `SEESAW_CAPTURE` / `SEESAW_CONSUMER` (N1) | Per-D4; one server; quota isolation; reply-subject injection impossible | One-time store-dir move + restart; anonymous users move to `LEGACY` account; clients use API prefix `JS.SEESAW.API` |
| B. Second `nats-server` on 127.0.0.1:4223 with its own `store_dir`, auth and 2 GB quota (LaunchAgent) | Zero effect on existing users; trivial rollback | Contradicts "existing server" wording of D4; one more daemon |
| C. Same account, `seesaw.>` subject permissions only | No migration | No isolation of KV/streams (JetStream API is account-wide); screen context readable by any anonymous client |

Recommendation: **A** (as decided), with **B** as the documented fallback if the migration rehearsal reveals consumer-state loss. C rejected.

### 9.5 Migration runbook (owner action; rehearsed pieces only)

1. Pre-flight: `curl 127.0.0.1:8222/jsz` -> record streams (13) and consumers (169); stop non-essential writers if possible.
2. Backup: `launchctl bootout` the server; copy `/opt/homebrew/var/nats/jetstream` to a dated backup directory; keep `nats.conf` backup.
3. Generate three bcrypt hashes (`nats server passwd`), store plaintexts in fnox, edit `nats.conf` with the section 9.2 fragment.
4. Move: `mv '/opt/homebrew/var/nats/jetstream/jetstream/$G' '/opt/homebrew/var/nats/jetstream/jetstream/LEGACY'`.
5. Start the server; verify anonymous `nats stream ls` shows 13 streams, `jsz` shows 169 consumers, and the three known clients reconnect (`connz`).
6. Run `seesaw provision` with `seesaw-gate`; run `seesaw doctor`.
7. Rollback: stop server, restore `nats.conf`, move `LEGACY` back to `$G` (or restore the directory backup), start.
Rehearse steps 3-5 first on a copy of the store directory with a server on another port (the same technique used in this research).

Owner notes (2026-12-02): validate edits with `nats-server -t -c <file>`; `nats-server --signal reload` applies config in place, but the `$G` -> `LEGACY` rename needs a stop/start. Consumers generally do not survive stream moves (though they may not fail during a restart): inventory them first and report losses rather than recreating them, since owning clients usually recreate durables on reconnect. The agent brief for this change is `docs/ops/nats-seesaw-account-brief.md`.

**Done 2026-12-02 (option A, in place; full report kept private because it maps the owner's machine).** Rehearsed on a copy first. 13 streams and 2,731 messages intact; all 168 durable consumers survived with identical delivered/ack-floor cursors. The single ephemeral consumer expired while its client was disconnected, and the client recreated it on reconnect. The stop-to-start window was about 68 s: clients whose reconnect budget is shorter (e.g. 30 x 2 s) give up and need a restart. Plan migrations with that window in mind. Server startup logs `[WRN] Plaintext passwords detected`, which is caused only by the password-less `legacy` user that `no_auth_user` requires; expected.

**Done 2026-12-04 (section 9.2 v1.8 account layout).** Only the `SEESAW` block changed (existing hashes kept), so no store directory moved. A config reload is **not** enough for this change: `--signal reload` accepts the new accounts, but the service imports into `SEESAW_CAPTURE`/`SEESAW_CONSUMER` do not work until the server is stopped and started (measured on a throw-away server in N1). `launchctl kickstart -k` restarted it in about 3 s; all clients reconnected, `LEGACY` kept its 13 streams and 169 consumers, and `seesaw provision` created the four `SEESAW` streams and the `seesaw-gate` and `ypka` consumers. Keep `nats.conf` (and its backups) mode 600: it holds the bcrypt hashes. Back up by copying, so rollback is copy back + `kickstart -k`.

## 10. Packaging, signing, TCC identity (D1)

TCC grants (Accessibility, Screen Recording) attach to the *code identity* of the process. A bundle signed with a real certificate has a designated requirement of the form `identifier "<bundle id>" and certificate leaf = H"<cert hash>"`, stable across rebuilds; an ad-hoc signature's identity is the code-directory hash, so **every rebuild would lose the grant**. Every build that holds or tests a TCC grant is signed with the stable identity (`briefcase package -i`); unsigned iteration happens only under the terminal's own grant (section 10.1).

| Option | Maintenance (PyPI, 2026-12-02) | Fit | Verdict |
|--------|-------------------------------|-----|---------|
| **Briefcase** 0.4.7 | 2026-10-27 | Builds `.app`, built-in `--identity` signing, entitlements, notarisation flow; a "GUI" app with `LSUIElement` is acceptable; console-app format on macOS is a `.pkg`, not a bundle (docs), so declare it a GUI app | **Recommended**: Developer ID switch = change the identity string |
| py2app 0.28.10 | 2026-02-13 | Mac-only, same maintainer as PyObjC (versions move together); modulegraph static analysis can miss PyObjC dynamic imports; signing is manual `codesign` | Runner-up / fallback if S1 fails |
| PyInstaller 6.22.3 | 2026-09-12 | Produces bundles but one-file mode re-execs from a temp dir (unstable identity); heavy dylib signing; GPL-with-exception | Rejected for TCC-sensitive process |
| Plain venv + a signed launcher stub | n/a | Python binary identity would own the grant - shared by every script using that interpreter | Rejected: wrong TCC subject |

Design points to verify in spike **S1** (cannot be verified without building and cannot be asserted from docs): that Briefcase's dev/`run` path signs with the chosen identity rather than ad-hoc (otherwise only `package` output is used and dev iterates with `python -m seesaw.capture` under the terminal's own grants); that the Developer ID-signed, notarised bundle passes hardened runtime + library validation with every nested `.so`/`.dylib` (Python framework, PyObjC extensions) deep-signed with the `SEESAW_SIGN_IDENTITY` hash, so all share one Team ID. That is the default; `com.apple.security.cs.disable-library-validation` is only a documented fallback, because it weakens the bundle that holds the Accessibility and Screen Recording grants; that notarisation and stapling succeed (`notarytool submit --wait`, `stapler validate`, `spctl -a -vv`); that the grant survives an incremental rebuild; that launching via LaunchAgent (Aqua session) keeps the bundle as the responsible process; Info.plist `LSUIElement=true`, `NSScreenCaptureUsageDescription` text. `seesaw-gate` is not bundled: it runs from a `uv`-managed venv under its own LaunchAgent.

Identity: **Decision R4: Developer ID Application**, passed to Briefcase/codesign as the SHA-1 hash in `SEESAW_SIGN_IDENTITY` (fnox), not by name (the same identity is listed once per keychain holding the cert, and a name match can be ambiguous). Notarisation via `notarytool` with credentials from fnox. Any later identity change alters the designated requirement, so Accessibility and Screen Recording must be re-granted once (expected; documented in `seesaw doctor`). Bundle id `com.standsure.seesaw.capture` (confirmed, DECISION R4).

### 10.1 Spike S1 results (2026-12-03, macOS 27, Briefcase 0.4.7, PyObjC 13.1)

Spike app: `packaging/capture-spike/` (bundle id `com.standsure.seesaw.capture-spike`, kept apart from the real bundle so its grants can be revoked cleanly). Evidence and commands: `packaging/capture-spike/FINDINGS.md`.

| Check | Result | Evidence |
|-------|--------|----------|
| (a) grant survives a rebuild | **Yes** | Source changed and re-packaged: CDHash `a6cf16...` -> `12bbfe...`, same Developer ID signer; `AXIsProcessTrusted` and `CGPreflightScreenCaptureAccess` stayed true with no new prompt (TCC matches the designated requirement, not the hash) |
| (b) dev `build`/`run` signed with the identity | **No** | Both always sign ad-hoc (`Signature=adhoc`, no Team ID), so a grant would not survive them. Signed dev loop: `briefcase package macOS app -i "$SEESAW_SIGN_IDENTITY" --no-notarize -p zip`, which signs the app in `build/` in place; run `briefcase update -r` first when requirements change |
| (c) hardened runtime + library validation, deep-signed under one Team ID | **Yes** | All 110 Mach-O files in the bundle signed by the Developer ID (0 ad-hoc, 0 other team); `flags=0x10000(runtime)`; Briefcase's default `allow-unsigned-executable-memory` and `disable-library-validation` overridden to `false`; the app imports the PyObjC ApplicationServices, Quartz and Cocoa extensions and runs. The fallback entitlement is not needed |
| (d) LaunchAgent launch keeps the bundle as the responsible process | **Yes** | One-shot agent (`ProgramArguments` = the bundle executable, `ProcessType=Interactive`) started it with ppid 1 under its own launchd label; both grants held and an AX read succeeded |
| (e) notarisation + stapling | **Yes** | `notarytool submit --wait --keychain-profile login` -> Accepted, notary log has no issues; `stapler staple`/`validate` OK; `spctl -a -vv -t exec` -> accepted, `source=Notarized Developer ID`. The first submission for the team sat "In Progress" for several hours, so release builds should not block on `--wait` with a short timeout |

Decisions that follow:

- **Packaging: Briefcase stays.** The py2app fallback is not needed.
- **Developer builds:** iterate on capture code with `python -m seesaw.capture` under the terminal's grant (PLAN risk note); anything that tests TCC identity uses `package -i` output, never `build`/`run`. During terminal iteration `seesaw-gate` runs from its own LaunchAgent or from a terminal without the grant, never from the granted terminal, so only capture code holds Accessibility and Screen Recording (process boundary).
- **Entitlements:** the real bundle sets both relaxing entitlements to `false` explicitly (Briefcase turns them on by default).
- **Signing prerequisites on a machine:** the Developer ID G2 intermediate in the keychain, and **no custom trust setting on the Developer ID leaf**. A user-domain "Always Trust" override on the leaf made `codesign` fail with `unable to build chain to self-signed root` / `errSecInternalComponent`; resetting it to system defaults fixed it. `seesaw doctor` should check both.
- **AX (R3, K5):** asking the system-wide element for `kAXFocusedApplicationAttribute` returns `-25204` (cannot complete) from an `LSUIElement` process even when trusted, while the frontmost app's own element (`NSWorkspace.frontmostApplication()` -> `AXUIElementCreateApplication(pid)`) reads fine (`0`). The capture loop takes the focused app from `NSWorkspace`, not the system-wide element.
- macOS 27 names the Accessibility pane "Device Control and Data Access"; user docs and `seesaw doctor` should give both names.

**Packaging and ops as built (K9b, 2026-12-10; PR #41).** Built and tested. The exit criterion (`seesaw doctor` green on the owner machine) waits for the owner steps below. Owner decisions 2026-12-10 (provisional):
1. capture fetches its own password;
2. no capture autostart until E1;
3. KeepAlive only for crashes, plus `--wait-for-nats`.

- **Capture password** (`src/seesaw/fnox.py`). If `SEESAW_NATS_CAPTURE_PASSWORD` is unset, capture runs `fnox get` itself:
  - fnox is called by absolute path: `[secrets] fnox`, default `/opt/homebrew/bin/fnox`.
  - No shell, a 5 s timeout, stdin closed, cwd `/`.
  - The output must be one UTF-8 line of at most 4 KiB, and it is never logged.
  - The LaunchAgent's program stays the `.app` executable. Wrapping it in `fnox exec` would move TCC responsibility to fnox (S1).
- **Exit codes:** 0 OK, 1 start failure, 2 config error, 3 password unavailable.
- **`--wait-for-nats`** (always passed by the bundle's entry point):
  - The first connect retries with backoff from 1 s to a 30 s cap (event 4043), so a login before NATS is up does not exit.
  - SIGTERM while waiting exits 0 (event 4044).
  - A rejected password is not retried: it exits 1.
- **Bundle** (Briefcase, `packaging/capture/`): `com.standsure.seesaw.capture`, `LSUIElement`, minimum macOS 15.0 (google-re2 has no older arm64 cp313 wheel; `tests/test_capture_wheels.py` compares every locked package with this minimum), hardened runtime, and both relaxing entitlements false. It is installed to `~/Applications/SeeSaw Capture.app`.
  - `scripts/build-capture-app.sh` signs with the Developer ID from `SEESAW_SIGN_IDENTITY` or fnox, and packages with `--no-notarize`. Notarisation stays a release step.
  - The script runs `briefcase build` between create/update and `package` (PR #46). Briefcase 0.4.7's `package` builds only when the `.app` is missing, and the build step is what renames `Contents/MacOS/Stub` to the `CFBundleExecutable` name. Without it, codesign failed with "code object is not signed at all, In subcomponent: .../Stub". `build` signs ad-hoc, and `package -i` replaces that signature with the Developer ID.
  - The bundle's dependencies are pinned to `uv.lock` (owner approved). The script exports the lock (`uv export --frozen`, with hashes) and adds a hashed wheel of this checkout. It passes that file to Briefcase with `-C requires=["-r", <file>]` and `--require-hashes`, so pip installs exactly the lock and refuses anything else. The build stops before signing if the bundle's packages differ from the file. CI's pip-audit and license check on `uv.lock` therefore cover what ships. `requires` in `packaging/capture/pyproject.toml` is a placeholder, `seesaw @ file:///DO-NOT-RUN-BRIEFCASE-BY-HAND/use-scripts-build-capture-app.sh`, so a hand-run `briefcase create`/`update -r` fails without the network instead of resolving fresh. It is a `file:` URL, never a package name that anyone could register on PyPI.
- **Capture LaunchAgent** (`packaging/launchd/com.standsure.seesaw.capture.plist.template`):
  - `ProgramArguments[0]` is the `.app` executable.
  - Keys: ProcessType Interactive, LimitLoadToSessionType Aqua, ExitTimeOut 30 (worst-case stop about 17 s), ThrottleInterval 10, Umask 077, WorkingDirectory `/`.
  - RunAtLoad and KeepAlive are **absent** by default (E1 pending). `--enable-capture-autostart` adds RunAtLoad and `KeepAlive {Crashed: true}`, so a config, rules or password error never restart-loops.
- **Logs:** rotated in the process (10 MiB × 4, JSON lines, `SEESAW_LOG_FILE`), not with newsyslog. launchd keeps the stderr file open, so newsyslog's rename would not stop the writes. Events that fire once per frame or once per event log at DEBUG (owner decision 2026-12-10): `capture_dropped`, `capture_no_answer`, `capture_ax_exhausted`, `capture_publish_deferred`, `capture_crop_queued`, `capture_crop_publish_deferred`, `gate_dropped` and `gate_published`. Their volume shows in the heartbeat counters, and later in a Prometheus consumer. Lifecycle, health, warning and error events keep their levels.
  - **Level:** `--log-level`, then `SEESAW_LOG_LEVEL` (empty counts as unset), then `[log] level` in `capture.toml` (capture only; the gate has no file), then INFO (`seesaw.log.resolve_level`). Allowed: debug, info, warning, error. A bad value at any layer exits 2 before start, naming the layer and never the value. It is read at start only. To switch capture to DEBUG, set `[log] level = "debug"` and run `launchctl kickstart -k`. For the gate, an environment change needs the plist rewritten and reloaded (`install --load`), because `kickstart` does not reread the plist. A bundle built before `[log]` existed rejects the section (exit 2, and the denylist hot reload fails), so rebuild and install before adding it. The same order for every other setting is issue #48.
- **`scripts/seesaw-agents.sh install|uninstall|status`.** Install:
  - creates the directories at 0700;
  - writes `capture.toml` at 0600 through `seesaw init-config` (crops off, never overwritten);
  - rebuilds the gate venv from a hash-pinned `uv export`, on a uv-managed Python 3.13 (`--managed-python`; the venv's `home` is uv's minor-version link, so patch upgrades keep it working). A venv on any other interpreter (its `pyvenv.cfg` `home` outside `uv python dir`, such as the owner's first install on miniforge) is recreated with `--clear`. A loaded gate is booted out first, and without `--load` install refuses up front (exit 2, nothing changed);
  - replaces the app safely: it verifies the source, copies it to `<app>.new` beside the old one and verifies the copy. If capture is loaded, it boots capture out (capture imports from its bundle). Only `--load` starts it again, so `--app` without `--load` refuses up front while capture is loaded (exit 2, nothing changed). Then it renames the old app to `<app>.old`, renames the new one into place and removes the old one. A failure or signal between the renames puts the old app back, and the next install recovers from a kill.
  - fetches the pinned model and installs the sidecar agent, with the gate in `shadow`, unless `--no-second-opinion` (julia-eval DESIGN 9.3.1).
  The plists are written after that. Bootout then bootstrap runs only with `--load`, and `--dry-run` prints the steps in order. Uninstall keeps the app, venv, model, config and logs. CI's shellcheck now covers `scripts/`.
- **`seesaw doctor [--json] [--wait S]`** (AC7.1). An OK, INFO, WARN or FAIL checklist; it exits non-zero on any FAIL. It **never publishes**, every subprocess has a timeout, and it prints no secrets. Checks:
  - config mode, owner and settings, and that the scrubber compiles;
  - both LaunchAgents loaded, running and not crash-looping; E1 status (autostart passes only as RunAtLoad with exactly `KeepAlive {Crashed: true}`);
  - the second opinion's mode in the gate plist and, unless `off`, the sidecar agent, its model file's sha256 and the model it serves;
  - the bundle's id, LSUIElement and version against the CLI;
  - `codesign --verify --deep --strict`, hardened runtime and entitlements, with a FAIL on ad-hoc signing;
  - the G2 intermediate and no user trust override on the leaf;
  - credentials resolve without being shown, and a NATS login works as capture and as gate;
  - topology: `SEESAW_RAW`, memos, the `ax_contexts` KV, `SEESAW_CROPS` and the durable `seesaw-gate`;
  - both heartbeats are live, with `status running`;
  - TCC comes **only from the capture heartbeat**, never from the terminal's own grants;
  - secure input, with its pid and process name;
  - non-zero `scrub_error`, `scrub_failure`, `publish_error` or outbox.
  Deferred: a per-file Mach-O sweep for ad-hoc or other-team code (`--verify --deep` only checks that each signature is valid), and an outbox trend across beats.
- **Owner steps:**
  1. `scripts/build-capture-app.sh`
  2. `scripts/seesaw-agents.sh install --app "<.app>" --load`
  3. `seesaw provision` if the topology is missing
  4. `launchctl kickstart gui/$UID/com.standsure.seesaw.capture`, then grant Accessibility to "SeeSaw Capture". A LaunchAgent `LSUIElement` app gets no prompt, so add `~/Applications/SeeSaw Capture.app` with **+**, turn it on, then `launchctl kickstart -k` capture
  5. `seesaw doctor`, which should be green apart from the "E1 pending" WARN
  6. after E1, run install again with `--enable-capture-autostart`

## 11. Observability and operations
Structured logging with metadata only (no captured text; NFR-S4). Heartbeat counters: events observed/published, drops by reason (`debounced`, `secure_input`, `denylist`, `secure_field`, `private_window`, `ax_timeout`, `scrub_error` (capture), `scrub_failure` (gate), `queue_overflow`; K6 adds `quarantined`, `permission_missing`, `observer_timeout`, and the events `quarantine`, `trust_revoked`, `trust_restored`), AX p50/p95 latency, crop count, NATS reconnects. K9a adds the capture heartbeat (section 3, "Capture process as built"): `redactions` (AC7.2), `publish_deferred`, outbox depths and level-triggered `permission_missing`. `seesaw doctor` (AC7.1). Prometheus is an *async consumer* of heartbeats later (constraint: no TSDB before the bus).

- **Settings precedence (issue #48, owner rule 2026-12-11).** Arguments win, then the environment, then the static config file, then the default, for every setting. Only the winning layer is read and checked; an error names that layer (`--url`, `SEESAW_NATS_URL`, `nats.url`, ...) and never echoes a value; an empty environment value counts as unset. Secrets are not settings: they come from the environment or fnox and never from the file.

  | Setting | Argument | Environment | `capture.toml` | Commands |
  |---|---|---|---|---|
  | NATS URL | `--url` | `SEESAW_NATS_URL` | `[nats] url` (capture, doctor) | provision, gate, capture, doctor (`seesaw.settings.resolve_nats_url`) |
  | Log level | `--log-level` | `SEESAW_LOG_LEVEL` | `[log] level` (capture) | gate, capture (`seesaw.log.resolve_level`) |
  | Capture heartbeat | none | `SEESAW_CAPTURE_HEARTBEAT_S` | `[nats] heartbeat_s` | capture; doctor (its heartbeat wait, and a bad value is a `config.env` FAIL) |
  | Gate tuning | none | `SEESAW_GATE_*` | none (the gate has no file) | gate |

  The denylist has no environment layer: it only adds, from the file and its hot reload. Which further file settings get an environment layer is provisional (decided with data after E1).

## 12. Test strategy (TDD, outside-in)
1. Contract tests first (schemas + fixtures); gate and capture are built against them.
2. Gate: in-memory fakes for `RawSource/PayloadStore/MemoPublisher`; then integration against an ephemeral `nats-server` on a random port with the real account config (the same harness proved the permission model).
3. Capture: fake `AxNode` trees (Chromium-like, terminal-like, hostile: huge/deep/slow); timeouts simulated; privacy property tests (hypothesis) asserting no planted secret survives.
4. Real-PyObjC tests are thin and run only on the owner machine (marked `manual`), driven by a fixture app (TextEdit) and the real apps in E1.
5. Perf tests: scrubber budget, extraction deadline enforcement, queue overflow behaviour.

## 13. Research summary (sources, alternatives, recommendations)

All claims below were checked on 2026-12-02 unless marked otherwise.

### R1 Julia 1 (Supersonic Labs)
- **Exists.** Hugging Face `SupersonicLabs/Julia-1` (created 2026-09-23, updated 2026-11-09), Apache-2.0, 144.3M parameters, fine-tuned from JHU CLSP `mmBERT-small` (multilingual ModernBERT-style encoder), 550.5 MiB FP32 safetensors, PyTorch runtime in the repo (CPU or CUDA). Interface: `state` + `question` + 2-20 options -> chosen option and probabilities (`choice`, `score`, `noul`), 8192-token limit (benchmarks used 1024).
- **Self-reported quality:** typed decisions 73.15% (1,463/2,000); AG News pilot 94/100; Emotion 86/100; Banking77 pilot 64/100 with shortlisting; CPU FP32 reproduction 426/600 choice, 542/800 score, 483/600 noul. The card itself warns the model compares supplied options and cannot supply missing facts. **It was not benchmarked on a "drop/aggregate/publish" task**; fit for this gate is unproven.
- **Planning-chat claims vs reality:** "144M ModernBERT" - true (via mmBERT). "ONNX" - the `Julia-1-ONNX` repo is a *browser WebGPU* export with a Rust/WASM tokenizer (published 75.5 ms/decision in Brave on Linux; not a CPU/CoreML package). "CoreML" - **no CoreML artifact exists** (not found). "<40 ms on Apple Silicon" - **no vendor-published Apple Silicon figure.** The vendor's CPU reproduction took ~0.3 s/question on 4 threads (hardware unstated).
- **Measured here (my own probe, treat as indicative):** `ggml-org/Julia-1-GGUF` (Q8_0, 168 MB, rev 28ada03) served by Homebrew `llama-server` build 12774 on this M5 Max via the `/v1/systemone` API (llama.cpp PR #29818, merged 2026-10-02). Warm HTTP latency, 6-8 requests each: ~8 ms at 82 input tokens, ~14 ms at 749 tokens, ~25 ms at 1,188 tokens; first request 18-154 ms. Requires `-b 2048 -ub 2048` (default physical batch 512 rejects longer inputs). Single prompt shape, one machine (high-end), accelerator vs CPU backend not confirmed from logs, **accuracy not evaluated**. I did not install the vendor Python package (would execute vendor code).
- **Newer family members exist** (HF listing): Julia-1.5, Julia-2, Julia-2-Flash, Julia-2-Nano (Julia-2 tagged Qwen3.5-based with vision/audio); not evaluated.
- **Recommendation:** ship the heuristic gate behind `DecisionModel` (section 8). The most promising later swap-in is the GGUF + `llama-server` sidecar (out-of-process, ~170 MB, no PyTorch in the gate); alternatives: vendor PyTorch CPU (550 MB FP32, Python deps), `onnxruntime` 1.32.0 with the browser ONNX export (custom tokenizer work, no CoreML). Gate evaluation against owner-labelled captures is PLAN J1; sources: https://huggingface.co/SupersonicLabs/Julia-1, https://huggingface.co/SupersonicLabs/Julia-1-ONNX, https://huggingface.co/ggml-org/Julia-1-GGUF, https://github.com/ggml-org/llama.cpp/pull/29818.

### R2 Packaging and TCC identity
See section 10 (Briefcase recommended; py2app fallback; PyInstaller/plain venv rejected). Sources: PyPI release metadata; https://briefcase.readthedocs.io/en/stable/reference/platforms/macOS/app.html (console apps are `.pkg`; GUI apps `.app/.dmg/.zip`; `--identity` signing). TCC/designated-requirement behaviour confirmed by spike S1 on this machine (section 10.1).

### R3 AX from Python
PyObjC 13.1 (2026-11-24) exposes the needed AX API (verified by import). Threading model in section 3. Alternatives: (a) PyObjC + 3-thread bridge (**recommended**); (b) rubicon-objc CFRunLoop-based asyncio loop (maintained, 0.6.0); (c) native Swift helper process emitting JSON to Python (most robust AX but breaks D1's "Python runtime" intent and adds a second signed binary - not chosen). Sources: PyPI metadata; local SDK headers; PyObjC attribute check.

### R4 Crops
ScreenCaptureKit `SCScreenshotManager` (macOS 14+) recommended; `CGWindowListCreateImage` obsoleted in macOS 15 per the installed SDK header. Object Store for images (KV 1 MiB limit measured). Source: `/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk` headers (`CGWindow.h`, `SCScreenshotManager.h`); NATS spike.

### R5 NATS
Section 9, all behaviours from a local throw-away server (2.15.3) and nats-py 2.17.0: KV 900 KiB put OK, 2 MiB fails with `MaxPayloadError`; Object Store 3 MiB OK; stream with `Nats-Msg-Id` duplicate detection (`duplicate=True` on second publish); account quota enforcement; permission denials.

### R6 Secure input and secret scrubbing
`IsSecureEventInputEnabled` (Carbon HIToolbox, `AVAILABLE_MAC_OS_X_VERSION_10_3_AND_LATER`) callable through `ctypes` (verified). `AXSecureTextField` subrole. Scrubbing: vendored gitleaks v8.30.1 rules (MIT, project pushed 2026-11-25) with google-re2 (221/221 compile). Alternatives and rejection reasons in section 5.1.

## 14. Risks
| Risk | Mitigation |
|------|-----------|
| TCC identity unstable under Briefcase/dev builds | Spike S1 before building capture; fallback py2app; dev uses terminal grants |
| Ghostty AX text may be absent | US4 crop fallback; E1 verification |
| Secure input stuck "on" (apps with Secure Keyboard Entry enabled, e.g. terminals) suppresses everything | Surfaced by counters and `doctor`; policy knob (F3) |
| AX hangs in a misbehaving app | per-call timeout, deadline, quarantine |
| `/v1/systemone` and `_AXUIElementGetWindow` are young/private APIs | Isolated behind interfaces; fallback window matching |
| Existing NATS clients disrupted during migration | Rehearsal on a copy, backup, rollback; fallback option B |

## 15. Findings that challenge decisions

None of these changes a decision. Owner resolutions (DECISION.md R1-R5) are noted inline.

- **F1 - D5 (crops) vs D7 ("nothing sensitive may reach the bus").** The scrubber cannot inspect pixels, so a window crop can contain secrets visible on screen (tokens in a terminal, a revealed password, private messages). D7 as written cannot be guaranteed for crops. Enforceable mitigations: no crop under secure input, with a secure field focused, in denylisted apps, in private browser windows; crops only when AX is degraded; 24 h TTL; per-app rate limit; separate Object Store that the owner can purge (`nats object rm`) and a config switch `crops.enabled=false`. Possible later hardening (not v1): local OCR + scrub and drop crops with matches. **Resolved (R1):** residual risk accepted absent data; `crops.enabled` becomes a user opt-in/out setting (default open). *K8 (2026-12-09):* "default open" here is superseded by SPEC AC4.1 (g) v1.1 and the external review: crops ship with `crops.enabled=false` until E1 has verified suppression live (section 6 "Crops as built").
- **F2 - D4 ("separate account ... without breaking existing users").** Achievable, but not by a config reload: any `accounts{}` block makes anonymous clients fail, and existing JetStream data lives under the `$G` directory, so keeping existing users working needs `no_auth_user` -> a new `LEGACY` account plus a one-time store-directory move and restart (section 9.5). Consumer-state preservation (169 durable/ephemeral consumers) was not verified. Fallback: a second dedicated server (option B). **Done (2026-12-02):** option A applied with no consumer loss. The server also currently listens on all interfaces without auth. **Resolved (R2):** SeeSaw presumes a user-installed local NATS; ship setup docs plus a sample account config; migrating an existing server is the user's ops step. Alternative buses (Redpanda, Valkey streams) are future work behind the existing ports.
- **F3 - D7 secure keyboard input.** `IsSecureEventInputEnabled()` is system-wide and cannot say *which* app holds it. Terminals offer a "Secure Keyboard Entry" option, and a stuck secure-input state is a known failure mode; with the literal D7 rule SeeSaw goes silent in those cases. v1 follows D7 strictly and makes the state visible; a `frontmost_only` relaxation needs an owner decision. **Deferred (R3):** keep strict in v1; a user toggle is likely later.
- **F4 - D1/D2 (TCC).** Switching from the local dev certificate to Developer ID changes the designated requirement and resets Accessibility/Screen Recording grants. Not a contradiction; an owner re-grant step. Ad-hoc dev builds would reset grants on every build; all builds must be signed with a stable identity.
- **F5 - Planning-chat claims.** "Julia 1 on CoreML/ONNX in <40 ms" is only partly supported: model exists and is permissively licensed; no CoreML build; ONNX is browser-only; sub-40 ms was observed here only through the GGUF/llama.cpp path (8-25 ms), unvalidated for accuracy on this task. D2's heuristic-first approach already accounts for this.
- **F6 - D6 acceptance.** **Resolved (R5):** iTerm2 is now installed (bundle id verified); Arc is dropped from scope. Ghostty's AX behaviour is still unverified (E1).
