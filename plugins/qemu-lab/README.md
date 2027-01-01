# qemu-lab plugin for Claude Code

Lets Claude test your changes on real, disposable QEMU/KVM virtual machines instead of mocks:
Debian 13 and Arch Linux images (minimal, KDE Plasma desktop, LUKS-encrypted root), driven
through the serial console, screenshots, mouse and keyboard, and the QEMU guest agent. Tests
are written as repeatable *labtest* definitions in your repository and produce a verdict,
TAP 14, a JSON run record, JUnit XML or CTRF.

The plugin contains a skill (when and how to use qemu-lab, the labtest workflow) and the MCP
server registration. The virtual machines themselves are run by the `qemu-lab` daemon from the
Python package [mcp-qemu-lab](https://pypi.org/project/mcp-qemu-lab/), which you install
separately.

## Install

```text
/plugin install qemu-lab --marketplace mrwiora/mcp-qemu-lab
```

(Claude Code 2.1.275 or later; older versions: `/plugin marketplace add mrwiora/mcp-qemu-lab`,
then `/plugin install qemu-lab@mcp-qemu-lab`.) The plugin needs the qemu-lab daemon described
below.

## Requirements

- Linux on x86_64 with KVM (`/dev/kvm` accessible to your user), QEMU, OVMF/edk2 firmware.
  Claude Code only: the plugin's MCP server is a local command, which claude.ai chat ignores.
- The Python package and its daemon, once per machine, in a normal terminal (the plugin cannot
  prepare the host):

  ```sh
  sudo pacman -S python-pipx          # Debian/Ubuntu: sudo apt install pipx   Fedora: sudo dnf install pipx
  pipx install mcp-qemu-lab
  qemu-lab setup --plugin             # guided: KVM group, QEMU/OVMF packages, an image, the daemon service
  ```

  `qemu-lab setup` shows every command and asks before running it (sudo only after your yes);
  `--dry-run` only prints the plan, `--images all` builds all six images. If it adds you to the
  `kvm` group, log out and back in (or reboot) before the first VM, then run `qemu-lab doctor`.
  If Claude reports that the qemu-lab tools are missing or the server cannot start, this step is
  what is missing.

Do not also run `qemu-lab integration install claude` without `--service-only`: it registers
the same server and skill a second time.

## What the plugin runs, sends and fetches

- **Runs:** `scripts/qemu-lab-mcp`, a one-line script that starts `qemu-lab mcp-stdio` from
  your installed package (if `qemu-lab` is not on your `PATH`, the server fails to start with
  "qemu-lab: not found"; install the package as shown above). That process forwards tool calls to the local daemon over a UNIX socket in your
  home directory. Nothing else is executed by the plugin.
- **Sends:** nothing leaves your machine through the plugin. The daemon listens on UNIX sockets
  and, if enabled, on `127.0.0.1` only; there is no telemetry.
- **Fetches:** the plugin fetches nothing. Separately, when you build images, `qemu-lab images
  build` downloads distribution packages from the Debian and Arch Linux mirrors and, if mkosi is
  not installed, a pinned mkosi release from GitHub. Test VMs with `network: nat` can reach the
  internet (for example to install packages); `restricted` and `none` cut that off.
- **Stores:** VM disks (copy-on-write overlays), serial logs and test records under
  `~/.local/state/mcp-qemu-lab/`, images under `~/.local/share/mcp-qemu-lab/pool/`. VMs are
  deleted when the session ends, after 30 minutes without use, or at their time limit.

## Using it

Ask Claude to test something, for example "test that my installer survives a reboot on Arch".
It will create a labtest definition in `tests/qemu-lab/`, run it and report the result line.
Documentation: https://github.com/mrwiora/mcp-qemu-lab (docs/agents.md, docs/labtest.md).

License: GPL-3.0-or-later.
