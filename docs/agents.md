# Using qemu-lab from coding agents

qemu-lab has two parts: the **daemon** (`qemu-lab serve`, owns all VMs, normally a systemd user
service) and the **MCP front-end** each agent session starts (`qemu-lab mcp-stdio --tenant auto`, a
small stdio proxy). The proxy derives the tenant from the project (git top level, else the working
directory), so every project sees only its own VMs and test runs. Agents also get a **skill**
(`SKILL.md`) that tells them when and how to use the lab; it is generated from the installed version
(`qemu-lab skill --agent claude|pi`).

Install the Python package first (it provides both commands) and build an image:

```sh
pipx install mcp-qemu-lab        # or: uv tool install mcp-qemu-lab
qemu-lab doctor
qemu-lab images build debian minimal
```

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

The plugin's `.mcp.json` runs `qemu-lab mcp-stdio --tenant auto` from `PATH`, so the front-end always
matches the installed daemon version (an `uvx`-launched copy could drift from the daemon after an
upgrade). Use one way, not both: both register an MCP server named `qemu-lab`. Restart running Claude
sessions after installing.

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
