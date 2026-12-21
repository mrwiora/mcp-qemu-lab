"""Tenant-scoped operations shared by the MCP server and the CLI, plus the local UNIX-socket API.

The socket (`<state>/daemon.sock`, 0600 in a 0700 dir) is the admin/CLI channel: whoever can open it
is the owning user, so requests may name any tenant or `null` for the admin view.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from .manager import Manager
from .vm import VM, VMError

log = logging.getLogger(__name__)
MAX_LINE = 64 * 1024 * 1024


def _png(png: bytes, w: int, h: int) -> dict:
    return {"png_b64": base64.b64encode(png).decode(), "width": w, "height": h}


class Api:
    """Every public coroutine takes `tenant` first (None = admin) and returns JSON-able data."""

    def __init__(self, manager: Manager):
        self.m = manager

    def _vm(self, tenant: str | None, vm: str) -> VM:
        return self.m.get(tenant, vm)

    async def _after(self, v: VM, screenshot: bool, result: dict) -> dict:
        if screenshot:
            await asyncio.sleep(0.4)
            result["screenshot"] = _png(*(await v.screenshot()))
        return result

    # images / capacity
    async def images_list(self, tenant):
        return [i.summary() for i in self.m.pool.list()]

    async def capacity(self, tenant):
        return self.m.capacity(tenant)

    # lifecycle
    async def vm_create(self, tenant, image: str, name: str | None = None, memory_mb: int | None = None,
                        cpus: int | None = None, ttl_minutes: int | None = None, network: str = "nat",
                        tpm: bool | None = None, shares: list[str] | None = None, wait_s: float = 0,
                        disk_gb: int | None = None):
        if tenant is None:
            tenant = "admin"
        v = await self.m.create(tenant, image, name=name, memory_mb=memory_mb, cpus=cpus,
                                ttl_minutes=ttl_minutes, network=network, tpm=tpm, shares=shares,
                                wait_s=min(float(wait_s or 0), 3600), disk_gb=disk_gb)
        return await v.info()

    async def vm_list(self, tenant):
        return [await v.info(verbose=tenant is None) | ({"tenant": v.tenant} if tenant is None else {})
                for v in self.m.list(tenant)]

    async def vm_info(self, tenant, vm: str):
        v = self._vm(tenant, vm)
        info = await v.info()
        info["overlay_mb"] = round(v.overlay_bytes() / 2**20, 1)
        return info

    async def vm_destroy(self, tenant, vm: str):
        return {"destroyed": await self.m.destroy(tenant, vm)}

    async def vm_power(self, tenant, vm: str, action: str):
        v = self._vm(tenant, vm)
        cursor = v.serial_log.size()
        return {"status": await v.power(action), "serial_cursor": cursor}

    async def vm_extend_ttl(self, tenant, vm: str, minutes: int):
        expires = self.m.extend_ttl(tenant, vm, int(minutes))
        return {"expires_in_minutes": round((expires - time.time()) / 60, 1)}

    async def vm_save_image(self, tenant, vm: str, new_image: str):
        return await self.m.save_image(tenant, vm, new_image)

    async def vm_vnc(self, tenant, vm: str):
        return {"vnc_socket": self._vm(tenant, vm).vnc_socket()}

    # screen + input
    async def screenshot(self, tenant, vm: str):
        return _png(*(await self._vm(tenant, vm).screenshot()))

    async def click(self, tenant, vm: str, x: float, y: float, button: str = "left", count: int = 1,
                    screenshot: bool = False):
        v = self._vm(tenant, vm)
        await v.click(x, y, button, int(count))
        return await self._after(v, screenshot, {"ok": True})

    async def mouse_move(self, tenant, vm: str, x: float, y: float, screenshot: bool = False):
        v = self._vm(tenant, vm)
        await v.mouse_move(x, y)
        return await self._after(v, screenshot, {"ok": True})

    async def mouse_down(self, tenant, vm: str, button: str = "left", x: float | None = None,
                         y: float | None = None):
        await self._vm(tenant, vm).mouse_button(x, y, button, True)
        return {"ok": True}

    async def mouse_up(self, tenant, vm: str, button: str = "left", x: float | None = None,
                       y: float | None = None):
        await self._vm(tenant, vm).mouse_button(x, y, button, False)
        return {"ok": True}

    async def drag(self, tenant, vm: str, x1: float, y1: float, x2: float, y2: float, button: str = "left",
                   screenshot: bool = False):
        v = self._vm(tenant, vm)
        await v.drag(x1, y1, x2, y2, button)
        return await self._after(v, screenshot, {"ok": True})

    async def scroll(self, tenant, vm: str, x: float, y: float, direction: str = "down", amount: int = 3,
                     screenshot: bool = False):
        v = self._vm(tenant, vm)
        await v.scroll(x, y, direction, int(amount))
        return await self._after(v, screenshot, {"ok": True})

    async def type(self, tenant, vm: str, text: str, screenshot: bool = False):
        v = self._vm(tenant, vm)
        n = await v.type_text(text)
        return await self._after(v, screenshot, {"typed_keys": n, "keymap": v.keymap})

    async def key(self, tenant, vm: str, combo: str, hold_ms: int = 0, repeat: int = 1,
                  screenshot: bool = False):
        v = self._vm(tenant, vm)
        keys = await v.key(combo, int(hold_ms), int(repeat))
        return await self._after(v, screenshot, {"keys": keys})

    async def wait_screen_stable(self, tenant, vm: str, timeout_s: float = 30, stable_s: float = 1.5,
                                 screenshot: bool = True):
        v = self._vm(tenant, vm)
        stable, waited = await v.wait_screen_stable(min(float(timeout_s), 600), float(stable_s))
        return await self._after(v, screenshot, {"stable": stable, "waited_s": round(waited, 1)})

    # serial
    async def serial_read(self, tenant, vm: str, cursor: int | None = None, max_bytes: int = 16384):
        return self._vm(tenant, vm).serial_read(cursor, int(max_bytes))

    async def serial_write(self, tenant, vm: str, text: str, enter: bool = True):
        data = text.encode() + (b"\r" if enter else b"")
        return {"cursor": await self._vm(tenant, vm).serial_write(data)}

    async def serial_write_raw(self, tenant, vm: str, data_b64: str):
        return {"cursor": await self._vm(tenant, vm).serial_write(base64.b64decode(data_b64))}

    async def serial_key(self, tenant, vm: str, key: str):
        return {"cursor": await self._vm(tenant, vm).serial_key(key)}

    async def serial_expect(self, tenant, vm: str, regex: str, timeout_s: float = 30,
                            cursor: int | None = None):
        r = await self._vm(tenant, vm).serial_expect(regex, min(float(timeout_s), 3600), cursor)
        out = {"matched": r.matched, "cursor": r.cursor}
        if r.matched:
            out.update(match=r.match, groups=list(r.groups), before=r.before)
        else:
            out["tail"] = r.before
        return out

    # snapshots
    async def snapshot_save(self, tenant, vm: str, tag: str):
        return await self._vm(tenant, vm).snapshot("save", tag)

    async def snapshot_load(self, tenant, vm: str, tag: str):
        return await self._vm(tenant, vm).snapshot("load", tag)

    async def snapshot_delete(self, tenant, vm: str, tag: str):
        return await self._vm(tenant, vm).snapshot("delete", tag)

    async def snapshot_list(self, tenant, vm: str):
        return await self._vm(tenant, vm).snapshot("list")

    # guest agent
    async def guest_ping(self, tenant, vm: str):
        return await self._vm(tenant, vm).guest_ping()

    async def guest_exec(self, tenant, vm: str, command: str, timeout_s: float = 60, stdin: str | None = None):
        return await self._vm(tenant, vm).guest_exec(command, min(float(timeout_s), 3600), stdin)

    async def guest_file_write(self, tenant, vm: str, path: str, content: str | None = None,
                               content_b64: str | None = None, append: bool = False):
        data = base64.b64decode(content_b64) if content_b64 is not None else (content or "").encode()
        if len(data) > 32 * 2**20:
            raise VMError("file too large (max 32 MiB); use a share instead")
        return {"written": await self._vm(tenant, vm).guest_file_write(path, data, append)}

    async def guest_file_read(self, tenant, vm: str, path: str, max_bytes: int = 65536):
        data, truncated = await self._vm(tenant, vm).guest_file_read(path, min(int(max_bytes), 8 * 2**20))
        try:
            return {"content": data.decode("utf-8"), "truncated": truncated}
        except UnicodeDecodeError:
            return {"content_b64": base64.b64encode(data).decode(), "truncated": truncated}

    # admin only
    async def pool_gc(self, tenant, dry_run: bool = True):
        self._admin(tenant)
        return self.m.pool_gc(bool(dry_run))

    async def destroy_all(self, tenant):
        self._admin(tenant)
        return {"destroyed": await self.m.destroy_all()}

    def _admin(self, tenant):
        if tenant is not None:
            raise VMError("admin only")

    async def call(self, method: str, tenant: str | None, params: dict) -> Any:
        if method not in METHODS:
            raise VMError(f"unknown method {method!r}")
        return await getattr(self, method)(tenant, **params)


METHODS = frozenset(n for n, f in vars(Api).items()
                    if not n.startswith("_") and n != "call" and inspect.iscoroutinefunction(f))


# ---- UNIX socket transport -----------------------------------------------------------------

async def serve_socket(api: Api, path: Path) -> asyncio.AbstractServer:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while line := await reader.readline():
                req = json.loads(line)
                try:
                    result = await api.call(req["method"], req.get("tenant"), req.get("params") or {})
                    resp = {"ok": True, "result": result}
                except (VMError, ValueError, TypeError, OSError) as e:
                    resp = {"ok": False, "error": str(e)}
                except Exception as e:  # noqa: BLE001
                    log.exception("API %s failed", req.get("method"))
                    resp = {"ok": False, "error": f"internal error: {e}"}
                writer.write(json.dumps(resp).encode() + b"\n")
                await writer.drain()
        except (ConnectionError, ValueError):
            pass
        finally:
            writer.close()

    if path.exists() or path.is_symlink():
        path.unlink()
    old = os.umask(0o177)
    try:
        server = await asyncio.start_unix_server(handle, str(path), limit=MAX_LINE)
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    return server


class ApiError(Exception):
    pass


class SocketClient:
    """Async client for the daemon socket (one connection per call; calls may run concurrently)."""

    def __init__(self, path: Path, tenant: str | None = None):
        self.path = path
        self.tenant = tenant

    async def call(self, method: str, tenant: str | None = ..., **params) -> Any:  # type: ignore[assignment]
        tenant = self.tenant if tenant is ... else tenant
        try:
            reader, writer = await asyncio.open_unix_connection(str(self.path), limit=MAX_LINE)
        except OSError as e:
            raise ApiError(f"qemu-lab daemon not reachable at {self.path} ({e}); start it with `qemu-lab serve`") from e
        try:
            writer.write(json.dumps({"method": method, "tenant": tenant, "params": params}).encode() + b"\n")
            await writer.drain()
            line = await reader.readline()
        finally:
            writer.close()
        if not line:
            raise ApiError("daemon closed the connection")
        resp = json.loads(line)
        if not resp["ok"]:
            raise ApiError(resp["error"])
        return resp["result"]
