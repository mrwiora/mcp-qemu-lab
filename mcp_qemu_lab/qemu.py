"""QEMU command line construction from a declarative VMSpec. Every channel is a UNIX socket."""

from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path


class QemuError(Exception):
    pass


@dataclass
class ShareSpec:
    tag: str
    path: str
    readonly: bool = True


@dataclass
class VMSpec:
    vm_id: str
    dir: str
    memory_mb: int = 2048
    cpus: int = 2
    accel: str = "kvm"  # kvm | tcg
    firmware: str = "uefi"  # uefi | bios
    secure_boot: bool = False
    ovmf_code: str = ""
    disk_bus: str = "virtio"  # virtio | nvme | sata
    network: str = "nat"  # nat | restricted | none
    net_backend: str = "user"  # user | passt
    display_device: str = "VGA"
    xres: int = 1280
    yres: int = 800
    qga: bool = False
    tpm: bool = False
    shares: list[ShareSpec] = field(default_factory=list)
    nat_mac: str | None = None  # first NIC; None = QEMU's default (VMs created before unique MACs)
    lab_socket: str | None = None  # lab network switch (second NIC)
    lab_mac: str | None = None
    kernel: str | None = None  # direct kernel boot (internal/dev use only)
    initrd: str | None = None
    append: str | None = None
    extra_args: list[str] = field(default_factory=list)  # admin config only
    qemu_binary: str = "qemu-system-x86_64"

    # Files inside the VM's state directory.
    def path(self, name: str) -> Path:
        return Path(self.dir) / name

    @property
    def disk(self) -> Path:
        return self.path("disk.qcow2")

    @property
    def vars_file(self) -> Path:
        return self.path("efivars.qcow2")

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "VMSpec":
        d = dict(d)
        d["shares"] = [ShareSpec(**s) for s in d.get("shares", [])]
        return cls(**d)


def _esc(value: str | os.PathLike) -> str:
    """Escape a value for QEMU's comma-separated option syntax."""
    return str(value).replace(",", ",,")


def _blockdev(node: str, filename: Path | str, fmt: str, read_only: bool = False, **extra) -> list[str]:
    spec = {"driver": fmt, "node-name": node, "read-only": read_only,
            "file": {"driver": "file", "filename": str(filename), "read-only": read_only}, **extra}
    return ["-blockdev", json.dumps(spec)]


