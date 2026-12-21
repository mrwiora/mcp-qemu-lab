"""MCP tool surface. Tools are thin wrappers over `Api` methods; the tenant comes from the caller."""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

# backend(method, tenant, params) -> result ; tenant_of(ctx) -> tenant name
Backend = Callable[[str, str | None, dict], Awaitable[Any]]
TenantResolver = Callable[[Context], str]

INSTRUCTIONS = """\
qemu-lab runs disposable QEMU/KVM test VMs (Debian/Arch, desktops, encrypted boot) for you.
Typical flow: images_list → vm_create → serial_expect / screenshot → interact → vm_destroy.
Each VM has a writable copy-on-write disk that persists across guest reboots until vm_destroy.
Screen coordinates are pixels of the latest screenshot. VMs expire after their TTL; destroy them when done.
Login credentials and LUKS passphrases are returned by vm_create / vm_info."""

VM = Annotated[str, Field(description="VM id or name")]
X = Annotated[float, Field(description="x pixel in screenshot")]
Y = Annotated[float, Field(description="y pixel in screenshot")]
SHOT = Annotated[bool, Field(description="return a screenshot after the action")]
Button = Literal["left", "right", "middle"]


def _text(result: Any) -> str:
    return json.dumps(result, indent=1, ensure_ascii=False)


def _with_screenshot(result: dict) -> list:
    shot = result.pop("screenshot", None)
    out: list = [_text(result)]
    if shot:
        out = [Image(data=base64.b64decode(shot["png_b64"]), format="png"),
               f"screenshot {shot['width']}x{shot['height']} px", *out]
    return out


