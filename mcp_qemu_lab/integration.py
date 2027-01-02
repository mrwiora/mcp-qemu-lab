"""`qemu-lab integration install|uninstall|status claude|pi`: skill file, systemd user unit, MCP registration.

Idempotent. Never prints the token. Paths derive from $HOME, binaries from $PATH (tests use fakes).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .auth import TokenStore
from .config import Config
from .skill import generate

SERVER_NAME = "qemu-lab"
UNIT_NAME = "qemu-lab.service"


def unit_text(exe: Path, home: Path) -> str:
    try:
        exec_path = "%h/" + str(exe.relative_to(home))
    except ValueError:
        exec_path = str(exe)
    return f"""[Unit]
Description=mcp-qemu-lab VM daemon (qemu-lab)

[Service]
ExecStart={exec_path} serve
# VMs must survive daemon restarts: only kill the daemon process itself.
KillMode=process
Restart=on-failure

[Install]
WantedBy=default.target
"""


@dataclass
class Integration:
    cfg: Config
    exe: Path  # the qemu-lab executable the service should run
    home: Path = field(default_factory=Path.home)
    dry_run: bool = False
    mode: str = "stdio"  # stdio: per-project tenants via the proxy; http: one token-based registration
    actions: list[str] = field(default_factory=list)
    agent = "claude"

    def skill_text(self) -> str:
        return generate(self.agent)

    # ---- paths -----------------------------------------------------------------------------
    @property
    def skill_path(self) -> Path:
        return self.home / ".claude" / "skills" / "qemu-lab" / "SKILL.md"

    @property
    def exe_record(self) -> Path:
        """Absolute path of qemu-lab for the plugin launcher (scripts/find-qemu-lab reads it)."""
        import os
        base = Path(os.environ["XDG_CONFIG_HOME"]) if os.environ.get("XDG_CONFIG_HOME") else self.home / ".config"
        return base / "mcp-qemu-lab" / "qemu-lab-path"

    def _record_exe(self) -> None:
        if self._write(self.exe_record, f"{self.exe}\n", "qemu-lab path for the plugin launcher") \
                and not self.dry_run:
            self.exe_record.chmod(0o644)

    def _remove_record(self) -> None:
        if self.exe_record.exists():
            self.actions.append(("would " if self.dry_run else "") + f"remove {self.exe_record}")
            if not self.dry_run:
                self.exe_record.unlink()

    @property
    def unit_path(self) -> Path:
        return self.home / ".config" / "systemd" / "user" / UNIT_NAME

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.cfg.http_port}/mcp"

    # ---- helpers ---------------------------------------------------------------------------
    def _do(self, description: str, argv: list[str] | None = None, check: bool = True) -> int:
        """Record an action; run argv unless dry-run. Descriptions never contain the token."""
        self.actions.append(("would " if self.dry_run else "") + description)
        if self.dry_run or argv is None:
            return 0
        r = subprocess.run(argv, capture_output=True, text=True)
        if check and r.returncode:
            raise RuntimeError(f"{description} failed: {(r.stderr or r.stdout).strip()}")
        return r.returncode

    def _write(self, path: Path, text: str, what: str) -> bool:
        if path.exists() and path.read_text() == text:
            self.actions.append(f"{what} up to date ({path})")
            return False
        self.actions.append(("would " if self.dry_run else "") + f"write {what} ({path})")
        if not self.dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return True

    def registered(self) -> dict | None:
        """User-scope MCP server entry from ~/.claude.json, if any."""
        try:
            data = json.loads((self.home / ".claude.json").read_text())
        except (OSError, ValueError):
            return None
        return (data.get("mcpServers") or {}).get(SERVER_NAME)

    def _systemctl(self) -> str | None:
        return shutil.which("systemctl")

    # ---- install ---------------------------------------------------------------------------
    def install(self, service: bool = True, service_only: bool = False) -> list[str]:
        self._record_exe()
        if service_only:  # e.g. for plugin installs that bring their own skill and MCP entry
            self._install_service()
            return self.actions
        self._write(self.skill_path, self.skill_text(), "skill")
        if service:
            self._install_service()
        tokens = TokenStore(self.cfg.tokens_file)
        if self.dry_run:
            token = None
            self.actions.append("would ensure the default tenant token exists")
        else:
            token = tokens.ensure_default()
        self._register(token)
        return self.actions

    def _install_service(self) -> None:
        changed = self._write(self.unit_path, unit_text(self.exe, self.home), "systemd user unit")
        sc = self._systemctl()
        if not sc:
            self.actions.append("systemctl not found: start `qemu-lab serve` yourself")
            return
        if changed:
            self._do("systemctl --user daemon-reload", [sc, "--user", "daemon-reload"])
        if subprocess.run([sc, "--user", "is-enabled", "--quiet", UNIT_NAME]).returncode != 0:
            self._do(f"enable {UNIT_NAME}", [sc, "--user", "enable", UNIT_NAME])
        active = subprocess.run([sc, "--user", "is-active", "--quiet", UNIT_NAME]).returncode == 0
        if active and changed:
            # KillMode=process: restarting the daemon leaves running VMs alone; they are re-attached
            self._do(f"restart {UNIT_NAME} (unit changed; VMs keep running)", [sc, "--user", "restart", UNIT_NAME])
        elif not active:
            self._do(f"start {UNIT_NAME}", [sc, "--user", "start", UNIT_NAME])
        else:
            self.actions.append(f"{UNIT_NAME} already running")

    @property
    def stdio_args(self) -> list[str]:
        return ["mcp-stdio", "--tenant", "auto"]

    def registration_mode(self, reg: dict | None) -> str | None:
        if not reg:
            return None
        return "http" if reg.get("url") else "stdio"

    def _register(self, token: str | None) -> None:
        claude = shutil.which("claude")
        current = self.registered()
        header = f"Bearer {token}" if token else None
        if self.mode == "stdio":
            up_to_date = current and current.get("command") == str(self.exe) and current.get("args") == self.stdio_args
        else:
            up_to_date = current and current.get("url") == self.url and (
                token is None or (current.get("headers") or {}).get("Authorization") == header)
        if up_to_date:
            self.actions.append(f"MCP server {SERVER_NAME!r} already registered ({self._target()})")
            return
        if not claude:
            self.actions.append("claude CLI not found: register manually with `qemu-lab mcp-config`")
            return
        if current:
            self._do(f"remove previous {self.registration_mode(current)} registration of {SERVER_NAME!r}",
                     [claude, "mcp", "remove", "-s", "user", SERVER_NAME], check=False)
        if self.mode == "stdio":
            argv = [claude, "mcp", "add", "-s", "user", SERVER_NAME, "--", str(self.exe), *self.stdio_args]
        else:
            argv = [claude, "mcp", "add", "-s", "user", "--transport", "http", SERVER_NAME, self.url,
                    "--header", f"Authorization: {header}"] if header else None
        self._do(f"register MCP server {SERVER_NAME!r} for all Claude sessions ({self._target()})", argv)

    def _target(self) -> str:
        if self.mode == "stdio":
            return f"stdio: {self.exe} {' '.join(self.stdio_args)} — one tenant per project"
        return f"http: {self.url}, token hidden"

    # ---- uninstall / status ----------------------------------------------------------------
    def uninstall(self, service: bool = False) -> list[str]:
        self._remove_record()
        if self.skill_path.exists():
            self.actions.append(("would " if self.dry_run else "") + f"remove skill ({self.skill_path})")
            if not self.dry_run:
                self.skill_path.unlink()
                if not any(self.skill_path.parent.iterdir()):
                    self.skill_path.parent.rmdir()
        claude = shutil.which("claude")
        if self.registered() and claude:
            self._do(f"remove MCP registration {SERVER_NAME!r}", [claude, "mcp", "remove", "-s", "user", SERVER_NAME],
                     check=False)
        if service and (sc := self._systemctl()):
            # disable only: stopping is up to the admin (running VMs would lose TTL enforcement)
            self._do(f"disable {UNIT_NAME} (not stopped; VMs keep running)", [sc, "--user", "disable", UNIT_NAME],
                     check=False)
        if not self.actions:
            self.actions.append("nothing to remove")
        return self.actions

    def status(self) -> dict:
        reg = self.registered()
        sc = self._systemctl()
        active = enabled = None
        if sc and self.unit_path.exists():
            active = subprocess.run([sc, "--user", "is-active", UNIT_NAME], capture_output=True,
                                    text=True).stdout.strip()
            enabled = subprocess.run([sc, "--user", "is-enabled", UNIT_NAME], capture_output=True,
                                     text=True).stdout.strip()
        skill_current = self.skill_path.exists() and self.skill_path.read_text() == self.skill_text()
        token_ok = None
        if reg and reg.get("url"):
            auth = (reg.get("headers") or {}).get("Authorization", "")
            token_ok = TokenStore(self.cfg.tokens_file).lookup(auth.removeprefix("Bearer ").strip()) is not None
        return {
            "skill": {"path": str(self.skill_path), "installed": self.skill_path.exists(),
                      "up_to_date": skill_current},
            "service": {"unit": str(self.unit_path), "installed": self.unit_path.exists(),
                        "up_to_date": self.unit_path.exists()
                        and self.unit_path.read_text() == unit_text(self.exe, self.home),
                        "enabled": enabled, "active": active},
            "mcp": {"registered": bool(reg), "mode": self.registration_mode(reg),
                    "command": " ".join([reg["command"], *reg.get("args", [])]) if reg and reg.get("command") else None,
                    "url": (reg or {}).get("url"), "token_valid": token_ok,
                    "up_to_date": bool(reg) and (
                        (reg.get("command") == str(self.exe) and reg.get("args") == self.stdio_args)
                        if self.mode == "stdio" else reg.get("url") == self.url)},
        }


PI_ENTRY_EXTRA = {"exposure": "direct", "timeout": 120,
                  "description": "Disposable QEMU/KVM test VMs and labtest runs"}


@dataclass
class PiIntegration(Integration):
    """pi coding agent: skill in ~/.pi/agent/skills, MCP entry merged into ~/.pi/agent/mcp.json."""

    agent = "pi"

    @property
    def skill_path(self) -> Path:
        return self.home / ".pi" / "agent" / "skills" / "qemu-lab" / "SKILL.md"

    @property
    def mcp_path(self) -> Path:
        return self.home / ".pi" / "agent" / "mcp.json"

    def _load(self) -> dict:
        try:
            data = json.loads(self.mcp_path.read_text())
        except FileNotFoundError:
            return {}
        except ValueError as e:
            raise RuntimeError(f"{self.mcp_path} is not valid JSON ({e}); fix it first") from None
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        if self.dry_run:
            return
        self.mcp_path.parent.mkdir(parents=True, exist_ok=True)
        backup = self.mcp_path.with_name("mcp.json.bak")
        if self.mcp_path.exists() and not backup.exists():
            shutil.copy2(self.mcp_path, backup)  # one backup of the user's original file
        tmp = self.mcp_path.with_name("mcp.json.tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        tmp.replace(self.mcp_path)

    def desired(self) -> dict:
        return {"command": str(self.exe), "args": self.stdio_args, **PI_ENTRY_EXTRA}

    def registered(self) -> dict | None:
        try:
            return (self._load().get("mcpServers") or {}).get(SERVER_NAME)
        except RuntimeError:
            return None

    def _register(self, token: str | None) -> None:
        if self.mode != "stdio":
            raise RuntimeError("pi uses the stdio proxy (per-project tenants); --http is for Claude Code only")
        data = self._load()
        servers = data.setdefault("mcpServers", {})
        if servers.get(SERVER_NAME) == self.desired():
            self.actions.append(f"MCP server {SERVER_NAME!r} already in {self.mcp_path}")
            return
        servers[SERVER_NAME] = self.desired()
        self.actions.append(("would " if self.dry_run else "") +
                            f"add MCP server {SERVER_NAME!r} to {self.mcp_path} ({self._target()}, exposure direct)")
        self._save(data)

    def uninstall(self, service: bool = False) -> list[str]:
        self._remove_record()
        if self.skill_path.exists():
            self.actions.append(("would " if self.dry_run else "") + f"remove skill ({self.skill_path})")
            if not self.dry_run:
                self.skill_path.unlink()
                if not any(self.skill_path.parent.iterdir()):
                    self.skill_path.parent.rmdir()
        data = self._load()
        if SERVER_NAME in (data.get("mcpServers") or {}):
            del data["mcpServers"][SERVER_NAME]
            self.actions.append(("would " if self.dry_run else "") + f"remove {SERVER_NAME!r} from {self.mcp_path}")
            self._save(data)
        if service and (sc := self._systemctl()):
            self._do(f"disable {UNIT_NAME} (not stopped; VMs keep running)", [sc, "--user", "disable", UNIT_NAME],
                     check=False)
        if not self.actions:
            self.actions.append("nothing to remove")
        return self.actions

    def status(self) -> dict:
        st = super().status()
        reg = self.registered()
        st["mcp"] = {"registered": bool(reg), "file": str(self.mcp_path), "mode": "stdio" if reg else None,
                     "command": " ".join([reg["command"], *reg.get("args", [])]) if reg else None,
                     "up_to_date": reg == self.desired()}
        return st


def default_exe() -> Path:
    """The qemu-lab entry point next to the running interpreter (the venv), else whatever is on PATH."""
    import sys
    candidate = Path(sys.executable).parent / "qemu-lab"
    if candidate.exists():
        return candidate
    found = shutil.which("qemu-lab")
    return Path(found) if found else candidate

