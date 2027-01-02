---
name: qemu-lab
description: "Test changes on real disposable QEMU/KVM VMs (Debian / Arch Linux; minimal, KDE desktop, LUKS-encrypted) with the qemu-lab MCP tools and repeatable labtest definitions. Use it without being asked before reporting a change as tested if it touches installers or install scripts, package upgrades (pacman/apt), systemd units/services/timers, boot/reboot/shutdown, bootloader/initrd/kernel, disk encryption, networking/firewall or the desktop - mocks and sourced scripts do not count. Also when the user wants to test software in a VM or mentions QEMU, qemu-lab, test VMs or test machines."
---

# qemu-lab

Disposable QEMU/KVM machines for testing software. Every VM boots from a read-only pool image with its own
copy-on-write disk: changes survive guest reboots and resets until `vm_destroy`. Tools come from the
`qemu-lab` MCP server (the qemu-lab plugin or `qemu-lab integration install claude`); if they
are missing, the server was added after the session started: restart the session (`/mcp` shows it).
If the tools are still missing or the server cannot start, the host is not set up: ask the user
to run in a normal terminal (sudo prompts need one): install pipx (distro package, e.g.
`sudo pacman -S python-pipx` / `sudo apt install pipx`), `pipx install mcp-qemu-lab`, `qemu-lab setup`.

## Rules

- **When to use, unasked:** before reporting a change as tested or done, test it in a qemu-lab VM if it
  touches installers, package upgrades, systemd units/timers, boot/reboot/shutdown, bootloader/initrd/
  kernel, disk encryption, networking/firewall or the desktop. Mocks, sourced scripts and faked
  pacman/systemctl/shutdown do not count; if you can't run qemu-lab, say the change is untested.
- **Testing policy:** when you test software with qemu-lab, capture the test as a labtest definition in
  the project (`tests/qemu-lab/labtest.yaml`; add scenarios to an existing one, no parallel files):
  `test_guide` (or `qemu-lab test init`) → write it → `test_validate(path)` → `test_run(path)` →
  `test_status(run_id, wait_s=20)` until done → `test_report(run_id)`. Quote the report's L0 line; never
  summarize or override results yourself. Use the manual vm_* tools only to explore or debug. Commit the
  definition with the project.
- VMs are ephemeral: destroyed when your session ends, after 30 min without tool calls, or at TTL (default
  60 min). Pass `persist=true` only if the user asked to keep the VM. Clean up with `vm_destroy_mine`.
- VMs are per project: sessions in other projects never see yours. Other sessions of the same project
  may: `vm_list` shows `owner` (project, pane, client, label) and `mine`; act only on your own VMs.
- No VM count limit: `capacity` shows free RAM/vCPUs/disk; `vm_create` fails (or queues with `wait_s`)
  when the host is full. `host_info` lists capabilities (tpm, shares, lab networks).
- Credentials (user, password, root_password) and the LUKS passphrase come back from `vm_create` / `vm_info`.
- Coordinates are pixels of the latest `screenshot`. Typing uses the image keymap.
- Never assume the screen is broken when it is black: KDE greeters can take 1-2 min under load. Use
  `vm_wait_ready` and `wait_screen_stable(require_content=true)`; a `stale` screenshot means QEMU still
  shows its "display not initialized" frame, retry shortly.

## Manual flows (exploring, debugging, interactive work)

Console / boot test:
1. `images_list` → `vm_create(image="debian-minimal", wait_ready="login")`
2. `serial_expect(regex="login: ?$")`, wait ~2 s, `serial_write(user)`, `serial_expect("Password")`,
   `serial_write(password)`; or simply `guest_exec(command=...)` (runs as root).
3. `vm_power(action="reset")` returns `serial_cursor` → `serial_expect(regex, cursor=...)` to watch the reboot.
4. `vm_destroy`. LUKS: `vm_create(luks_autounlock=true)`, or `serial_write(luks_passphrase)` at boot_state `passphrase`.
   Boot chain: `secure_boot="setup-mode"|"enforcing"` (signed images), `tpm=true`; labtest: `tpm`, `luks`, serial steps.

Desktop (KDE): `vm_create(image="debian-kde", wait_ready="greeter")` → `wait_screen_stable(require_content=true)`
→ `left_click` the password field → `type(password + "\n")` → `vm_wait_ready(target="desktop")` →
`screenshot`, `left_click`, `type`, `key("ctrl+alt+t")` …

Install the software under test: `guest_file_write(path, content, encoding="base64", mode="0755")` for
binaries, `guest_copy_from_share(share, path, dest)` from an admin-configured share (`host_info.shares`), or
download inside the guest (`network="nat"` has internet; apt/pacman work).

Long commands (> 60 s: builds, apt/pacman upgrades): `guest_exec(command, background=true)` → `pid`, then
poll `guest_exec_status(pid)` (output so far included) or `guest_exec_kill(pid)`. Files: `guest_file_write`
creates 0644 files; use `mode`, `owner="user"` and `create_parents=true` as needed.