def build_server(backend: Backend, tenant_of: TenantResolver, **kwargs) -> MCPServer:
    mcp = MCPServer("qemu-lab", instructions=INSTRUCTIONS, **kwargs)

    async def call(ctx: Context, method: str, **params) -> Any:
        params = {k: v for k, v in params.items() if v is not None}
        try:
            return await backend(method, tenant_of(ctx), params)
        except ToolError:
            raise
        except Exception as e:  # backend failures are expected, model-visible tool errors
            raise ToolError(str(e)) from e

    # ---- images & lifecycle ---------------------------------------------------------------
    @mcp.tool()
    async def images_list(ctx: Context) -> str:
        """List bootable images (name, distro, role, firmware, luks, version)."""
        return _text(await call(ctx, "images_list"))

    @mcp.tool()
    async def capacity(ctx: Context) -> str:
        """Show host and per-tenant resource usage/limits (VMs, RAM, vCPUs, disk)."""
        return _text(await call(ctx, "capacity"))

    @mcp.tool()
    async def vm_create(ctx: Context, image: str, name: str | None = None, memory_mb: int | None = None,
                        cpus: int | None = None, ttl_minutes: int | None = None,
                        network: Literal["nat", "restricted", "none"] = "nat", tpm: bool | None = None,
                        shares: list[str] | None = None,
                        wait_s: Annotated[float, Field(description="queue up to N s if host is full")] = 0,
                        disk_gb: Annotated[int | None, Field(description="min. virtual disk size")] = None,
                        ) -> str:
        """Create and boot a VM from a pool image. Returns id, credentials, LUKS passphrase.
        network: nat (internet), restricted (no outbound), none (no NIC).
        Serial login: after 'login:' appears wait ~2 s before sending the user name."""
        return _text(await call(ctx, "vm_create", image=image, name=name, memory_mb=memory_mb, cpus=cpus,
                                ttl_minutes=ttl_minutes, network=network, tpm=tpm, shares=shares,
                                wait_s=wait_s, disk_gb=disk_gb))

    @mcp.tool()
    async def vm_list(ctx: Context) -> str:
        """List your VMs with status and remaining TTL."""
        return _text(await call(ctx, "vm_list"))

    @mcp.tool()
    async def vm_info(ctx: Context, vm: VM) -> str:
        """VM details: status, credentials, LUKS passphrase, keymap, screen size, recent power events."""
        return _text(await call(ctx, "vm_info", vm=vm))

    @mcp.tool()
    async def vm_destroy(ctx: Context, vm: VM) -> str:
        """Stop the VM and delete its disk overlay and all state."""
        return _text(await call(ctx, "vm_destroy", vm=vm))

    @mcp.tool()
    async def vm_power(ctx: Context, vm: VM,
                       action: Literal["reset", "powerdown", "poweroff", "start", "pause", "resume"]) -> str:
        """Power control: reset=hard reboot, powerdown=ACPI shutdown request, poweroff=hard off,
        start=power on again. Disk changes survive all of these. Returns serial_cursor for serial_expect."""
        return _text(await call(ctx, "vm_power", vm=vm, action=action))

    @mcp.tool()
    async def vm_extend_ttl(ctx: Context, vm: VM, minutes: int) -> str:
        """Make the VM expire `minutes` from now."""
        return _text(await call(ctx, "vm_extend_ttl", vm=vm, minutes=minutes))

    @mcp.tool()
    async def vm_save_image(ctx: Context, vm: VM, new_image: str) -> str:
        """Save the VM's current disk as a new pool image (only when explicitly asked to)."""
        return _text(await call(ctx, "vm_save_image", vm=vm, new_image=new_image))

    # ---- screen & input -------------------------------------------------------------------
    @mcp.tool()
    async def screenshot(ctx: Context, vm: VM) -> list:
        """Capture the VM display (PNG). Input coordinates are pixels in this image."""
        r = await call(ctx, "screenshot", vm=vm)
        return [Image(data=base64.b64decode(r["png_b64"]), format="png"),
                f"screenshot {r['width']}x{r['height']} px"]

    @mcp.tool()
    async def left_click(ctx: Context, vm: VM, x: X, y: Y, screenshot: SHOT = False) -> list:
        """Left-click at (x, y)."""
        return _with_screenshot(await call(ctx, "click", vm=vm, x=x, y=y, screenshot=screenshot))

    @mcp.tool()
    async def click(ctx: Context, vm: VM, x: X, y: Y, button: Button = "left",
                    count: Annotated[int, Field(description="1=single, 2=double, 3=triple")] = 1,
                    screenshot: SHOT = False) -> list:
        """Click a mouse button at (x, y), optionally double/triple."""
        return _with_screenshot(await call(ctx, "click", vm=vm, x=x, y=y, button=button, count=count,
                                           screenshot=screenshot))

    @mcp.tool()
    async def mouse_move(ctx: Context, vm: VM, x: X, y: Y, screenshot: SHOT = False) -> list:
        """Move the pointer to (x, y) (hover)."""
        return _with_screenshot(await call(ctx, "mouse_move", vm=vm, x=x, y=y, screenshot=screenshot))

    @mcp.tool()
    async def left_click_drag(ctx: Context, vm: VM, x1: X, y1: Y, x2: X, y2: Y, button: Button = "left",
                              screenshot: SHOT = False) -> list:
        """Press at (x1, y1), drag to (x2, y2), release."""
        return _with_screenshot(await call(ctx, "drag", vm=vm, x1=x1, y1=y1, x2=x2, y2=y2, button=button,
                                           screenshot=screenshot))

    @mcp.tool()
    async def mouse_down(ctx: Context, vm: VM, button: Button = "left",
                         x: float | None = None, y: float | None = None) -> str:
        """Press and hold a mouse button (optionally move to x, y first)."""
        return _text(await call(ctx, "mouse_down", vm=vm, button=button, x=x, y=y))

    @mcp.tool()
    async def mouse_up(ctx: Context, vm: VM, button: Button = "left",
                       x: float | None = None, y: float | None = None) -> str:
        """Release a mouse button (optionally move to x, y first)."""
        return _text(await call(ctx, "mouse_up", vm=vm, button=button, x=x, y=y))

    @mcp.tool()
    async def scroll(ctx: Context, vm: VM, x: X, y: Y, direction: Literal["up", "down", "left", "right"] = "down",
                     amount: Annotated[int, Field(description="wheel notches")] = 3,
                     screenshot: SHOT = False) -> list:
        """Scroll the mouse wheel at (x, y)."""
        return _with_screenshot(await call(ctx, "scroll", vm=vm, x=x, y=y, direction=direction,
                                           amount=amount, screenshot=screenshot))

    @mcp.tool(name="type")
    async def type_(ctx: Context, vm: VM, text: str, screenshot: SHOT = False) -> list:
        """Type text on the VM keyboard using the image's keymap ('\\n' = Enter)."""
        return _with_screenshot(await call(ctx, "type", vm=vm, text=text, screenshot=screenshot))

    @mcp.tool()
    async def key(ctx: Context, vm: VM,
                  combo: Annotated[str, Field(description="e.g. Return, ctrl+alt+f2, super, alt+F4")],
                  hold_ms: int = 0, repeat: int = 1, screenshot: SHOT = False) -> list:
        """Press a key or key combination (optionally hold it, or repeat)."""
        return _with_screenshot(await call(ctx, "key", vm=vm, combo=combo, hold_ms=hold_ms, repeat=repeat,
                                           screenshot=screenshot))

    @mcp.tool()
    async def wait_screen_stable(ctx: Context, vm: VM, timeout_s: float = 30, stable_s: float = 1.5) -> list:
        """Wait until the display stops changing for stable_s seconds; returns a screenshot."""
        return _with_screenshot(await call(ctx, "wait_screen_stable", vm=vm, timeout_s=timeout_s,
                                           stable_s=stable_s, screenshot=True))

    # ---- serial console -------------------------------------------------------------------
    @mcp.tool()
    async def serial_read(ctx: Context, vm: VM,
                          cursor: Annotated[int | None, Field(description="byte offset; omit for tail")] = None,
                          max_bytes: int = 16384) -> str:
        """Read serial console output (ANSI stripped) from cursor; returns text and next cursor."""
        return _text(await call(ctx, "serial_read", vm=vm, cursor=cursor, max_bytes=max_bytes))

    @mcp.tool()
    async def serial_write(ctx: Context, vm: VM, text: str, enter: bool = True) -> str:
        """Send text to the serial console (adds Enter unless enter=false). Returns the log cursor
        from before the write; pass it to serial_expect to match only newer output."""
        return _text(await call(ctx, "serial_write", vm=vm, text=text, enter=enter))

    @mcp.tool()
    async def serial_key(ctx: Context, vm: VM,
                         key: Annotated[str, Field(description="ctrl+c, ctrl+d, enter, esc, tab, up, f2 ...")]
                         ) -> str:
        """Send a control key to the serial console."""
        return _text(await call(ctx, "serial_key", vm=vm, key=key))

    @mcp.tool()
    async def serial_expect(ctx: Context, vm: VM,
                            regex: Annotated[str, Field(description="Python regex (MULTILINE)")],
                            timeout_s: float = 60,
                            cursor: Annotated[int | None, Field(
                                description="start offset; omit = continue after the previous match")] = None,
                            ) -> str:
        """Wait for serial output matching regex. Returns matched, match, groups, the text before
        the match and the cursor after it (or the output tail on timeout)."""
        return _text(await call(ctx, "serial_expect", vm=vm, regex=regex, timeout_s=timeout_s, cursor=cursor))

    # ---- snapshots ------------------------------------------------------------------------
    @mcp.tool()
    async def snapshot_save(ctx: Context, vm: VM, tag: str) -> str:
        """Save full VM state (RAM + disk + UEFI vars) under tag."""
        return _text(await call(ctx, "snapshot_save", vm=vm, tag=tag))

    @mcp.tool()
    async def snapshot_load(ctx: Context, vm: VM, tag: str) -> str:
        """Restore the VM to a saved snapshot."""
        return _text(await call(ctx, "snapshot_load", vm=vm, tag=tag))

    @mcp.tool()
    async def snapshot_list(ctx: Context, vm: VM) -> str:
        """List snapshots of a VM."""
        return _text(await call(ctx, "snapshot_list", vm=vm))

    @mcp.tool()
    async def snapshot_delete(ctx: Context, vm: VM, tag: str) -> str:
        """Delete a snapshot."""
        return _text(await call(ctx, "snapshot_delete", vm=vm, tag=tag))

    # ---- guest agent ----------------------------------------------------------------------
    @mcp.tool()
    async def guest_ping(ctx: Context, vm: VM) -> str:
        """Check whether the in-guest agent (qemu-guest-agent) answers."""
        return _text(await call(ctx, "guest_ping", vm=vm))

    @mcp.tool()
    async def guest_exec(ctx: Context, vm: VM, command: str, timeout_s: float = 60,
                         stdin: str | None = None) -> str:
        """Run a shell command as root via the guest agent; returns exit_code, stdout, stderr."""
        return _text(await call(ctx, "guest_exec", vm=vm, command=command, timeout_s=timeout_s, stdin=stdin))

    @mcp.tool()
    async def guest_file_write(ctx: Context, vm: VM, path: str, content: str, append: bool = False) -> str:
        """Write a text file in the guest via the guest agent."""
        return _text(await call(ctx, "guest_file_write", vm=vm, path=path, content=content, append=append))

    @mcp.tool()
    async def guest_file_read(ctx: Context, vm: VM, path: str, max_bytes: int = 65536) -> str:
        """Read a file from the guest via the guest agent."""
        return _text(await call(ctx, "guest_file_read", vm=vm, path=path, max_bytes=max_bytes))

    return mcp
