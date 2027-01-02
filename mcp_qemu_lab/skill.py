"""SKILL.md for coding agents (Claude Code, pi), generated from the real MCP tool list so it always matches
the installed version. The text is agent-neutral except for how the agent (re)loads MCP tools."""

from __future__ import annotations

import asyncio

from . import __version__

NAME = "qemu-lab"
DESCRIPTION = (
    "Test changes on real disposable QEMU/KVM VMs (Debian / Arch Linux; minimal, KDE desktop, "
    "LUKS-encrypted) with the qemu-lab MCP tools and repeatable labtest definitions. Use it without being "
    "asked before reporting a change as tested if it touches installers or install scripts, package "
    "upgrades (pacman/apt), systemd units/services/timers, boot/reboot/shutdown, bootloader/initrd/kernel, "
    "disk encryption, networking/firewall or the desktop - mocks and sourced scripts do not count. Also when "
    "the user wants to test software in a VM or mentions QEMU, qemu-lab, test VMs or test machines."
)

GROUPS = [
    ("Discover", ["images_list", "host_info", "capacity"]),
    ("Lifecycle", ["vm_create", "vm_wait_ready", "vm_list", "vm_info", "vm_power", "vm_extend_ttl",
                   "vm_destroy", "vm_save_image", "lab_network_info"]),
    ("Screen & input", ["screenshot", "wait_screen_stable", "left_click", "click", "mouse_move",
                        "left_click_drag", "mouse_down", "mouse_up", "scroll", "type", "key"]),
    ("Serial console", ["serial_read", "serial_write", "serial_key", "serial_expect"]),
    ("Guest agent", ["guest_ping", "guest_exec", "guest_exec_status", "guest_exec_kill", "guest_file_write",
                     "guest_file_read", "guest_copy_from_share"]),
    ("Snapshots", ["snapshot_save", "snapshot_load", "snapshot_list", "snapshot_delete"]),
    ("labtest", ["test_guide", "test_validate", "test_run", "test_status", "test_report", "test_cancel", "test_list"]),
]

GUIDE = """\
# qemu-lab

Disposable QEMU/KVM machines for testing software. Every VM boots from a read-only pool image with its own
copy-on-write disk: changes survive guest reboots and resets until `vm_destroy`. @@TOOLS_NOTE@@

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
→ `left_click` the password field → `type(password + "\\n")` → `vm_wait_ready(target="desktop")` →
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

"""


async def tool_summaries() -> list[tuple[str, str]]:
    """(name, first description line) of every tool the MCP server really exposes."""
    from .mcp_server import build_server

    async def backend(method, tenant, params, caller):  # never called: we only list tools
        raise RuntimeError("introspection only")

    tools = await build_server(backend, lambda ctx: "skill").list_tools()
    return sorted((t.name, first_sentence(t.description or "")) for t in tools)


def first_sentence(text: str, limit: int = 140) -> str:
    flat = " ".join(text.split())
    sentence = flat.split(". ")[0].rstrip(".") + "."
    return sentence if len(sentence) <= limit else sentence[:limit - 1].rstrip() + "…"


AGENTS = ("claude", "pi")
SETUP_NOTE = ("If the tools are still missing or the server cannot start, the host is not set up: ask the user\n"
              "to run in a normal terminal (sudo prompts need one): install pipx (distro package, e.g.\n"
              "`sudo pacman -S python-pipx` / `sudo apt install pipx`), `pipx install mcp-qemu-lab`, `qemu-lab setup`.")
TOOLS_NOTE = {
    "claude": ("Tools come from the\n`qemu-lab` MCP server (the qemu-lab plugin or `qemu-lab integration install claude`); if they\n"
               "are missing, the server was added after the session started: restart the session (`/mcp` shows it).\n"
               + SETUP_NOTE),
    "pi": ("Tools come from the\n`qemu-lab` MCP server (set up by `qemu-lab integration install pi`); if they are missing, run\n"
           "`/reload` (`/mcp` shows the server).\n" + SETUP_NOTE),
}


def render(summaries: list[tuple[str, str]], agent: str = "claude") -> str:
    if agent not in AGENTS:
        raise ValueError(f"agent must be one of {AGENTS}")
    desc = dict(summaries)
    guide = GUIDE.replace("@@TOOLS_NOTE@@", TOOLS_NOTE[agent]).rstrip() + "\n"
    lines = ["---", f"name: {NAME}", f"description: \"{DESCRIPTION}\"", "---", "", guide,
             f"## Tools (qemu-lab {__version__}; all per-VM tools take `vm` = id or name)", ""]
    listed: set[str] = set()
    for title, names in GROUPS:
        present = [n for n in names if n in desc]
        if present:
            lines.append(f"**{title}**")
            lines += [f"- `{n}`: {desc[n]}" for n in present]
            lines.append("")
            listed.update(present)
    rest = [n for n in desc if n not in listed]
    if rest:
        lines.append("**Other**")
        lines += [f"- `{n}`: {desc[n]}" for n in rest]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def generate(agent: str = "claude") -> str:
    return render(asyncio.run(tool_summaries()), agent)
