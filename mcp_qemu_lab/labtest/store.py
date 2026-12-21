"""Run store: <state>/runs/<run_id>/ (0700) with run.json, definition.json, results, record, evidence;
upload slots in <state>/runs/.slots/; retention by age and disk quota."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from pathlib import Path

from ..store import ensure_private_dir, write_json_atomic

SLOT_TTL_S = 3600


class RunStore:
    def __init__(self, root: Path, keep_days: int = 14, quota_mb: int = 2048):
        self.root = ensure_private_dir(root)
        self.slots = ensure_private_dir(root / ".slots")
        self.keep_days = keep_days
        self.quota_mb = quota_mb

    # runs
    def new_run_dir(self) -> tuple[str, Path]:
        while True:
            run_id = secrets.token_hex(4)
            d = self.root / run_id
            if not d.exists():
                d.mkdir(mode=0o700)
                (d / "evidence").mkdir(mode=0o700)
                return run_id, d

    def run_dir(self, run_id: str) -> Path:
        if not run_id or not all(c in "0123456789abcdef" for c in run_id) or len(run_id) != 8:
            raise KeyError(run_id)
        return self.root / run_id

    def load(self, run_id: str) -> dict | None:
        try:
            return json.loads((self.run_dir(run_id) / "run.json").read_text())
        except (OSError, ValueError, KeyError):
            return None

    def save(self, run_id: str, meta: dict) -> None:
        write_json_atomic(self.run_dir(run_id) / "run.json", meta)

    def write(self, run_id: str, name: str, text: str) -> Path:
        p = self.run_dir(run_id) / name
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        return p

    def ids(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and not p.name.startswith("."))

    # upload slots
    def new_slot(self, tenant: str, max_bytes: int) -> str:
        slot = secrets.token_hex(8)
        write_json_atomic(self.slots / f"{slot}.json", {"tenant": tenant, "max_bytes": max_bytes,
                                                         "created": time.time()})
        return slot

    def slot_meta(self, slot: str, tenant: str) -> dict:
        if not slot or not all(c in "0123456789abcdef" for c in slot):
            raise KeyError("bad slot id")
        meta = json.loads((self.slots / f"{slot}.json").read_text())
        if meta["tenant"] != tenant:
            raise KeyError("no such slot")
        return meta

    def slot_path(self, slot: str) -> Path:
        return self.slots / f"{slot}.tar"

    def take_slot(self, slot: str, tenant: str, dest: Path) -> Path:
        self.slot_meta(slot, tenant)
        src = self.slot_path(slot)
        if not src.exists():
            raise KeyError("slot has no upload")
        os.replace(src, dest)
        (self.slots / f"{slot}.json").unlink(missing_ok=True)
        return dest

    # retention
    def usage_mb(self) -> float:
        total = 0
        for dirpath, _, files in os.walk(self.root):
            for f in files:
                try:
                    total += os.lstat(os.path.join(dirpath, f)).st_size
                except OSError:
                    pass
        return total / 2**20

    def gc(self, active: set[str]) -> list[str]:
        """Delete finished runs older than keep_days, then the oldest finished ones over the quota."""
        removed = []
        now = time.time()
        for f in self.slots.glob("*.json"):
            try:
                if now - json.loads(f.read_text())["created"] > SLOT_TTL_S:
                    f.unlink(missing_ok=True)
                    (self.slots / (f.stem + ".tar")).unlink(missing_ok=True)
            except (OSError, ValueError, KeyError):
                f.unlink(missing_ok=True)
        finished = []
        for rid in self.ids():
            meta = self.load(rid) or {}
            if rid in active:
                continue
            ts = meta.get("finished") or meta.get("created") or 0
            if now - ts > self.keep_days * 86400:
                shutil.rmtree(self.root / rid, ignore_errors=True)
                removed.append(rid)
            else:
                finished.append((ts, rid))
        finished.sort()
        while finished and self.usage_mb() > self.quota_mb:
            _, rid = finished.pop(0)
            shutil.rmtree(self.root / rid, ignore_errors=True)
            removed.append(rid)
        return removed
