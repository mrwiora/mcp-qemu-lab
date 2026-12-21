"""`qemu-lab doctor`: check host prerequisites and print distribution-specific fixes."""

from __future__ import annotations

import grp
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .firmware import discover

PACKAGES = {  # what to install, per distribution family
    "qemu": {"arch": "qemu-base qemu-img", "debian": "qemu-system-x86 qemu-utils", "fedora": "qemu-kvm qemu-img"},
    "ovmf": {"arch": "edk2-ovmf", "debian": "ovmf", "fedora": "edk2-ovmf"},
    "mkosi": {"arch": "bubblewrap shadow git", "debian": "bubblewrap uidmap git",
              "fedora": "bubblewrap shadow-utils git"},
    "swtpm": {"arch": "swtpm", "debian": "swtpm", "fedora": "swtpm"},
    "passt": {"arch": "passt", "debian": "passt", "fedora": "passt"},
    "virtio-vga": {"arch": "qemu-hw-display-virtio-vga", "debian": "qemu-system-x86",
                   "fedora": "qemu-device-display-virtio-vga"},
}
INSTALL = {"arch": "sudo pacman -S --needed", "debian": "sudo apt install", "fedora": "sudo dnf install"}
REQUIRED_DEVICES = ("VGA", "virtio-blk-pci", "virtio-net-pci", "qemu-xhci", "usb-tablet", "usb-kbd",
                    "virtio-serial-pci", "virtio-rng-pci")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    required: bool = True


def distro_family(os_release: str | None = None) -> str:
    """arch | debian (also Ubuntu) | fedora (also RHEL-likes); debian when unknown."""
    if os_release is None:
        try:
            os_release = Path("/etc/os-release").read_text()
        except OSError:
            return "debian"
    ids = " ".join(line.split("=", 1)[1].strip('"').lower() for line in os_release.splitlines()
                   if line.startswith(("ID=", "ID_LIKE=")))
    if "arch" in ids:
        return "arch"
    if any(x in ids for x in ("fedora", "rhel", "centos")):
        return "fedora"
    return "debian"


def install_hint(what: str, fam: str) -> str:
    return f"{INSTALL[fam]} {PACKAGES[what][fam]}"


def _subid(path: str) -> bool:
    user = os.environ.get("USER") or str(os.getuid())
    try:
        return any(line.split(":")[0] in (user, str(os.getuid())) for line in Path(path).read_text().splitlines())
    except OSError:
        return False


def run_checks(cfg) -> list[Check]:
    fam = distro_family()
    user = os.environ.get("USER", "$USER")
    out: list[Check] = []
    kvm = Path("/dev/kvm")
    usable = kvm.exists() and os.access(kvm, os.R_OK | os.W_OK)
    try:
        in_group = "kvm" in [grp.getgrgid(g).gr_name for g in os.getgroups()]
    except KeyError:
        in_group = False
    detail = ("/dev/kvm usable" if usable else
              "/dev/kvm missing (enable virtualization in the firmware setup or nested virtualization)"
              if not kvm.exists() else f"/dev/kvm not accessible{'' if in_group else ' (not in group kvm)'}")
    out.append(Check("KVM", usable, detail, f"sudo usermod -aG kvm {user}  (then log in again)"))
    qemu = shutil.which(cfg.qemu_binary)
    out.append(Check("QEMU", bool(qemu), qemu or f"{cfg.qemu_binary} not found", install_hint("qemu", fam)))
    if qemu:
        try:
            devs = subprocess.run([qemu, "-device", "help"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.TimeoutExpired):
            devs = ""
        missing = [d for d in REQUIRED_DEVICES if f'"{d}"' not in devs]
        out.append(Check("QEMU devices", not missing, "all present" if not missing else f"missing: {missing}",
                         install_hint("qemu", fam)))
        vv = '"virtio-vga"' in devs
        out.append(Check("virtio-vga", vv, "available" if vv else "not available; std VGA is used (fine)",
                         install_hint("virtio-vga", fam), required=False))
    out.append(Check("qemu-img", bool(shutil.which("qemu-img")), shutil.which("qemu-img") or "not found",
                     install_hint("qemu", fam)))
    fw = discover()
    code_ok = Path(cfg.ovmf_code).exists() and Path(cfg.ovmf_vars).exists()
    out.append(Check("UEFI firmware", code_ok, f"{cfg.ovmf_code} (found via {fw.source})" if code_ok else
                     "OVMF not found", install_hint("ovmf", fam)))
    sb = Path(cfg.ovmf_code_secboot).exists()
    out.append(Check("Secure Boot firmware", sb, str(cfg.ovmf_code_secboot) if sb else "not found",
                     install_hint("ovmf", fam), required=False))
    tools = [t for t in ("bwrap", "newuidmap", "newgidmap") if not shutil.which(t)]
    subids = _subid("/etc/subuid") and _subid("/etc/subgid")
    fix = install_hint("mkosi", fam)
    if not subids:
        fix += f"; sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 {user}"
    out.append(Check("image builds (mkosi)", not tools and subids,
                     "bubblewrap, newuidmap and subordinate ids present" if not tools and subids else
                     (f"missing {tools}" if tools else "no /etc/subuid or /etc/subgid entry for this user"),
                     fix, required=False))
    git = shutil.which("git")
    out.append(Check("git", bool(git), "found" if git else
                     "not found (needed to fetch mkosi and for labtest artifacts)", install_hint("mkosi", fam),
                     required=False))
    try:
        base = cfg.state_dir if Path(cfg.state_dir).exists() else Path.home()
        free = shutil.disk_usage(base).free // 2**30
    except OSError:
        free = 0
    out.append(Check("free disk", free >= 10, f"{free} GiB free for images and VM overlays",
                     "a minimal image takes ~0.7 GB, KDE ~2 GB; each VM adds only what it changes",
                     required=False))
    out.append(Check("swtpm (optional)", bool(shutil.which("swtpm")), "found" if shutil.which("swtpm") else
                     "not found: vm_create(tpm=true) is unavailable", install_hint("swtpm", fam), required=False))
    out.append(Check("passt (optional)", bool(shutil.which("passt")), "found" if shutil.which("passt") else
                     "not found: user-mode NAT (slirp) is used", install_hint("passt", fam), required=False))
    pool = Path(cfg.pool_dir)
    images = sorted(p.stem for p in pool.glob("*.json") if "@" not in p.name) if pool.is_dir() else []
    out.append(Check("images", bool(images), f"{len(images)} in {pool}" if images else f"none in {pool}",
                     "qemu-lab images build debian minimal   (or --all)", required=False))
    return out


def report(cfg) -> int:
    checks = run_checks(cfg)
    for c in checks:
        mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
        print(f"[{mark}] {c.name:22} {c.detail}")
        if not c.ok and c.fix:
            print(f"       fix: {c.fix}")
    bad = [c for c in checks if c.required and not c.ok]
    print("\nready" if not bad else f"\n{len(bad)} required check(s) failed")
    return 1 if bad else 0
