"""On-disk VM state: `<state>/vms/<id>/meta.json` plus sockets, logs, overlay and VARS."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
from pathlib import Path


def new_vm_id() -> str:
    return secrets.token_hex(4)


def ensure_private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def process_matches(pid: int | None, marker: str) -> bool:
    """True if `pid` is alive and its command line contains `marker` (guards against PID reuse)."""
    if not pid:
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return False
    return marker in cmdline


def read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def kill_matching(pid: int | None, marker: str, sig: int = signal.SIGKILL) -> bool:
    if process_matches(pid, marker):
        try:
            os.kill(pid, sig)  # type: ignore[arg-type]
            return True
        except ProcessLookupError:
            return False
    return False


class Store:
    def __init__(self, vms_dir: Path):
        self.vms_dir = ensure_private_dir(vms_dir)

    def vm_dir(self, vm_id: str) -> Path:
        return self.vms_dir / vm_id

    def create_dir(self, vm_id: str) -> Path:
        d = self.vm_dir(vm_id)
        d.mkdir(mode=0o700)
        return d

    def ids(self) -> list[str]:
        return sorted(p.name for p in self.vms_dir.iterdir() if p.is_dir())

    def load_meta(self, vm_id: str) -> dict | None:
        return read_json(self.vm_dir(vm_id) / "meta.json")

    def save_meta(self, vm_id: str, meta: dict) -> None:
        write_json_atomic(self.vm_dir(vm_id) / "meta.json", meta)

    def remove(self, vm_id: str) -> None:
        shutil.rmtree(self.vm_dir(vm_id), ignore_errors=True)

    def backing_files_in_use(self) -> set[Path]:
        out = set()
        for vm_id in self.ids():
            meta = self.load_meta(vm_id) or {}
            if meta.get("backing_file"):
                out.add(Path(meta["backing_file"]))
        return out
