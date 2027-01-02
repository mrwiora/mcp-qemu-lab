"""UEFI firmware (OVMF) discovery that works across distributions.

First QEMU's firmware descriptors (/usr/share/qemu/firmware/*.json, the interoperable way all major
distributions ship), then well-known paths (Arch, Debian/Ubuntu, Fedora).
"""

from __future__ import annotations

import functools
import json
from dataclasses import dataclass
from pathlib import Path

DESCRIPTOR_DIRS = (Path("/etc/qemu/firmware"), Path("/usr/share/qemu/firmware"))

# (code, vars, secure-boot code) candidates, preferred first
KNOWN = [
    ("/usr/share/edk2/x64/OVMF_CODE.4m.fd", "/usr/share/edk2/x64/OVMF_VARS.4m.fd",
     "/usr/share/edk2/x64/OVMF_CODE.secboot.4m.fd"),  # Arch
    ("/usr/share/OVMF/OVMF_CODE_4M.fd", "/usr/share/OVMF/OVMF_VARS_4M.fd",
     "/usr/share/OVMF/OVMF_CODE_4M.secboot.fd"),  # Debian, Ubuntu
    ("/usr/share/edk2/ovmf/OVMF_CODE.fd", "/usr/share/edk2/ovmf/OVMF_VARS.fd",
     "/usr/share/edk2/ovmf/OVMF_CODE.secboot.fd"),  # Fedora
    ("/usr/share/OVMF/OVMF_CODE.fd", "/usr/share/OVMF/OVMF_VARS.fd", "/usr/share/OVMF/OVMF_CODE.secboot.fd"),
    ("/usr/share/qemu/ovmf-x86_64-code.bin", "/usr/share/qemu/ovmf-x86_64-vars.bin",
     "/usr/share/qemu/ovmf-x86_64-ms-code.bin"),  # openSUSE
]


@dataclass(frozen=True)
class Firmware:
    code: str | None
    vars: str | None
    secboot_code: str | None
    source: str  # "descriptor", "known path" or "none"


def _descriptors() -> list[dict]:
    seen: dict[str, dict] = {}
    for d in DESCRIPTOR_DIRS:  # /etc overrides /usr/share for the same file name
        if d.is_dir():
            for f in sorted(d.glob("*.json")):
                if f.name not in seen:
                    try:
                        seen[f.name] = json.loads(f.read_text())
                    except (OSError, ValueError):
                        continue
    return [seen[k] for k in sorted(seen)]


def _usable(desc: dict) -> tuple[str, str] | None:
    """(code, vars) of a raw-format x86_64 q35 UEFI flash descriptor, else None."""
    if "uefi" not in desc.get("interface-types", []):
        return None
    m = desc.get("mapping", {})
    if m.get("device") != "flash" or m.get("mode", "split") != "split":
        return None
    exe, nv = m.get("executable", {}), m.get("nvram-template", {})
    if exe.get("format", "raw") != "raw" or nv.get("format", "raw") != "raw":
        return None
    if not any(t.get("architecture") == "x86_64" and any("q35" in mm for mm in t.get("machines", []))
               for t in desc.get("targets", [])):
        return None
    code, nvram = exe.get("filename"), nv.get("filename")
    if code and nvram and Path(code).exists() and Path(nvram).exists():
        return code, nvram
    return None


@functools.cache
def discover() -> Firmware:
    plain = secure = None
    for desc in _descriptors():
        hit = _usable(desc)
        if not hit:
            continue
        feats = set(desc.get("features", []))
        if "secure-boot" in feats:
            if secure is None and "enrolled-keys" not in feats and "requires-smm" in feats:
                secure = hit
        elif plain is None and "amd-sev" not in desc.get("description", "").lower():
            plain = hit
    if plain:
        return Firmware(plain[0], plain[1], secure[0] if secure else None, "descriptor")
    for code, nvram, sb in KNOWN:
        if Path(code).exists() and Path(nvram).exists():
            return Firmware(code, nvram, sb if Path(sb).exists() else None, "known path")
    return Firmware(None, None, None, "none")


# ---- Secure Boot variable stores ------------------------------------------------------------------

SECURE_BOOT_MODES = ("off", "setup-mode", "microsoft")
KNOWN_ENROLLED = (  # vars with Microsoft keys enrolled and Secure Boot enabled, shipped by distributions
    "/usr/share/OVMF/OVMF_VARS_4M.ms.fd",  # Debian, Ubuntu
    "/usr/share/edk2/ovmf/OVMF_VARS.secboot.fd",  # Fedora
    "/usr/share/edk2/ovmf-4m/OVMF_VARS.secboot.fd",
    "/usr/share/qemu/ovmf-x86_64-ms-vars.bin",  # openSUSE
)
ENROLL_HINT = ("Secure Boot with Microsoft keys needs an OVMF variable store with enrolled keys. Install "
               "virt-firmware (Arch: pacman -S virt-firmware; Debian/Ubuntu: apt install python3-virt-firmware; "
               "Fedora: dnf install python3-virt-firmware), which provides virt-fw-vars; qemu-lab then "
               "enrolls the keys into a copy of the plain OVMF vars once")


class FirmwareError(Exception):
    pass


def enrolled_vars_shipped() -> str | None:
    """Enrolled vars from a firmware descriptor (feature enrolled-keys) or a well-known path."""
    for desc in _descriptors():
        feats = set(desc.get("features", []))
        if {"secure-boot", "enrolled-keys"} <= feats:
            hit = _usable(desc)
            if hit:
                return hit[1]
    return next((p for p in KNOWN_ENROLLED if Path(p).exists()), None)


def virt_fw_vars() -> str | None:
    import shutil
    import sys
    local = Path(sys.executable).parent / "virt-fw-vars"
    return str(local) if local.exists() else shutil.which("virt-fw-vars")


def microsoft_vars(plain_vars: Path, cache_dir: Path) -> Path:
    """A vars template with Microsoft keys enrolled and Secure Boot on: shipped, or generated once."""
    shipped = enrolled_vars_shipped()
    if shipped:
        return Path(shipped)
    import hashlib
    import subprocess
    tool = virt_fw_vars()
    if not tool:
        raise FirmwareError(ENROLL_HINT)
    digest = hashlib.sha256(plain_vars.read_bytes()).hexdigest()[:16]
    out = cache_dir / f"OVMF_VARS.microsoft.{digest}.fd"
    if out.exists():
        return out
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    r = subprocess.run([tool, "-i", str(plain_vars), "-o", str(tmp), "--enroll-microsoft", "--secure-boot"],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise FirmwareError(f"virt-fw-vars failed: {(r.stderr or r.stdout).strip()[-500:]}")
    tmp.replace(out)
    return out


def secure_boot_support(secboot_code: Path) -> dict:
    """What host_info reports: which secure_boot modes can work on this host."""
    code = Path(secboot_code).exists()
    enrolled = bool(enrolled_vars_shipped() or virt_fw_vars())
    return {"setup-mode": code, "microsoft": code and enrolled}
