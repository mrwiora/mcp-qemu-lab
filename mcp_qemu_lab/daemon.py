"""`qemu-lab serve`: long-lived daemon owning all VMs; serves MCP over HTTP (127.0.0.1 + bearer token)
and the admin/CLI API over a UNIX socket."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import signal
from pathlib import Path

import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from .api import Api, serve_socket
from .auth import TokenStore
from .config import Config
from .manager import Manager
from .mcp_server import build_server
from .qemu import available_devices, pick_display_device
from .store import ensure_private_dir

log = logging.getLogger("qemu-lab")


def bearer(headers) -> str | None:
    value = headers.get("authorization") if headers else None
    if value and value.lower().startswith("bearer "):
        return value[7:].strip()
    return None


class BearerAuth:
    """ASGI middleware: reject requests without a valid tenant token; store the tenant in scope."""

    def __init__(self, app: ASGIApp, tokens: TokenStore):
        self.app = app
        self.tokens = tokens

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            token = bearer(headers)
            tenant = self.tokens.lookup(token) if token else None
            if tenant is None:
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b"invalid or missing bearer token\n"})
                return
            scope.setdefault("state", {})["qemu_lab_tenant"] = tenant
        await self.app(scope, receive, send)


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):  # signals are handled by the daemon itself
        yield


def build_http_app(api: Api, tokens: TokenStore):
    def tenant_of(ctx) -> str:
        tenant = tokens.lookup(bearer(ctx.headers) or "")
        if tenant is None:  # middleware already rejected; defensive
            raise PermissionError("unauthenticated")
        return tenant

    mcp = build_server(api.call, tenant_of, sessions=api.m.cfg.mcp_sessions)
    app = mcp.streamable_http_app(stateless_http=not api.m.cfg.mcp_sessions, json_response=True)
    wrapped = BearerAuth(app, tokens)
    wrapped.mcp = mcp
    return wrapped


async def close_mcp_sessions(mcp) -> int:
    """Terminate open MCP sessions so their long-lived GET streams end cleanly before uvicorn stops
    (otherwise they are cancelled after the graceful timeout, with tracebacks). Clients re-initialize."""
    try:
        transports = list(mcp.session_manager._server_instances.values())  # noqa: SLF001
    except (RuntimeError, AttributeError):
        return 0
    for t in transports:
        with contextlib.suppress(Exception):
            await t.terminate()
    return len(transports)


def _lock(cfg: Config):
    f = open(cfg.state_dir / "daemon.lock", "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(f"another qemu-lab daemon is already running (lock {cfg.state_dir / 'daemon.lock'})") from None
    return f


def preflight(cfg: Config) -> None:
    devices = available_devices(cfg.qemu_binary)
    pick_display_device(cfg.qemu_binary, cfg.display_device, "uefi")  # raises if configured one missing
    for dev in ("qemu-xhci", "usb-tablet", "virtio-blk-pci"):
        if dev not in devices:
            raise SystemExit(f"{cfg.qemu_binary} lacks required device {dev}")
    for p in (cfg.ovmf_code, cfg.ovmf_vars):
        if not Path(p).exists():
            log.warning("OVMF file missing: %s (UEFI images will fail)", p)


async def serve(cfg: Config) -> None:
    ensure_private_dir(cfg.state_dir)
    lock = _lock(cfg)
    preflight(cfg)
    tokens = TokenStore(cfg.tokens_file)
    tokens.ensure_default()
    manager = Manager(cfg)
    await manager.start()
    api = Api(manager)
    await api.engine.reconcile()  # labtest runs interrupted by a restart: verdict error, evidence, cleanup
    with contextlib.suppress(OSError):
        api.engine.store.gc(set())
    sock_server = await serve_socket(api, cfg.api_socket)
    log.info("API socket %s; pool %s; %d VM(s) re-attached", cfg.api_socket, cfg.pool_dir, len(manager.vms))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def drain_watch() -> None:  # `qemu-lab drain`: exit once no labtest run is active
        while True:
            await asyncio.sleep(1)
            if api.engine.draining and not api.engine.active_runs():
                log.info("drained: no active labtest runs; exiting")
                stop.set()
                return
    drain_task = asyncio.create_task(drain_watch())

    http = None
    if cfg.http_enabled:
        http_app = build_http_app(api, tokens)
        config = uvicorn.Config(http_app, host="127.0.0.1", port=cfg.http_port,
                                log_level="warning", lifespan="on", timeout_graceful_shutdown=10)
        http = _Server(config)
        http_task = asyncio.create_task(http.serve())
        log.info("MCP endpoint http://127.0.0.1:%d/mcp", cfg.http_port)
    try:
        if http:
            done, _ = await asyncio.wait([http_task, asyncio.create_task(stop.wait())],  # noqa: ASYNC
                                         return_when=asyncio.FIRST_COMPLETED)
            if http_task in done and http_task.exception():
                raise http_task.exception()
        else:
            await stop.wait()
    finally:
        log.info("shutting down (VMs keep running and are re-attached on next start)")
        # 1. let in-flight tool calls (guest_exec, serial_expect, waits) return normal results
        await manager.begin_shutdown()
        deadline = loop.time() + 10
        while api.inflight and loop.time() < deadline:
            await asyncio.sleep(0.05)
        if api.inflight:
            log.warning("%d call(s) still running after 10 s; stopping anyway", api.inflight)
        drain_task.cancel()
        await api.engine.stop()  # active labtest runs: teardown, verdict error ("daemon restarted")
        await asyncio.sleep(0.3)  # let the last responses go out
        # 2. close MCP sessions (ends their SSE streams), then stop the HTTP server
        if http:
            await close_mcp_sessions(http_app.mcp)
            http.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(http_task, 10)
        sock_server.close()
        await manager.stop()
        with contextlib.suppress(OSError):
            cfg.api_socket.unlink()
        lock.close()
