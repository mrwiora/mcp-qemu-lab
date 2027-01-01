# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow [SemVer](https://semver.org/).

## [0.1.4] - 2027-01-02

### Added
- `qemu-lab setup`: guided host setup for new machines. Shows every command and asks first:
  adds the user to the group owning `/dev/kvm` (with a warning), installs host packages via
  pacman/apt/dnf/zypper, adds subordinate ids, builds a first image, connects Claude Code
  (or the plugin) and pi. `--dry-run`, `--yes`, `--images minimal|all|none`, `--agent`, `--plugin`.
- `qemu-lab doctor`: detects "in the kvm group but not in this login" and a daemon service
  without KVM access; every failing check prints its fix and points to `qemu-lab setup`.

### Changed
- README quickstart covers host preparation (pipx, `qemu-lab setup`, manual fallback).
- Dependencies: GitHub Actions and the pinned development set updated (Dependabot).

## [0.1.3] - 2027-01-01

### Added
- labtest: `${param.*}` in `vms[].image`, `memory_mb`, `cpus` and `vars`, validated after
  substitution (also by `test validate --param` / `test_validate(params=…)`); the record lists
  the resolved values. One definition can run per distribution:
  `qemu-lab test run def.yaml --param image=arch-minimal`.
- labtest: `--dest` / `test_report(dest=…)` also writes the evidence files listed in the record.

### Docs
- Static lab networks pass 802.1Q-tagged frames: one lab NIC per VM plus VLANs gives
  multi-segment topologies.

## [0.1.2] - 2026-12-23

### Changed
- Plugin MCP launcher reduced to a single `exec` line, so it meets the Claude plugin directory's
  rules for scripts run by local MCP servers (no variables, loops or package-launcher names).

## [0.1.1] - 2026-12-23

### Changed
- Claude Code plugin prepared for the Claude plugin directory: README in the plugin folder that
  states requirements and everything the plugin runs, sends and fetches; the MCP server starts
  through `${CLAUDE_PLUGIN_ROOT}/scripts/qemu-lab-mcp`, which explains how to install qemu-lab
  when it is missing.
- Release workflow fills in a GitHub release that already exists instead of failing.
- README: the plugin and `integration install claude` are alternatives.

## [0.1.0] - 2026-12-21

First public release.

### Added
- Daemon (`qemu-lab serve`) that owns all VMs with on-disk state: VMs survive daemon restarts and are
  re-attached; TTL, idle and session-end cleanup; resource-based admission control.
- MCP server: streamable HTTP on 127.0.0.1 with bearer tokens, and a stdio front-end
  (`qemu-lab mcp-stdio --tenant auto`) with one tenant per project.
- VMs from read-only pool images with qcow2 overlays: UEFI (OVMF, optional Secure Boot), optional TPM
  (swtpm), virtio devices, absolute USB tablet, all QEMU channels on UNIX sockets.
- Tools for screenshots and input (pixel coordinates, `us`/`de` keymaps), serial console with
  cursor/expect, guest agent exec (background jobs, status, kill) and file transfer, snapshots,
  lab networks for VM-to-VM traffic, read-only host shares.
- labtest: declarative multi-VM test definitions (YAML/JSON), runner with TAP 14 parsing, verdict,
  JSON run record, JUnit and CTRF output; `qemu-lab test …` CLI and `test_*` MCP tools.
- Pool images built with mkosi from bundled recipes: Debian and Arch Linux, minimal and KDE, LUKS
  variants (`qemu-lab images build`), and `qemu-lab doctor` for host prerequisites.
- Agent integration: generated skill (`qemu-lab skill --agent claude|pi`),
  `qemu-lab integration install claude|pi`, a Claude Code plugin marketplace, a pi package and an MCP
  registry `server.json`.
