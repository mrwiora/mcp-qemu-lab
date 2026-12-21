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
