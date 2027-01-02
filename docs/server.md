# qemu-lab server: daemon, MCP interface and CLI

`qemu-lab` gives LLM agents (and humans) disposable QEMU/KVM machines built from the read-only
image pool (`pool/`, see [images.md](images.md)). An agent can boot a Debian or Arch Linux VM, watch
and drive the firmware/boot loader/LUKS prompt over the **serial console**, see and operate the
**graphical desktop** (screenshots, mouse, keyboard), run commands through the **guest agent**,
reboot it as often as needed with its disk changes kept, snapshot it, and finally throw it away.

```
 LLM agent A ──MCP/HTTP (token A)──┐                      ┌─ QEMU vm 1a2b3c4d (tenant A)
 LLM agent B ──MCP/HTTP (token B)──┤   qemu-lab daemon       │    disk.qcow2 ─backing─▶ pool/debian-kde@v3.qcow2
 Claude Code ──stdio proxy─────────┤   (qemu-lab serve)      ├─ QEMU vm 5e6f7a8b (tenant B)
 human CLI   ──UNIX socket─────────┘   asyncio, 1 process │    disk.qcow2 ─backing─▶ pool/arch-minimal@v7.qcow2
                                       state on disk ─────┘  (all channels: UNIX sockets in 0700 dirs)
```

## Quick start

From PyPI (recommended):

```sh
pipx install mcp-qemu-lab            # or: uv tool install mcp-qemu-lab
qemu-lab setup                       # guided: KVM group, packages, first image, Claude integration
# or step by step:
qemu-lab doctor                      # KVM, QEMU, OVMF, mkosi prerequisites; prints fixes per distribution
qemu-lab images build debian minimal # first image (~5 min); --all builds the whole matrix
qemu-lab integration install claude  # service + MCP registration + skill (idempotent); or: … install pi
```

From a source checkout (development):

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[test]' -c constraints.txt
.venv/bin/qemu-lab integration install claude
```

Other agents and clients (Claude Code plugin, pi, generic MCP over HTTP): see [agents.md](agents.md).

`qemu-lab integration install claude [--dry-run] [--no-service] [--service-only] [--http]`:

* writes `~/.claude/skills/qemu-lab/SKILL.md` (same text as `qemu-lab --skill` / `qemu-lab skill`,
  generated at runtime from the real MCP tool list, so it matches the installed version);
* installs `~/.config/systemd/user/qemu-lab.service` (ExecStart = this venv's `qemu-lab serve`,
  `KillMode=process`, `Restart=on-failure`), enables and starts it; if the unit text changed it is
  restarted — running VMs are not affected and are re-attached;
* registers the server for all Claude sessions as the **stdio proxy with per-project tenants**:
  `claude mcp add -s user qemu-lab -- <venv>/bin/qemu-lab mcp-stdio --tenant auto` (an existing HTTP
  registration is replaced; kept if already registered like this). Every Claude session starts its own
  proxy in its project, so each project is its own tenant (see "Multi-tenancy");
* `--http` instead registers the HTTP endpoint with the `default` tenant token
  (`claude mcp add -s user --transport http qemu-lab http://127.0.0.1:<port>/mcp --header "Authorization: Bearer …"`):
  one shared tenant for all sessions. The `default` token is created either way (for HTTP/remote clients);
  it is never printed.

`qemu-lab integration status claude` shows what is installed and current (including `mcp.mode`:
`stdio` or `http`); `qemu-lab integration uninstall
claude [--service]` removes the skill and the MCP registration (and disables, but does not stop, the unit).
Claude sessions that were already running need a restart to see newly registered tools.

Manual alternative (the daemon must be running; `qemu-lab mcp-config` prints the line with the token):

```sh
# per-project tenant (what `integration install` does), or an explicit shared tenant name:
claude mcp add -s user qemu-lab -- /path/to/mcp-qemu-lab/.venv/bin/qemu-lab mcp-stdio --tenant auto
# token-based HTTP (remote or non-Claude clients; tenant = token):
claude mcp add --transport http qemu-lab http://127.0.0.1:8765/mcp --header "Authorization: Bearer qlab_..."
```

Human CLI (talks to the daemon socket with admin rights):

```sh
qemu-lab images                       # pool images
qemu-lab create debian-minimal        # → JSON with id, credentials (tenant "cli")
qemu-lab ls                           # all VMs of all tenants (tenant, owner: label · project · pane · client)
qemu-lab serial <id>                  # interactive serial console, Ctrl-] detaches
qemu-lab screenshot <id> out.png
qemu-lab vnc <id>                     # how to watch the display (vncviewer <unix socket>)
qemu-lab exec <id> 'systemctl --failed'
qemu-lab cp ./build/app.deb <id>:/tmp/app.deb [-p] [--mode 0644] [--owner user]   # host → VM (binary-safe)
qemu-lab cp <id>:/var/log/app.log ./app.log                                        # VM → host
qemu-lab create debian-minimal --secure-boot setup-mode | enforcing
qemu-lab create debian-minimal-luks --luks-autounlock   # answer the passphrase prompt on every boot
qemu-lab --version                    # or: qemu-lab version
qemu-lab power <id> reset
qemu-lab destroy <id> | --all
qemu-lab capacity                     # committed RAM/vCPUs, limits, host capabilities
qemu-lab create debian-minimal --lab net1 --wait-agent   # join lab network "net1", return when agent is up
qemu-lab labnets                      # lab networks of all tenants
qemu-lab token create agent-2         # per-agent token (printed once)
qemu-lab pool gc [--yes]              # delete unreferenced old image versions (dry run by default)
```

### systemd user unit

