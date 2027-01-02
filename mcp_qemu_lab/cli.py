"""Command line interface for humans (talks to the daemon's UNIX socket as admin)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import uuid
import base64
import json
import logging
import re
import os
import shlex
import tempfile
import signal
import sys
from pathlib import Path

from .api import ApiError, SocketClient, hold_session_forever
from .auth import DEFAULT_TENANT, TokenStore
from . import __version__
from .config import Config


def _client(cfg: Config) -> SocketClient:
    return SocketClient(cfg.api_socket, tenant=None)


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


async def _call(cfg: Config, method: str, **params):
    return await _client(cfg).call(method, **params)


def owner_label(v: dict) -> str:
    o = v.get("owner") or {}
    parts = [o.get("label") or "", Path(o["project"]).name if o.get("project") else "",
             f"pane {o['pane']}" if o.get("pane") else "", (o.get("client") or "").split("/")[0]]
    tag = " · ".join(p for p in parts if p) or "-"
    return tag + (" [persist]" if v.get("persist") else "")


GUEST_REF = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,47}):(/.*)$")


def parse_cp(src: str, dst: str) -> tuple[str, str, str, str]:
    """→ (direction 'up'|'down', vm, guest path, host path). Exactly one side is VM:/absolute/path."""
    s, d = GUEST_REF.match(src), GUEST_REF.match(dst)
    if bool(s) == bool(d):
        raise ValueError("exactly one of SRC and DST must be VM:/absolute/guest/path")
    if d:
        return "up", d.group(1), d.group(2), src
    return "down", s.group(1), s.group(2), dst


def cmd_cp(cfg: Config, args) -> int:
    try:
        direction, vm, gpath, hpath = parse_cp(args.src, args.dst)
    except ValueError as e:
        print(f"qemu-lab cp: {e}", file=sys.stderr)
        return 64
    limit = cfg.max_file_transfer_mb * 2**20
    if direction == "up":
        host = Path(hpath)
        if not host.is_file():
            print(f"qemu-lab cp: {host}: not a regular file", file=sys.stderr)
            return 1
        if host.stat().st_size > limit:
            print(f"qemu-lab cp: {host} is larger than max_file_transfer_mb ({cfg.max_file_transfer_mb} MiB)",
                  file=sys.stderr)
            return 1
        if gpath.endswith("/"):
            gpath += host.name
        data = host.read_bytes()
        params = {k: v for k, v in (("mode", args.mode), ("owner", args.owner)) if v}
        r = asyncio.run(_call(cfg, "guest_file_write", vm=vm, path=gpath, content_b64=base64.b64encode(data).decode(),
                              create_parents=args.parents, **params))
        print(f"{host} -> {vm}:{gpath} ({r.get('written', len(data))} bytes)")
        return 0
    r = asyncio.run(_call(cfg, "guest_file_read", vm=vm, path=gpath, max_bytes=limit + 1, encoding="base64"))
    if r.get("truncated") or r.get("size", 0) > limit:
        print(f"qemu-lab cp: {vm}:{gpath} is larger than max_file_transfer_mb ({cfg.max_file_transfer_mb} MiB)",
              file=sys.stderr)
        return 1
    data = base64.b64decode(r["content"])
    host = Path(hpath)
    if host.is_dir():
        host = host / Path(gpath).name
    host.write_bytes(data)
    print(f"{vm}:{gpath} -> {host} ({len(data)} bytes)")
    return 0


def cmd_images(cfg: Config, args) -> None:
    if getattr(args, "images_cmd", None) == "build":
        from .imagebuild import MATRIX, BuildError, build
        if args.all:
            targets = MATRIX
        elif args.distro and args.role:
            targets = [(args.distro, args.role, args.luks, args.native)]
        else:
            sys.exit("usage: qemu-lab images build <debian|arch> <minimal|kde> [--luks] [--native] | --all")
        try:
            build(targets, Path(cfg.pool_dir))
        except BuildError as e:
            sys.exit(f"qemu-lab images build: {e}")
        return
    from .images import Pool  # list straight from the pool (no daemon needed)
    images = Pool(Path(cfg.pool_dir)).list()
    if not images:
        print(f"no images in {cfg.pool_dir}; build one: qemu-lab images build debian minimal")
    for i in images:
        s = i.summary()
        print(f"{s['name']:28} {s['distro']:8} {s['role']:10} {s['firmware']:5} "
              f"luks={str(s['luks']).lower():5} signed={str(s['secure_boot_signed']).lower():5} version={s['version']}")


def cmd_serve(cfg: Config, args) -> None:
    from .daemon import serve
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(serve(cfg))


def stdio_identity(tenant_arg: str) -> tuple[str, dict]:
    """(tenant, owner extras) for a stdio proxy: `auto` derives a per-project tenant."""
    from .project import project_root, tenant_for
    root = project_root()
    extra = {"project": str(root)}
    if os.environ.get("HERDR_PANE_ID"):  # optional terminal-multiplexer pane id, shown in owner info
        extra["pane"] = os.environ["HERDR_PANE_ID"]
    tenant = tenant_for(root) if tenant_arg == "auto" else tenant_arg
    return tenant, extra


def cmd_mcp_stdio(cfg: Config, args) -> None:
    """Stdio MCP server that forwards to the daemon (VMs live in the daemon, not in this process).
    Every call opens a fresh connection to the daemon socket, so the proxy survives daemon restarts."""
    from .mcp_server import build_server
    client = SocketClient(cfg.api_socket)
    tenant, extra = stdio_identity(args.tenant)
    session = f"stdio-{uuid.uuid4().hex}"  # one session per proxy process

    async def backend(method, tenant, params, caller):
        if method in ("test_validate", "test_run", "test_report"):  # labtest front-end runs here
            from .labtest.frontend import handle
            return await handle(client, method, tenant, caller, params, Path(extra["project"]),
                                Path(tempfile.gettempdir()))
        return await client.call(method, tenant=tenant, caller=caller, **params)

    async def run() -> None:
        # clients usually stop stdio servers with SIGTERM: turn it into a cancellation so `finally` runs
        main = asyncio.current_task()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            loop.add_signal_handler(sig, main.cancel)
        holder = asyncio.create_task(hold_session_forever(cfg.api_socket, session))
        try:
            # one client per process: the session is the process, any protocol revision is fine
            await build_server(backend, lambda ctx: tenant, fixed_session=session, sessions=False,
                               caller_extra=extra).run_stdio_async()
        except asyncio.CancelledError:
            pass
        finally:  # the client went away: its non-persistent VMs go after the grace period
            holder.cancel()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.call("session_end", tenant=tenant, session=session), 5)

    asyncio.run(run())


async def _serial_attach(cfg: Config, vm: str) -> None:
    import termios
    import tty
    client = _client(cfg)
    first = await client.call("serial_read", vm=vm, max_bytes=4096)
    sys.stdout.write(first["text"])
    sys.stdout.flush()
    cursor = first["cursor"]
    print("\r\n[qemu-lab] attached to serial console; Ctrl-] to detach\r", file=sys.stderr)
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes] = asyncio.Queue()
    loop.add_reader(fd, lambda: queue.put_nowait(os.read(fd, 1024)))
    try:
        while True:
            try:
                data = await asyncio.wait_for(queue.get(), 0.15)
                if b"\x1d" in data:
                    break
                await client.call("serial_write_raw", vm=vm, data_b64=base64.b64encode(data).decode())
            except TimeoutError:
                pass
            # raw bytes, not the ANSI-stripped view
            r = await client.call("serial_read", vm=vm, cursor=cursor, max_bytes=65536)
            if r["cursor"] != cursor:
                sys.stdout.write(r["text"].replace("\n", "\r\n"))
                sys.stdout.flush()
                cursor = r["cursor"]
    finally:
        loop.remove_reader(fd)
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        print("\n[qemu-lab] detached", file=sys.stderr)


def cmd_mcp_config(cfg: Config, args) -> None:
    tokens = TokenStore(cfg.tokens_file)
    if args.tenant == DEFAULT_TENANT:
        token = tokens.ensure_default()
    else:
        token = tokens.create(args.tenant)
        print(f"# new token for tenant {args.tenant!r} (previous token of this tenant is now invalid)")
    url = f"http://127.0.0.1:{cfg.http_port}/mcp"
    print("# Claude Code (HTTP, daemon must be running):")
    print(f"claude mcp add --transport http qemu-lab {url} --header {shlex.quote('Authorization: Bearer ' + token)}")
    print("\n# .mcp.json entry:")
    _print({"mcpServers": {"qemu-lab": {"type": "http", "url": url,
                                     "headers": {"Authorization": f"Bearer {token}"}}}})
    exe = Path(sys.argv[0]).resolve()
    print("\n# alternative: stdio proxy (talks to the daemon's UNIX socket):")
    print(f"claude mcp add qemu-lab -- {exe} mcp-stdio --tenant {args.tenant}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="qemu-lab", description="Throwaway QEMU/KVM test VMs for LLM agents")
    p.add_argument("--config", type=Path, help="config.toml (default ~/.config/mcp-qemu-lab/config.toml)")
    p.add_argument("--pool", type=Path, help="image pool directory")
    p.add_argument("--state-dir", type=Path)
    p.add_argument("--version", action="version", version=f"qemu-lab {__version__}")
    p.add_argument("--skill", action="store_true", help="print the SKILL.md for this version and exit")
    p.add_argument("--agent", choices=["claude", "pi"], help="with --skill: which coding agent (default claude)")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("skill", help="print the SKILL.md for this version (Claude Code or pi)")
    s.add_argument("--agent", dest="skill_agent", choices=["claude", "pi"])
    s = sub.add_parser("integration", help="install/uninstall/status of the Claude integration")
    s.add_argument("action", choices=["install", "uninstall", "status"])
    s.add_argument("client", choices=["claude", "pi"])
    s.add_argument("--service-only", action="store_true",
                   help="install: only the systemd user unit for the daemon (plugin installs bring the rest)")
    s.add_argument("--dry-run", action="store_true", help="only show what would be done")
    s.add_argument("--no-service", dest="service", action="store_false", default=None,
                   help="install: do not install/start the systemd user unit")
    s.add_argument("--service", dest="service", action="store_true",
                   help="uninstall: also disable the systemd user unit")
    s.add_argument("--http", dest="mode", action="store_const", const="http", default="stdio",
                   help="install: register the HTTP endpoint with the default token (one shared tenant) "
                        "instead of the per-project stdio proxy")

    s = sub.add_parser("serve", help="run the daemon in the foreground")
    s.add_argument("--port", type=int)
    s.add_argument("--no-http", action="store_true", help="only serve the UNIX socket")
    s.add_argument("-v", "--verbose", action="store_true")
    s = sub.add_parser("mcp-stdio", help="stdio MCP server proxying to the daemon")
    s.add_argument("--tenant", default="auto",
                   help="'auto' (default): one tenant per project (git toplevel or cwd); or an explicit name")
    s = sub.add_parser("images", help="list or build pool images")
    isub = s.add_subparsers(dest="images_cmd")
    isub.add_parser("list", help="images in the pool (default)")
    b = isub.add_parser("build", help="build images with mkosi from the bundled recipes")
    b.add_argument("distro", nargs="?", choices=["debian", "arch"])
    b.add_argument("role", nargs="?", choices=["minimal", "kde"])
    b.add_argument("--luks", action="store_true", help="encrypted root (LUKS2)")
    b.add_argument("--native", action="store_true",
                   help="boot the distribution's own kernel + initrd (mkinitcpio / initramfs-tools); minimal only")
    b.add_argument("--all", action="store_true", help="the default matrix (6 images)")
    sub.add_parser("doctor", help="check host prerequisites and print fixes")
    s = sub.add_parser("setup", help="guided host setup: KVM access, packages, images, agent integration")
    s.add_argument("--agent", choices=["claude", "pi", "both", "none"], default="claude")
    s.add_argument("--plugin", action="store_true",
                   help="Claude Code plugin install: only the daemon service here, then the /plugin commands")
    s.add_argument("--images", choices=["minimal", "all", "none"], default="minimal",
                   help="minimal: debian-minimal (default); all: the six images")
    s.add_argument("--yes", action="store_true", help="run every step without asking (including sudo)")
    s.add_argument("--dry-run", action="store_true", help="only print the planned commands")
    sub.add_parser("ls", help="list all VMs (all tenants)")
    sub.add_parser("capacity", help="show resource usage and limits")
    s = sub.add_parser("create", help="create a VM")
    s.add_argument("image")
    s.add_argument("--name")
    s.add_argument("--tenant", default="cli")
    s.add_argument("--memory", type=int, dest="memory_mb")
    s.add_argument("--cpus", type=int)
    s.add_argument("--ttl", type=int, dest="ttl_minutes")
    s.add_argument("--network", choices=["nat", "restricted", "none"], default="nat")
    s.add_argument("--tpm", action="store_true", default=None)
    s.add_argument("--secure-boot", dest="secure_boot", choices=["off", "setup-mode", "microsoft", "enforcing"],
                   help="enforcing (= microsoft): Microsoft keys + the image's signing key, Secure Boot on")
    s.add_argument("--luks-autounlock", dest="luks_autounlock", action="store_true", default=None,
                   help="answer the LUKS passphrase prompt on every boot")
    s.add_argument("--share", action="append", dest="shares")
    s.add_argument("--lab", dest="lab_network", help="join this lab network (per tenant)")
    s.add_argument("--wait-agent", action="store_true", dest="wait_for_agent", default=None)
    s.add_argument("--persist", action="store_true", default=None,
                   help="keep the VM until its TTL (no idle timeout)")
    s.add_argument("--label")
    sub.add_parser("labnets", help="list lab networks (all tenants)")
    s = sub.add_parser("info", help="show VM details")
    s.add_argument("vm")
    s = sub.add_parser("destroy", help="destroy VMs")
    s.add_argument("vm", nargs="*")
    s.add_argument("--all", action="store_true")
    s = sub.add_parser("power", help="reset|powerdown|poweroff|start|pause|resume")
    s.add_argument("vm")
    s.add_argument("action")
    s = sub.add_parser("screenshot", help="save a PNG screenshot")
    s.add_argument("vm")
    s.add_argument("out", type=Path)
    s = sub.add_parser("serial", help="attach to the serial console (Ctrl-] detaches)")
    s.add_argument("vm")
    s = sub.add_parser("cp", help="copy a file host→VM or VM→host via the guest agent (binary-safe)",
                       description="qemu-lab cp HOST_PATH VM:/GUEST_PATH  or  qemu-lab cp VM:/GUEST_PATH HOST_PATH")
    s.add_argument("src")
    s.add_argument("dst")
    s.add_argument("--mode", help="octal mode of the guest file, e.g. 0755 (default 0644 for new files)")
    s.add_argument("--owner", help="guest owner: user, root or <name>[:<group>]")
    s.add_argument("-p", "--parents", action="store_true", help="create missing guest directories")
    s = sub.add_parser("version", help="print the version")
    s = sub.add_parser("exec", help="run a command via the guest agent")
    s.add_argument("vm")
    s.add_argument("command")
    s = sub.add_parser("vnc", help="show how to view the VM display")
    s.add_argument("vm")
    s = sub.add_parser("mcp-config", help="print MCP client configuration")
    s.add_argument("--tenant", default=DEFAULT_TENANT)
    s = sub.add_parser("token", help="manage tenant tokens")
    s.add_argument("action", choices=["create", "list", "revoke"])
    s.add_argument("tenant", nargs="?")
    from .labtest.cli import add_parsers as add_test_parsers
    add_test_parsers(sub)
    s = sub.add_parser("pool", help="pool maintenance")
    s.add_argument("action", choices=["gc"])
    s.add_argument("--yes", action="store_true", help="actually delete (default: dry run)")

    args = p.parse_args(argv)
    if args.skill or args.cmd == "skill":
        from .skill import generate
        sys.stdout.write(generate(args.agent or getattr(args, "skill_agent", None) or "claude"))
        return
    if not args.cmd:
        p.error("a command is required")
    overrides = {"pool_dir": args.pool, "state_dir": args.state_dir}
    if args.cmd == "serve":
        overrides["http_port"] = args.port
        if args.no_http:
            overrides["http_enabled"] = False
    cfg = Config.load(args.config, **overrides)
    try:
        _dispatch(cfg, args)
    except ApiError as e:
        sys.exit(f"qemu-lab: {e}")


def cmd_integration(cfg: Config, args) -> None:
    from .integration import Integration, PiIntegration, default_exe
    cls = PiIntegration if args.client == "pi" else Integration
    integ = cls(cfg, default_exe(), dry_run=args.dry_run, mode=args.mode)
    if args.action == "status":
        _print(integ.status())
        return
    if args.action == "install":
        try:
            actions = integ.install(service=args.service is not False, service_only=args.service_only)
        except RuntimeError as e:
            sys.exit(f"qemu-lab integration: {e}")
    else:
        actions = integ.uninstall(service=bool(args.service))
    for a in actions:
        print("-", a)


def _dispatch(cfg: Config, args) -> None:
    run = asyncio.run
    match args.cmd:
        case "integration":
            cmd_integration(cfg, args)
        case "serve":
            cmd_serve(cfg, args)
        case "mcp-stdio":
            cmd_mcp_stdio(cfg, args)
        case "images":
            cmd_images(cfg, args)
        case "doctor":
            from .doctor import report
            sys.exit(report(cfg))
        case "setup":
            from .setup import Options, main as setup_main
            sys.exit(setup_main(cfg, Options(agent=args.agent, plugin=args.plugin, images=args.images,
                                             yes=args.yes, dry_run=args.dry_run)))
        case "ls":
            print(f"{'ID':8}  {'NAME':24} {'TENANT':22} {'IMAGE':20} {'STATUS':10} {'TTL':>6}  OWNER")
            for v in run(_call(cfg, "vm_list")):
                print(f"{v['id']:8}  {v['name'][:24]:24} {v['tenant'][:22]:22} {v['image'][:20]:20} "
                      f"{v['status'][:10]:10} {v['expires_in_minutes']:>5}m  {owner_label(v)}")
        case "capacity":
            _print(run(_call(cfg, "capacity")))
        case "labnets":
            _print(run(_call(cfg, "lab_networks")))
        case "create":
            params = {k: getattr(args, k) for k in ("name", "memory_mb", "cpus", "ttl_minutes", "network",
                                                    "tpm", "shares", "lab_network", "wait_for_agent", "persist", "label",
                                                    "secure_boot", "luks_autounlock")
                      if getattr(args, k) is not None}
            _print(run(_client(cfg).call("vm_create", tenant=args.tenant, image=args.image, **params)))
        case "info":
            _print(run(_call(cfg, "vm_info", vm=args.vm)))
        case "destroy":
            if args.all:
                _print(run(_call(cfg, "destroy_all")))
            for vm in args.vm:
                _print(run(_call(cfg, "vm_destroy", vm=vm)))
        case "power":
            _print(run(_call(cfg, "vm_power", vm=args.vm, action=args.action)))
        case "screenshot":
            r = run(_call(cfg, "screenshot", vm=args.vm))
            args.out.write_bytes(base64.b64decode(r["png_b64"]))
            print(f"{args.out}: {r['width']}x{r['height']}")
        case "serial":
            run(_serial_attach(cfg, args.vm))
        case "version":
            print(f"qemu-lab {__version__}")
        case "cp":
            sys.exit(cmd_cp(cfg, args))
        case "exec":
            r = run(_call(cfg, "guest_exec", vm=args.vm, command=args.command))
            sys.stdout.write(r.get("stdout", ""))
            sys.stderr.write(r.get("stderr", ""))
            sys.exit(r.get("exit_code") or 0)
        case "vnc":
            sock = run(_call(cfg, "vm_vnc", vm=args.vm))["vnc_socket"]
            print(f"VNC socket: {sock}\nView with:  vncviewer {sock}   (TigerVNC accepts a UNIX socket path)\n"
                  f"or:         socat TCP-LISTEN:5901,bind=127.0.0.1,reuseaddr UNIX-CONNECT:{sock} "
                  f"& vncviewer 127.0.0.1:5901")
        case "mcp-config":
            cmd_mcp_config(cfg, args)
        case "token":
            tokens = TokenStore(cfg.tokens_file)
            if args.action == "list":
                print("\n".join(tokens.tenants()))
            elif not args.tenant:
                sys.exit("tenant name required")
            elif args.action == "create":
                print(tokens.create(args.tenant))
            else:
                print("revoked" if tokens.revoke(args.tenant) else "no such tenant")
        case "test" | "drain":
            from .labtest.cli import run_cli
            run_cli(cfg, args)
        case "pool":
            try:
                _print(run(_call(cfg, "pool_gc", dry_run=not args.yes)))
            except ApiError as e:  # daemon not running: run locally (on-disk VM state still protects images)
                if "not reachable" not in str(e):
                    raise
                from .manager import Manager

                async def local():
                    return Manager(cfg).pool_gc(dry_run=not args.yes)
                _print(run(local()))


if __name__ == "__main__":
    main()
