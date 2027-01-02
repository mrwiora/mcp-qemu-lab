"""labtest runner engine (daemon side): run-owned topology, steps over QGA background jobs, teardown,
results. Talks to guests only through the guest agent; never opens tenant host paths."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import math
import secrets
import tarfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

import regex

from .. import __version__
from ..manager import CapacityError, Manager
from ..vm import VM, VMError
from . import tap as tapmod
from .context import Ctx, StepError, env_file, redact, shell_quote, substitute
from .definition import (RUNNER_VERSION, TEST_POINT_KINDS, TPM_MISSING, count_steps, parse_duration, resolve_topology,
                         step_kind, validate, vm_list)
from ..firmware import UNSIGNED_HINT
from ..serial import compile_expect
from .results import l0_line, summarize, tap_stream, validate_record, verdict
from .store import RunStore

log = logging.getLogger(__name__)

GUEST_ROOT = "/var/lib/labtest"
TTL_GRACE_MIN = 15
DEFAULTS = {"timeout": "60m", "queue_timeout": "10m", "exec": "10m", "check": "60s", "tap": "30m",
            "wait": "5m", "interval": "5s", "attempt_timeout": "30s", "serial_expect": "60s"}
AGENT_WAIT_S = 300  # steps on a VM whose agent is not up yet (e.g. LUKS entered by a step) wait this long
OUTPUT_KEEP = 16 * 1024  # guest output kept per result in the record (tail)
REGEX_TIMEOUT = 2.0
MAX_MATCH_INPUT = 1024 * 1024
CAPTURE_FILE_MAX = 64 * 1024
COLLECT_TIMEOUT = 60


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Limits:
    max_steps: int = 2000
    step_output_bytes: int = 1024 * 1024
    evidence_item_bytes: int = 1024 * 1024
    evidence_run_bytes: int = 50 * 1024 * 1024
    bundle_bytes: int = 512 * 1024 * 1024
    max_vms_per_run: int = 0  # 0 = unlimited (admission decides)
    max_active_runs_per_tenant: int = 0


class RunCancelled(Exception):
    pass


@dataclass
class JobResult:
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    truncated: bool = False
    signal: int | None = None


@dataclass
class Run:
    id: str
    tenant: str
    defn: dict
    dir: Path
    params: dict
    only: list[str] | None
    fail_on_skip: bool
    keep_on_failure: bool
    project: dict
    def_path: str | None
    def_sha: str
    bundle: Path | None
    state: str = "queued"
    started: float = field(default_factory=time.time)
    t0: float = field(default_factory=time.monotonic)
    events: list[dict] = field(default_factory=list)
    results: list[dict] = field(default_factory=list)
    captures_record: dict = field(default_factory=dict)
    secrets: set[str] = field(default_factory=set)
    vms: dict[str, VM] = field(default_factory=dict)
    facts: dict[str, dict] = field(default_factory=dict)
    jobs: set[tuple[str, int]] = field(default_factory=set)  # (logical vm, pid) still running
    warnings: list[str] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    record: dict | None = None
    verdict: str | None = None
    exit_reason: str | None = None
    aborted: bool = False
    task: asyncio.Task | None = None
    finishing: asyncio.Future | None = None  # teardown + record (survives cancellation of `task`)
    cond: asyncio.Condition = field(default_factory=asyncio.Condition)
    prepared: set[str] = field(default_factory=set)  # logical vms with run dir, helper, facts, artifacts
    serial_pos: dict[str, int] = field(default_factory=dict)  # per vm: end of the last serial_expect match
    step_serial: dict[str, dict[str, int]] = field(default_factory=dict)  # step id -> {vm: log size at start}

    @property
    def guest_dir(self) -> str:
        return f"{GUEST_ROOT}/{self.id}"

    def elapsed(self) -> float:
        return time.monotonic() - self.t0


class Engine:
    def __init__(self, manager: Manager, store: RunStore, limits: Limits):
        self.m = manager
        self.store = store
        self.limits = limits
        self.runs: dict[str, Run] = {}
        self.draining = False
        self.idle = asyncio.Event()
        self.idle.set()

    # ---- public API ------------------------------------------------------------------------------
    def active_runs(self, tenant: str | None = None) -> list[Run]:
        return [r for r in self.runs.values() if r.verdict is None and (tenant is None or r.tenant == tenant)]

    def run_active(self, run_id: str) -> bool:
        r = self.runs.get(run_id)
        return r is not None and r.verdict is None

    def get(self, tenant: str | None, run_id: str) -> Run | dict:
        r = self.runs.get(run_id)
        if r is not None and (tenant is None or r.tenant == tenant):
            return r
        meta = self.store.load(run_id) if len(run_id) == 8 else None
        if meta and (tenant is None or meta.get("tenant") == tenant):
            return meta
        raise KeyError(f"no such run: {run_id!r}")

    def submit(self, tenant: str, defn: dict, *, params: dict, only: list[str] | None, fail_on_skip: bool,
               keep_on_failure: bool | None, project: dict, def_path: str | None, def_sha: str,
               bundle_slot: str | None) -> Run:
        if self.draining or self.m.stopping.is_set():
            raise VMError("qemu-lab is draining for a restart; no new runs are accepted")
        errors = validate(defn)
        if errors:
            raise VMError("invalid definition: " + "; ".join(f"{e['pointer'] or '/'}: {e['message']}"
                                                              for e in errors[:10]))
        if count_steps(defn) > self.limits.max_steps:
            raise VMError(f"definition expands to more than {self.limits.max_steps} steps")
        if self.limits.max_vms_per_run and len(defn["vms"]) > self.limits.max_vms_per_run:
            raise VMError(f"more than {self.limits.max_vms_per_run} VMs per run")
        if self.limits.max_active_runs_per_tenant and \
                len(self.active_runs(tenant)) >= self.limits.max_active_runs_per_tenant:
            raise VMError(f"at most {self.limits.max_active_runs_per_tenant} active runs per tenant")
        declared = defn.get("params") or {}
        unknown = sorted(set(params) - set(declared))
        if unknown:
            raise VMError(f"unknown params {unknown} (declared: {sorted(declared)})")
        defn, errors = resolve_topology(defn, params, images=[i.name for i in self.m.pool.list()])
        if errors:  # ${param.*} in vms[] (image, memory_mb, cpus, vars) resolved and checked here
            raise VMError("invalid definition: " + "; ".join(f"{e['pointer']}: {e['message']}" for e in errors))
        if defn.get("artifacts") and not bundle_slot:
            raise VMError("this definition has artifacts: submit it through the CLI or the stdio proxy "
                          "(they resolve and upload artifacts); HTTP clients can only run artifact-free definitions")
        for a in defn.get("artifacts", []):
            if "resolved" not in a:
                raise VMError(f"artifact {a['id']!r} was not resolved by a front-end")
        self._check_images(defn)
        run_id, rdir = self.store.new_run_dir()
        bundle = None
        if bundle_slot:
            try:
                bundle = self.store.take_slot(bundle_slot, tenant, rdir / "bundle.tar")
            except (KeyError, OSError, ValueError) as e:
                raise VMError(f"artifact bundle: {e}") from e
        run = Run(run_id, tenant, defn, rdir, {**declared, **params}, only, fail_on_skip,
                  bool(defn.get("teardown", {}).get("keep_on_failure")) if keep_on_failure is None
                  else bool(keep_on_failure), project, def_path, def_sha, bundle)
        self.store.write(run_id, "definition.json", json.dumps(defn, indent=2))
        self.runs[run_id] = run
        self._persist(run)
        self.idle.clear()
        run.task = asyncio.create_task(self._main(run))
        return run

    def cancel(self, run: Run) -> None:
        if run.verdict is None and run.task:
            run.aborted = True
            run.exit_reason = run.exit_reason or "cancelled"
            run.task.cancel()

    def status(self, run: Run | dict, since: int = 0, max_events: int = 200) -> dict:
        if isinstance(run, dict):  # finished run from disk
            rec = run.get("record") or {}
            return {"run_id": run["id"], "state": run.get("state"), "verdict": run.get("verdict"),
                    "summary": rec.get("summary"), "l0": run.get("l0"), "events": [], "cursor": since,
                    "done": True}
        evs = [e for e in run.events if e["seq"] >= since][:max_events]
        return {"run_id": run.id, "state": run.state, "verdict": run.verdict,
                "exit_reason": run.exit_reason, "elapsed_s": round(run.elapsed(), 1),
                "summary": summarize(run.results), "events": evs,
                "cursor": evs[-1]["seq"] + 1 if evs else since, "done": run.verdict is not None,
                "l0": l0_line(run.record) if run.record else None}

    async def wait_change(self, run: Run, since: int, wait_s: float) -> None:
        """Long-poll: return when new events exist, the run ended, wait_s passed or the daemon stops."""
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline and not self.m.stopping.is_set():
            if run.verdict is not None or any(e["seq"] >= since for e in run.events):
                return
            async with run.cond:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(run.cond.wait(), min(1.0, deadline - time.monotonic()))

    def list(self, tenant: str | None) -> list[dict]:
        out = []
        for rid in self.store.ids():
            meta = self.store.load(rid)
            if not meta or (tenant is not None and meta.get("tenant") != tenant):
                continue
            out.append({k: meta.get(k) for k in ("id", "name", "state", "verdict", "created", "finished", "l0")})
        return sorted(out, key=lambda r: r.get("created") or 0, reverse=True)

    # ---- bookkeeping -----------------------------------------------------------------------------
    def _check_images(self, defn: dict) -> None:
        host = self.m.host_info()
        arts = {a["id"]: a for a in defn.get("artifacts", [])}
        for vm in defn["vms"]:
            try:
                man = self.m.pool.get(vm["image"]).manifest
            except Exception as e:  # noqa: BLE001
                raise VMError(f"vm {vm['id']!r}: {e}") from e
            if not man.get("qga"):
                raise VMError(f"vm {vm['id']!r}: image {vm['image']!r} has no guest agent (labtest needs qga)")
            if vm.get("luks") and not man.get("luks"):
                raise VMError(f"vm {vm['id']!r}: luks: {vm['luks']} but image {vm['image']!r} is not a LUKS image")
            if vm.get("tpm") and not host.get("tpm"):
                raise VMError(f"vm {vm['id']!r}: {TPM_MISSING}")
            sb = vm.get("secure_boot")
            if sb and sb != "off" and not host.get("secure_boot_modes", {}).get(sb):
                raise VMError(f"vm {vm['id']!r}: secure_boot {sb} is not available on this host")
            if sb in ("microsoft", "enforcing") and not man.get("secure_boot_signed"):
                raise VMError(f"vm {vm['id']!r}: " + UNSIGNED_HINT.format(name=vm["image"]))
            state = vm.get("tpm_state")
            if state and state != "fresh" and arts.get(state, {}).get("resolved", {}).get("kind") != "file":
                raise VMError(f"vm {vm['id']!r}: tpm_state {state!r} must name a file artifact (a tarball)")

    def _persist(self, run: Run) -> None:
        meta = {"id": run.id, "tenant": run.tenant, "name": run.defn["name"], "state": run.state,
                "verdict": run.verdict, "exit_reason": run.exit_reason, "created": run.started,
                "finished": time.time() if run.verdict else None, "vms": {k: v.id for k, v in run.vms.items()},
                "l0": l0_line(run.record) if run.record else None,
                "record": {"summary": run.record["summary"]} if run.record else None,
                "kept": bool(run.record and run.keep_on_failure and run.verdict != "passed"),
                "params": run.params}
        with contextlib.suppress(OSError):
            self.store.save(run.id, meta)
            self.store.write(run.id, "results.json", json.dumps(run.results))

    async def _event(self, run: Run, etype: str, **data) -> None:
        ev = {"seq": len(run.events), "t": round(run.elapsed(), 1), "type": etype, **data}
        run.events.append(ev)
        async with run.cond:
            run.cond.notify_all()

    async def _state(self, run: Run, state: str) -> None:
        run.state = state
        self._persist(run)
        await self._event(run, "state", state=state)

    def _add(self, run: Run, result: dict) -> dict:
        result.setdefault("reason", None)
        result["duration_s"] = round(max(0.0, result.get("duration_s", 0.0)), 3)
        if result.get("output"):
            out = result["output"]
            for k in ("stdout", "stderr"):
                if out.get(k):
                    text = redact(out[k], run.secrets)
                    if len(text) > OUTPUT_KEEP:
                        text = "[…truncated…]\n" + text[-OUTPUT_KEEP:]
                        out["truncated"] = True
                    out[k] = text
            out["untrusted"] = True
        if result.get("reason"):
            result["reason"] = redact(result["reason"], run.secrets)[:2000]
        run.results.append(result)
        return result

    # ---- main ------------------------------------------------------------------------------------
    async def _main(self, run: Run) -> None:
        d = run.defn
        timeout = parse_duration(d.get("timeout", DEFAULTS["timeout"]))
        try:
            await self._event(run, "log", message=f"run {run.id} of {d['name']} queued")
            await self._admit_and_boot(run, parse_duration(d.get("queue_timeout", DEFAULTS["queue_timeout"])),
                                       timeout)
            run.t0 = time.monotonic()  # the run timeout excludes admission queueing
            async with asyncio.timeout(timeout):
                await self._prepare(run)
                if await self._setup(run):
                    await self._suites(run)
        except TimeoutError:
            run.aborted = True
            run.exit_reason = f"run timeout ({d.get('timeout', DEFAULTS['timeout'])})"
        except asyncio.CancelledError:
            if self.m.stopping.is_set() and not run.aborted:
                run.exit_reason = "daemon restarted"  # unplanned restart: verdict error (spec §7.5)
            else:
                run.aborted = True
                run.exit_reason = run.exit_reason or "cancelled"
        except (CapacityError, StepError, VMError) as e:
            run.exit_reason = str(e)
        except Exception as e:  # noqa: BLE001
            log.exception("labtest run %s crashed", run.id)
            run.exit_reason = f"internal error: {e}"
        finally:
            run.finishing = asyncio.ensure_future(self._finish(run))
            await asyncio.shield(run.finishing)

    async def _finish(self, run: Run) -> None:
        try:
            await self._teardown(run)
        except Exception as e:  # noqa: BLE001
            log.exception("teardown of run %s failed", run.id)
            run.warnings.append(f"teardown: {e}")
        if self.m.stopping.is_set() and not run.aborted and not (run.exit_reason or "").startswith("daemon"):
            run.exit_reason = "daemon restarted" + (f" ({run.exit_reason})" if run.exit_reason else "")
        self._finalize(run)
        with contextlib.suppress(OSError):
            self.store.gc({r.id for r in self.active_runs()})  # retention + disk quota
        if not self.active_runs():
            self.idle.set()

    # ---- topology ----------------------------------------------------------------------------------
    async def _admit_and_boot(self, run: Run, queue_timeout: float, timeout: float) -> None:
        d = run.defn
        key = f"run-{run.id}"
        await self._destroy_kept(run.tenant)
        sizes = {}
        for vm in d["vms"]:
            man = self.m.pool.get(vm["image"]).manifest
            sizes[vm["id"]] = (int(vm.get("memory_mb") or man["memory_mb"]), int(vm.get("cpus") or man["cpus"]))
        mem = sum(s[0] for s in sizes.values())
        cpus = sum(s[1] for s in sizes.values())
        await self._event(run, "log", message=f"admission: {len(sizes)} VMs, {mem} MB, {cpus} vCPUs")
        try:
            await self.m.reserve_topology(key, run.tenant, mem, cpus, queue_timeout)
        except CapacityError as e:
            raise CapacityError(f"topology admission (queued up to {queue_timeout:.0f}s): {e}") from None
        await self._state(run, "starting")
        ttl = min(self.m.cfg.max_ttl_minutes, math.ceil(timeout / 60) + TTL_GRACE_MIN)
        nets = {n["id"]: n for n in d.get("networks", [])}
        try:
            async def create(vm: dict) -> None:
                lab = vm.get("lab")
                man = self.m.pool.get(vm["image"]).manifest
                if man.get("luks") and man.get("luks_passphrase"):
                    run.secrets.add(man["luks_passphrase"])  # never in record, evidence or TAP
                state = vm.get("tpm_state")
                tpm_state = self._bundle_file(run, state) if state and state != "fresh" else None
                v = await self.m.create(
                    run.tenant, vm["image"], name=f"lt-{run.id}-{vm['id']}", memory_mb=sizes[vm["id"]][0],
                    cpus=sizes[vm["id"]][1], ttl_minutes=ttl, network=vm.get("network", "nat"),
                    disk_gb=vm.get("disk_gb"), lab_network=f"lt-{run.id}-{lab['network']}" if lab else None,
                    lab_dhcp=bool(nets[lab["network"]].get("dhcp", True)) if lab else True,
                    owner={"run": run.id, "label": f"labtest {d['name']}"}, preadmitted=True,
                    lab_alias=vm["id"], tpm=bool(vm.get("tpm")) or None, tpm_state=tpm_state,
                    secure_boot=vm.get("secure_boot"),
                    luks_autounlock=bool(man.get("luks")) and vm.get("luks", "auto") == "auto")
                run.serial_pos[vm["id"]] = 0
                run.facts[vm["id"]] = {"id": vm["id"], "image_version": man.get("version") or "",
                                       "vars": dict(vm.get("vars") or {}),
                                       **({"luks.passphrase": man["luks_passphrase"]}
                                          if man.get("luks") and man.get("luks_passphrase") else {})}
                run.vms[vm["id"]] = v
                self.m.shrink_reservation(key, *sizes[vm["id"]])
                await self._event(run, "vm", vm=vm["id"], name=v.name, state="created")
            await asyncio.gather(*(create(vm) for vm in d["vms"]))
        finally:
            await self.m.drop_reservation(key)
            self._persist(run)

    def _bundle_file(self, run: Run, art_id: str) -> bytes:
        a = next(x for x in run.defn.get("artifacts", []) if x["id"] == art_id)
        with tarfile.open(run.bundle, "r:") as tf:
            member = tf.getmember(art_id)
            if not member.isfile() or member.size > self.limits.bundle_bytes:
                raise StepError(f"artifact {art_id!r}: bad bundle member")
            data = tf.extractfile(member).read()
        if hashlib.sha256(data).hexdigest() != a["resolved"]["sha256"]:
            raise StepError(f"artifact {art_id!r}: hash mismatch in the bundle")
        return data

    async def _destroy_kept(self, tenant: str) -> None:
        for v in list(self.m.vms.values()):
            if v.tenant == tenant and v.meta.get("kept_from_run"):
                with contextlib.suppress(Exception):
                    await self.m._destroy(v, "replaced by a newer labtest run (one kept run per tenant)")

    # ---- guest helpers -----------------------------------------------------------------------------
    async def _job(self, run: Run, vm_id: str, command: str, env: dict[str, str], timeout: float,
                   on_output=None, agent_wait: float = AGENT_WAIT_S) -> JobResult:
        """Run a shell command as a background job; env travels in a 0600 file, never in argv."""
        await self._ensure_prepared(run, vm_id, agent_wait)
        v = run.vms[vm_id]
        full_env = {"LT_RUN_DIR": run.guest_dir, "LT_RUN_ID": run.id, "LT_VM": vm_id,
                    "LABTEST_LIB": f"{run.guest_dir}/labtest.sh", **env}
        envf = f"{run.guest_dir}/.env/{secrets.token_hex(6)}.env"
        await v.guest_file_write(envf, env_file(full_env).encode(), mode="0600", create_parents=True)
        script = (f". {shell_quote(envf)} || exit 125\nrm -f {shell_quote(envf)}\n"
                  f"cd \"$LT_RUN_DIR\" || exit 125\n{command}\n")
        started = await v.guest_exec(script, 0, background=True)
        pid = started["pid"]
        run.jobs.add((vm_id, pid))
        deadline = time.monotonic() + timeout
        try:
            while True:
                st = await v.guest_exec_status(pid, self.limits.step_output_bytes)  # capped, marked truncated
                if on_output and st.get("stdout"):
                    await on_output(st["stdout"])
                if st.get("exited"):
                    return JobResult(st.get("exit_code"), st.get("stdout", ""), st.get("stderr", ""),
                                     truncated=bool(st.get("truncated")), signal=st.get("signal"))
                if time.monotonic() >= deadline:
                    with contextlib.suppress(Exception):
                        st = await v.guest_exec_kill(pid, "KILL")
                    return JobResult(None, st.get("stdout", ""), st.get("stderr", ""), timed_out=True,
                                     truncated=bool(st.get("truncated")))
                await asyncio.sleep(0.5)
        except VMError as e:
            raise StepError(f"job on {vm_id} lost: {e}") from e  # e.g. the guest rebooted
        finally:
            run.jobs.discard((vm_id, pid))

    async def _sh(self, run: Run, vm_id: str, argv_cmd: str, timeout: float = 60) -> dict:
        r = await run.vms[vm_id].guest_run(["/bin/sh", "-c", argv_cmd], timeout)
        return r

    async def _refresh_facts(self, run: Run, vm_id: str) -> None:
        v = run.vms[vm_id]
        f = run.facts.setdefault(vm_id, {})
        if f.get("_boot") == v.booted_at:
            return
        vmdef = next(x for x in run.defn["vms"] if x["id"] == vm_id)
        f.update({"id": vm_id, "image_version": v.meta.get("manifest", {}).get("version") or "",
                  "vars": dict(vmdef.get("vars") or {})})
        links = (await self._sh(run, vm_id, "ip -o link show")).get("stdout", "")

        def nic_for(mac: str | None) -> str | None:
            for line in links.splitlines():
                if mac and mac.lower() in line.lower():
                    return line.split(":")[1].strip().split("@")[0]
            return None
        if v.spec.nat_mac and v.spec.network != "none":
            f["nat.nic"] = nic_for(v.spec.nat_mac)
        lab = v.meta.get("lab")
        if lab:
            f.update({"lab.ip": lab.get("ip") or lab.get("suggested_ip"), "lab.mac": lab["mac"],
                      "lab.subnet": lab["subnet"], "lab.nic": nic_for(lab["mac"])})
        f["_boot"] = v.booted_at

    async def _prepare(self, run: Run) -> None:
        d = run.defn
        await self._state(run, "booting")

        async def ready(vm: dict) -> None:
            v = run.vms[vm["id"]]
            r = await v.wait_ready(vm.get("ready", "login"), parse_duration(d.get("timeout", DEFAULTS["timeout"])))
            if r["level"] == "passphrase":  # luks: manual - the steps type the passphrase; prepare later
                await self._event(run, "vm", vm=vm["id"], state="passphrase prompt")
                return
            if not r["reached"]:
                raise StepError(f"vm {vm['id']!r} did not reach {r['target']!r} (level {r['level']})")
            await self._prepare_vm(run, vm)
        await asyncio.gather(*(ready(vm) for vm in d["vms"]))
        if any("to" in a for a in d.get("artifacts", [])):
            await self._state(run, "artifacts")
        for vm_id in sorted(run.prepared):
            await self._place_artifacts(run, vm_id)

    async def _ensure_prepared(self, run: Run, vm_id: str, wait_s: float = AGENT_WAIT_S) -> None:
        """A VM whose boot stopped at a LUKS prompt (luks: manual) is prepared once its agent is up."""
        if vm_id in run.prepared:
            return
        v = run.vms[vm_id]
        if not await v.wait_agent(wait_s):
            raise StepError(f"guest agent of {vm_id} is not up"
                            + (" (the LUKS passphrase prompt is waiting)" if v.luks_prompt_pending() else ""))
        vm = next(x for x in run.defn["vms"] if x["id"] == vm_id)
        await self._prepare_vm(run, vm)
        await self._place_artifacts(run, vm_id)

    async def _prepare_vm(self, run: Run, vm: dict) -> None:
        if vm["id"] in run.prepared:
            return
        v = run.vms[vm["id"]]
        hn = shell_quote(vm["id"])
        await self._sh(run, vm["id"], f"hostnamectl set-hostname {hn} 2>/dev/null || hostname {hn}")
        r = await self._sh(run, vm["id"], f"mkdir -p {run.guest_dir}/.env && chmod 700 {run.guest_dir}")
        if r.get("exit_code") != 0:
            raise StepError(f"vm {vm['id']!r}: cannot create {run.guest_dir}: {r.get('stderr')}")
        lib = resources.files(__package__).joinpath("labtest.sh").read_bytes()
        await v.guest_file_write(f"{run.guest_dir}/labtest.sh", lib, mode="0644")
        await self._refresh_facts(run, vm["id"])
        await self._configure_lab(run, vm)
        run.prepared.add(vm["id"])
        await self._event(run, "vm", vm=vm["id"], state="ready")

    async def _configure_lab(self, run: Run, vm: dict) -> None:
        lab = vm.get("lab")
        if not lab:
            return
        f = run.facts[vm["id"]]
        net = next(n for n in run.defn.get("networks", []) if n["id"] == lab["network"])
        if lab.get("configure") == "runner":
            unit = (f"[Match]\nMACAddress={f['lab.mac']}\n[Network]\nAddress={f['lab.ip']}/24\n"
                    "LinkLocalAddressing=no\n")
            await run.vms[vm["id"]].guest_file_write("/etc/systemd/network/05-labtest.network", unit.encode(),
                                                     mode="0644")
            nic = f.get("lab.nic") or ""
            await self._sh(run, vm["id"], f"networkctl reload 2>/dev/null; ip link set {shell_quote(nic)} up; "
                                          f"ip addr add {f['lab.ip']}/24 dev {shell_quote(nic)} 2>/dev/null; true")
        if net.get("dhcp", True) or lab.get("configure") == "runner":
            ip = f.get("lab.ip")
            for _ in range(30):  # give DHCP / networkd a moment so steps can use the address at once
                r = await self._sh(run, vm["id"], "ip -o -4 addr show")
                if ip and f"{ip}/" in r.get("stdout", ""):
                    return
                await asyncio.sleep(1)
            run.warnings.append(f"vm {vm['id']}: lab address {ip} not configured after 30 s")

    async def _place_artifacts(self, run: Run, only_vm: str) -> None:
        arts = [a for a in run.defn.get("artifacts", []) if "to" in a and only_vm in vm_list(a["to"]["vm"])]
        if not arts:
            return
        with tarfile.open(run.bundle, "r:") as tf:
            for a in arts:
                res = a["resolved"]
                name = a["id"] if res["kind"] == "file" else f"{a['id']}.tar"
                member = tf.getmember(name)
                if not member.isfile() or member.size > self.limits.bundle_bytes:
                    raise StepError(f"artifact {a['id']!r}: bad bundle member")
                data = tf.extractfile(member).read()
                if hashlib.sha256(data).hexdigest() != res["sha256"]:
                    raise StepError(f"artifact {a['id']!r}: hash mismatch in the bundle")
                for vm_id in [only_vm]:
                    ctx = self._ctx(run).with_self(vm_id)
                    path = substitute(a["to"]["path"], ctx)
                    v = run.vms[vm_id]
                    if res["kind"] == "file":
                        await v.guest_file_write(path, data, mode=a["to"].get("mode") or "0644",
                                                 create_parents=True)
                    else:
                        await self._unpack_dir(run, vm_id, a["id"], data, path)
                    await self._event(run, "artifact", id=a["id"], vm=vm_id, path=path)

    async def _unpack_dir(self, run: Run, vm_id: str, art: str, data: bytes, dest: str) -> None:
        """Place a directory artifact file by file through the agent (guests need no tar)."""
        v = run.vms[vm_id]
        dest = dest.rstrip("/") or "/"

        async def run_argv(argv: list[str]) -> None:
            r = await v.guest_run(argv, 60)
            if r.get("exit_code") != 0:
                raise StepError(f"artifact {art!r} on {vm_id}: {' '.join(argv[:2])} failed: {r.get('stderr')}")
        await run_argv(["mkdir", "-p", "--", dest])
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tf:
            for m in tf.getmembers():
                parts = Path(m.name).parts
                if m.name.startswith("/") or ".." in parts or not parts:
                    raise StepError(f"artifact {art!r}: bad member {m.name!r}")
                target = f"{dest}/{m.name}"
                if m.isdir():
                    await run_argv(["mkdir", "-p", "--", target])
                elif m.isfile():
                    await v.guest_file_write(target, tf.extractfile(m).read(), mode=f"0{m.mode & 0o777:o}",
                                             create_parents=True)
                elif m.issym():
                    await run_argv(["ln", "-sfn", "--", m.linkname, target])

    # ---- steps -------------------------------------------------------------------------------------
    def _ctx(self, run: Run, matrix: dict | None = None, captures: list[dict] | None = None) -> Ctx:
        return Ctx(run.id, run.guest_dir, run.params, run.facts, matrix, captures or [])

    async def _match(self, pattern: str, text: str) -> list:
        def work():
            return list(regex.finditer(pattern, text[:MAX_MATCH_INPUT], regex.MULTILINE, timeout=REGEX_TIMEOUT))
        try:
            return await asyncio.to_thread(work)
        except TimeoutError as e:
            raise StepError(f"regex {pattern!r} timed out") from e

    async def _holds(self, cond: dict, job: JobResult) -> tuple[bool, str]:
        """All listed operators must hold. → (holds, explanation)"""
        exit_want = cond.get("exit", 0)
        exits = exit_want if isinstance(exit_want, list) else [exit_want]
        if job.exit_code not in exits:
            return False, f"exit code {job.exit_code}, expected {exit_want}"
        for key, text, negate in (("stdout", job.stdout, False), ("stderr", job.stderr, False),
                                  ("not_stdout", job.stdout, True)):
            if key in cond:
                found = bool(await self._match(cond[key], text))
                if found == negate:
                    return False, f"{key} {'matched' if negate else 'did not match'} {cond[key]!r}"
        return True, "ok"

    async def _resolve_env(self, body: dict, ctx: Ctx) -> dict[str, str]:
        return {k: substitute(v, ctx, env=True) for k, v in (body.get("env") or {}).items()}

    def _output(self, job: JobResult) -> dict:
        return {"stdout": job.stdout, "stderr": job.stderr, "exit_code": job.exit_code,
                "truncated": job.truncated}

    async def _step(self, run: Run, step: dict, rid: str, ctx: Ctx, starts: dict, scope_caps: dict,
                    phase: str) -> bool:
        """Execute one step; append results; → True if it passed (or was a passing action)."""
        kind, body = step_kind(step)
        starts[step["id"]] = time.monotonic()
        run.step_serial[step["id"]] = {vm_id: v.serial_log.size() for vm_id, v in run.vms.items()}
        await self._event(run, "step", id=rid, kind=kind, state="start")
        ok = True
        try:
            if kind == "sleep":
                await asyncio.sleep(parse_duration(body["duration"]))
                self._add(run, {"id": rid, "kind": "sleep", "status": "pass",
                                "duration_s": time.monotonic() - starts[step["id"]]})
            elif kind == "copy":
                for vm_id in [*vm_list(body["from"]["vm"]), body["to"]["vm"]]:
                    await self._ensure_prepared(run, vm_id)
                ok = await self._copy(run, step, body, rid, ctx)
            elif kind == "serial_expect":
                ok = await self._serial_expect(run, step, body, rid)
            elif kind == "serial_write":
                ok = await self._serial_write(run, body, rid, ctx.with_self(body["vm"]))
            else:
                vms = vm_list(body["vm"])
                fan = isinstance(body["vm"], list)
                per_vm_caps: dict = {}
                for vm_id in vms:
                    sub = f"{rid}[{vm_id}]" if fan else rid
                    if kind != "wait":
                        await self._ensure_prepared(run, vm_id)
                    if vm_id in run.prepared:  # a wait may start while the agent is still down
                        with contextlib.suppress(VMError):
                            await self._refresh_facts(run, vm_id)
                    vctx = ctx.with_self(vm_id)
                    if kind == "exec":
                        good, caps = await self._exec(run, body, sub, vm_id, vctx, phase)
                        if good:
                            per_vm_caps[vm_id if fan else None] = caps
                    elif kind == "check":
                        good = await self._check(run, body, sub, vm_id, vctx)
                    elif kind == "wait":
                        good = await self._wait(run, body, sub, vm_id, vctx, starts)
                    else:
                        good = await self._tap(run, body, sub, vm_id, vctx)
                    ok = ok and good
                    if not good and not fan:
                        break
                if kind == "exec" and body.get("capture"):
                    scope_caps[step["id"]] = per_vm_caps
        except StepError as e:
            self._add(run, {"id": rid, "kind": kind if kind in ("check", "wait", "tap") else kind,
                            "status": "error", "reason": str(e),
                            "duration_s": time.monotonic() - starts[step["id"]]})
            ok = False
        await self._event(run, "step", id=rid, kind=kind, state="pass" if ok else "fail")
        self._persist(run)
        return ok

    async def _exec(self, run: Run, body: dict, rid: str, vm_id: str, ctx: Ctx, phase: str) -> tuple[bool, dict]:
        t = time.monotonic()
        cmd = substitute(body["run"], ctx)
        env = await self._resolve_env(body, ctx)
        job = await self._job(run, vm_id, cmd, env, parse_duration(body.get("timeout", DEFAULTS["exec"])))
        res = {"id": rid, "kind": "exec", "vm": vm_id, "duration_s": time.monotonic() - t}
        if job.timed_out:
            self._add(run, {**res, "status": "error", "reason": f"timed out after {body.get('timeout', DEFAULTS['exec'])}",
                            "output": self._output(job)})
            return False, {}
        if job.exit_code != 0:
            self._add(run, {**res, "status": "error", "reason": f"exit code {job.exit_code}",
                            "output": self._output(job)})
            return False, {}
        caps = {}
        for name, spec in (body.get("capture") or {}).items():
            if "regex" in spec:
                matches = await self._match(spec["regex"], job.stdout)
                if len(matches) != 1:
                    self._add(run, {**res, "status": "error", "output": self._output(job),
                                    "reason": f"capture {name}: {len(matches)} matches of {spec['regex']!r} "
                                              "(exactly one required)"})
                    return False, {}
                m = matches[0]
                value = m.group(1) if m.re.groups else m.group(0)
            else:
                path = substitute(spec["file"], ctx)
                try:
                    data, truncated = await run.vms[vm_id].guest_file_read(path, CAPTURE_FILE_MAX + 1)
                except VMError as e:
                    self._add(run, {**res, "status": "error", "reason": f"capture {name}: {e}"})
                    return False, {}
                if truncated or len(data) > CAPTURE_FILE_MAX:
                    self._add(run, {**res, "status": "error", "reason": f"capture {name}: file larger than 64 KiB"})
                    return False, {}
                value = data.decode("utf-8", errors="replace")
            caps[name] = value
            key = rid.split("/")[-1].replace("[", ".").rstrip("]") + f".{name}"
            if spec.get("secret"):
                run.secrets.add(value)
                if value.strip():
                    run.secrets.add(value.strip())
                run.captures_record[key] = {"secret": True, "length": len(value)}
            else:
                run.captures_record[key] = redact(value, run.secrets)[:4096]
        self._add(run, {**res, "status": "pass"})
        return True, caps

    async def _check(self, run: Run, body: dict, rid: str, vm_id: str, ctx: Ctx) -> bool:
        t = time.monotonic()
        cmd = substitute(body["run"], ctx)
        env = await self._resolve_env(body, ctx)
        job = await self._job(run, vm_id, cmd, env, parse_duration(body.get("timeout", DEFAULTS["check"])))
        res = {"id": rid, "kind": "check", "vm": vm_id, "duration_s": time.monotonic() - t}
        if job.timed_out:
            self._add(run, {**res, "status": "fail", "reason": "timed out", "output": self._output(job)})
            return False
        holds, why = await self._holds(body.get("expect") or {}, job)
        self._add(run, {**res, "status": "pass" if holds else "fail", "reason": None if holds else why,
                        **({} if holds else {"output": self._output(job)})})
        return holds

    async def _wait(self, run: Run, body: dict, rid: str, vm_id: str, ctx: Ctx, starts: dict) -> bool:
        t = time.monotonic()
        cmd = substitute(body["run"], ctx)
        env = await self._resolve_env(body, ctx)
        deadline = t + parse_duration(body.get("timeout", DEFAULTS["wait"]))
        interval = parse_duration(body.get("interval", DEFAULTS["interval"]))
        attempt = parse_duration(body.get("attempt_timeout", DEFAULTS["attempt_timeout"]))
        until = body.get("until") or {}
        last, why = None, "never ran"
        while True:
            try:
                job = await self._job(run, vm_id, cmd, env, min(attempt, max(1.0, deadline - time.monotonic())),
                                      agent_wait=min(attempt, max(1.0, deadline - time.monotonic())))
            except (StepError, VMError) as e:
                # The guest may be rebooting (often what the wait is for): agent gone or not up yet
                # counts as "not yet" until the step timeout, never as an error of the step.
                job, why = None, f"guest agent unavailable ({e})"
            if job is None:
                pass
            elif not job.timed_out:
                if body.get("fail_if"):
                    bad, _ = await self._holds(body["fail_if"], job)
                    if bad:
                        self._add(run, {"id": rid, "kind": "wait", "vm": vm_id, "status": "fail",
                                        "reason": "fail_if condition held", "duration_s": time.monotonic() - t,
                                        "elapsed_s": round(time.monotonic() - t, 3), "output": self._output(job)})
                        return False
                holds, why = await self._holds(until, job)
                if holds:
                    res = {"id": rid, "kind": "wait", "vm": vm_id, "status": "pass",
                           "duration_s": time.monotonic() - t, "elapsed_s": round(time.monotonic() - t, 3)}
                    if body.get("measure"):
                        since = starts.get(body["measure"]["since"])
                        if since is not None:
                            res["measure"] = {body["measure"]["id"]: round(time.monotonic() - since, 3)}
                    self._add(run, res)
                    return True
            else:
                why = "attempt timed out"
            last = job or last
            if time.monotonic() + interval >= deadline:
                break
            await asyncio.sleep(interval)
        self._add(run, {"id": rid, "kind": "wait", "vm": vm_id, "status": "fail",
                        "reason": f"timed out after {body.get('timeout', DEFAULTS['wait'])}; last attempt: {why}",
                        "duration_s": time.monotonic() - t, "elapsed_s": round(time.monotonic() - t, 3),
                        "output": self._output(last) if last else None})
        return False

    async def _tap(self, run: Run, body: dict, rid: str, vm_id: str, ctx: Ctx) -> bool:
        t = time.monotonic()
        cmd = substitute(body["run"], ctx)
        env = await self._resolve_env(body, ctx)
        seen = {"n": 0}

        async def progress(stdout: str) -> None:
            lines = [ln for ln in stdout.splitlines() if ln.startswith(("ok", "not ok"))]
            if len(lines) <= seen["n"]:
                return
            failed = [tapmod.failing_description(ln) for ln in lines[seen["n"]:]]
            failed = [redact(f, run.secrets)[:200] for f in failed if f is not None]
            seen["n"] = len(lines)
            extra = {"failed": failed, "untrusted": True} if failed else {}
            await self._event(run, "tap", id=rid, points=len(lines), **extra)
        job = await self._job(run, vm_id, cmd, env, parse_duration(body.get("timeout", DEFAULTS["tap"])), progress)
        doc = tapmod.parse(job.stdout)
        points = tapmod.results(doc, f"{rid}/")
        dur = time.monotonic() - t
        ok = True
        for p in points:
            r = {"id": p.name, "kind": "tap", "vm": vm_id, "status": p.status, "reason": p.reason,
                 "duration_s": 0.0}
            if p.measure:
                r["measure"] = p.measure
            if p.unexpected:
                r["unexpected"] = True
            self._add(run, r)
            ok = ok and p.status not in ("fail", "error")
        if job.timed_out:
            self._add(run, {"id": f"{rid}/timeout", "kind": "tap", "vm": vm_id, "status": "fail",
                            "reason": f"timed out after {body.get('timeout', DEFAULTS['tap'])}",
                            "duration_s": dur, "output": self._output(job)})
            return False
        if job.exit_code != 0 and all(p.status in ("pass", "skip", "todo") for p in points):
            self._add(run, {"id": f"{rid}/script error", "kind": "tap", "vm": vm_id, "status": "fail",
                            "reason": f"script exited {job.exit_code} with all points ok",
                            "duration_s": dur, "output": self._output(job)})
            return False
        if not ok:  # keep the script's output next to the failing points (not a counted result)
            self._add(run, {"id": f"{rid}/output", "kind": "run", "status": "pass", "duration_s": dur,
                            "output": self._output(job)})
        return ok

    async def _serial_expect(self, run: Run, step: dict, body: dict, rid: str) -> bool:
        """Test point on the serial console. Default start: after the previous match on this VM (the log
        spans the whole run, guest reboots included); `from` = step-start | run-start | <earlier step id>."""
        t = time.monotonic()
        vm_id, v = body["vm"], run.vms[body["vm"]]
        frm = body.get("from")
        if frm == "run-start":
            start = 0
        elif frm == "step-start":
            start = run.step_serial[step["id"]][vm_id]
        elif frm:
            start = run.step_serial.get(frm, {}).get(vm_id, 0)
        else:
            start = run.serial_pos.get(vm_id, 0)
        timeout = parse_duration(body.get("timeout", DEFAULTS["serial_expect"]))
        compile_expect(body["regex"])
        r = await v.serial_expect(body["regex"], timeout, start)
        res = {"id": rid, "kind": "serial_expect", "vm": vm_id, "duration_s": time.monotonic() - t}
        if r.interrupted:
            raise StepError("interrupted: the daemon is stopping")
        if body.get("absent"):
            if r.matched:
                self._add(run, {**res, "status": "fail", "reason": f"{body['regex']!r} appeared on the console: "
                                                                   f"{redact(r.match, run.secrets)[:200]!r}",
                                "output": {"stdout": r.before[-2000:] + r.match, "stderr": ""}})
                return False
            self._add(run, {**res, "status": "pass"})
            return True
        if not r.matched:
            self._add(run, {**res, "status": "fail", "reason": f"{body['regex']!r} not seen within "
                                                               f"{body.get('timeout', DEFAULTS['serial_expect'])}",
                            "output": {"stdout": r.before[-4000:], "stderr": ""}})
            return False
        run.serial_pos[vm_id] = r.cursor
        self._add(run, {**res, "status": "pass"})
        return True

    async def _serial_write(self, run: Run, body: dict, rid: str, ctx: Ctx) -> bool:
        t = time.monotonic()
        text = substitute(body["text"], ctx, env=True)  # typed, never run by a shell
        if body.get("secret"):
            run.secrets.update({text, text.strip()} - {""})
        data = text.encode() + (b"\r" if body.get("enter", True) else b"")
        try:
            await run.vms[body["vm"]].serial_write(data)
        except VMError as e:
            self._add(run, {"id": rid, "kind": "serial_write", "vm": body["vm"], "status": "error",
                            "reason": str(e), "duration_s": time.monotonic() - t})
            return False
        self._add(run, {"id": rid, "kind": "serial_write", "vm": body["vm"], "status": "pass",
                        "duration_s": time.monotonic() - t})
        return True

    async def _copy(self, run: Run, step: dict, body: dict, rid: str, ctx: Ctx) -> bool:
        t = time.monotonic()
        fan = isinstance(body["from"]["vm"], list)
        limit = self.m.cfg.max_file_transfer_mb * 2**20
        for src in vm_list(body["from"]["vm"]):
            sctx = ctx.with_self(src)
            src_path = substitute(body["from"]["path"], sctx)
            dst_path = substitute(body["to"]["path"], sctx)
            sub = f"{rid}[{src}]" if fan else rid
            try:
                data, truncated = await run.vms[src].guest_file_read(src_path, limit + 1)
                if truncated:
                    raise StepError(f"{src}:{src_path} is larger than max_file_transfer_mb")
                if body.get("secret"):
                    text = data.decode("utf-8", errors="replace")
                    run.secrets.update({text, text.strip()} - {""})
                    run.captures_record[f"{step['id']}.{src}" if fan else step["id"]] = {
                        "secret": True, "length": len(data)}
                await run.vms[body["to"]["vm"]].guest_file_write(dst_path, data, mode=body["to"].get("mode") or "0644",
                                                                 create_parents=True)
            except VMError as e:
                self._add(run, {"id": sub, "kind": "copy", "status": "error", "reason": str(e),
                                "duration_s": time.monotonic() - t})
                return False
            self._add(run, {"id": sub, "kind": "copy", "status": "pass", "duration_s": time.monotonic() - t})
        return True

    # ---- phases ------------------------------------------------------------------------------------
    async def _setup(self, run: Run) -> bool:
        setup = run.defn.get("setup", [])
        await self._state(run, "setup")
        caps: dict = {}
        run._setup_caps = caps  # type: ignore[attr-defined]
        run._setup_starts = {}  # type: ignore[attr-defined]
        for step in setup:
            ctx = self._ctx(run, captures=[caps])
            ok = await self._step(run, step, f"setup/{step['id']}", ctx, run._setup_starts, caps, "setup")
            if not ok:
                run.exit_reason = f"setup step {step['id']!r} failed"
                # test points of setup that failed are errors (setup failure = run error)
                for r in run.results:
                    if r["id"].startswith(f"setup/{step['id']}") and r["status"] == "fail":
                        r["status"] = "error"
                return False
        return True

    def _selected(self, run: Run, suite: str, entry: str | None, scenario: str) -> bool:
        if not run.only:
            return True
        names = {suite, f"{suite}/{scenario}"}
        if entry:
            names |= {f"{suite}[{entry}]", f"{suite}[{entry}]/{scenario}"}
        return any(o in names for o in run.only)

    async def _suites(self, run: Run) -> None:
        await self._state(run, "running")
        matched = False
        for suite in run.defn.get("suites", []):
            entries = suite.get("matrix") or [None]
            for entry in entries:
                prefix = f"{suite['id']}[{entry['id']}]" if entry else suite["id"]
                stopped: str | None = None
                for sc in suite["scenarios"]:
                    if not self._selected(run, suite["id"], entry["id"] if entry else None, sc["id"]):
                        continue
                    matched = True
                    base = f"{prefix}/{sc['id']}"
                    first = len(run.results)
                    if stopped:
                        self._skip_steps(run, sc["steps"], base, stopped)
                    else:
                        stopped = await self._scenario(run, sc, base, entry)
                    if sc.get("required") or run.fail_on_skip:
                        for r in run.results[first:]:
                            if r["status"] == "skip":
                                r["status"] = "fail"
                                r["reason"] = ("required scenario: " if sc.get("required") else "fail_on_skip: ") \
                                    + (r.get("reason") or "skipped")
        if run.only and not matched:
            run.exit_reason = f"--only {run.only} matched no scenario"
        if run.fail_on_skip:
            for r in run.results:
                if r["status"] == "skip":
                    r["status"] = "fail"
                    r["reason"] = "fail_on_skip: " + (r.get("reason") or "skipped")

    def _skip_steps(self, run: Run, steps: list, base: str, reason: str) -> None:
        for st in steps:
            kind, _ = step_kind(st)
            if kind in TEST_POINT_KINDS:
                self._add(run, {"id": f"{base}/{st['id']}", "kind": kind, "status": "skip", "reason": reason})

    async def _scenario(self, run: Run, sc: dict, base: str, entry: dict | None) -> str | None:
        """→ reason to stop the suite entry (cleanup failure), else None."""
        caps: dict = {}
        starts = dict(run._setup_starts)  # type: ignore[attr-defined]
        ctx = self._ctx(run, matrix=entry, captures=[caps, run._setup_caps])  # type: ignore[attr-defined]
        steps = sc["steps"]
        for i, step in enumerate(steps):
            ok = await self._step(run, step, f"{base}/{step['id']}", ctx, starts, caps, "scenario")
            if not ok:
                self._skip_steps(run, steps[i + 1:], base, f"prior step {step['id']!r} failed")
                break
        for step in sc.get("cleanup", []):
            ok = await self._step(run, step, f"{base}/cleanup/{step['id']}", ctx, starts, caps, "cleanup")
            if not ok:
                self._add(run, {"id": f"{base}/cleanup", "kind": "cleanup", "status": "error",
                                "reason": f"cleanup step {step['id']!r} failed; suite entry stopped (VM state unknown)"})
                return f"suite entry stopped after cleanup failure in {base}"
        return None

    # ---- teardown & record -------------------------------------------------------------------------
    async def _teardown(self, run: Run) -> None:
        if not run.vms:
            return
        await self._state(run, "teardown")
        for vm_id, pid in list(run.jobs):  # stop jobs
            with contextlib.suppress(Exception):
                await run.vms[vm_id].guest_exec_kill(pid, "KILL")
        await self._collect(run)
        kept = run.keep_on_failure and verdict(run.results, run.aborted, run.exit_reason)[0] != "passed"
        for v in run.vms.values():
            if v.destroyed or v.id not in self.m.vms:
                continue
            if kept:
                v.meta["owner"] = {"label": f"kept from labtest run {run.id}"}
                v.meta["kept_from_run"] = run.id
                v.meta["expires_at"] = min(v.meta["expires_at"], time.time() + 3600)
                v.last_activity = time.time()
                v.save_meta()
            else:
                with contextlib.suppress(Exception):
                    await self.m._destroy(v, f"labtest run {run.id} finished")
        if kept:
            await self._event(run, "log", message="VMs kept for inspection (ownerless, idle rule, TTL ≤ 60 min): "
                                                  + ", ".join(v.name for v in run.vms.values()))

    async def _collect(self, run: Run) -> None:
        items = (run.defn.get("teardown") or {}).get("collect", [])
        total = 0
        for item in items:
            for vm_id in vm_list(item["vm"]):
                if vm_id not in run.vms or run.vms[vm_id].destroyed:
                    continue
                try:
                    ctx = self._ctx(run).with_self(vm_id)
                    if "run" in item:
                        cmd = substitute(item["run"], ctx)
                    else:
                        pattern = substitute(item["file"], ctx)
                        cmd = (f"for f in {pattern}; do [ -f \"$f\" ] || continue; "
                               f"printf '=== %s ===\\n' \"$f\"; head -c {self.limits.evidence_item_bytes} \"$f\"; "
                               "echo; done")
                    job = await asyncio.wait_for(self._job(run, vm_id, cmd, {}, COLLECT_TIMEOUT), COLLECT_TIMEOUT + 30)
                    text = job.stdout + (("\n--- stderr ---\n" + job.stderr) if job.stderr else "")
                except Exception as e:  # noqa: BLE001
                    run.warnings.append(f"collect {item['id']} on {vm_id}: {e}")
                    continue
                text = redact(text, run.secrets)
                data = text.encode()
                truncated = len(data) > self.limits.evidence_item_bytes
                data = data[: self.limits.evidence_item_bytes]
                if total + len(data) > self.limits.evidence_run_bytes:
                    run.warnings.append(f"evidence cap reached; {item['id']} on {vm_id} dropped")
                    continue
                total += len(data)
                fan = isinstance(item["vm"], list)  # like result ids: [vm] only for vm lists
                ev_id = f"{item['id']}[{vm_id}]" if fan else item["id"]
                name = f"{item['id']}-{vm_id}.txt" if fan else f"{item['id']}.txt"
                p = run.dir / "evidence" / name
                p.write_bytes(data)
                p.chmod(0o600)
                run.evidence.append({"id": ev_id, "vm": vm_id, "path": f"evidence/{name}",
                                     "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                                     "truncated": truncated})

    @staticmethod
    def _luks_mode(run: Run, vm: dict) -> str | None:
        v = run.vms.get(vm["id"])
        is_luks = bool((v.meta.get("manifest") or {}).get("luks")) if v else bool(vm.get("luks"))
        return (vm.get("luks") or "auto") if is_luks else None

    def _finalize(self, run: Run) -> None:
        v, reason = verdict(run.results, run.aborted, run.exit_reason)
        run.verdict, run.exit_reason = v, reason
        d = run.defn
        host = self.m.host_info()
        record = {
            "schema": "labtest-run/v1", "run_id": run.id, "verdict": v, "exit_reason": reason,
            "runner": {"version": RUNNER_VERSION},
            "definition": {"name": d["name"], "path": run.def_path, "sha256": run.def_sha,
                           "params": dict(run.params), "only": run.only, "fail_on_skip": run.fail_on_skip},
            "project": {k: run.project.get(k) for k in ("name", "git_commit", "dirty")},
            "lab": {"version": __version__, "host": {"kvm": host.get("kvm"), "lab_networks": host.get("lab_networks")}},
            "started": datetime.fromtimestamp(run.started, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "finished": now_iso(), "duration_s": round(time.time() - run.started, 1),
            "vms": [{"id": vm["id"], "image": vm["image"], "tpm": bool(vm.get("tpm")),
                     "secure_boot": vm.get("secure_boot") or "off",
                     "luks": self._luks_mode(run, vm),
                     **({"memory_mb": run.vms[vm["id"]].spec.memory_mb, "cpus": run.vms[vm["id"]].spec.cpus}
                        if vm["id"] in run.vms else {}),
                     "image_version": (run.vms[vm["id"]].meta.get("manifest") or {}).get("version")
                     if vm["id"] in run.vms else None,
                     "lab": ({"network": vm["lab"]["network"], "ip": run.facts.get(vm["id"], {}).get("lab.ip"),
                              "mac": run.facts.get(vm["id"], {}).get("lab.mac") or "",
                              "subnet": run.facts.get(vm["id"], {}).get("lab.subnet") or ""}
                             if vm.get("lab") and vm["id"] in run.vms else None)}
                    for vm in d["vms"]],
            "artifacts": [{"id": a["id"], "from": a["from"],
                           **{k: a["resolved"][k] for k in ("sha256", "kind", "size", "files") if k in a["resolved"]}}
                          for a in d.get("artifacts", [])],
            "captures": run.captures_record,
            "results": [{k: val for k, val in r.items() if val is not None} for r in run.results],
            "evidence": run.evidence,
            "summary": summarize(run.results),
            "warnings": [redact(w, run.secrets) for w in run.warnings],
        }
        for r in record["results"]:
            r.setdefault("reason", None)
        problems = validate_record(record)
        if problems:
            log.error("run %s produced an invalid record: %s", run.id, problems[:5])
            record["warnings"].append("record schema problems: " + "; ".join(problems[:5]))
        run.record = record
        self.store.write(run.id, "record.json", json.dumps(record, indent=2))
        self.store.write(run.id, "tap.txt", tap_stream(record))
        run.secrets.clear()  # values used during the run are not kept
        (run.dir / "bundle.tar").unlink(missing_ok=True)
        run.state = "done"
        self._persist(run)
        ev = {"seq": len(run.events), "t": round(run.elapsed(), 1), "type": "done", "verdict": v,
              "l0": l0_line(record)}
        run.events.append(ev)
        with contextlib.suppress(Exception):
            asyncio.get_running_loop().create_task(self._notify(run))
        log.info("%s", l0_line(record))

    async def _notify(self, run: Run) -> None:
        async with run.cond:
            run.cond.notify_all()

    # ---- daemon start: reconcile ---------------------------------------------------------------------
    async def reconcile(self) -> None:
        """Runs that were active when the daemon stopped: verdict error, collect evidence, destroy VMs."""
        for rid in self.store.ids():
            meta = self.store.load(rid)
            if not meta or meta.get("verdict"):
                continue
            try:
                defn = json.loads((self.store.run_dir(rid) / "definition.json").read_text())
            except (OSError, ValueError):
                defn = {"name": meta.get("name", "?"), "vms": []}
            run = Run(rid, meta["tenant"], defn, self.store.run_dir(rid), meta.get("params") or {}, None, False,
                      False, {}, None,
                      "0" * 64, None, started=meta.get("created") or time.time())
            with contextlib.suppress(OSError, ValueError):
                run.results = json.loads((run.dir / "results.json").read_text())
            for v in list(self.m.vms.values()):
                if (v.meta.get("owner") or {}).get("run") == rid:
                    logical = v.name.removeprefix(f"lt-{rid}-")
                    run.vms[logical] = v
            run.exit_reason = "daemon restarted"
            try:
                for logical in run.vms:
                    with contextlib.suppress(Exception):
                        await self._refresh_facts(run, logical)
                await self._collect(run)
            except Exception as e:  # noqa: BLE001
                run.warnings.append(f"reconcile collect: {e}")
            for v in run.vms.values():
                with contextlib.suppress(Exception):
                    await self.m._destroy(v, f"labtest run {rid} ended by a daemon restart")
            try:
                self._finalize(run)
            except Exception:  # noqa: BLE001
                log.exception("cannot finalize run %s", rid)
                meta.update(verdict="error", exit_reason="daemon restarted", state="done", finished=time.time())
                self.store.save(rid, meta)
            log.info("labtest run %s ended by daemon restart", rid)

    async def stop(self) -> None:
        """Daemon shutdown: active runs end with verdict error ("daemon restarted") after teardown."""
        for run in self.active_runs():
            if run.task and run.finishing is None:
                run.task.cancel()
        await asyncio.sleep(0)
        pending = [r.finishing or r.task for r in self.active_runs() if r.finishing or r.task]
        if pending:
            await asyncio.wait(pending, timeout=90)