```ini
# ~/.config/systemd/user/qemu-lab.service
[Unit]
Description=qemu-lab VM daemon

[Service]
ExecStart=%h/.local/bin/qemu-lab serve
# VMs must survive daemon restarts: only kill the daemon process itself.
KillMode=process
Restart=on-failure

[Install]
WantedBy=default.target
```

`systemctl --user enable --now qemu-lab`. On restart the daemon re-attaches to running VMs.

## Architecture

| module | role |
|---|---|
| `daemon.py` | `qemu-lab serve`: single-instance lock, preflight, starts manager, UNIX API, MCP HTTP (uvicorn) |
| `manager.py` | VM registry, tenancy, admission control, TTL reaper, reconcile with on-disk state, pool GC, save-image |
| `vm.py` | one VM: spawn/attach/destroy, power, screen, pointer/keyboard, serial, snapshots, guest agent |
| `qemu.py` | `VMSpec` dataclass → QEMU argv (pure function, unit tested); swtpm/passt command lines |
| `qmp.py` | asyncio QMP client (commands, events, jobs) |
| `serial.py` | serial log reader with byte cursors, ANSI stripping, regex expect, serial key names |
| `qga.py` | qemu-guest-agent client (exec, file read/write, ping) |
| `keymaps.py`, `input.py`, `screen.py` | text→qcodes per layout, absolute pointer math, PNG/PPM helpers |
| `images.py` | read-only pool access with symlink → versioned file resolution |
| `auth.py` | per-tenant bearer tokens (hashed) |
| `api.py` | tenant-scoped operations shared by MCP and CLI; JSON-lines UNIX socket transport |
| `mcp_server.py` | MCP tool definitions (thin wrappers over `api.py`) |
| `cli.py` | human CLI, `mcp-stdio` proxy |

Design points (each one fixes a problem seen in earlier tools):

* **VMs live in a long-lived daemon, state lives on disk.** QEMU is started with
  `start_new_session=True`, so neither an MCP session ending nor a daemon restart kills it. At start the
  daemon reconciles `~/.local/state/mcp-qemu-lab/vms/*`: VMs whose QEMU still runs (pid + `qemu-lab-<id>` in its
  command line, guarding against PID reuse) are re-attached over their QMP/serial sockets; dead or
  half-created ones are cleaned up. Every VM has a TTL (default 120 min) enforced by a reaper.
* **Copy-on-write only.** Each VM gets `disk.qcow2` with the pool image as backing file
  (`-F qcow2`) and a virtual size of max(base size, manifest `disk_gb`, `vm_create(disk_gb)`) — the
  guests grow root/LUKS/ext4 into the extra space at first boot; the overlay stays sparse. The backing path is the *resolved versioned file* (`debian-kde@2026-12-19.qcow2`), recorded
  in `meta.json` together with a manifest snapshot, so rebuilding an image (switching the pool symlink)
  never breaks running VMs. The overlay persists across guest reboots, resets, power off/on and daemon
  restarts, and is deleted with the VM. UEFI VARS are copied per VM and converted to qcow2 so internal
  snapshots cover them too.
* **Desktop-ready machine.** q35 (`vmport=off`: no VMware vmmouse stealing absolute pointer events) + KVM (`-cpu host`; falls back to TCG with a warning if `/dev/kvm` is
  unusable and `allow_tcg_fallback` is on), memory/CPUs from the manifest, virtio-blk (or `disk_bus`
  nvme/sata from the manifest), virtio-net, OVMF pflash (secure-boot build + SMM when
  `secure_boot: true`), `qemu-xhci` + `usb-tablet` (absolute pointer) + `usb-kbd` (PS/2 stays for early
  boot), display `VGA,edid=on,xres=1280,yres=800` (`virtio-vga` is used automatically when the QEMU module
  is installed), virtio-rng, guest agent channel when `qga: true`, optional swtpm `tpm-crb`,
  `-action shutdown=pause` (a guest poweroff keeps the VM; `start` powers it on again).
  QEMU is started with `-S`; QMP and the serial reader connect first, then `cont`, so no output is lost.
* **Serial console.** QEMU itself appends every byte to `serial.log` (`logfile=` on the chardev, so
  output is captured even while the daemon is restarting). The daemon keeps one connection on the
  serial socket that continuously drains output (no backpressure on the guest) and is used for writes.
  Cursors are byte offsets into the raw log; text given to the LLM has ANSI/control sequences removed.
* **Concurrency.** One asyncio loop; blocking work (file reads, PNG/PPM parsing, log scanning) runs in
  threads; locks are per VM (input, serial write, guest agent, power/snapshot). A slow `guest_exec`
  or `serial_expect` on VM A never blocks VM B.

## Multi-tenancy (parallel agents)

* **Tenant = project (stdio proxy, the default registration).** `qemu-lab mcp-stdio --tenant auto`
  derives the tenant from the project the Claude session runs in: `$CLAUDE_PROJECT_DIR` (Claude Code sets
  it to the directory it was started in and also starts the proxy there — verified with Claude Code
  2.1.353), resolved to its **git toplevel** if it is inside a repository, else that directory. Tenant name =
  sanitized basename (lowercase `[a-z0-9_.-]`, ≤ 24 chars) + `-` + 6 hex digits of a hash of the full path,
  e.g. `mcp-qemu-lab-3fa91c`, so equal basenames elsewhere do not collide. VMs are therefore **per
  project**: sessions in other projects cannot see them. To **share** a tenant between projects, register
  the server for those projects with an explicit name instead, e.g. in each project's `.mcp.json`
  (project scope): `claude mcp add -s project qemu-lab -- …/qemu-lab mcp-stdio --tenant shared-lab`.
  The proxy opens a new connection to the daemon socket for every call, so it survives daemon restarts
  (calls fail with "daemon not reachable" only while it is down); when the proxy exits it signals the end
  of its session.