def build_cmdline(spec: VMSpec) -> list[str]:
    s = spec
    machine = f"q35,accel={s.accel},vmport=off"  # no vmmouse: the USB tablet is the only absolute pointer
    args = [s.qemu_binary, "-name", f"qemu-lab-{s.vm_id},process=qemu-lab-{s.vm_id}",
            "-nodefaults", "-no-user-config", "-S", "-pidfile", _esc(s.path("qemu.pid")),
            "-cpu", "host" if s.accel == "kvm" else "max",
            "-m", str(s.memory_mb), "-smp", str(s.cpus),
            "-rtc", "base=utc", "-boot", "menu=off", "-action", "shutdown=pause",
            "-display", "none", "-vnc", f"unix:{_esc(s.path('vnc.sock'))}"]

    # control + console channels
    args += ["-chardev", f"socket,id=qmp,path={_esc(s.path('qmp.sock'))},server=on,wait=off",
             "-mon", "chardev=qmp,mode=control",
             "-chardev", f"socket,id=ser0,path={_esc(s.path('serial.sock'))},server=on,wait=off,"
                         f"logfile={_esc(s.path('serial.log'))},logappend=on",
             "-serial", "chardev:ser0"]

    # firmware
    if s.firmware == "uefi":
        args += _blockdev("fw-code", s.ovmf_code, "raw", read_only=True)
        args += _blockdev("fw-vars", s.vars_file, "qcow2")
        machine += ",pflash0=fw-code,pflash1=fw-vars"
        if s.secure_boot:
            machine += ",smm=on"
            args += ["-global", "driver=cfi.pflash01,property=secure,value=on"]
    elif s.firmware != "bios":
        raise QemuError(f"unknown firmware {s.firmware!r}")
    args += ["-machine", machine]

    # disk (overlay over the pool image)
    args += _blockdev("disk0", s.disk, "qcow2", discard="unmap")
    if s.disk_bus == "virtio":
        args += ["-device", "virtio-blk-pci,drive=disk0,bootindex=1"]
    elif s.disk_bus == "nvme":
        args += ["-device", "nvme,drive=disk0,serial=qlab0,bootindex=1"]
    elif s.disk_bus == "sata":
        args += ["-device", "ide-hd,drive=disk0,bus=ide.0,bootindex=1"]
    else:
        raise QemuError(f"unknown disk_bus {s.disk_bus!r}")

    # display + input (absolute pointer)
    dev = s.display_device
    args += ["-device", f"{dev},edid=on,xres={s.xres},yres={s.yres}",
             "-device", "qemu-xhci,id=xhci",
             "-device", "usb-tablet,bus=xhci.0", "-device", "usb-kbd,bus=xhci.0",
             "-device", "virtio-rng-pci"]

    # network: own user-mode stack per VM, never host forwards
    if s.network in ("nat", "restricted"):
        if s.net_backend == "passt":
            args += ["-netdev", f"stream,id=net0,server=off,addr.type=unix,addr.path={_esc(s.path('passt.sock'))}"]
        else:
            restrict = ",restrict=on" if s.network == "restricted" else ""
            args += ["-netdev", f"user,id=net0,ipv6=off{restrict}"]
        mac = f",mac={s.nat_mac}" if s.nat_mac else ""
        args += ["-device", f"virtio-net-pci,netdev=net0{mac}"]
    elif s.network != "none":
        raise QemuError(f"unknown network mode {s.network!r}")

    if s.lab_socket:  # private L2 segment shared with other VMs of the same tenant + lab network
        args += ["-netdev", f"stream,id=lab0,server=off,addr.type=unix,addr.path={_esc(s.lab_socket)},"
                            "reconnect-ms=1000",
                 "-device", f"virtio-net-pci,netdev=lab0,mac={s.lab_mac}"]

    if s.qga:
        args += ["-chardev", f"socket,id=qga0,path={_esc(s.path('qga.sock'))},server=on,wait=off",
                 "-device", "virtio-serial-pci,id=vser0",
                 "-device", "virtserialport,bus=vser0.0,chardev=qga0,name=org.qemu.guest_agent.0"]

    if s.tpm:
        args += ["-chardev", f"socket,id=chrtpm,path={_esc(s.path('swtpm.sock'))}",
                 "-tpmdev", "emulator,id=tpm0,chardev=chrtpm", "-device", "tpm-crb,tpmdev=tpm0"]

    for sh in s.shares:
        ro = ",readonly=on" if sh.readonly else ""
        args += ["-fsdev", f"local,id=fs-{sh.tag},path={_esc(sh.path)},security_model=none{ro}",
                 "-device", f"virtio-9p-pci,fsdev=fs-{sh.tag},mount_tag={sh.tag}"]

    if s.kernel:
        args += ["-kernel", s.kernel]
        if s.initrd:
            args += ["-initrd", s.initrd]
        if s.append:
            args += ["-append", s.append]

    return args + list(s.extra_args)


def nat_mac(vm_id: str) -> str:
    """Deterministic MAC for a VM's first NIC (52:54:00:…; lab NICs use 52:54:01:…)."""
    import hashlib
    h = hashlib.sha256(f"nat/{vm_id}".encode()).digest()
    return "52:54:00:" + ":".join(f"{b:02x}" for b in h[:3])


def swtpm_cmdline(spec: VMSpec) -> list[str]:
    exe = shutil.which("swtpm")
    if not exe:
        raise QemuError("TPM requested but swtpm is not installed (Arch: pacman -S swtpm; Debian: apt install swtpm)")
    return [exe, "socket", "--tpm2", "--tpmstate", f"dir={spec.path('tpm')}",
            "--ctrl", f"type=unixio,path={spec.path('swtpm.sock')}", "--terminate",
            "--log", f"file={spec.path('swtpm.log')}"]


def passt_cmdline(spec: VMSpec) -> list[str]:
    exe = shutil.which("passt")
    if not exe:
        raise QemuError("passt is not installed")
    # --no-map-gw: the guest cannot reach host loopback services via the gateway address.
    return [exe, "--foreground", "--one-off", "--no-map-gw", "--socket", str(spec.path("passt.sock")),
            "--pid", str(spec.path("passt.pid"))]


@functools.cache
def available_devices(qemu_binary: str) -> frozenset[str]:
    try:
        out = subprocess.run([qemu_binary, "-device", "help"], capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        raise QemuError(f"cannot run {qemu_binary}: {e}") from e
    return frozenset(line.split('"')[1] for line in out.splitlines() if line.startswith("name \""))


def pick_display_device(qemu_binary: str, wanted: str, firmware: str) -> str:
    devices = available_devices(qemu_binary)
    if wanted != "auto":
        if wanted not in devices:
            raise QemuError(f"display device {wanted!r} not available in {qemu_binary}")
        return wanted
    if "virtio-vga" in devices:
        return "virtio-vga"
    return "VGA"  # std VGA (bochs-drm): works with BIOS, UEFI GOP, GRUB and Linux KMS


def kvm_usable() -> bool:
    return os.access("/dev/kvm", os.R_OK | os.W_OK)
