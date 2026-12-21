"""Daemon configuration: paths, limits and admin-only settings (TOML)."""

from __future__ import annotations

import logging
import os
import warnings
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


class ConfigError(Exception):
    pass


DEPRECATED_KEYS = {
    "max_vms": "VM counts are no longer limited; admission is based on free RAM, vCPUs and disk",
    "tenant_max_vms": "VM counts are no longer limited; use tenant_max_ram_mb for a per-tenant cap",
}


def _xdg(var: str, default: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / default)


def default_config_dir() -> Path:
    return Path(os.environ.get("QEMU_LAB_CONFIG_DIR") or _xdg("XDG_CONFIG_HOME", ".config") / "mcp-qemu-lab")


def default_state_dir() -> Path:
    return Path(os.environ.get("QEMU_LAB_STATE_DIR") or _xdg("XDG_STATE_HOME", ".local/state") / "mcp-qemu-lab")


def default_pool_dir() -> Path:
    if os.environ.get("QEMU_LAB_POOL"):
        return Path(os.environ["QEMU_LAB_POOL"])
    checkout = Path(__file__).resolve().parent.parent / "pool"  # editable install in the repo
    if checkout.is_dir():
        return checkout
    return _xdg("XDG_DATA_HOME", ".local/share") / "mcp-qemu-lab" / "pool"


def _fw(kind: str) -> Path:
    from .firmware import discover
    value = getattr(discover(), kind)
    return Path(value) if value else Path("/nonexistent/OVMF-not-found")


@dataclass
class Share:
    """Admin-allowlisted host directory that VMs may mount via 9p."""

    name: str
    path: Path
    readonly: bool = True


@dataclass
class Config:
    pool_dir: Path = field(default_factory=default_pool_dir)
    state_dir: Path = field(default_factory=default_state_dir)
    config_dir: Path = field(default_factory=default_config_dir)
    http_port: int = 8765
    http_enabled: bool = True
    # lifetime
    default_ttl_minutes: int = 60
    idle_minutes: int = 30  # non-persistent VMs without tool calls for this long are destroyed
    session_grace_minutes: int = 5  # non-persistent VMs of an ended MCP session are destroyed after this
    max_exec_timeout_s: int = 600  # blocking guest_exec limit; longer jobs use background=true
    mcp_sessions: bool = True  # serve the session-based MCP protocol (needed to tell sessions apart)
    max_ttl_minutes: int = 24 * 60
    # admission control
    ram_reserve_mb: int = 4096
    cpu_overcommit: float = 2.0
    max_vm_memory_mb: int = 16384
    max_vm_cpus: int = 8
    max_vm_disk_gb: int = 200
    tenant_max_ram_mb: int = 0  # 0 = no per-tenant RAM cap (admission is purely host-resource based)
    min_free_disk_mb: int = 4096
    # machine defaults
    accel: str = "auto"  # auto | kvm | tcg
    allow_tcg_fallback: bool = True
    display_device: str = "auto"  # auto | virtio-vga | VGA | virtio-gpu-pci
    screen_width: int = 1280
    screen_height: int = 800
    network_backend: str = "auto"  # auto | user | passt
    # UEFI firmware: auto-detected (QEMU firmware descriptors, then Arch/Debian/Fedora paths)
    ovmf_code: Path = field(default_factory=lambda: _fw("code"))
    ovmf_code_secboot: Path = field(default_factory=lambda: _fw("secboot_code"))
    ovmf_vars: Path = field(default_factory=lambda: _fw("vars"))
    qemu_binary: str = "qemu-system-x86_64"
    lab_subnet_prefix: str = "10.77"  # lab networks get <prefix>.<n>.0/24
    max_file_transfer_mb: int = 64
    # labtest (daemon protection caps; VM counts are not limited, admission decides)
    runs_keep_days: int = 14
    runs_quota_mb: int = 2048
    labtest_max_steps: int = 2000
    labtest_step_output_kb: int = 1024
    labtest_evidence_item_kb: int = 1024
    labtest_evidence_run_mb: int = 50
    labtest_bundle_mb: int = 512
    labtest_max_vms_per_run: int = 0  # 0 = unlimited
    labtest_max_active_runs_per_tenant: int = 0  # 0 = unlimited
    allow_save_image: bool = False  # admin opt-in: lets tenants write new pool images
    shares: dict[str, Share] = field(default_factory=dict)
    image_extra_args: dict[str, list[str]] = field(default_factory=dict)

    @property
    def vms_dir(self) -> Path:
        return self.state_dir / "vms"

    @property
    def labnets_dir(self) -> Path:
        return self.state_dir / "labnets"

    @property
    def api_socket(self) -> Path:
        return self.state_dir / "daemon.sock"

    @property
    def tokens_file(self) -> Path:
        return self.config_dir / "tokens.json"

    @classmethod
    def load(cls, path: Path | None = None, **overrides) -> "Config":
        cfg = cls()
        path = path or cfg.config_dir / "config.toml"
        if path.exists():
            cfg._apply(tomllib.loads(path.read_text()))
        for k, v in overrides.items():
            if v is not None:
                setattr(cfg, k, type(getattr(cfg, k))(v) if isinstance(getattr(cfg, k), Path) else v)
        return cfg

    def _apply(self, data: dict) -> None:
        known = {f.name: f for f in fields(self)}
        for key, value in data.items():
            if key == "shares":
                self.shares = {
                    n: Share(n, Path(s["path"]).expanduser(), bool(s.get("readonly", True)))
                    for n, s in value.items()
                }
            elif key == "images":
                self.image_extra_args = {n: list(v.get("extra_args", [])) for n, v in value.items()}
            elif key in DEPRECATED_KEYS:
                warnings.warn(f"config key {key!r} is ignored: {DEPRECATED_KEYS[key]}", stacklevel=2)
                logging.getLogger("qemu-lab").warning("config key %r is ignored: %s", key, DEPRECATED_KEYS[key])
            elif key in known:
                cur = getattr(self, key)
                setattr(self, key, Path(value).expanduser() if isinstance(cur, Path) else type(cur)(value))
            else:
                raise ConfigError(f"unknown config key: {key}")