* **Tenant = token (HTTP).** `qemu-lab token create <tenant>` issues a token (`qlab_…`, printed once; only
  its SHA-256 is stored in `~/.config/mcp-qemu-lab/tokens.json`, mode 0600). The `default` tenant's token
  is kept in `~/.config/mcp-qemu-lab/token` (0600) for `qemu-lab mcp-config`. `qemu-lab token revoke
  <tenant>` disables it immediately (tokens are checked on every request). VMs created before per-project
  tenants stay in `default` (no migration); project sessions do not see them.
* A tenant only sees its own VMs: `vm_list`, `vm_info` and every per-VM tool return "no such VM" for
  another tenant's VM, even when given its id. VM ids are global random 8-hex strings; names are per
  tenant. The admin CLI (UNIX socket) sees everything.
* Within a tenant, VMs are attributed to the **MCP session** that created them (see "Sessions and
  ephemeral VMs" below): `owner {session, client, label, project, pane}` (project path and,
  if set, `$HERDR_PANE_ID` — an optional terminal-multiplexer pane id — come from the stdio proxy) and `mine` tell agents sharing a tenant apart.
* **Shared:** pool base images (read-only backing files, never copied or written). **Not shared:**
  overlays, VARS, swtpm state, sockets, logs (one 0700 directory per VM). No fixed TCP ports per VM.
* **Admission control is purely resource based** (checked atomically when creating, counting VMs still
  booting); there is no limit on the number of VMs: committed RAM ≤ host RAM − `ram_reserve_mb`,
  committed vCPUs ≤ cores × `cpu_overcommit`, free disk in the state dir ≥ `min_free_disk_mb`, and only if
  configured a per-tenant RAM cap `tenant_max_ram_mb` (default 0 = none). The old `max_vms` /
  `tenant_max_vms` keys are ignored with a warning. A request that does not fit fails immediately with
  what it needs and what is free, e.g. `capacity exhausted: not enough host RAM: request needs 4096 MB,
  2048 MB free (24576 MB committed by 6 VMs of 26623 MB usable = 30719 MB host - 4096 MB reserve) (pass
  wait_s to queue for capacity)`. `vm_create(wait_s=N)` waits up to N seconds for
  capacity. The `capacity` tool shows the numbers.

## Security model

* Only the owning user can reach anything: state dir and per-VM dirs are 0700, the API socket 0600.
  QMP, serial, guest agent and VNC are UNIX sockets inside the VM dir — never TCP.
* MCP over HTTP binds **127.0.0.1 only** and requires a valid bearer token on every request (401
  otherwise). The SDK's DNS-rebinding protection (Host/Origin checks) stays enabled.
* The LLM never gets raw QMP/HMP, cannot pass QEMU arguments, and references images by **name** only
  (names are validated and must resolve inside the pool directory). Host directories can be exposed only
  through admin-configured `[shares]` (9p, read-only by default). Extra QEMU arguments per image can
  only be set in the admin config file.
* `vm_save_image` is the only operation that writes into the pool; it writes to a temp file and renames
  it (`<name>@<timestamp>.qcow2` + symlink + manifest) and never overwrites an existing image. It is
  **off by default** (any tenant could otherwise fill the disk or publish images to every other tenant);
  enable it with `allow_save_image = true` in the admin config.
* Credentials returned to the LLM (user/root password, LUKS passphrase) are test-only values from the
  image manifest.

## Sessions and ephemeral VMs

VMs are **ephemeral by default**: a VM is destroyed when the MCP session that created it ends, after
`idle_minutes` (30) without a tool call targeting it, or at its TTL (`default_ttl_minutes` = 60).
`vm_create(persist=true)` exempts a VM from the session and idle rules (only the TTL applies;
`vm_extend_ttl` extends it) — agents are told to use it only when the user asked to keep a VM.

* **Owner.** `vm_create` records `owner = {session, client, label}`: the MCP session id, the client name
  and version from the handshake, and the optional `label`. `vm_list` / `vm_info` show `owner`,
  `mine` (created by the calling session), `persist`, `expires_in_minutes` and
  `idle_expires_in_minutes`; `vm_list(mine_only=true)` filters; `vm_destroy_mine()` destroys exactly the
  calling session's VMs.
* **Session ids.** The daemon serves MCP in the session-based mode (handshake + `Mcp-Session-Id`;
  `server/discover` is not offered, so clients that also speak the sessionless 2026-07-28 protocol fall
  back to the handshake — verified with the Python SDK client and Claude Code 2.1.353). `mcp_sessions = false` re-enables the
  sessionless protocol; then there are no session ids and only the idle timeout and TTL apply.
  The stdio proxy (`qemu-lab mcp-stdio`) is one session per proxy process.
* **Which session-end signals work:**
  * **stdio proxy (the default registration):** the proxy keeps a "session hold" connection open on the
    daemon socket for its whole life (re-established after daemon restarts). When the proxy process ends —
    normal exit, SIGTERM, or even SIGKILL / a crashed Claude Code — the connection closes and the daemon
    ends the session. Verified with Claude Code 2.1.353 (`claude -p` exits → session ended within a second).
  * **HTTP:** an HTTP `DELETE` of the session (the Python SDK client sends it on close) or the SDK's
    30-min session idle timeout. Claude Code over HTTP does **not** send `DELETE` when it exits, so there
    the session ends via the 30-min timeout — in practice the same as the VM idle timeout.
  * After an end signal, non-persistent VMs are destroyed after `session_grace_minutes` (5). A daemon
    shutdown never counts as a session end.
