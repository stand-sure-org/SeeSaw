# pyxis manifests

pyxis (`~/services/pyxis`) puts a launchd agent in a signed app (team WYDW5YU7D6), so Login
Items shows a name, an icon and a developer instead of "fnox" or "Unknown Developer".

| Manifest | Mode | What launchd runs |
| --- | --- | --- |
| `seesaw-gate.pyxis.toml` | wrap | `NMIL SeeSaw Gate.app`'s launcher, which execs `fnox exec -- <venv>/bin/seesaw gate` |
| `seesaw-sidecar.pyxis.toml` | wrap | `NMIL SeeSaw Sidecar.app`'s launcher, which execs `<venv>/bin/seesaw sidecar run ...` |
| `seesaw-capture.pyxis.toml` | bundle | `~/Applications/SeeSaw Capture.app` itself (`scripts/build-capture-app.sh`); TCC grants stay with it |

They were drafted with `pyxis import` from the plists `scripts/seesaw-agents.sh` renders, so
`deno task pyxis diff <manifest>` shows only `+ AssociatedBundleIdentifiers`, `+ Program` and
`- ProgramArguments`.

**After the cutover the manifests own the plists.** pyxis locks each one (`chflags uchg`).
`seesaw-agents.sh install` still updates the venv, the model and the app, and `--load` still
restarts the agents, but it leaves these plists alone. An option that would change one (the
second-opinion mode, capture autostart, `--fnox`, `--llama-server`) has to go in the manifest,
followed by `pyxis install` of that manifest. The installer refuses (exit 2) rather than ignore such an option. In particular the capture
manifest has `run_at_load = true`, so **every routine install after the cutover must pass
`--enable-capture-autostart`**, for example `scripts/seesaw-agents.sh install --load
--enable-capture-autostart`. `uninstall` and `--no-second-opinion` refuse
until `deno task pyxis uninstall <manifest> --restore` has taken the agent back.

**Order.** `seesaw doctor` reads `Program` and the launcher's `CygnusLaunch` arguments only
from the version that added these manifests. So reinstall the venv's seesaw before the
cutover, or the first doctor after it fails.

pyxis installs are done by claude.pyxis, after the owner OKs each one. Nothing in this repo
runs pyxis.
