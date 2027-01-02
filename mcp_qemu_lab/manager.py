"""VM registry: tenancy, admission control, TTL enforcement and reconciliation with on-disk state."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .firmware import (SECURE_BOOT_MODES, UNSIGNED_HINT, FirmwareError, canonical_secure_boot, microsoft_vars,
                       secure_boot_support)
from .images import MANIFEST_DEFAULTS, NAME_RE, Image, Pool
from .keymaps import KEYMAPS, get_keymap
from .lifecycle import expiry_reason
from .labnet import HOSTS_UPDATE_CMD, LabNet, LabNetError, LabNetRegistry, hosts_block, vm_mac
from .qemu import ShareSpec, VMSpec, nat_mac, available_devices, kvm_usable, pick_display_device, swtpm_cmdline
from .store import Store, new_vm_id, write_json_atomic
from .vm import VM, VMError, run_tool

log = logging.getLogger(__name__)

VM_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
NETWORK_MODES = ("nat", "restricted", "none")


class NotFound(VMError):
    pass


class CapacityError(VMError):
    pass


@dataclass
class DevBoot:
    """Internal/test-only direct kernel boot (never reachable from MCP or the socket API)."""

    kernel: str
    initrd: str | None = None
    append: str | None = None
    disk_bus: str = "nvme"
    firmware: str = "bios"
    blank_disk: str = "256M"


def host_memory_mb() -> int:
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    return 0


class Manager:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.pool = Pool(cfg.pool_dir)
        self.store = Store(cfg.vms_dir)
        self.vms: dict[str, VM] = {}
        self._reserved: dict[str, tuple[str, int, int]] = {}  # id -> (tenant, mem, cpus) while creating
        self._capacity = asyncio.Condition()
        self._reaper: asyncio.Task | None = None
        self.host_mem_mb = host_memory_mb()
        self.host_cpus = os.cpu_count() or 1
        self.labnets = LabNetRegistry(cfg.labnets_dir, cfg.lab_subnet_prefix)
        self.stopping = asyncio.Event()  # set first on shutdown: long waits return promptly
        self.live_sessions: set[str] = set()  # MCP sessions seen since daemon start
        self.ended_sessions: dict[str, float] = {}  # session -> time it ended
        self.graveyard: dict[tuple[str, str], tuple[float, str]] = {}  # (tenant, id/name) -> (when, why)
        self._bg: set[asyncio.Task] = set()

    # ---- startup / shutdown ---------------------------------------------------------------
    async def start(self) -> None:
        await self.labnets.load()  # switches first, so re-attached VMs can reconnect their lab NIC
        await self.reconcile()
        for net in list(self.labnets.nets.values()):
            if not self.lab_members(net):
                await self.labnets.remove(net)
        self._reaper = asyncio.create_task(self._reap_loop())

    async def begin_shutdown(self) -> None:
        """Make in-flight waits (guest_exec, serial_expect, wait_ready, capacity queue) return now."""
        self.stopping.set()
        async with self._capacity:
            self._capacity.notify_all()

    async def stop(self) -> None:
        """Detach from VMs without killing them (they survive daemon restarts)."""
        self.stopping.set()
        if self._reaper:
            self._reaper.cancel()
        for vm in self.vms.values():
            vm.save_meta()
            if vm._agent_task:
                vm._agent_task.cancel()
            if vm.qmp:
                await vm.qmp.close()
            if vm.serial:
                await vm.serial.close()
        await self.labnets.stop()

    async def reconcile(self) -> None:
        for vm_id in self.store.ids():
            meta = self.store.load_meta(vm_id)
            if not meta or "spec" not in meta:
                log.warning("removing incomplete VM dir %s", vm_id)
                self.store.remove(vm_id)
                continue
            vm = self._vm_obj(meta)
            if vm.qemu_alive():
                try:
                    vm.on_agent_ready = self._on_agent_ready
                    await vm.attach()
                    self.vms[vm_id] = vm
                    log.info("re-attached VM %s (%s, tenant %s)", vm_id, vm.name, vm.tenant)
                    continue
                except Exception as e:  # noqa: BLE001 - any failure means the VM is unusable
                    log.warning("cannot re-attach VM %s: %s; destroying", vm_id, e)
            else:
                log.info("VM %s is no longer running; cleaning up", vm_id)
            await vm.shutdown_process(timeout=2)
            self.store.remove(vm_id)
            lab = meta.get("lab")
            if lab and (net := self.labnets.get(meta["tenant"], lab["network"])):
                net.release(lab["mac"])

    def _vm_obj(self, meta: dict) -> VM:
        vm = VM(meta, self.store)
        vm.stopping = self.stopping
        vm.last_activity = time.time()  # re-attached VMs: idle timer starts at daemon start
        return vm

    def expiry(self, vm: VM, now: float) -> str | None:
        owner = vm.meta.get("owner") or {}
        run_owned = bool(owner.get("run"))  # labtest run VMs: only the TTL backstop applies
        return expiry_reason(now=now, expires_at=vm.meta["expires_at"],
                             persist=bool(vm.meta.get("persist")) or run_owned,
                             last_activity=vm.last_activity, idle_s=self.cfg.idle_minutes * 60,
                             session_ended_at=self.ended_sessions.get(owner.get("session")),
                             grace_s=self.cfg.session_grace_minutes * 60)

    async def reap(self, now: float | None = None) -> list[tuple[str, str]]:
        """Destroy expired VMs (TTL, idle timeout, ended session). → [(vm id, reason)]"""
        now = time.time() if now is None else now
        done = []
        for vm in list(self.vms.values()):
            reason = self.expiry(vm, now)
            if reason and not vm.destroyed:
                log.info("destroying VM %s (%s, tenant %s): %s", vm.id, vm.name, vm.tenant, reason)
                with contextlib.suppress(Exception):
                    await self._destroy(vm, reason)
                done.append((vm.id, reason))
        horizon = now - 86400
        for key in [k for k, (t, _) in self.graveyard.items() if t < horizon]:
            del self.graveyard[key]
        for sid in [k for k, t in self.ended_sessions.items() if t < horizon]:
            del self.ended_sessions[sid]
        return done

    async def _reap_loop(self) -> None:
        while not self.stopping.is_set():
            await asyncio.sleep(10)
            with contextlib.suppress(Exception):
                await self.reap()

    # ---- sessions -------------------------------------------------------------------------
    def session_seen(self, session: str | None) -> None:
        if session:
            self.live_sessions.add(session)

    def session_ended(self, session: str) -> None:
        if self.stopping.is_set():
            return  # the daemon is shutting down, the client did not go away
        self.ended_sessions[session] = time.time()
        self.live_sessions.discard(session)
        log.info("MCP session %s ended; its non-persistent VMs go in %d min", session[:12],
                 self.cfg.session_grace_minutes)

    def touch(self, vm: VM, session: str | None, client: str | None) -> None:
        """Record a tool call on the VM; a session of the same tenant adopts VMs whose owner session is
        gone (client reconnect, daemon restart)."""
        vm.last_activity = time.time()
        if not session or (vm.meta.get("owner") or {}).get("run"):
            return  # run-owned VMs are never adopted
        owner = vm.meta.setdefault("owner", {})
        prev = owner.get("session")
        if prev != session and (prev is None or prev in self.ended_sessions or prev not in self.live_sessions):
            owner.update(session=session, client=client or owner.get("client"))
            vm.save_meta()
            log.info("VM %s adopted by session %s (previous owner %s gone)", vm.id, session[:12], prev)

    # ---- lookup ---------------------------------------------------------------------------
    def get(self, tenant: str | None, ref: str) -> VM:
        """Find a VM by id or name. tenant=None is the admin view (all tenants)."""
        for vm in self.vms.values():
            if tenant is not None and vm.tenant != tenant:
                continue
            if vm.id == ref or vm.name == ref:
                return vm
        gone = self.graveyard.get((tenant or "", ref))
        if gone:
            raise NotFound(f"no such VM: {ref!r} (destroyed {(time.time() - gone[0]) / 60:.0f} min ago: {gone[1]})")
        raise NotFound(f"no such VM: {ref!r} (see vm_list)")

    def list(self, tenant: str | None) -> list[VM]:
        return [vm for vm in self.vms.values() if tenant is None or vm.tenant == tenant]

    # ---- admission control ----------------------------------------------------------------
    def _committed(self, tenant: str | None = None) -> tuple[int, int, int]:
        """(vms, memory_mb, cpus) of live + reserving VMs, optionally for one tenant."""
        n = mem = cpus = 0
        for vm in self.vms.values():
            if vm.destroyed or (tenant and vm.tenant != tenant):
                continue
            if vm.qmp and vm.qmp.closed.is_set():
                continue  # QEMU exited; holds no resources
            n, mem, cpus = n + 1, mem + vm.spec.memory_mb, cpus + vm.spec.cpus
        for t, m, c in self._reserved.values():
            if tenant and t != tenant:
                continue
            n, mem, cpus = n + 1, mem + m, cpus + c
        return n, mem, cpus

    def capacity(self, tenant: str | None = None) -> dict:
        """Committed vs. available host resources (no VM count limits: admission is resource based)."""
        c = self.cfg
        n, mem, cpus = self._committed()
        mem_limit = max(0, self.host_mem_mb - c.ram_reserve_mb)
        cpu_limit = int(self.host_cpus * c.cpu_overcommit)
        disk_free = shutil.disk_usage(c.state_dir).free // 2**20
        out = {
            "running_vms": n,
            "memory_mb": {"committed": mem, "limit": mem_limit, "free": max(0, mem_limit - mem),
                          "host_total": self.host_mem_mb, "reserve": c.ram_reserve_mb},
            "vcpus": {"committed": cpus, "limit": cpu_limit, "free": max(0, cpu_limit - cpus),
                      "host_cores": self.host_cpus, "overcommit": c.cpu_overcommit},
            "disk_mb": {"free": disk_free, "min_free": c.min_free_disk_mb},
            "host": self.host_info(),
        }
        if tenant:
            tn, tmem, tcpu = self._committed(tenant)
            out["tenant"] = {"name": tenant, "running_vms": tn, "memory_mb": tmem, "vcpus": tcpu,
                             "memory_cap_mb": c.tenant_max_ram_mb or None}
        return out

    def host_info(self) -> dict:
        """Host capabilities an agent needs before choosing vm_create options (no host paths)."""
        c = self.cfg
        try:
            display = pick_display_device(c.qemu_binary, c.display_device, "uefi")
            devices = available_devices(c.qemu_binary)
        except Exception:  # noqa: BLE001
            display, devices = None, frozenset()
        return {
            "kvm": kvm_usable(),
            "tpm": bool(shutil.which("swtpm")),
            "passt": bool(shutil.which("passt")),
            "network_backend": self._net_backend(),
            "display_device": display,
            "uefi_firmware": Path(c.ovmf_code).exists(),
            "secure_boot_firmware": Path(c.ovmf_code_secboot).exists(),
            "secure_boot_modes": {"off": True, **secure_boot_support(Path(c.ovmf_code_secboot))},
            "secure_boot_signed_images": sorted(i.name for i in self.pool.list()
                                                if i.manifest.get("secure_boot_signed")),
            "http": f"127.0.0.1:{c.http_port}" if c.http_enabled else "disabled",
            "lab_networks": "virtio-net-pci" in devices,
            "lab_subnets": f"{c.lab_subnet_prefix}.<n>.0/24",
            "shares": [{"name": n, "readonly": sh.readonly} for n, sh in sorted(c.shares.items())],
            "max_file_transfer_mb": c.max_file_transfer_mb,
            "keymaps": sorted(KEYMAPS),
            "screen": f"{c.screen_width}x{c.screen_height}",
        }

    def _check_capacity(self, tenant: str, mem: int, cpus: int) -> str | None:
        """Return a human-readable reason if the request does not fit right now."""
        c = self.cfg
        cap = self.capacity(tenant)
        t, m, v, d = cap["tenant"], cap["memory_mb"], cap["vcpus"], cap["disk_mb"]
        if c.tenant_max_ram_mb and t["memory_mb"] + mem > c.tenant_max_ram_mb:
            return (f"tenant {tenant!r} RAM cap: {t['memory_mb']} MB of {c.tenant_max_ram_mb} MB used, "
                    f"request needs {mem} MB")
        if mem > m["free"]:
            return (f"not enough host RAM: request needs {mem} MB, {m['free']} MB free "
                    f"({m['committed']} MB committed by {cap['running_vms']} VMs of {m['limit']} MB usable = "
                    f"{m['host_total']} MB host - {m['reserve']} MB reserve)")
        if cpus > v["free"]:
            return (f"not enough vCPUs: request needs {cpus}, {v['free']} free ({v['committed']} committed by "
                    f"{cap['running_vms']} VMs of {v['limit']} = {v['host_cores']} cores x {v['overcommit']})")
        if d["free"] < c.min_free_disk_mb:
            return f"low disk space in the state dir: {d['free']} MB free, at least {c.min_free_disk_mb} MB required"
        return None

    async def _reserve(self, vm_id: str, tenant: str, mem: int, cpus: int, wait_s: float) -> None:
        deadline = time.monotonic() + max(0.0, wait_s)
        async with self._capacity:
            while (reason := self._check_capacity(tenant, mem, cpus)) is not None:
                if self.stopping.is_set():
                    raise CapacityError("qemu-lab daemon is restarting; retry in a few seconds")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    hint = " (pass wait_s to queue for capacity)" if wait_s <= 0 else f" (waited {wait_s:.0f}s)"
                    raise CapacityError(f"capacity exhausted: {reason}{hint}")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._capacity.wait(), remaining)
            self._reserved[vm_id] = (tenant, mem, cpus)

    async def reserve_topology(self, key: str, tenant: str, mem: int, cpus: int, wait_s: float) -> None:
        """Atomic admission for several VMs at once (labtest runs); queue up to wait_s."""
        await self._reserve(key, tenant, mem, cpus, wait_s)

    def shrink_reservation(self, key: str, mem: int, cpus: int) -> None:
        t, m, c = self._reserved.get(key, (None, 0, 0))
        if t is not None:
            self._reserved[key] = (t, max(0, m - mem), max(0, c - cpus))

    async def drop_reservation(self, key: str) -> None:
        self._reserved.pop(key, None)
        await self._release()

    async def _release(self) -> None:
        async with self._capacity:
            self._capacity.notify_all()

    # ---- create / destroy -----------------------------------------------------------------
    def _resolve_shares(self, names: list[str]) -> list[ShareSpec]:
        out = []
        for n in names:
            if n not in self.cfg.shares:
                raise VMError(f"unknown share {n!r}; configured: {sorted(self.cfg.shares) or 'none'}")
            s = self.cfg.shares[n]
            out.append(ShareSpec(n, str(s.path), s.readonly))
        return out

    def _pick_accel(self, warnings: list[str]) -> str:
        want = self.cfg.accel
        if want in ("auto", "kvm") and kvm_usable():
            return "kvm"
        if want == "kvm" or not self.cfg.allow_tcg_fallback:
            raise VMError("/dev/kvm is not usable (check kvm group membership) and TCG fallback is disabled")
        if want == "auto":
            warnings.append("KVM unavailable: running under TCG emulation (very slow)")
        return "tcg"

    async def create(self, tenant: str, image: str | None, name: str | None = None,
                     memory_mb: int | None = None, cpus: int | None = None, ttl_minutes: int | None = None,
                     network: str = "nat", tpm: bool | None = None, shares: list[str] | None = None,
                     wait_s: float = 0, disk_gb: int | None = None, lab_network: str | None = None,
                     lab_dhcp: bool = True, persist: bool = False, owner: dict | None = None,
                     preadmitted: bool = False, lab_alias: str | None = None,
                     dev_boot: DevBoot | None = None, secure_boot: str | None = None,
                     tpm_state: bytes | None = None, luks_autounlock: bool = False) -> VM:
        c = self.cfg
        if dev_boot is None:
            img: Image | None = self.pool.get(image or "")
            manifest = img.manifest
        else:
            img, manifest = None, {"name": image or "dev", "distro": "dev", "role": "dev", "keymap": "us",
                                   "firmware": dev_boot.firmware, "disk_bus": dev_boot.disk_bus, "qga": False}
            manifest = {**MANIFEST_DEFAULTS, **manifest}
        mem = int(memory_mb or manifest["memory_mb"])
        ncpu = int(cpus or manifest["cpus"])
        if not 256 <= mem <= c.max_vm_memory_mb:
            raise VMError(f"memory_mb must be 256..{c.max_vm_memory_mb}")
        if not 1 <= ncpu <= min(c.max_vm_cpus, self.host_cpus):
            raise VMError(f"cpus must be 1..{min(c.max_vm_cpus, self.host_cpus)}")
        ttl = int(ttl_minutes or c.default_ttl_minutes)
        if not 1 <= ttl <= c.max_ttl_minutes:
            raise VMError(f"ttl_minutes must be 1..{c.max_ttl_minutes}")
        disk = max(int(manifest.get("disk_gb") or 0), int(disk_gb or 0))
        if disk > c.max_vm_disk_gb:
            raise VMError(f"disk_gb must be <= {c.max_vm_disk_gb}")
        if network not in NETWORK_MODES:
            raise VMError(f"network must be one of {NETWORK_MODES}")
        want_tpm = bool(manifest.get("tpm")) if tpm is None else bool(tpm)
        if tpm_state is not None and not want_tpm:
            raise VMError("tpm_state needs tpm")
        if secure_boot is not None and secure_boot not in SECURE_BOOT_MODES:
            raise VMError(f"secure_boot must be one of {SECURE_BOOT_MODES}")
        secure_boot = canonical_secure_boot(secure_boot)
        get_keymap(manifest.get("keymap") or "us")  # validate early
        vm_id = new_vm_id()
        name = name or f"{manifest['name']}-{vm_id}"
        if not VM_NAME_RE.match(name):
            raise VMError("name must match [A-Za-z0-9][A-Za-z0-9._-]{0,47}")
        if any(v.name == name for v in self.list(tenant)):
            raise VMError(f"you already have a VM named {name!r}")

        warnings: list[str] = []
        accel = self._pick_accel(warnings)
        firmware = manifest.get("firmware", "uefi")
        sb_mode = secure_boot or ("microsoft" if manifest.get("secure_boot") else "off")
        vars_src = Path(manifest["ovmf_vars"]) if manifest.get("ovmf_vars") else c.ovmf_vars
        if sb_mode != "off":
            if firmware != "uefi":
                raise VMError("secure_boot needs a UEFI image")
            if not Path(c.ovmf_code_secboot).exists():
                raise VMError("no Secure Boot OVMF firmware on the host (install edk2-ovmf / ovmf)")
            if sb_mode == "microsoft" and not manifest.get("ovmf_vars"):
                if not manifest.get("secure_boot_signed"):  # enforcing firmware would refuse the image
                    raise VMError(UNSIGNED_HINT.format(name=manifest["name"]))
                try:
                    vars_src = await asyncio.to_thread(microsoft_vars, Path(c.ovmf_vars), c.state_dir / "firmware",
                                                       manifest.get("secure_boot_cert_pem"))
                except FirmwareError as e:
                    raise VMError(str(e)) from None
            elif sb_mode == "setup-mode":
                vars_src = c.ovmf_vars  # no PK enrolled: the firmware starts in Setup Mode
        spec = VMSpec(
            vm_id=vm_id, dir=str(self.store.vm_dir(vm_id)), memory_mb=mem, cpus=ncpu, accel=accel,
            firmware=firmware, secure_boot=sb_mode != "off",
            ovmf_code=str(c.ovmf_code_secboot if sb_mode != "off" else c.ovmf_code),
            disk_bus=manifest.get("disk_bus") or "virtio", network=network,
            net_backend=self._net_backend(), display_device=pick_display_device(c.qemu_binary,
                                                                                c.display_device, firmware),
            xres=c.screen_width, yres=c.screen_height, qga=bool(manifest.get("qga")), tpm=want_tpm,
            shares=self._resolve_shares(shares or []), qemu_binary=c.qemu_binary,
            extra_args=list(c.image_extra_args.get(manifest["name"], [])),
        )
        spec.nat_mac = nat_mac(vm_id)
        if dev_boot:
            spec.kernel, spec.initrd, spec.append = dev_boot.kernel, dev_boot.initrd, dev_boot.append
        if want_tpm:
            swtpm_cmdline(spec)  # fail fast with a clear message if swtpm is missing

        if not preadmitted:  # labtest runs reserve their whole topology up front
            await self._reserve(vm_id, tenant, mem, ncpu, wait_s)
        try:
            lab = await self._join_lab(tenant, lab_network, vm_id, spec, lab_dhcp) if lab_network else None
            if lab and lab_alias:
                lab["alias"] = lab_alias
        except BaseException:
            self._reserved.pop(vm_id, None)
            await self._release()
            raise
        now = time.time()
        meta = {"id": vm_id, "name": name, "tenant": tenant, "image": manifest["name"],
                "backing_file": str(img.real_path) if img else None, "manifest": manifest,
                "keymap": manifest.get("keymap") or "us", "spec": spec.to_dict(), "created_at": now,
                "expires_at": now + ttl * 60, "warnings": warnings, "lab": lab, "persist": bool(persist),
                "owner": dict(owner or {}), "secure_boot_mode": sb_mode,
                "luks_autounlock": bool(luks_autounlock and manifest.get("luks"))}
        vm = None
        try:
            self.store.create_dir(vm_id)
            vm = self._vm_obj(meta)
            vm.save_meta()
            if tpm_state is not None:
                vm.install_tpm_state(tpm_state)
            await vm.prepare_disks(img.real_path if img else None, vars_src,
                                   dev_boot.blank_disk if dev_boot else "1G", disk_gb=disk)
            vm.on_agent_ready = self._on_agent_ready
            await vm.start()
            self.vms[vm_id] = vm
            if lab:
                self._spawn_bg(self._sync_lab_hosts(self.labnets.get(tenant, lab["network"])))
            return vm
        except BaseException:
            if vm:
                await vm.shutdown_process(timeout=2)
            self.store.remove(vm_id)
            if lab:
                await self._leave_lab(tenant, lab)
            raise
        finally:
            self._reserved.pop(vm_id, None)
            await self._release()

    def _net_backend(self) -> str:
        want = self.cfg.network_backend
        if want == "passt" or (want == "auto" and shutil.which("passt")):
            return "passt"
        return "user"

    async def _destroy(self, vm: VM, reason: str = "vm_destroy") -> None:
        await vm.destroy()
        self.vms.pop(vm.id, None)
        for key in (vm.id, vm.name):
            self.graveyard[(vm.tenant, key)] = (time.time(), reason)
        if vm.meta.get("lab"):
            await self._leave_lab(vm.tenant, vm.meta["lab"])
        await self._release()

    # ---- lab networks ---------------------------------------------------------------------
    def _spawn_bg(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    def lab_members(self, net: LabNet) -> list[VM]:
        return [v for v in self.vms.values() if not v.destroyed and v.tenant == net.tenant
                and (v.meta.get("lab") or {}).get("network") == net.name]

    async def _join_lab(self, tenant: str, name: str, vm_id: str, spec: VMSpec, dhcp: bool = True) -> dict:
        try:
            net = await self.labnets.get_or_create(tenant, name, dhcp)
        except LabNetError as e:
            raise VMError(str(e)) from e
        macs = {(v.meta.get("lab") or {}).get("mac") for v in self.lab_members(net)}
        salt = 0
        while (mac := vm_mac(vm_id, salt)) in macs:
            salt += 1
        ip = net.assign(mac)
        spec.lab_socket, spec.lab_mac = str(net.socket), mac
        if net.dhcp:
            return {"network": name, "ip": ip, "mac": mac, "subnet": str(net.subnet), "dhcp": True}
        return {"network": name, "suggested_ip": ip, "mac": mac, "subnet": str(net.subnet), "dhcp": False,
                "configure": f"ip addr add {ip}/24 dev <lab NIC with MAC {mac}> && ip link set <NIC> up"}

    async def _leave_lab(self, tenant: str, lab: dict) -> None:
        net = self.labnets.get(tenant, lab["network"])
        if not net:
            return
        net.release(lab["mac"])
        if not self.lab_members(net):
            await self.labnets.remove(net)
        else:
            self._spawn_bg(self._sync_lab_hosts(net))

    def _on_agent_ready(self, vm: VM) -> None:
        lab = vm.meta.get("lab")
        net = self.labnets.get(vm.tenant, lab["network"]) if lab else None
        if net:
            self._spawn_bg(self._sync_lab_hosts(net, only=vm))

    async def _sync_lab_hosts(self, net: LabNet | None, only: VM | None = None) -> None:
        """Best effort: write `ip name name.lab` for every member into each ready member's /etc/hosts."""
        if net is None or not net.dhcp:
            return  # static networks: addresses are up to the user, no names are pushed
        members = self.lab_members(net)
        block = hosts_block([(v.name, v.meta["lab"]["ip"], v.meta["lab"].get("alias")) for v in members])
        for v in [only] if only else members:
            if not v.spec.qga or not v.agent_ready.is_set():
                continue  # synced when its agent comes up
            try:
                r = await v.guest_run(["/bin/sh", "-c", HOSTS_UPDATE_CMD], 30, stdin=block)
                if r.get("exit_code") != 0:
                    log.warning("hosts sync on %s failed: %s", v.id, r.get("stderr"))
            except Exception as e:  # noqa: BLE001
                log.warning("hosts sync on %s failed: %s", v.id, e)

    def lab_network_info(self, tenant: str, name: str) -> dict:
        net = self.labnets.get(tenant, name)
        if not net:
            raise NotFound(f"no lab network {name!r} (it exists while one of your VMs uses it)")
        members = []
        for v in self.lab_members(net):
            lab = v.meta["lab"]
            m = {"name": v.name, "id": v.id, "mac": lab["mac"]}
            if net.dhcp:
                m.update(ip=lab["ip"], hostnames=[v.name, f"{v.name}.lab"])
            else:
                m["suggested_ip"] = lab.get("suggested_ip")
            members.append(m)
        return {"name": net.name, "subnet": str(net.subnet), "dhcp": net.dhcp,
                "dhcp_server": net.server_ip if net.dhcp else None, "members": members}

    def lab_networks(self, tenant: str | None) -> list[dict]:
        return [{"name": n.name, "tenant": n.tenant, "subnet": str(n.subnet), "members": len(self.lab_members(n))}
                for n in self.labnets.nets.values() if tenant is None or n.tenant == tenant]

    # ---- file transfer from shares --------------------------------------------------------
    def share_file(self, share: str, rel_path: str) -> Path:
        """Resolve a file inside a configured share; rejects traversal and symlink escapes."""
        if share not in self.cfg.shares:
            raise VMError(f"unknown share {share!r}; configured: {sorted(self.cfg.shares) or 'none'}")
        root = self.cfg.shares[share].path.resolve()
        target = (root / rel_path.lstrip("/")).resolve()
        if not target.is_relative_to(root):
            raise VMError("path escapes the share")
        if not target.is_file():
            raise VMError(f"no such file in share {share!r}: {rel_path}")
        if target.stat().st_size > self.cfg.max_file_transfer_mb * 2**20:
            raise VMError(f"file larger than max_file_transfer_mb={self.cfg.max_file_transfer_mb}")
        return target

    async def destroy(self, tenant: str | None, ref: str) -> str:
        vm = self.get(tenant, ref)
        await self._destroy(vm)
        return vm.id

    async def destroy_all(self) -> int:
        vms = list(self.vms.values())
        await asyncio.gather(*(self._destroy(v) for v in vms), return_exceptions=True)
        return len(vms)

    def extend_ttl(self, tenant: str | None, ref: str, minutes: int) -> float:
        vm = self.get(tenant, ref)
        if not 1 <= minutes <= self.cfg.max_ttl_minutes:
            raise VMError(f"minutes must be 1..{self.cfg.max_ttl_minutes}")
        vm.meta["expires_at"] = time.time() + minutes * 60
        vm.save_meta()
        return vm.meta["expires_at"]

    # ---- images ---------------------------------------------------------------------------
    async def save_image(self, tenant: str | None, ref: str, new_name: str) -> dict:
        """Flatten a VM's disk into a new pool image (explicit admin-enabled action)."""
        if not self.cfg.allow_save_image:
            raise VMError("saving images is disabled by the administrator")
        if not NAME_RE.match(new_name) or "@" in new_name:
            raise VMError("invalid image name")
        if (self.cfg.pool_dir / f"{new_name}.json").exists():
            raise VMError(f"image {new_name!r} already exists")
        vm = self.get(tenant, ref)
        qmp = vm.require_running()
        version = time.strftime("%Y-%m-%d-%H%M%S")
        final = self.cfg.pool_dir / f"{new_name}@{version}.qcow2"
        tmp = self.cfg.pool_dir / f".{new_name}@{version}.qcow2.tmp"
        async with vm.op_lock:
            was_running = (await qmp.execute("query-status"))["status"] == "running"
            if was_running:
                await qmp.execute("stop")
            try:
                await run_tool("qemu-img", "convert", "-U", "-O", "qcow2", "-c", str(vm.spec.disk), str(tmp))
            finally:
                if was_running:
                    await qmp.execute("cont")
        os.chmod(tmp, 0o444)
        os.replace(tmp, final)
        link = self.cfg.pool_dir / f"{new_name}.qcow2"
        link_tmp = self.cfg.pool_dir / f".{new_name}.qcow2.lnk"
        with contextlib.suppress(FileNotFoundError):
            link_tmp.unlink()
        link_tmp.symlink_to(final.name)
        os.replace(link_tmp, link)
        manifest = {**vm.meta["manifest"], "name": new_name, "version": version,
                    "derived_from": vm.meta["image"]}
        manifest.pop("ovmf_vars", None)
        write_json_atomic(self.cfg.pool_dir / f"{new_name}.json", manifest)
        os.chmod(self.cfg.pool_dir / f"{new_name}.json", 0o644)
        return {"image": new_name, "version": version, "file": final.name}

    def pool_gc(self, dry_run: bool = True) -> dict:
        """Delete versioned pool files that no pool symlink and no VM overlay references."""
        keep = self.pool.referenced() | {p.resolve() for p in self.store.backing_files_in_use()}
        keep |= {Path(v.meta["backing_file"]).resolve() for v in self.vms.values() if v.meta.get("backing_file")}
        removed, kept = [], []
        for f in self.pool.versioned_files():
            if f.resolve() in keep:
                kept.append(f.name)
                continue
            removed.append(f.name)
            if not dry_run:
                f.unlink()
        return {"dry_run": dry_run, "removed": removed, "kept": kept}