* **Reconnects and daemon restarts.** Sessions do not survive a daemon restart and a reconnecting client
  gets a new session id. A VM whose owner session has ended or is unknown is **adopted** by the first
  session of the same tenant that calls a tool on it (it becomes `mine` there). VMs created before
  ownership tracking have `owner.session = null`, `persist = false`, and their idle timer starts at
  daemon start.
* Destroyed VMs are remembered for a day: tools on them answer e.g. `no such VM: 'b1' (destroyed 3 min
  ago: the MCP session that created it ended)`.

## Lab networks (VM-to-VM)

The first NIC (`network`: nat / restricted / none) is a private user-mode stack per VM; VMs never see
each other there (all are 10.0.2.15). For multi-VM tests, VMs of the **same tenant** that pass the same
`lab_network` name get a **second NIC** on a shared L2 segment:

* The daemon runs one learning Ethernet switch per (tenant, name) on a UNIX socket
  (`<state>/labnets/<n>/sw.sock`); each member VM connects with
  `-netdev stream,server=off,addr.type=unix,…,reconnect-ms=1000` + `virtio-net-pci` with a deterministic
  MAC (`52:54:01:…`). Different tenants never share a segment, even with the same name. No root, bridges
  or TCP ports are needed.
* The switch answers **DHCP** itself: each VM gets a stable address from `10.77.<n>.0/24` (`.1` is the
  switch/DHCP server, lease 1 day, addresses persisted in `net.json` and announced by `vm_create`).
  No router and no DNS option are sent, so the default route and resolver stay on the NAT NIC.
* **Names**: every member's `/etc/hosts` gets a managed block (`10.77.n.x  <vm-name> <vm-name>.lab`),
  written through the guest agent when a VM joins/leaves and whenever a member's agent becomes ready
  (best effort; failures are logged by the daemon).
* `network: "none"` + `lab_network` gives a lab-only VM without internet.
* Daemon restarts: switches are recreated from `net.json` before VMs are re-attached; QEMU reconnects
  within a second (MAC tables are relearned). A network is deleted with its last member.
* `vm_create` / `vm_info` / `vm_list` show `lab: {network, ip, mac, subnet}`; `lab_network_info(name)`
  lists the members (name, id, ip, mac) of one of your networks.
* **Static networks** (`lab_dhcp=false`, decided by the network's first member; a later member asking
  for the other mode gets an error): the switch does not answer DHCP (DHCP frames are forwarded like any
  broadcast, so a VM may run its own DHCP server) and no `/etc/hosts` names are pushed. Each member still
  has a reserved address shown as `lab.suggested_ip`. Configure it in the guest, e.g. temporarily
  `ip addr add 10.77.3.2/24 dev <nic> && ip link set <nic> up` (find `<nic>` by the MAC:
  `ip -o link | grep -i <lab.mac>`), or persistently with a systemd-networkd file that matches before the
  images' DHCP rule:

  ```ini
  # /etc/systemd/network/05-lab.network
  [Match]
  MACAddress=52:54:01:xx:xx:xx
  [Network]
  Address=10.77.3.2/24
  ```
  then `networkctl reload`.
* Every VM's first (NAT) NIC has a deterministic unique MAC `52:54:00:…` derived from its id (VMs created
  before this change keep QEMU's default `52:54:00:12:34:56`).

Example (server + client):

```
vm_create(image="debian-minimal", name="srv", lab_network="demo", wait_for_agent=true)  → lab.ip 10.77.1.2
vm_create(image="arch-kde",       name="cli", lab_network="demo", wait_for_agent=true)  → lab.ip 10.77.1.3
guest_exec(vm="srv", command="nc -l 8080 > /tmp/got &")
guest_exec(vm="cli", command="echo hi | nc -N srv.lab 8080")      # or ping srv / curl http://srv:8080
```

The switch is a small Python asyncio process inside the daemon: fine for functional tests (HTTP, SSH,
agents talking to servers), not for throughput benchmarks.

### Daemon restarts and in-flight calls

On SIGTERM (e.g. `systemctl --user restart qemu-lab`) the daemon first makes every in-flight long call
return a normal tool result: `guest_exec` returns `{interrupted: true, pid, stdout/stderr so far,
hint: "… daemon is restarting …; poll guest_exec_status(pid)"}` (the command keeps running in the guest),
`serial_expect`, `vm_wait_ready` and `wait_screen_stable` return with `interrupted: true`, and a
`vm_create(wait_s=…)` waiting for capacity fails with "daemon is restarting; retry". Only when those calls
have been answered (at most 10 s) does it stop the HTTP server (uvicorn graceful shutdown, 10 s), so
clients see no HTTP 500 and the journal shows no tracebacks. VMs keep running and are re-attached.

### Network isolation caveat

Each VM gets its *own* user-mode network stack (`-netdev user`), so VMs cannot reach each other.
However slirp maps the guest's gateway `10.0.2.2` to the **host's loopback**: a guest can connect to
services listening on the host's 127.0.0.1 — including the qemu-lab MCP port (still protected by the token)
and anything else you run locally. QEMU 11.1 does not expose libslirp's `disable_host_loopback`.
Mitigations:

* `network: "restricted"` (`restrict=on`): no outbound connections at all (guest agent, serial and
  shares keep working). `network: "none"`: no NIC.
