# Using qemu-lab from coding agents

qemu-lab has two parts: the **daemon** (`qemu-lab serve`, owns all VMs, normally a systemd user
service) and the **MCP front-end** each agent session starts (`qemu-lab mcp-stdio --tenant auto`, a
small stdio proxy). The proxy derives the tenant from the project (git top level, else the working
directory), so every project sees only its own VMs and test runs. Agents also get a **skill**
(`SKILL.md`) that tells them when and how to use the lab; it is generated from the installed version
(`qemu-lab skill --agent claude|pi`).

## Preparing the host (once per machine, in a terminal)

Installing the plugin or MCP entry in an agent does not prepare the host: the daemon needs the Python
package, KVM access, QEMU and firmware, and at least one image. Run in a normal terminal:

```sh
sudo pacman -S python-pipx       # Debian/Ubuntu: sudo apt install pipx   Fedora: sudo dnf install pipx
pipx install mcp-qemu-lab        # or: uv tool install mcp-qemu-lab
qemu-lab setup                   # guided: KVM group, packages, debian-minimal image, Claude integration
```

`qemu-lab setup` runs `qemu-lab doctor`'s checks and turns every failing one into a command. It shows
each command before running it and asks `run it? [y/N]`; `sudo` never runs without that yes (or
`--yes`). Options: `--agent claude|pi|both|none` (default claude), `--plugin` (only the daemon service;
then it prints the two `/plugin` commands), `--images minimal|all|none` (it shows the estimated time and
disk first), `--dry-run` (print the plan, run nothing). Without a terminal and without `--yes` it
refuses.

What it can do:

* **KVM access:** if you are not in the group that owns `/dev/kvm` it prints a warning — this lets your
  user start hardware-accelerated VMs — and runs `sudo usermod -aG <group> $USER`. The group only reaches
  new logins: log out of every session and back in (or reboot), then run `qemu-lab doctor`. `newgrp kvm`
  only helps one shell, not the systemd user service; if doctor reports "daemon KVM access", run
  `systemctl --user restart qemu-lab` after logging back in. If `/dev/kvm` does not exist, virtualization
  is off (BIOS/UEFI setting, nested virtualization, `kvm_intel`/`kvm_amd` module); setup explains, it
  cannot fix that.
* **Packages:** one `pacman`/`apt`/`dnf`/`zypper` command for QEMU, qemu-img, OVMF, and (for image
  builds) bubblewrap, uidmap and git; swtpm and passt are offered separately as optional.
* **Images:** `qemu-lab images build …` (no KVM needed, so this works before you log in again).
* **Agents:** `qemu-lab integration install claude|pi` (or `--service-only` with `--plugin`); this also
  records the path of `qemu-lab` for the plugin launcher. `pipx ensurepath` is offered only as a
  convenience for terminals.

In Claude Code, `! qemu-lab setup --dry-run` shows the plan inside the session. Run the real setup in a
terminal: `!` commands have no interactive terminal, so the confirmations and sudo password prompts
cannot work there (setup refuses instead of hanging).

The manual equivalent: `qemu-lab doctor`, fix what it reports (every failing check prints its command),
`qemu-lab images build debian minimal` (or `--all`), `qemu-lab integration install claude`.

## Claude Code

Either the integration command (writes everything, keeps it current after upgrades):

```sh
qemu-lab integration install claude     # daemon service + skill + `claude mcp add -s user qemu-lab …`
qemu-lab integration status claude
```

or the plugin from this repository's marketplace (skill + MCP entry), plus the daemon service:

```sh
claude plugin marketplace add mrwiora/mcp-qemu-lab
claude plugin install qemu-lab@mcp-qemu-lab
qemu-lab integration install claude --service-only    # the plugin cannot start the daemon
```

The plugin's `.mcp.json` runs `scripts/qemu-lab-mcp`, which hands over to `scripts/find-qemu-lab`: it
starts `qemu-lab mcp-stdio --tenant auto` of your installed package, so the front-end always matches the
installed daemon version (an `uvx`-launched copy could drift from the daemon after an upgrade). Claude Code
started outside a login shell often has only `/usr/local/sbin:/usr/local/bin:/usr/bin` on its PATH, so
the launcher looks in this order: `$QEMU_LAB_BIN`; `qemu-lab` on PATH; the path that `qemu-lab integration
install claude|pi [--service-only]` records in `~/.config/mcp-qemu-lab/qemu-lab-path` (every install
updates it, uninstall removes it); `~/.local/bin/qemu-lab`; the pipx venv; the uv tool directory. If none
exists it logs "qemu-lab not found: install the mcp-qemu-lab package … or set QEMU_LAB_BIN" and exits;
`/mcp` then shows the server as failed. `qemu-lab doctor` checks this ("qemu-lab on PATH"). Use one way,
not both: both register an MCP server named `qemu-lab`. Restart running Claude sessions after installing.

## pi coding agent

```sh
qemu-lab integration install pi         # daemon service + ~/.pi/agent/skills/qemu-lab + ~/.pi/agent/mcp.json
qemu-lab integration status pi
```

The `qemu-lab` entry merged into `~/.pi/agent/mcp.json` (other servers are kept; the previous file is
saved once as `mcp.json.bak`):

```json
{"command": "/abs/path/to/qemu-lab", "args": ["mcp-stdio", "--tenant", "auto"],
 "exposure": "direct", "timeout": 120, "description": "Disposable QEMU/KVM test VMs and labtest runs"}
```

`exposure: direct` declares the tools to the model like built-ins (pi's default, `codemode`, would hide
them behind code execution). pi starts the proxy in the session's working directory; the tenant comes
from its git top level. In a running session `/reload` picks up changes, `/mcp` shows the server;
`pi mcp list` checks it from the shell.

The skill alone is also available as a pi package: `pi install git:github.com/mrwiora/mcp-qemu-lab`
(it ships `pi/skills/qemu-lab`). The MCP entry still comes from `qemu-lab integration install pi`; if
both install the skill, pi keeps the user-level copy and reports a name collision, which is harmless.

## Other MCP clients

Anything that can start a stdio server: run `qemu-lab mcp-stdio --tenant auto` in the project
directory (or `--tenant <name>` for a fixed shared tenant). The MCP registry entry
(`io.github.mrwiora/mcp-qemu-lab`) launches the same via `uvx mcp-qemu-lab mcp-stdio --tenant auto`;
the daemon must still run (`qemu-lab serve` or the service).

Clients that speak streamable HTTP: `http://127.0.0.1:8765/mcp` with `Authorization: Bearer <token>`
(loopback only). `qemu-lab mcp-config` prints the registration for the `default` tenant token; `qemu-lab
token create <tenant>` makes per-tenant tokens. The skill text for such clients: `qemu-lab skill`.
