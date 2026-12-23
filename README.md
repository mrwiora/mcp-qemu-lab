# mcp-qemu-lab

**Real machines for your coding agent.** mcp-qemu-lab gives Claude Code, pi and other
MCP clients disposable QEMU/KVM virtual machines (Debian and Arch Linux; minimal, KDE
desktop, LUKS-encrypted) that the agent can boot, watch, type into, reboot and throw away,
and a test protocol that turns what the agent did into a repeatable, shareable test.

<!-- mcp-name: io.github.mrwiora/mcp-qemu-lab -->

[![License: GPL-3.0-or-later](https://img.shields.io/badge/license-GPL--3.0--or--later-blue)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![Linux + KVM](https://img.shields.io/badge/host-Linux%20%2B%20KVM-informational)

> "Test that my installer survives a reboot on Arch." The agent creates a VM, installs your
> package, reboots it, waits for the login prompt and checks the service, all on a real
> system instead of mocked `pacman`, `systemctl` and `shutdown`.

## Why

- **Mocks don't catch system bugs. VMs do.** Installers, package upgrades, systemd units and
  timers, reboots, boot loaders, disk encryption, firewalls and desktops only show their bugs
  on a real system. With qemu-lab installed, the agent tests such changes in a VM, even when
  nobody asked it to.
- **Sees everything, from the first byte.** Serial console from firmware on (GRUB, LUKS
  passphrase prompt, initrd, login), screenshots of any screen (firmware, display manager,
  Wayland desktop), real USB keyboard and tablet input, and the guest agent for commands and
  files.
- **Tests you can hand over.** The *labtest* protocol describes a test as a file in your repo:
  VMs, networks, artifacts, setup, checks. Any agent, human or CI job runs it the same way
  and gets the same verdict, as a one-line result, TAP 14, a JSON run record, JUnit XML or
  CTRF. Agents exchange test definitions and results, not chat summaries.
- **Small disk footprint.** VMs start from shared read-only images and write only their own
  changes (copy-on-write). All six images together take about 8.6 GB; a new VM starts at a
  few megabytes, and parallel VMs share the same base.
- **Built for many agents at once.** One daemon serves every session. Each project is its own
  tenant and sees only its own VMs and lab networks. VMs are ephemeral by default: they go
  away when the session ends, after 30 minutes without use, or at their TTL.
- **The agent already knows how to use it.** `qemu-lab integration install claude` (or
  `pi`) installs a skill and registers the MCP server. The skill is generated from the live
  tool list, so it never drifts from the installed version.
- **Multi-VM tests are easy.** Private lab networks between an agent's VMs, with stable
  addresses and `<vm>.lab` names, for client/server, firewall and cluster tests.
- **No root, no libvirt.** QEMU runs as your user; images are built unprivileged with
  [mkosi](https://github.com/systemd/mkosi). All control channels are UNIX sockets, and the
  model never gets raw QEMU access or host paths.

## What a run looks like

```yaml
# tests/qemu-lab/labtest.yaml (excerpt)
apiVersion: labtest/v1
name: nginx-smoke
vms:
  - id: web
    image: debian-minimal
setup:
  - id: install
    vm: web
    run: apt-get update -qq && apt-get install -y -qq nginx
suites:
  - id: http
    scenarios:
      - id: serves
        steps:
          - id: port-open
            wait: { vm: web, run: "nc -z localhost 80", timeout: 2m }
          - id: page
            check: { vm: web, run: "curl -fsS http://localhost/", expect: { stdout: "nginx" } }
```

```console
$ qemu-lab test run tests/qemu-lab/labtest.yaml
[   48.6s] pass http/serves/port-open
[   49.9s] pass http/serves/page
labtest nginx-smoke 3f9a2c1e (a1b2c3d) PASSED: 2 pass, 0 fail, 0 skip, 0 todo (50s)
```

The same run is available to agents as `test_run` / `test_status` / `test_report`.
`qemu-lab test init` scaffolds a definition; `qemu-lab test guide` explains the format.

## Install

**Host requirements:** Linux with KVM (`/dev/kvm` accessible, your user in the `kvm`
group), QEMU (x86_64 system emulator and `qemu-img`), OVMF/edk2 UEFI firmware, Python 3.12+,
and for building images `git`, `bubblewrap` and subordinate user ids (`/etc/subuid`).
`qemu-lab doctor` checks all of this and prints the packages to install for your
distribution.

```sh
pipx install mcp-qemu-lab           # or: uv tool install mcp-qemu-lab
qemu-lab doctor                     # host check with fixes
qemu-lab images build --all         # build the six images (about 5 min each, unprivileged)
qemu-lab integration install claude # daemon as systemd user service + skill + MCP registration
qemu-lab integration install pi     # the same for the pi coding agent
```

Start a new agent session and ask it to test something. Already running sessions pick up the
tools after a restart (`/mcp` in Claude Code, `/reload` in pi).

**Claude Code plugin.** Instead of `integration install claude` you can install the plugin
from this repository's marketplace. It brings the skill and the MCP registration; the
`qemu-lab` command and the daemon still come from the Python package:

```sh
pipx install mcp-qemu-lab
qemu-lab integration install claude --service-only   # daemon as systemd user service
claude plugin marketplace add mrwiora/mcp-qemu-lab
claude plugin install qemu-lab@mcp-qemu-lab
```

Use either the plugin or `integration install claude`, not both: otherwise every session
has the server and the skill twice.

**pi coding agent.** `qemu-lab integration install pi` writes the skill to
`~/.pi/agent/skills/` and adds the server to `~/.pi/agent/mcp.json` with
`"exposure": "direct"`. The skill alone is also available as a pi package:
`pi install git:github.com/mrwiora/mcp-qemu-lab`.

**Other MCP clients** talk to the daemon over streamable HTTP on `127.0.0.1:8765/mcp` with
a bearer token per tenant (`qemu-lab token create <name>`, `qemu-lab mcp-config`).
See [docs/agents.md](docs/agents.md).

## Images

| Image | System | Boots to | Size on disk |
|---|---|---|---|
| `debian-minimal` | Debian 13 | serial + text login | 0.5 GB |
| `debian-minimal-luks` | Debian 13, LUKS2 root | passphrase prompt, then login | 0.8 GB |
| `debian-kde` | Debian 13, KDE Plasma | SDDM login screen | 2.0 GB |
| `arch-minimal` | Arch Linux | serial + text login | 1.0 GB |
| `arch-minimal-luks` | Arch Linux, LUKS2 root | passphrase prompt, then login | 1.4 GB |
| `arch-kde` | Arch Linux, KDE Plasma | SDDM login screen | 3.1 GB |

All images boot with UEFI, ship the guest agent and their package manager (agents install
the software under test with `apt` or `pacman`), and give each VM a 20 GB root file system
that only costs what is written. Images are built from the mkosi recipes in
[`images/`](images/) and rebuilt instead of patched: `qemu-lab images build` publishes a new
version atomically while running VMs keep theirs. New roles or distributions are a profile
away ([docs/images.md](docs/images.md)).

## What the agent can do

| Area | Tools |
|---|---|
| Lifecycle | `images_list`, `host_info`, `capacity`, `vm_create` (wait for agent, login, greeter or desktop), `vm_list`, `vm_info`, `vm_power`, `vm_wait_ready`, `vm_extend_ttl`, `vm_destroy`, `vm_destroy_mine`, `vm_save_image` (admin opt-in) |
| Screen and input | `screenshot`, `left_click`, `click`, `mouse_move`, `left_click_drag`, `mouse_down`, `mouse_up`, `scroll`, `type`, `key`, `wait_screen_stable` |
| Serial console | `serial_read`, `serial_write`, `serial_key`, `serial_expect` |
| Guest agent | `guest_ping`, `guest_exec` (also as background job), `guest_exec_status`, `guest_exec_kill`, `guest_file_read`, `guest_file_write` (text or binary), `guest_copy_from_share` |
| State and networks | `snapshot_save`, `snapshot_load`, `snapshot_list`, `snapshot_delete`, `lab_network_info` |
| labtest | `test_guide`, `test_validate`, `test_run`, `test_status`, `test_report`, `test_cancel`, `test_list` |

## How it works

```
 Claude Code / pi ──stdio proxy (tenant = project)──┐
 other MCP client ──HTTP + token────────────────────┤   qemu-lab daemon (systemd user service)
 you ──qemu-lab CLI──────────────────────────────────┘   state on disk, VMs survive restarts
                                                         │
               pool/<image>@<version>.qcow2 (read-only) ─┤ backing file
                                                         ▼
                     QEMU/KVM VM: overlay disk, UEFI vars, serial log, guest agent,
                     NAT NIC + optional lab network NIC, all channels on UNIX sockets
```

## Documentation

- [docs/agents.md](docs/agents.md): setup for Claude Code, pi and other MCP clients
- [docs/labtest.md](docs/labtest.md): the test protocol, user guide ([spec](docs/labtest-spec.md))
- [docs/server.md](docs/server.md): daemon, tools, configuration, security model, multi-tenancy
- [docs/images.md](docs/images.md): images, building, adding roles and distributions
- [docs/releasing.md](docs/releasing.md): how releases are published

## Status and limits

Version 0.1: used daily on an Arch Linux host with several agents in parallel. x86_64
Linux hosts with KVM only. Not tested yet: TPM (needs `swtpm`) and the `passt` network
backend. Windows guests are not provided. Labtest v1 does not resume runs across daemon
restarts; `qemu-lab drain` lets active runs finish before a restart.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Unit tests run anywhere; integration tests need a
host with KVM and the images.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