* Install **passt** (`pacman -S passt`): with `network_backend = "auto"` (default) qemu-lab then runs one
  `passt --no-map-gw` per VM (UNIX socket, `-netdev stream`) so the gateway no longer maps to the host.
  *This path is implemented but untested here because passt is not installed on the dev host.*
* For local MCP clients you can disable HTTP (`qemu-lab serve --no-http`) and use `qemu-lab mcp-stdio`, which
  talks to the daemon over its UNIX socket only.

## State layout

```
~/.config/mcp-qemu-lab/            config.toml, tokens.json (0600), token (default tenant, 0600)
~/.local/state/mcp-qemu-lab/       (0700)
  daemon.sock               admin/CLI API (0600), JSON lines
  daemon.lock               single-instance lock
  vms/<id>/                 (0700) one per VM
    meta.json               id, name, tenant, image, backing_file, manifest snapshot, spec, ttl, pids
    disk.qcow2              overlay (backing = versioned pool file)
    efivars.qcow2           per-VM UEFI variable store
    qmp.sock serial.sock qga.sock vnc.sock [swtpm.sock passt.sock]
    serial.log              raw serial output (written by QEMU)
    qemu.log cmdline qemu.pid [tpm/ swtpm.log]
  runs/<run>/               (0700) labtest runs: run.json, definition.json, results.json, record.json,
                            tap.txt, evidence/ (files 0600); runs/.slots/ = artifact upload slots
  labnets/<n>/              (0700) one per lab network
    net.json                tenant, name, subnet, leases {mac: ip}
    sw.sock                 switch socket the members' lab NICs connect to
```

`QEMU_LAB_STATE_DIR`, `QEMU_LAB_CONFIG_DIR`, `QEMU_LAB_POOL` override the locations (also `--state-dir`,
`--pool`, `--config`).

## Configuration (`~/.config/mcp-qemu-lab/config.toml`)

All keys are optional; defaults shown.

```toml
pool_dir = "~/.local/share/mcp-qemu-lab/pool"   # default; a source checkout uses its ./pool
http_port = 8765
http_enabled = true
default_ttl_minutes = 60
idle_minutes = 30              # non-persistent VMs without tool calls are destroyed
session_grace_minutes = 5      # ... and those of an ended MCP session after this grace period
max_exec_timeout_s = 600       # blocking guest_exec limit (longer: background=true)
mcp_sessions = true            # session-based MCP (needed for owner/mine); false = also sessionless 2026 protocol
max_ttl_minutes = 1440
# admission control
ram_reserve_mb = 4096          # host RAM kept free
cpu_overcommit = 2.0           # vCPU budget = cores * this
max_vm_memory_mb = 16384
max_vm_cpus = 8
max_vm_disk_gb = 200
tenant_max_ram_mb = 0          # optional per-tenant RAM cap; 0 = none (no VM count limits exist)
min_free_disk_mb = 4096
# machine
accel = "auto"                 # auto | kvm | tcg
allow_tcg_fallback = true
display_device = "auto"        # auto (virtio-vga if available, else VGA) | VGA | virtio-vga | virtio-gpu-pci
screen_width = 1280
screen_height = 800
network_backend = "auto"       # auto (passt if installed) | user | passt
ovmf_code = "/usr/share/edk2/x64/OVMF_CODE.4m.fd"
ovmf_code_secboot = "/usr/share/edk2/x64/OVMF_CODE.secboot.4m.fd"
ovmf_vars = "/usr/share/edk2/x64/OVMF_VARS.4m.fd"
allow_save_image = false       # true lets tenants publish new pool images
# labtest caps (protect the daemon; VMs per run / runs per tenant are unlimited unless set)
runs_keep_days = 14
runs_quota_mb = 2048
labtest_max_steps = 2000
labtest_step_output_kb = 1024
labtest_evidence_item_kb = 1024
labtest_evidence_run_mb = 50
labtest_bundle_mb = 512
labtest_max_vms_per_run = 0
labtest_max_active_runs_per_tenant = 0
lab_subnet_prefix = "10.77"    # lab networks use <prefix>.<n>.0/24
max_file_transfer_mb = 64      # guest_file_write/read and guest_copy_from_share limit

[shares.app]                   # named share: vm_create(shares=["app"]) → mount -t 9p -o trans=virtio,version=9p2000.L app /mnt/app
                               # or guest_copy_from_share(vm, "app", "build/tool", "/usr/local/bin/tool", mode="0755")
path = "~/projects/myapp/dist"
readonly = true

[images.debian-kde]            # admin-only extra QEMU args for one image
extra_args = ["-device", "intel-hda", "-device", "hda-duplex"]
```

Image manifest keys used by the server: `firmware` (uefi|bios), `disk_gb`, `secure_boot`, `ovmf_vars` (file in
the pool with enrolled keys for secure boot), `tpm`, `qga`, `keymap` (us, de, de-nodeadkeys),
`memory_mb`, `cpus`, `disk_bus` (virtio|nvme|sata), `user`/`password`/`root_password`, `luks`,
`luks_passphrase`, `serial_console`.

## labtest (declarative multi-VM tests)

`qemu-lab test validate|run|status|report|cancel|list` and the MCP tools `test_validate`, `test_run`,
`test_status`, `test_report`, `test_cancel`, `test_list` run test definitions on run-owned VMs and
compute verdict, TAP 14, a JSON record, JUnit and CTRF. User guide: [labtest.md](labtest.md); spec:
TEST-PROTOCOL.md v0.3. Server-side pieces: the CLI and the stdio proxy are the front-end (definition
parsing, artifact resolution inside the git toplevel, bundle upload over the daemon socket into an upload
slot, report writing); the daemon engine (`mcp_qemu_lab/labtest/engine.py`) creates the topology with
whole-topology admission, runs steps as guest-agent background jobs with env files, tears down, writes
`<state>/runs/<run>/`. Run VMs (`lt-<run>-<id>`) are owned by the run (only the TTL backstop applies,
read-only tools only while the run is active). `qemu-lab drain` stops the daemon after active runs
finished; an unplanned restart ends them with verdict `error` (teardown at shutdown, reconcile at start).