Several machines: create them with the same `lab_network="name"`: a second NIC on a private segment,
stable IPs (`10.77.<n>.x`) and names `<vm-name>` / `<vm-name>.lab`; `lab_network_info(name)` lists members.
`lab_dhcp=false` (first member decides) for static setups: configure `suggested_ip` yourself.

Snapshots: `snapshot_save(tag)` before risky steps, `snapshot_load(tag)` to retry (RAM + disk + UEFI vars).

## Tools (qemu-lab 0.1.6; all per-VM tools take `vm` = id or name)

**Discover**
- `images_list`: List bootable images (name, distro, role, firmware, luks, secure_boot_signed, version).
- `host_info`: Host capabilities: kvm, tpm (swtpm), passt, display, secure-boot firmware, lab networks, configured shares (names usable in vm_create/guest…
- `capacity`: Show host and per-tenant resource usage/limits (VMs, RAM, vCPUs, disk) plus host capabilities.

**Lifecycle**
- `vm_create`: Create and boot a VM from a pool image.
- `vm_wait_ready`: Wait for a boot milestone (via the guest agent): agent = agent answers; login = system up (systemctl running/degraded); greeter = display-m…
- `vm_list`: List your tenant's VMs: status, boot_state, owner (session/client/label), mine, persist, lab network/IP, TTL and idle expiry.
- `vm_info`: VM details: status, credentials, LUKS passphrase, keymap, screen size, recent power events.
- `vm_power`: Power control: reset=hard reboot, powerdown=ACPI shutdown request, poweroff=hard off, start=power on again.
- `vm_extend_ttl`: Make the VM expire `minutes` from now.
- `vm_destroy`: Stop the VM and delete its disk overlay and all state.
- `vm_save_image`: Save the VM's current disk as a new pool image (only when explicitly asked to).
- `lab_network_info`: Members (name, id, ip, mac) and subnet of one of your lab networks.

**Screen & input**
- `screenshot`: Capture the VM display (PNG).
- `wait_screen_stable`: Wait until the display stops changing for stable_s seconds; returns a screenshot plus changed_ratio, stale, content_ratio (share of non-bac…
- `left_click`: Left-click at (x, y).
- `click`: Click a mouse button at (x, y), optionally double/triple.
- `mouse_move`: Move the pointer to (x, y) (hover).
- `left_click_drag`: Press at (x1, y1), drag to (x2, y2), release.
- `mouse_down`: Press and hold a mouse button (optionally move to x, y first).
- `mouse_up`: Release a mouse button (optionally move to x, y first).
- `scroll`: Scroll the mouse wheel at (x, y).
- `type`: Type text on the VM keyboard using the image's keymap ('\n' = Enter).
- `key`: Press a key or key combination (optionally hold it, or repeat).

**Serial console**
- `serial_read`: Read serial console output (ANSI stripped) from cursor; returns text and next cursor.
- `serial_write`: Send text to the serial console (adds Enter unless enter=false).
- `serial_key`: Send a control key to the serial console.
- `serial_expect`: Wait for serial output matching regex.

**Guest agent**
- `guest_ping`: Check whether the in-guest agent (qemu-guest-agent) answers.
- `guest_exec`: Run a shell command as root via the guest agent; returns exit_code, stdout, stderr.
- `guest_exec_status`: Status of a guest_exec command: exited, exit_code, stdout/stderr (so far).
- `guest_exec_kill`: Send a signal to a running guest_exec command; returns its status.
- `guest_file_write`: Write a file in the guest (text, or binary as base64; up to host_info.max_file_transfer_mb).
- `guest_file_read`: Read a file from the guest; auto returns text for UTF-8, otherwise base64.
- `guest_copy_from_share`: Copy a (binary) file from an admin-configured host share into the guest via the agent.

**Snapshots**
- `snapshot_save`: Save full VM state (RAM + disk + UEFI vars) under tag.
- `snapshot_load`: Restore the VM to a saved snapshot.
- `snapshot_list`: List snapshots of a VM.
- `snapshot_delete`: Delete a snapshot.

**labtest**
- `test_guide`: How to write a labtest definition (repeatable multi-VM test): overview with the workflow, steps, variables, tap (guest script helper), resu…
- `test_validate`: Validate a labtest definition (schema + references + params resolved into vms[], images checked against the pool; no VMs); errors carry JSO…
- `test_run`: Start a labtest run in the background (own VMs, lab networks, teardown); returns run_id.
- `test_status`: Run state, progress events after since_cursor, summary; verdict and L0 line when done.
- `test_report`: Results of a finished run: summary (verdict, L0, failing points), TAP 14, record JSON, JUnit, CTRF.
- `test_cancel`: Stop a run: jobs are killed, evidence collected, VMs torn down; verdict aborted.
- `test_list`: This project's (tenant's) labtest runs, newest first.

**Other**
- `vm_destroy_mine`: Destroy every VM created by this session (never other sessions' VMs).
