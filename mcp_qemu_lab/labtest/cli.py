"""`qemu-lab test validate|run|status|report|cancel|list` and `qemu-lab drain` (exit codes per §8.2)."""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from pathlib import Path

from ..api import ApiError, SocketClient
from .frontend import (FrontendError, fetch_reports, host_caps, parse_params, pool_images, submit, validate_path,
                       write_reports)
from .results import EXIT_CODES

EX_USAGE = 64


def add_parsers(sub) -> None:
    t = sub.add_parser("test", help="labtest: declarative multi-VM tests (validate, run, status, report, …)")
    t.add_argument("--tenant", default="auto", help="'auto' (default): the project tenant, like the stdio proxy")
    ts = t.add_subparsers(dest="test_cmd", required=True)
    s = ts.add_parser("validate", help="check a definition (no VMs)")
    s.add_argument("file", type=Path)
    s.add_argument("--param", action="append", default=[], help="key=value (repeatable), as for run")
    s = ts.add_parser("run", help="run a definition (blocks; exit 0 passed, 1 failed, 2 error, 3 aborted)")
    s.add_argument("file", type=Path)
    s.add_argument("--param", action="append", default=[], help="key=value (repeatable)")
    s.add_argument("--only", action="append", help="suite | suite/scenario | suite[entry]/scenario (repeatable)")
    s.add_argument("--keep-on-failure", action="store_true", default=None)
    s.add_argument("--fail-on-skip", action="store_true")
    s.add_argument("--detach", action="store_true", help="print the run id and return")
    s.add_argument("--dest", type=Path, help="write record/TAP/JUnit/CTRF here (git-ignored dir)")
    s.add_argument("-q", "--quiet", action="store_true")
    s = ts.add_parser("status", help="state and progress of a run")
    s.add_argument("run_id")
    s.add_argument("--wait", action="store_true", help="follow until the run ends")
    s = ts.add_parser("report", help="results of a finished run")
    s.add_argument("run_id")
    s.add_argument("--format", choices=["summary", "tap", "json", "junit", "ctrf"], default="summary")
    s.add_argument("--dest", type=Path)
    s = ts.add_parser("cancel", help="stop a run (verdict aborted)")
    s.add_argument("run_id")
    ts.add_parser("list", help="this project's runs")
    s = ts.add_parser("guide", help="labtest authoring guide (same text as the test_guide MCP tool)")
    s.add_argument("topic", nargs="?", default="overview",
                   choices=["overview", "steps", "variables", "tap", "results", "template", "schema"])
    s = ts.add_parser("init", help="scaffold tests/qemu-lab/{labtest.yaml,checks.sh,README.md}")
    s.add_argument("--dir", type=Path, default=Path("tests/qemu-lab"))
    s.add_argument("--force", action="store_true", help="overwrite existing files")
    sub.add_parser("drain", help="refuse new labtest runs, wait for active ones, then stop the daemon")


def _identity(tenant_arg: str) -> tuple[str, dict, Path]:
    from ..cli import stdio_identity
    tenant, extra = stdio_identity(tenant_arg)
    caller = {"session": f"cli-{uuid.uuid4().hex[:12]}", "client": "qemu-lab-cli", **extra}
    return tenant, caller, Path(extra["project"])


def _event_line(ev: dict) -> str | None:
    t = f"[{ev['t']:7.1f}s]"
    k = ev["type"]
    if k == "state":
        return f"{t} {ev['state']}"
    if k == "step" and ev.get("state") != "start":
        return f"{t} {ev['state']:4} {ev['id']}"
    if k in ("log", "vm", "artifact"):
        return f"{t} " + (ev.get("message") or " ".join(f"{a}={b}" for a, b in ev.items() if a not in ("seq", "t", "type")))
    if k == "tap":
        fails = "".join(f"\n{t} fail {ev['id']}/{d}" for d in ev.get("failed", []))  # guest text (capped)
        return f"{t} tap  {ev['id']}: {ev['points']} points{fails}"
    return None


async def _follow(client: SocketClient, tenant: str, caller: dict, run_id: str, quiet: bool) -> dict:
    cursor = 0
    while True:
        st = await client.call("test_status", tenant=tenant, caller=caller, run_id=run_id, since_cursor=cursor,
                               wait_s=20)
        for ev in st["events"]:
            line = _event_line(ev)
            if line and not quiet:
                print(line, flush=True)
        cursor = st["cursor"]
        if st["done"]:
            return st