## MCP tools

All per-VM tools take `vm` (id or name). Errors are returned as tool errors with a readable message.

| tool | purpose |
|---|---|
| `images_list` | pool images (name, distro, role, firmware, luks, version, keymap, qga …) |
| `capacity` | host/tenant usage and limits, plus `host` capabilities |
| `host_info` | capabilities: `kvm`, `tpm` (swtpm present), `passt`, `display_device`, `uefi_firmware`, `secure_boot_firmware`, `secure_boot_modes` ({off, setup-mode, enforcing, microsoft}: usable on this host), `secure_boot_signed_images`, `http` (`127.0.0.1:<port>` or `disabled`), `lab_networks`, configured `shares` (name, readonly — never host paths), `max_file_transfer_mb`, keymaps |
| `vm_create(image, name?, memory_mb?, cpus?, ttl_minutes?, network=nat\|restricted\|none, tpm?, shares?, wait_s=0, disk_gb?, lab_network?, lab_dhcp=true, wait_for_agent=false, agent_timeout_s=180, wait_ready?, ready_timeout_s=300, persist=false, label?, secure_boot=off\|setup-mode\|enforcing, luks_autounlock=false)` | boot a VM; returns id, credentials, LUKS passphrase, keymap, `boot_state`, `lab`, `owner`, `mine`, `persist` |
| `vm_list(mine_only=false)`, `vm_info(vm)` | status (`running`, `paused`, `shutdown`, `off`, `exited`), `boot_state`, owner/mine/persist, lab network/IP, TTL and idle expiry, events, overlay size |
| `vm_destroy_mine()` | destroy all VMs created by the calling session |
| `lab_network_info(name)` | subnet and members (name, id, ip, mac) of one of your lab networks |
| `vm_destroy(vm)` | stop QEMU, delete overlay and state |
| `vm_power(vm, action)` | `reset`, `powerdown` (ACPI), `poweroff` (hard), `start`, `pause`, `resume`; returns `serial_cursor` |
| `vm_extend_ttl(vm, minutes)` | new expiry from now |
| `vm_save_image(vm, new_image)` | flatten disk into a new pool image (explicit request only) |
| `screenshot(vm)` | PNG image + "screenshot WxH px" |
| `left_click(vm,x,y)`, `click(vm,x,y,button,count)`, `mouse_move`, `left_click_drag(vm,x1,y1,x2,y2)`, `mouse_down/up(vm,button,x?,y?)`, `scroll(vm,x,y,direction,amount)` | pointer in screenshot pixel coordinates (USB tablet, absolute) |
| `type(vm, text)` | type text via the image keymap; unmappable characters are an error |
| `key(vm, combo, hold_ms=0, repeat=1)` | e.g. `Return`, `ctrl+alt+f2`, `super`, `alt+F4` |
| `wait_screen_stable(vm, timeout_s, stable_s, require_content=false, max_changed_ratio=0.005, ignore_regions?)` | wait until the display settles; returns a screenshot, `stable`, `changed_ratio`, `stale`, `content_ratio`, `black` |
| `vm_wait_ready(vm, target=agent\|login\|greeter\|desktop, timeout_s, screenshot?)` | wait for a boot milestone (see below); returns `reached`, `level`, `elapsed_s`, `boot_state` |
| `serial_read(vm, cursor?, max_bytes)` | text + next `cursor` (omit cursor → tail) |
| `serial_write(vm, text, enter=true)` | returns the cursor from before the write |
| `serial_key(vm, key)` | `ctrl+c`, `ctrl+d`, `enter`, `esc`, `up`, `f2`, … |
| `serial_expect(vm, regex, timeout_s, cursor?)` | wait for a match; returns `match`, `groups`, `before`, `cursor`; on timeout `matched:false` + `tail`. Without `cursor` it continues after the previous match (pexpect-style) |
| `test_validate(path\|definition)`, `test_run(path\|definition, params?, only?, keep_on_failure?, fail_on_skip?)`, `test_status(run_id, since_cursor?, wait_s?)`, `test_report(run_id, format, dest?)`, `test_cancel(run_id)`, `test_list()` | labtest runs (see [labtest.md](labtest.md)); `path`/`dest` and artifacts need the stdio proxy (or the CLI) |
| `snapshot_save/load/delete(vm, tag)`, `snapshot_list(vm)` | internal qcow2 snapshots incl. RAM and UEFI vars (QMP `snapshot-*` jobs) |
| `guest_ping`, `guest_exec(vm, command, timeout_s=60, stdin?, wait_agent_s=0, background=false)` | qemu-guest-agent (images with `qga: true`). `background=true` returns `{pid}` at once; blocking calls are limited to `max_exec_timeout_s` (600). On timeout the command keeps running and `timed_out`, `pid` and the output so far are returned |
| `guest_exec_status(vm, pid)`, `guest_exec_kill(vm, pid, signal=TERM)` | poll a long-running `guest_exec` (exited, exit_code, stdout/stderr so far) or signal its whole process tree |
| `guest_file_write(vm, path, content, encoding=text\|base64, append, mode?, owner?, create_parents=false)`, `guest_file_read(vm, path, max_bytes, encoding=auto\|text\|base64)` | file transfer incl. binaries (chunked 1 MiB per agent request, limit `max_file_transfer_mb`). New files get mode 0644 unless `mode` is given (the agent alone would create 0666); `owner` = `user` (image test user), `root` or `name[:group]` (chown); `create_parents` = `mkdir -p` first |
| `guest_copy_from_share(vm, share, path, dest, mode?, owner?, create_parents=false)` | copy a file from an admin-configured share into the guest via the agent (path is resolved inside the share; `..`/symlink escapes are rejected); no 9p mount, so snapshots keep working |

