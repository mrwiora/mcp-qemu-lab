# mcp-qemu-lab

Disposable QEMU/KVM test machines for LLM agents. An agent asks for a Debian or
Arch Linux machine (minimal, KDE desktop, or with an encrypted disk), drives it
through the serial console, the screen, mouse and keyboard, and the guest agent,
reboots it as often as it needs (disk changes are kept), and throws it away.
Several agents can do this at the same time without seeing each other's machines.
Repeatable multi-VM tests are written as labtest definitions and run by qemu-lab itself
(`qemu-lab test run …`, verdict + TAP + JUnit/CTRF; see [docs/labtest.md](docs/labtest.md)). Policy for
agents (part of the MCP instructions and the skill): tests become a `tests/qemu-lab/labtest.yaml` in the
project, run with `test_run` and reported from `test_report`; manual VM work is for exploring and
debugging. `qemu-lab test init` scaffolds the files, `test_guide` / `qemu-lab test guide` explains them.
An agent's VMs can share a private lab network (stable DHCP addresses, `<vm>.lab` names) for
client/server tests, and binaries can be copied in through the guest agent.

Intended for testing applications under development: desktop applications,
boot integration (LUKS unlock, display manager, systemd units), installers.

```
images/ (mkosi recipes) ──build.sh──▶ pool/<image>@<version>.qcow2  (read-only, shared)
                                              ▲ backing file
LLM agents ──MCP (token per agent)──▶ qemu-lab daemon ──▶ QEMU VM: own overlay disk, UEFI vars,
                                                         serial log, UNIX sockets, TTL
```

## Pieces

| Part | What it does | Docs |
|---|---|---|
| `images/` | mkosi recipes for every distro × role × disk combination, `build.sh`, `smoke-test.py` | [docs/images.md](docs/images.md) |
| `pool/` | Built images (versioned qcow2 + JSON manifest, `latest` symlinks); not in git | [docs/images.md](docs/images.md) |
| `mcp_qemu_lab/` | Daemon, MCP server and CLI (Python) | [docs/server.md](docs/server.md) |
| `tests/` | Unit tests, integration tests, `acceptance.py` (every image in parallel over MCP) | [docs/server.md](docs/server.md#testing) |

## Images

`debian-minimal`, `debian-minimal-luks`, `debian-kde`, `arch-minimal`,
`arch-minimal-luks`, `arch-kde`. All UEFI, serial console on `ttyS0`, test user
`tester`/`tester` (passwordless sudo), root `root`, LUKS passphrase
`qemu-lab-luks`. A minimal image takes about 0.5–0.8 GB on disk, a KDE image about
2 GB; each VM adds only the blocks it changes.

## Getting started

```sh
# 1. tools (once): mkosi checkout and the Python environment
git clone https://github.com/systemd/mkosi .tools/mkosi && git -C .tools/mkosi checkout v27.1
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'

# 2. images (rebuild regularly instead of updating machines)
images/build.sh all                        # or: images/build.sh debian kde
images/smoke-test.py debian-minimal        # optional: boot check without the server

# 3. server + Claude integration (idempotent; re-run after every update)
.venv/bin/qemu-lab integration install claude
#   → systemd user unit (started), `claude mcp add -s user qemu-lab -- qemu-lab mcp-stdio --tenant auto`,
#     ~/.claude/skills/qemu-lab/SKILL.md generated from the installed tool list
.venv/bin/qemu-lab integration status claude
```

New Claude sessions then have the `qemu-lab` tools and the skill. Each project (git toplevel, or the
directory Claude runs in) is its own tenant: sessions only see the VMs of their project. For remote or
non-Claude clients there is the token-based HTTP endpoint (`qemu-lab token create <name>`,
`integration install claude --http`); see docs/server.md.

Then ask the agent, for example: *"Create an arch-kde VM, log in on the SDDM
screen, open Konsole and show me `uname -a`."*

## How it avoids the old problems

- **Disk space:** one read-only base per image; each VM gets a copy-on-write
  overlay that is deleted with the VM.
- **Parallel use:** a single daemon manages any number of VMs for any number of
  agents. Each project (tenant) only sees its own VMs. Admission is based on free
  RAM, vCPUs and disk space only — no fixed VM count limits.
- **Different machines:** roles and disk layouts are mkosi profiles that combine
  freely, for Debian and Arch from the same recipes.
- **Updates:** `images/build.sh` publishes a new version atomically; running VMs
  keep the version they started with; `qemu-lab pool gc` removes unused versions.
- **Boot interaction:** QEMU starts paused, so the serial log has every byte from
  the firmware on. `serial_expect` / `serial_write` handle prompts such as the
  LUKS passphrase; screenshots and input work from the firmware screen to the desktop.

## Verifying a checkout

```sh
.venv/bin/pytest                           # unit tests (seconds)
.venv/bin/pytest -m integration -s         # real VMs from the pool (minutes)
.venv/bin/python tests/acceptance.py       # every pool image in parallel, one agent each
```

## Not covered (yet)

- Windows guests: the server only needs a qcow2 + manifest in `pool/`, but no
  Windows image recipe exists.
- TPM2 (needs `swtpm` on the host) and the `passt` network backend (better
  isolation of the guest from host services) are implemented but untested here
  because neither is installed.
- GRUB, initramfs-tools and mkinitcpio boot chains: the images use systemd-boot,
  a UKI and mkosi's systemd initrd (see docs/images.md for how to add a profile).
