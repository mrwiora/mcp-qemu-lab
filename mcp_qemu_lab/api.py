"""Tenant-scoped operations shared by the MCP server and the CLI, plus the local UNIX-socket API.

The socket (`<state>/daemon.sock`, 0600 in a 0700 dir) is the admin/CLI channel: whoever can open it
is the owning user, so requests may name any tenant or `null` for the admin view.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import inspect
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from .lifecycle import idle_expires_in
from .manager import Manager
from .vm import VM, VMError

# who is calling: {"session": MCP session id or None, "client": client name/version or None}
_CALLER: contextvars.ContextVar[dict | None] = contextvars.ContextVar("qemu_lab_caller", default=None)


class _Caller:
    """Context-local caller info; `get()` never returns None."""

    def get(self) -> dict:
        return _CALLER.get() or {}

    def set(self, value: dict):
        return _CALLER.set(value)

    def reset(self, token) -> None:
        _CALLER.reset(token)


CALLER = _Caller()
LABTEST_HINT = ("For a repeatable test, write a labtest definition (test_guide, qemu-lab test init) and run it "
                "with test_run.")
PATH_NEEDS_FRONTEND = ("path-based definitions need the qemu-lab front-end: restart the Claude session (the stdio registration is installed) or use the CLI `qemu-lab test …`; HTTP clients can pass an inline `definition`")
_METHOD: contextvars.ContextVar[str] = contextvars.ContextVar("qemu_lab_method", default="")
READ_ONLY_VM_METHODS = {"vm_info", "screenshot", "serial_read", "snapshot_list", "guest_exec_status", "vm_vnc",
                        "wait_screen_stable", "vm_list"}

log = logging.getLogger(__name__)
MAX_LINE = 64 * 1024 * 1024


def _check_mode(mode: str | None) -> None:
    if mode is not None and not re.fullmatch(r"0?[0-7]{3,4}", mode):
        raise VMError("mode must be octal like '0755' or '644'")


def _png(png: bytes, w: int, h: int, stale: bool = False) -> dict:
    return {"png_b64": base64.b64encode(png).decode(), "width": w, "height": h, "stale": stale}


class Api:
    """Every public coroutine takes `tenant` first (None = admin) and returns JSON-able data."""

    def __init__(self, manager: Manager, engine=None):
        self.m = manager
        self.inflight = 0  # calls being served (the daemon drains them before stopping)
        self._hinted: set[str] = set()  # sessions that already got the labtest hint
        if engine is None:
            from .engine_glue import make_engine
            engine = make_engine(manager)
        self.engine = engine
        manager.engine = engine

    def _vm(self, tenant: str | None, vm: str) -> VM:
        v = self.m.get(tenant, vm)
        run_id = (v.meta.get("owner") or {}).get("run")
        if run_id and _METHOD.get() not in READ_ONLY_VM_METHODS and self.engine.run_active(run_id):
            raise VMError(f"VM {v.name!r} belongs to active labtest run {run_id}; read-only tools only "
                          f"(vm_info, screenshot, serial_read, …) — stop the run with test_cancel")
        caller = CALLER.get()
        self.m.touch(v, caller.get("session"), caller.get("client"))
        return v

    def _ownership(self, v: VM) -> dict:
        owner = v.meta.get("owner") or {}
        session = CALLER.get().get("session")
        idle = idle_expires_in(now=time.time(), persist=bool(v.meta.get("persist")), last_activity=v.last_activity,
                               idle_s=self.m.cfg.idle_minutes * 60)
        return {"owner": {k: owner.get(k) for k in ("session", "client", "label", "project", "pane")},
                "mine": bool(session) and owner.get("session") == session,
                "persist": bool(v.meta.get("persist")),
                "idle_expires_in_minutes": None if idle is None else round(idle / 60, 1)}

    async def _info(self, v: VM, verbose: bool = True) -> dict:
        return (await v.info(verbose)) | self._ownership(v)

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

    async def host_info(self, tenant):
        return self.m.host_info()

    async def lab_network_info(self, tenant, name: str):
        return self.m.lab_network_info(tenant or "admin", name)

    async def lab_networks(self, tenant):
        return self.m.lab_networks(tenant)

    # lifecycle
    async def vm_create(self, tenant, image: str, name: str | None = None, memory_mb: int | None = None,
                        cpus: int | None = None, ttl_minutes: int | None = None, network: str = "nat",
                        tpm: bool | None = None, shares: list[str] | None = None, wait_s: float = 0,
                        disk_gb: int | None = None, lab_network: str | None = None,
                        wait_for_agent: bool = False, agent_timeout_s: float = 180,
                        wait_ready: str | None = None, ready_timeout_s: float = 300, lab_dhcp: bool = True,
                        persist: bool = False, label: str | None = None, secure_boot: str | None = None,
                        luks_autounlock: bool = False):
        if tenant is None:
            tenant = "admin"
        if label is not None and (len(label) > 64 or not label.isprintable()):
            raise VMError("label must be printable and at most 64 characters")
        caller = CALLER.get()
        owner = {"session": caller.get("session"), "client": caller.get("client"), "label": label,
                 "project": caller.get("project"), "pane": caller.get("pane")}
        v = await self.m.create(tenant, image, name=name, memory_mb=memory_mb, cpus=cpus,
                                ttl_minutes=ttl_minutes, network=network, tpm=tpm, shares=shares,
                                wait_s=min(float(wait_s or 0), 3600), disk_gb=disk_gb, lab_network=lab_network,
                                lab_dhcp=bool(lab_dhcp), persist=bool(persist), owner=owner,
                                secure_boot=secure_boot, luks_autounlock=bool(luks_autounlock))
        if wait_ready:
            r = await v.wait_ready(wait_ready, min(float(ready_timeout_s), 1800))
            info = self._hint(await self._info(v))
            info["ready"] = r
            if not r["reached"]:
                info["warnings"] = info.get("warnings", []) + [
                    f"{wait_ready!r} not reached after {r['elapsed_s']}s (level {r['level']}); check screenshot"]
            return info
        if wait_for_agent:
            if not v.spec.qga:
                raise VMError("image has no guest agent (qga=false); VM created as " + v.id)
            ready = await v.wait_agent(min(float(agent_timeout_s), 1800))
            info = self._hint(await self._info(v))
            if not ready:
                info["warnings"] = info.get("warnings", []) + [
                    f"guest agent not ready after {agent_timeout_s:.0f}s; check serial_read / screenshot"]
            return info
        return self._hint(await self._info(v))

    def _hint(self, info: dict) -> dict:
        """Once per MCP session: point agents doing manual VM work at labtest."""
        session = CALLER.get().get("session")
        if session and session not in self._hinted:
            self._hinted.add(session)
            info["hint"] = LABTEST_HINT
        return info

    async def vm_list(self, tenant, mine_only: bool = False):
        out = []
        for v in self.m.list(tenant):
            info = await self._info(v, verbose=tenant is None) | ({"tenant": v.tenant} if tenant is None else {})
            if not mine_only or info["mine"]:
                out.append(info)
        return out

    async def vm_destroy_mine(self, tenant):
        session = CALLER.get().get("session")
        if not session:
            raise VMError("no MCP session on this connection; destroy VMs by name with vm_destroy")
        mine = [v for v in self.m.list(tenant) if (v.meta.get("owner") or {}).get("session") == session]
        for v in mine:
            await self.m.destroy(tenant, v.id)
        return {"destroyed": [{"id": v.id, "name": v.name} for v in mine]}

    async def session_end(self, tenant, session: str):
        self.m.session_ended(session)
        return {"ok": True}

    async def vm_info(self, tenant, vm: str):
        v = self._vm(tenant, vm)
        info = await self._info(v)
        info["overlay_mb"] = round(v.overlay_bytes() / 2**20, 1)
        return info

    async def vm_destroy(self, tenant, vm: str):
        self._vm(tenant, vm)  # refuses VMs of active labtest runs
        return {"destroyed": await self.m.destroy(tenant, vm)}

    async def vm_power(self, tenant, vm: str, action: str):
        v = self._vm(tenant, vm)
        cursor = v.serial_log.size()
        return {"status": await v.power(action), "serial_cursor": cursor}

    async def vm_extend_ttl(self, tenant, vm: str, minutes: int):
        self._vm(tenant, vm)  # counts as activity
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

    async def vm_wait_ready(self, tenant, vm: str, target: str = "agent", timeout_s: float = 300,
                            screenshot: bool = False):
        v = self._vm(tenant, vm)
        r = await v.wait_ready(target, min(float(timeout_s), 1800))
        return await self._after(v, screenshot, r)

    async def wait_screen_stable(self, tenant, vm: str, timeout_s: float = 30, stable_s: float = 1.5,
                                 max_changed_ratio: float = 0.005, ignore_regions: list | None = None,
                                 require_content: bool = False, min_content: float = 0.01, screenshot: bool = True):
        v = self._vm(tenant, vm)
        r = await v.wait_screen_stable(min(float(timeout_s), 600), float(stable_s),
                                       max_changed_ratio=float(max_changed_ratio), ignore_regions=ignore_regions,
                                       require_content=bool(require_content), min_content=float(min_content))
        return await self._after(v, screenshot, r)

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
        if r.interrupted:
            out.update(interrupted=True, hint="qemu-lab daemon is restarting; retry in a few seconds")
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

    async def guest_exec(self, tenant, vm: str, command: str, timeout_s: float = 60, stdin: str | None = None,
                         wait_agent_s: float = 0, background: bool = False):
        limit = self.m.cfg.max_exec_timeout_s
        if not background and float(timeout_s) > limit:
            raise VMError(f"timeout_s={timeout_s} exceeds the blocking limit of {limit} s; use background=true "
                          "and poll guest_exec_status(pid) for long commands")
        return await self._vm(tenant, vm).guest_exec(command, float(timeout_s), stdin,
                                                     min(float(wait_agent_s), 1800), bool(background))

    async def guest_exec_status(self, tenant, vm: str, pid: int):
        return await self._vm(tenant, vm).guest_exec_status(int(pid))

    async def guest_exec_kill(self, tenant, vm: str, pid: int, signal: str = "TERM"):
        return await self._vm(tenant, vm).guest_exec_kill(int(pid), signal)

    def _max_transfer(self) -> int:
        return self.m.cfg.max_file_transfer_mb * 2**20

    async def guest_file_write(self, tenant, vm: str, path: str, content: str | None = None,
                               encoding: str = "text", content_b64: str | None = None, append: bool = False,
                               mode: str | None = None, wait_agent_s: float = 0, create_parents: bool = False,
                               owner: str | None = None):
        if content_b64 is not None:
            content, encoding = content_b64, "base64"
        content = content or ""
        if encoding == "base64":
            try:
                data = base64.b64decode(content, validate=True)
            except ValueError as e:
                raise VMError(f"content is not valid base64: {e}") from e
        elif encoding == "text":
            data = content.encode()
        else:
            raise VMError("encoding must be 'text' or 'base64'")
        if len(data) > self._max_transfer():
            raise VMError(f"file too large (max {self.m.cfg.max_file_transfer_mb} MiB); use a share")
        _check_mode(mode)
        n = await self._vm(tenant, vm).guest_file_write(path, data, append, mode, float(wait_agent_s),
                                                        bool(create_parents), owner)
        return {"written": n, "path": path, "mode": mode or "0644 (default for new files)", "owner": owner}

    async def guest_file_read(self, tenant, vm: str, path: str, max_bytes: int = 65536, encoding: str = "auto",
                              wait_agent_s: float = 0):
        if encoding not in ("auto", "text", "base64"):
            raise VMError("encoding must be auto, text or base64")
        data, truncated = await self._vm(tenant, vm).guest_file_read(
            path, max(1, min(int(max_bytes), self._max_transfer())), float(wait_agent_s))
        out = {"size": len(data), "truncated": truncated}
        if encoding != "base64":
            try:
                return {"content": data.decode("utf-8"), "encoding": "text", **out}
            except UnicodeDecodeError:
                if encoding == "text":
                    raise VMError("file is not UTF-8 text; use encoding='base64'") from None
        return {"content": base64.b64encode(data).decode(), "encoding": "base64", **out}

    async def guest_copy_from_share(self, tenant, vm: str, share: str, path: str, dest: str,
                                    mode: str | None = None, wait_agent_s: float = 0, create_parents: bool = False,
                                    owner: str | None = None):
        v = self._vm(tenant, vm)
        _check_mode(mode)
        src = self.m.share_file(share, path)
        data = await asyncio.to_thread(src.read_bytes)
        n = await v.guest_file_write(dest, data, False, mode, float(wait_agent_s), bool(create_parents), owner)
        return {"written": n, "dest": dest, "mode": mode or "0644 (default for new files)", "owner": owner,
                "share": share, "path": path}

    # labtest
    def _run(self, tenant, run_id: str):
        try:
            return self.engine.get(tenant or "admin" if tenant is not None else None, str(run_id))
        except KeyError as e:
            raise VMError(str(e).strip("'\"")) from None

    async def test_validate(self, tenant, definition=None, path: str | None = None, params: dict | None = None):
        if path is not None:
            raise VMError(PATH_NEEDS_FRONTEND)
        if not isinstance(definition, dict):
            raise VMError("definition must be a JSON object here (YAML is parsed by the front-end)")
        from .labtest.definition import validate
        errors = validate(definition, params=params, images=[i.name for i in self.m.pool.list()],
                          host=self.m.host_info())
        return {"valid": not errors, "errors": errors}

    async def run_prepare(self, tenant):
        """Front-end internal: an upload slot for the artifact bundle (streamed over the daemon socket)."""
        lim = self.engine.limits.bundle_bytes
        return {"slot": self.engine.store.new_slot(tenant or "admin", lim), "max_bytes": lim}

    async def test_submit(self, tenant, definition: dict, params: dict | None = None, only: list | None = None,
                          keep_on_failure: bool | None = None, fail_on_skip: bool = False,
                          project: dict | None = None, def_path: str | None = None, def_sha: str | None = None,
                          slot: str | None = None):
        import hashlib
        run = self.engine.submit(
            tenant or "admin", definition, params={str(k): str(v) for k, v in (params or {}).items()},
            only=list(only) if only else None, fail_on_skip=bool(fail_on_skip), keep_on_failure=keep_on_failure,
            project=project or {}, def_path=def_path if def_path and not str(def_path).startswith("/") else None,
            def_sha=def_sha or hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest(),
            bundle_slot=slot)
        return {"run_id": run.id, "state": run.state}

    async def test_run(self, tenant, definition=None, path: str | None = None, params: dict | None = None,
                       only: list | None = None, keep_on_failure: bool | None = None, fail_on_skip: bool = False):
        """Daemon-side entry (HTTP tenants): inline JSON definitions without artifacts only."""
        if path is not None:
            raise VMError(PATH_NEEDS_FRONTEND)
        if not isinstance(definition, dict):
            raise VMError("over HTTP only inline JSON definitions are accepted (YAML text and artifacts need the "
                          "front-end: the stdio proxy or `qemu-lab test run`)")
        return await self.test_submit(tenant, definition, params, only, keep_on_failure, fail_on_skip)

    async def test_status(self, tenant, run_id: str, since_cursor: int = 0, wait_s: float = 0):
        run = self._run(tenant, run_id)
        if not isinstance(run, dict) and wait_s:
            await self.engine.wait_change(run, int(since_cursor), min(float(wait_s), 50.0))
        return self.engine.status(run, int(since_cursor))

    async def test_report(self, tenant, run_id: str, format: str = "summary", max_chars: int = 200_000,
                          dest: str | None = None):
        if dest:
            raise VMError("dest needs a front-end (the stdio proxy or `qemu-lab test report --dest`)")
        from .labtest.results import render
        run = self._run(tenant, run_id)
        rid = run["id"] if isinstance(run, dict) else run.id
        if not isinstance(run, dict) and run.verdict is None:
            raise VMError(f"run {rid} is still active ({run.state}); use test_status")
        try:
            record = json.loads((self.engine.store.run_dir(rid) / "record.json").read_text())
        except (OSError, ValueError) as e:
            raise VMError(f"run {rid} has no record: {e}") from None
        out = {"run_id": rid, "verdict": record["verdict"], "summary": record["summary"], "format": format}
        if format == "summary":
            out["l0"] = render(record, "summary")
            out["exit_reason"] = record["exit_reason"]
            out["problems"] = [{k: r.get(k) for k in ("id", "status", "reason")} for r in record["results"]
                               if r["status"] in ("fail", "error", "skip", "todo") or r.get("unexpected")][:200]
            out["note"] = "structured results only; guest output is in format=json (marked untrusted)"
        else:
            text = render(record, format)
            out["truncated"] = len(text) > max_chars
            out["content"] = text[:max_chars]
        return out

    async def test_evidence(self, tenant, run_id: str, path: str):
        """Front-end internal: one evidence file listed in the run record (for report `dest`)."""
        import base64
        import re
        run = self._run(tenant, run_id)
        rid = run["id"] if isinstance(run, dict) else run.id
        rdir = self.engine.store.run_dir(rid)
        try:
            record = json.loads((rdir / "record.json").read_text())
        except (OSError, ValueError) as e:
            raise VMError(f"run {rid} has no record: {e}") from None
        if not re.fullmatch(r"evidence/[A-Za-z0-9._-]+", path) or \
                path not in {e["path"] for e in record.get("evidence", [])}:
            raise VMError(f"run {rid} has no evidence {path!r}")
        try:
            data = (rdir / path).read_bytes()[: self.engine.limits.evidence_item_bytes]
        except OSError as e:
            raise VMError(f"evidence {path}: {e}") from None
        return {"path": path, "bytes": len(data), "content_b64": base64.b64encode(data).decode()}

    async def test_cancel(self, tenant, run_id: str):
        run = self._run(tenant, run_id)
        if isinstance(run, dict) or run.verdict is not None:
            return {"run_id": run["id"] if isinstance(run, dict) else run.id, "state": "done"}
        self.engine.cancel(run)
        return {"run_id": run.id, "state": "cancelling"}

    async def test_list(self, tenant):
        return self.engine.list(tenant)

    async def drain(self, tenant):
        self._admin(tenant)
        self.engine.draining = True
        return {"draining": True, "active_runs": [r.id for r in self.engine.active_runs()]}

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

    async def call(self, method: str, tenant: str | None, params: dict, caller: dict | None = None) -> Any:
        if method not in METHODS:
            raise VMError(f"unknown method {method!r}")
        caller = caller or {}
        token = CALLER.set(caller)
        mtoken = _METHOD.set(method)
        self.m.session_seen(caller.get("session"))
        self.inflight += 1
        try:
            return await getattr(self, method)(tenant, **params)
        finally:
            self.inflight -= 1
            CALLER.reset(token)
            _METHOD.reset(mtoken)


METHODS = frozenset(n for n, f in vars(Api).items()
                    if not n.startswith("_") and n != "call" and inspect.iscoroutinefunction(f))


# ---- UNIX socket transport -----------------------------------------------------------------

async def serve_socket(api: Api, path: Path) -> asyncio.AbstractServer:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while line := await reader.readline():
                req = json.loads(line)
                if req.get("method") == "session_hold":
                    await hold_session(req, reader, writer)
                    return
                if req.get("method") == "slot_upload":
                    await slot_upload(req, reader, writer)
                    continue
                try:
                    result = await api.call(req["method"], req.get("tenant"), req.get("params") or {},
                                            req.get("caller"))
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

    async def slot_upload(req: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Raw upload: the JSON line is followed by exactly `size` bytes (never inside JSON)."""
        p = req.get("params") or {}
        try:
            meta = api.engine.store.slot_meta(str(p.get("slot")), req.get("tenant") or "admin")
            size = int(p.get("size", -1))
            if not 0 <= size <= meta["max_bytes"]:
                raise ValueError(f"size must be 0..{meta['max_bytes']}")
        except (KeyError, ValueError, OSError) as e:
            writer.write(json.dumps({"ok": False, "error": f"upload refused: {e}"}).encode() + b"\n")
            await writer.drain()
            writer.close()
            raise ConnectionError from e
        path = api.engine.store.slot_path(str(p["slot"]))
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            left = size
            while left:
                chunk = await reader.read(min(left, 1 << 20))
                if not chunk:
                    raise ConnectionError("upload truncated")
                f.write(chunk)
                left -= len(chunk)
        writer.write(json.dumps({"ok": True, "result": {"bytes": size}}).encode() + b"\n")
        await writer.drain()

    async def hold_session(req: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """A stdio proxy keeps this connection open for its lifetime; when it closes (the proxy exited,
        even via SIGKILL) the session has ended. Daemon shutdowns are not counted (Manager ignores them)."""
        session = str((req.get("params") or {}).get("session") or "")
        if not session.startswith("stdio-"):
            writer.write(json.dumps({"ok": False, "error": "session_hold needs a stdio session id"}).encode() + b"\n")
            return
        api.m.session_seen(session)
        writer.write(json.dumps({"ok": True, "result": {"holding": session}}).encode() + b"\n")
        await writer.drain()
        with contextlib.suppress(ConnectionError):
            while await reader.read(4096):
                pass
        api.m.session_ended(session)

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


async def upload_file(path: Path, slot: str, file: Path, tenant: str | None) -> dict:
    """Stream a file into an upload slot over the daemon socket (raw bytes after one JSON line)."""
    size = file.stat().st_size
    reader, writer = await asyncio.open_unix_connection(str(path), limit=MAX_LINE)
    try:
        writer.write(json.dumps({"method": "slot_upload", "tenant": tenant,
                                 "params": {"slot": slot, "size": size}}).encode() + b"\n")
        with open(file, "rb") as f:
            while chunk := f.read(1 << 20):
                writer.write(chunk)
                await writer.drain()
        resp = json.loads(await reader.readline() or b'{"ok": false, "error": "no answer"}')
    finally:
        writer.close()
    if not resp["ok"]:
        raise ApiError(resp["error"])
    return resp["result"]


async def hold_session_forever(path: Path, session: str) -> None:
    """Proxy side of session_hold: keep a connection open; reconnect after daemon restarts."""
    while True:
        try:
            reader, writer = await asyncio.open_unix_connection(str(path))
            writer.write(json.dumps({"method": "session_hold", "params": {"session": session}}).encode() + b"\n")
            await writer.drain()
            await reader.readline()
            while await reader.read(4096):
                pass
            writer.close()
        except OSError:
            pass
        await asyncio.sleep(2)


class SocketClient:
    """Async client for the daemon socket (one connection per call; calls may run concurrently)."""

    def __init__(self, path: Path, tenant: str | None = None):
        self.path = path
        self.tenant = tenant

    async def upload(self, slot: str, file: Path, tenant: str | None = ...) -> dict:  # type: ignore[assignment]
        return await upload_file(self.path, slot, file, self.tenant if tenant is ... else tenant)

    async def call(self, method: str, tenant: str | None = ..., caller: dict | None = None,  # type: ignore[assignment]
                   **params) -> Any:
        tenant = self.tenant if tenant is ... else tenant
        try:
            reader, writer = await asyncio.open_unix_connection(str(self.path), limit=MAX_LINE)
        except OSError as e:
            raise ApiError(f"qemu-lab daemon not reachable at {self.path} ({e}); start it with `qemu-lab serve`") from e
        try:
            writer.write(json.dumps({"method": method, "tenant": tenant, "params": params,
                                     "caller": caller}).encode() + b"\n")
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