Input tools accept `screenshot=true` to return a fresh screenshot after the action.
Coordinates refer to the most recent screenshot of that VM; if the guest changed resolution, take a new
screenshot first.

### Boot state, readiness targets and blank screens

The daemon polls each VM's guest agent in the background until it answers, and re-arms after every
reset/reboot/snapshot load. `boot_state` is `starting` → `booting` → `agent_ready` → (images with
`display: true`) `greeter` → `desktop` (or `running` for images without agent; `off`, `paused`,
`shutdown`, `exited` otherwise). LUKS images show `passphrase` while a passphrase prompt printed on the
serial console since the last boot is unanswered; `vm_wait_ready` then returns at once with
`level: "passphrase"` and a hint instead of waiting for the timeout — unless the VM was created with
`luks_autounlock=true` (the daemon answers every prompt, first boot and reboots, also after a daemon
restart).

`vm_wait_ready(vm, target)` and `vm_create(wait_ready=target)` wait for a milestone, probed through the
guest agent with `systemctl is-system-running`, `loginctl show-session` and `pgrep`:

| target | reached when |
|---|---|
| `agent` | the guest agent answers |
| `login` | `systemctl is-system-running` is `running` or `degraded` (images without agent: `login:` on serial) |
| `greeter` | a `Class=greeter` session exists and a display server/greeter process runs (Xorg, Xwayland, kwin_wayland, sddm-greeter, gnome-shell …) |
| `desktop` | an x11/wayland session of class `user` exists for the image's user (after logging in) |

**Stale frames.** Until the guest sets a display mode, QEMU shows a 640x480 "Guest has not initialized the
display (yet)." frame. The daemon fingerprints that frame for each VM while it is still paused at start;
`screenshot` recognises it, sends a harmless wake (absolute pointer move to the current position), retries
and reports `stale: true` if it persists (the MCP caption says so). `wait_screen_stable` never treats the
placeholder as stable or as content.

**Small changes.** `wait_screen_stable` compares frames in 8-pixel cells; up to `max_changed_ratio`
(default 0.005 = 0.5 %) of cells may change between frames and still count as stable. Measured on the
SDDM greeters: blinking cursor ≈ 0.0002 (arch-kde) and ≈ 0.0022 (debian-kde), real redraws ≥ 0.008.
`ignore_regions=[[x, y, w, h], …]` excludes areas such as clocks; `changed_ratio` reports the measurement.

A black or cursor-only text console is also "stable": `wait_screen_stable` therefore returns
`content_ratio` (share of sampled pixels that differ from the dominant colour) and `black`, and with
`require_content=true` keeps waiting until the stable frame has `content_ratio >= 0.01` (a text console
with only a few lines counts as blank). KDE greeters can stay black for 1–2 minutes after boot when the
host is busy; prefer `vm_wait_ready(target="greeter")` before the first screenshot. `vm_create(wait_for_agent=true)`
returns once the agent answers (a warning is added if `agent_timeout_s` passes first); guest tools accept
`wait_agent_s`. A guest tool called too early fails with
`VM is still booting (guest agent not up yet, started N s ago); retry, pass wait_agent_s, or use
vm_create(wait_for_agent=true)`. Typical time to `agent_ready`: 30–60 s.

Typical agent flows:

* **Serial login**: getty probes the terminal right after printing `login:`; wait ~2 s after the
  prompt before sending the user name (or resend it if no `Password:` follows).
* **Boot chain / LUKS**: `vm_create` → `serial_expect("Please enter passphrase")` (or `screenshot` for a
  graphical prompt) → `serial_write(luks_passphrase)` / `type(...)` → `serial_expect("login:")`; or
  `vm_create(luks_autounlock=true)` when the prompt itself is not under test.
* **Secure Boot**: `vm_create(secure_boot="setup-mode")` boots the Secure Boot OVMF (SMM) with an empty
  variable store: Setup Mode, no keys, so a test can enroll its own PK/KEK/db (e.g. `sbctl`).
  `secure_boot="enforcing"` (alias `"microsoft"`) turns Secure Boot on with the Microsoft keys plus the
  image's signing certificate (manifest `secure_boot_cert_pem`) enrolled in db; the store is generated once
  per certificate into `<state>/firmware/` with `virt-fw-vars --enroll-microsoft --secure-boot --add-db
  <qemu-lab GUID> <cert>` (install virt-firmware: Arch `virt-firmware`, Debian/Ubuntu/Fedora
  `python3-virt-firmware`). Only images with `secure_boot_signed: true` (see `images_list`) accept it;
  native images and older unsigned builds get "image X is not signed for Secure Boot (it boots the
  distribution's unsigned kernel); use secure_boot: setup-mode or off". A signed image without a
  certificate in its manifest (signed by distribution keys) uses a distribution store with Microsoft keys
  (`/usr/share/OVMF/OVMF_VARS_4M.ms.fd`, Fedora `OVMF_VARS.secboot.fd`).
  With a TPM, Debian's `systemd-pcrlock-secureboot-policy.service` (it only runs when a TPM is present)
  has been reported to fail — system "degraded" — because the plain OVMF build has no `SecureBoot`/
  `SetupMode` variables; `setup-mode` provides them (`SecureBoot=0`, `SetupMode=1`).