async def _main(cfg, args) -> int:
    client = SocketClient(cfg.api_socket)
    if args.cmd == "drain":
        r = await client.call("drain", tenant=None)
        print(f"draining: {len(r['active_runs'])} active run(s) {r['active_runs']}; the daemon exits when they end")
        while cfg.api_socket.exists():
            await asyncio.sleep(2)
        print("daemon stopped")
        return 0
    c = args.test_cmd
    if c == "guide":
        from .guide import guide
        print(guide(args.topic), end="")
        return 0
    if c == "init":
        return init(args.dir, args.force)
    if c == "validate":
        try:
            overrides = parse_params(args.param)
        except FrontendError as e:
            print(f"qemu-lab test: {e}", file=sys.stderr)
            return EX_USAGE
        res = validate_path(args.file.resolve(), overrides, await pool_images(client), await host_caps(client))
        if res.get("note"):
            print(f"note: {res['note']}", file=sys.stderr)
        for e in res["errors"]:
            print(f"{args.file}:{e.get('line') or '?'}: {e.get('pointer') or '/'}: {e['message']}", file=sys.stderr)
        print(f"{args.file}: {'valid' if res['valid'] else 'INVALID'}")
        return 0 if res["valid"] else EX_USAGE
    tenant, caller, root = _identity(args.tenant)
    if c == "run":
        try:
            r = await submit(client, tenant, caller, path=args.file.resolve(), project_root=None,
                             params=parse_params(args.param), only=args.only, keep_on_failure=args.keep_on_failure,
                             fail_on_skip=args.fail_on_skip, tmpdir=Path("/tmp"))
        except FrontendError as e:
            for x in e.errors:
                print(f"{args.file}:{x.get('line') or '?'}: {x.get('pointer') or '/'}: {x['message']}",
                      file=sys.stderr)
            print(f"qemu-lab test: {e}", file=sys.stderr)
            return EX_USAGE
        run_id = r["run_id"]
        if args.detach:
            print(run_id)
            return 0
        if not args.quiet:
            print(f"run {run_id} (tenant {tenant})", flush=True)
        try:
            st = await _follow(client, tenant, caller, run_id, args.quiet)
        except (KeyboardInterrupt, asyncio.CancelledError):
            await client.call("test_cancel", tenant=tenant, caller=caller, run_id=run_id)
            st = await _follow(client, tenant, caller, run_id, True)
        return await _finish(client, tenant, caller, run_id, st, args.dest)
    if c == "status":
        st = await (_follow(client, tenant, caller, args.run_id, False) if args.wait else
                    client.call("test_status", tenant=tenant, caller=caller, run_id=args.run_id))
        print(json.dumps({k: v for k, v in st.items() if k != "events"}, indent=2))
        return 0
    if c == "report":
        r = await client.call("test_report", tenant=tenant, caller=caller, run_id=args.run_id, format=args.format,
                              max_chars=64 * 2**20)
        print(r.get("content") or r.get("l0"))
        if args.format == "summary":
            for p in r.get("problems", []):
                print(f"  {p['status']:5} {p['id']}" + (f" — {p['reason']}" if p.get("reason") else ""))
        if args.dest:
            for w in write_reports(args.dest, await fetch_reports(client, tenant, caller, args.run_id)):
                print("wrote", w)
        return EXIT_CODES.get(r["verdict"], 2)
    if c == "cancel":
        print(json.dumps(await client.call("test_cancel", tenant=tenant, caller=caller, run_id=args.run_id)))
        return 0
    if c == "list":
        for r in await client.call("test_list", tenant=tenant, caller=caller):
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r.get("created") or 0))
            print(f"{r['id']}  {when}  {r.get('state') or '':9} {r.get('verdict') or '-':8} {r.get('name')}")
        return 0
    return EX_USAGE


async def _finish(client, tenant, caller, run_id: str, st: dict, dest: Path | None) -> int:
    r = await client.call("test_report", tenant=tenant, caller=caller, run_id=run_id, format="summary")
    for p in r.get("problems", []):
        print(f"  {p['status']:5} {p['id']}" + (f" — {p['reason']}" if p.get("reason") else ""))
    print(r["l0"])
    if dest:
        for w in write_reports(dest, await fetch_reports(client, tenant, caller, run_id)):
            print("wrote", w)
    return EXIT_CODES.get(r["verdict"], 2)


def init(directory: Path, force: bool) -> int:
    """Write a valid starter definition, a TAP guest script and a README (refuses to overwrite)."""
    from ..project import project_root, sanitize
    from .guide import CHECKS_SH, README, template
    root = project_root(env={})
    d = directory if directory.is_absolute() else Path.cwd() / directory
    name = sanitize(root.name, 62).replace("_", "-").replace(".", "-")
    if not name[:1].isalpha():
        name = "t-" + name
    files = {"labtest.yaml": template(name), "checks.sh": CHECKS_SH, "README.md": README}
    existing = [n for n in files if (d / n).exists()]
    if existing and not force:
        print(f"qemu-lab test init: {', '.join(existing)} already exist in {d} (use --force)", file=sys.stderr)
        return EX_USAGE
    d.mkdir(parents=True, exist_ok=True)
    for fname, text in files.items():
        (d / fname).write_text(text)
    (d / "checks.sh").chmod(0o755)
    rel = d.relative_to(root) if d.is_relative_to(root) else d
    print(f"wrote {rel}/labtest.yaml, {rel}/checks.sh, {rel}/README.md\n"
          f"next: edit them, then `qemu-lab test validate {rel}/labtest.yaml` and `qemu-lab test run …`")
    return 0


def run_cli(cfg, args) -> None:
    try:
        code = asyncio.run(_main(cfg, args))
    except ApiError as e:
        print(f"qemu-lab: {e}", file=sys.stderr)
        code = EX_USAGE if "no such run" in str(e) or "invalid" in str(e) else 2
    sys.exit(code)
