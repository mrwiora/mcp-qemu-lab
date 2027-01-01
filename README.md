<p align="center">
  <img src="https://raw.githubusercontent.com/mrwiora/mcp-qemu-lab/main/docs/assets/qemu-lab-icon.png" alt="mcp-qemu-lab" width="112">
</p>

<h1 align="center">mcp-qemu-lab</h1>

<p align="center"><b>Give your coding agent real machines to test on.</b></p>

<p align="center">
  <a href="https://pypi.org/project/mcp-qemu-lab/"><img src="https://img.shields.io/pypi/v/mcp-qemu-lab" alt="PyPI"></a>
  <a href="https://registry.modelcontextprotocol.io/v0.1/servers?search=mcp-qemu-lab"><img src="https://img.shields.io/badge/MCP%20Registry-io.github.mrwiora%2Fmcp--qemu--lab-6f42c1" alt="MCP Registry"></a>
  <a href="https://github.com/mrwiora/mcp-qemu-lab/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-blue" alt="License"></a>
  <img src="https://img.shields.io/badge/host-Linux%20%2B%20KVM-informational" alt="Linux + KVM">
</p>

<!-- mcp-name: io.github.mrwiora/mcp-qemu-lab -->

Your agent changed an installer, a systemd timer or a boot setting and says "tested". With
mocks. mcp-qemu-lab lets Claude Code (and pi, and other MCP clients) spin up a throwaway
Debian or Arch Linux VM, install your change, reboot it, watch the boot, log in, click
through the desktop, and tell you what actually happened. Then it throws the VM away.

> **You:** "Check that my package survives a reboot on Arch."
>
> **Claude:** creates a VM, installs the package, reboots, waits for the login prompt,
> checks the service, and reports `PASSED: 4 pass, 0 fail` from a test file it left in
> your repo, so you, CI or the next agent can run the same test again.

## Quickstart

You need a Linux PC or server with hardware virtualization (KVM) and Python 3.12+.
Everything else is checked and set up for you.

**1. Install qemu-lab** with pipx (from your distribution):

```sh
sudo pacman -S python-pipx      # Arch     | Debian/Ubuntu: sudo apt install pipx | Fedora: sudo dnf install pipx
pipx install mcp-qemu-lab
```

**2. Set up this machine and connect Claude Code:**

```sh
qemu-lab setup
```

`qemu-lab setup` checks your host and walks you through what is missing. It shows every
command before it runs and asks first:

- **KVM access:** if your user may not use `/dev/kvm` yet, it adds you to the `kvm` group
  (`sudo usermod -aG kvm $USER`). *This lets your user start hardware-accelerated virtual
  machines. It takes effect after you log out and back in.*
- **Host packages:** QEMU, UEFI firmware and image-build tools, if missing.
- **A first image:** Debian minimal (about 5 minutes; `--images all` builds all six).
- **Claude Code:** starts the qemu-lab service, registers the MCP server and installs the
  skill. Add `--agent pi` for pi, or `--plugin` if you use the Claude Code plugin (below).

If you were just added to the `kvm` group, log out and back in, then run `qemu-lab doctor`.

<details>
<summary>Prefer to do it by hand?</summary>

```sh
sudo usermod -aG kvm $USER                       # then log out and back in
sudo pacman -S qemu-base edk2-ovmf bubblewrap git # package names for your distro: qemu-lab doctor
pipx install mcp-qemu-lab
qemu-lab doctor
qemu-lab images build debian minimal             # or: qemu-lab images build --all
qemu-lab integration install claude              # service + MCP server + skill
```

</details>

*Prefer the Claude Code plugin?* Run `qemu-lab setup --plugin` (service only), then in
Claude Code:

```text
/plugin marketplace add mrwiora/mcp-qemu-lab
/plugin install qemu-lab@mcp-qemu-lab
```

Use either the plugin or the plain integration, not both. Installing the plugin alone is not
enough: the VMs run in the qemu-lab service on your machine, which steps 1 and 2 set up.

**3. Try it.** Start `claude` in one of your projects (`/mcp` shows `qemu-lab` connected)
and ask:

- "Start a Debian VM and show me its login screen."
- "Test that our install script works on a fresh Debian, including a reboot."
- "Write a labtest that checks nginx serves our page, and run it."

More images (Arch Linux, KDE Plasma desktops, LUKS-encrypted disks):
`qemu-lab images build --all`. Something not working? `qemu-lab doctor` tells you what and
how to fix it.

## Why you'll like it

- **Real systems, not mocks.** Package upgrades, systemd units, reboots, boot loaders,
  encryption, firewalls and desktops show their bugs only on a real machine. Claude reaches
  for qemu-lab on its own when a change touches them.
- **Claude sees everything.** From the first firmware line on the serial console to the
  desktop screenshot, with real keyboard and mouse input.
- **Tests you can share.** Every test becomes a small *labtest* file in your repository.
  Anyone can rerun it: you, CI or another agent. Results come as a one-line verdict, TAP,
  JSON, JUnit or CTRF.
- **Light on your disk.** VMs share read-only images and store only their own changes: all
  six images take about 8.6 GB, and a fresh VM starts at a few megabytes.
- **Safe for many agents at once.** Each project sees only its own VMs. VMs clean themselves
  up when the session ends or sits idle.
- **Multi-VM setups.** Private networks between VMs for client/server, firewall and VPN tests.
- **No root, no libvirt.** Everything runs as your user.

## A test you can hand over

```yaml
# tests/qemu-lab/labtest.yaml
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

Claude writes and runs these for you. `qemu-lab test init` gives you a starter file.

## Learn more

| Topic | Where |
|---|---|
| Setup for Claude Code, pi and other MCP clients | [docs/agents.md](https://github.com/mrwiora/mcp-qemu-lab/blob/main/docs/agents.md) |
| Writing and running tests (labtest) | [docs/labtest.md](https://github.com/mrwiora/mcp-qemu-lab/blob/main/docs/labtest.md) · [spec](https://github.com/mrwiora/mcp-qemu-lab/blob/main/docs/labtest-spec.md) |
| Images: what's included, building, adding your own | [docs/images.md](https://github.com/mrwiora/mcp-qemu-lab/blob/main/docs/images.md) |
| How it works: daemon, tools, security, configuration | [docs/server.md](https://github.com/mrwiora/mcp-qemu-lab/blob/main/docs/server.md) |
| Releasing | [docs/releasing.md](https://github.com/mrwiora/mcp-qemu-lab/blob/main/docs/releasing.md) |

## Status

Version 0.1, used daily with several agents in parallel. Linux x86_64 hosts with KVM.
Windows guests are not provided yet. Found a bug or have an idea? Please
[open an issue](https://github.com/mrwiora/mcp-qemu-lab/issues).

## Contributing

Contributions are welcome, see [CONTRIBUTING.md](https://github.com/mrwiora/mcp-qemu-lab/blob/main/CONTRIBUTING.md).

## License

GPL-3.0-or-later, see [LICENSE](https://github.com/mrwiora/mcp-qemu-lab/blob/main/LICENSE).