* **Long commands**: anything that may take more than a minute (package builds, upgrades):
  `guest_exec(command, background=true)` → `pid`, then poll `guest_exec_status(pid)` (output so far
  included) or stop it with `guest_exec_kill(pid)`. Output is written to `/run/qemu-lab/exec/<id>/` in the
  guest and removed once the exit was reported. The job map (pid → output dir, start time, command) is
  kept in the VM's `meta.json`, so polling works across daemon restarts; a guest reboot invalidates it.
* **Desktop app**: `vm_create(debian-kde, wait_ready="greeter")` → `wait_screen_stable(require_content=true)`
  → click + type the password → `vm_wait_ready(target="desktop")` → `left_click`/`type` → `screenshot`.
* **Install the app under test**: `guest_file_write(encoding="base64", mode="0755")` for binaries,
  `guest_copy_from_share` from a configured share, a 9p mount of the share, or download inside the guest.
* **Client/server test**: two VMs with the same `lab_network`, talk via `<vm-name>.lab`.

## Testing

```sh
.venv/bin/pytest                                   # unit tests (hermetic, no VMs)
.venv/bin/pytest -m integration -s                 # boots real VMs: host kernel + pool images
QEMU_LAB_TEST_IMAGE=arch-minimal .venv/bin/pytest -m integration -s tests/test_integration.py -k pool
```

`tests/test_integration.py` boots the host kernel directly (internal dev-only code path, unreachable from
MCP) and the pool image: serial login, guest agent, keyboard typing on tty1, USB-tablet events,
persistence across guest reboot / reset / poweroff+start, snapshots, cleanup.
`tests/test_guest_exec_integration.py` checks that a timed-out `guest_exec` keeps its output and can be
polled and killed, background execution, and file modes/owners/parent creation.
`tests/test_sessions_e2e.py` runs two MCP sessions of one tenant against a real daemon (owner/mine,
`vm_destroy_mine`, a closed session's VM destroyed after the grace period, `persist=true` kept), then
SIGTERMs the daemon during a blocking `guest_exec` (proper `interrupted` result, no traceback) and polls
the job after the restart. `tests/test_lifecycle.py` covers the expiry rules with a fake clock.
`tests/test_project_tenants_e2e.py` starts two stdio proxies in different git projects with the same
basename: separate tenants, `vm_list`/`vm_info` isolation, owner project/pane, and `qemu-lab ls` columns. `tests/test_integration_install.py` (unit) runs the Claude integration against a fake
HOME with fake `claude`/`systemctl` binaries.
`tests/test_labnet_integration.py` puts debian-minimal and arch-minimal on one lab network (DHCP
addresses, names, ping, TCP via nc) next to another tenant's VM with the same lab name (isolation), and
checks that lab NICs keep working across a daemon restart.
`tests/test_e2e_mcp.py` starts a real daemon, connects two MCP clients with different tokens over HTTP,
creates VMs in parallel, checks isolation, admission control and re-attach after a daemon restart.

`tests/acceptance.py` is the whole-system check: it starts a private daemon and runs every pool image
at the same time, each with its own tenant token, exactly as separate agents would:

```sh
.venv/bin/python tests/acceptance.py                         # all images in pool/
.venv/bin/python tests/acceptance.py arch-kde --out shots/   # selected images, keep screenshots
```

Minimal images: serial login and OS check. LUKS images: passphrase prompt answered over serial,
root verified to be dm-crypt. KDE images: SDDM login with the keyboard, graphical session verified
through the guest agent, desktop screenshot saved.

## Troubleshooting

* **`another qemu-lab daemon is already running`** — one daemon per state dir; use `--state-dir` for a second.
* **`/dev/kvm is not usable`** — add yourself to the `kvm` group; or allow TCG (slow).
* **`display device 'virtio-vga' not available`** — install `qemu-hw-display-virtio-vga` or set
  `display_device = "VGA"` (the `auto` default already falls back).
* **`TPM requested but swtpm is not installed`** — `pacman -S swtpm` / `apt install swtpm`.
* **VM status `exited`** — QEMU died; `vm_info` shows the tail of `qemu.log`; `vm_destroy` it.
* **No login prompt on serial** — the image must have `console=ttyS0` and a serial getty; check
  `qemu-lab serial <id>` or `serial_read`.
* **Clicks land in the wrong place** — take a fresh `screenshot` (coordinates are scaled from the last
  screenshot's size). The guest must have USB HID (usb-tablet) support.
* **Snapshots fail with a migration blocker** — 9p shares mounted in the guest block snapshots; unmount
  first or don't use shares in that VM.
* **Watch a VM**: `qemu-lab vnc <id>` → `vncviewer ~/.local/state/mcp-qemu-lab/vms/<id>/vnc.sock`.
* Logs: daemon on stderr (journal when run under systemd), per-VM `qemu.log`, `serial.log`.
* **Lab NIC has no address** — the guest must run a DHCP client on every ethernet NIC (the pool images
  use systemd-networkd `[Match] Type=ether`, `DHCP=yes`). `lab_network_info` shows the expected IP.
* **`<vm>.lab` does not resolve** — names are written to `/etc/hosts` once the VM's agent is ready
  (`boot_state: agent_ready`); check the daemon log for `hosts sync` warnings.
* **`unknown share`** — shares are named entries in the admin `config.toml` (`[shares.<name>]`);
  `host_info` lists the configured names.
