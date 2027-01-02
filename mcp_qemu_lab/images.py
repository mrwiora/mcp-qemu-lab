"""Read-only image pool: `<name>.qcow2` (often a symlink to `<name>@<version>.qcow2`) + `<name>.json`."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

MANIFEST_DEFAULTS = {
    "distro": "unknown",
    "role": "unknown",
    "version": None,
    "firmware": "uefi",
    "secure_boot": False,
    "tpm": False,
    "display": True,
    "serial_console": "ttyS0",
    "luks": False,
    "luks_passphrase": None,
    "user": None,
    "password": None,
    "root_password": None,
    "keymap": "us",
    "memory_mb": 2048,
    "cpus": 2,
    "qga": False,
    "disk_bus": "virtio",
    "ovmf_vars": None,
}


class ImageError(Exception):
    pass


@dataclass(frozen=True)
class Image:
    name: str
    manifest: dict
    path: Path  # the pool entry (may be a symlink)
    real_path: Path  # resolved, versioned file used as backing file

    def summary(self) -> dict:
        m = self.manifest
        keys = ("distro", "role", "version", "firmware", "secure_boot", "luks", "display", "qga", "keymap",
                "memory_mb", "cpus")
        return {"name": self.name, **{k: m.get(k) for k in keys},
                "secure_boot_signed": bool(m.get("secure_boot_signed"))}


class Pool:
    def __init__(self, root: Path):
        self.root = root

    def list(self) -> list[Image]:
        if not self.root.is_dir():
            return []
        out = []
        for manifest in sorted(self.root.glob("*.json")):
            try:
                out.append(self.get(manifest.stem))
            except ImageError:
                continue
        return out

    def get(self, name: str) -> Image:
        if not NAME_RE.match(name) or "@" in name:
            raise ImageError(f"invalid image name: {name!r}")
        root = self.root.resolve()
        qcow = self.root / f"{name}.qcow2"
        manifest_file = self.root / f"{name}.json"
        if not qcow.exists() or not manifest_file.exists():
            raise ImageError(f"image not found: {name} (see images_list)")
        real = qcow.resolve()
        if real.parent != root:
            raise ImageError(f"image {name} resolves outside the pool")
        try:
            data = json.loads(manifest_file.read_text())
        except (OSError, ValueError) as e:
            raise ImageError(f"bad manifest for {name}: {e}") from e
        manifest = {**MANIFEST_DEFAULTS, **data, "name": name}
        if manifest.get("ovmf_vars"):
            vars_path = (self.root / manifest["ovmf_vars"]).resolve()
            if vars_path.parent != root:
                raise ImageError(f"ovmf_vars of {name} outside the pool")
            manifest["ovmf_vars"] = str(vars_path)
        return Image(name, manifest, qcow, real)

    def versioned_files(self) -> list[Path]:
        """All `*@*.qcow2` files (candidates for garbage collection)."""
        return sorted(p for p in self.root.glob("*@*.qcow2") if p.is_file() and not p.is_symlink())

    def referenced(self) -> set[Path]:
        """Files currently pointed to by a pool symlink."""
        return {p.resolve() for p in self.root.glob("*.qcow2") if p.is_symlink()}
