"""`qemu-lab integration` with a fake HOME and fake `claude`/`systemctl` binaries (never the real ones)."""

import json
import os
import stat

import pytest

from mcp_qemu_lab.auth import TokenStore
from mcp_qemu_lab.config import Config
from mcp_qemu_lab.integration import Integration, unit_text
from mcp_qemu_lab.skill import first_sentence, generate, render

FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys
log = os.environ["FAKE_LOG"]
open(log, "a").write(json.dumps(sys.argv[1:]) + "\\n")
cfg = os.path.join(os.environ["HOME"], ".claude.json")
data = json.load(open(cfg)) if os.path.exists(cfg) else {}
servers = data.setdefault("mcpServers", {})
a = sys.argv[1:]
if a[:2] == ["mcp", "add"] and "--" in a:  # stdio: mcp add -s user NAME -- CMD ARGS...
    i = a.index("--")
    servers[a[4]] = {"type": "stdio", "command": a[i + 1], "args": a[i + 2:], "env": {}}
elif a[:2] == ["mcp", "add"]:
    name, url = a[6], a[7]
    servers[name] = {"type": "http", "url": url, "headers": {"Authorization": a[9].split(": ", 1)[1]}}
elif a[:2] == ["mcp", "remove"]:
    servers.pop(a[4], None)
json.dump(data, open(cfg, "w"))
"""

FAKE_SYSTEMCTL = """#!/usr/bin/env python3
import json, os, sys
open(os.environ["FAKE_LOG"], "a").write(json.dumps(["systemctl"] + sys.argv[1:]) + "\\n")
state = os.path.join(os.environ["HOME"], "svc-state")
s = open(state).read().split() if os.path.exists(state) else []
cmd = sys.argv[2]
if cmd in ("enable", "start"):
    s.append({"enable": "enabled", "start": "active"}[cmd])
    open(state, "w").write(" ".join(s))
elif cmd in ("is-active", "is-enabled"):
    want = "active" if cmd == "is-active" else "enabled"
    print(want if want in s else "inactive")
    sys.exit(0 if want in s else 3)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, text in (("claude", FAKE_CLAUDE), ("systemctl", FAKE_SYSTEMCTL)):
        p = bindir / name
        p.write_text(text)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.log"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    cfg = Config(pool_dir=tmp_path / "pool", state_dir=tmp_path / "state", config_dir=home / ".config/mcp-qemu-lab",
                 http_port=18765)
    exe = home / "venv/bin/qemu-lab"

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return home, cfg, exe, calls


def test_skill_lists_every_tool_and_has_frontmatter():
    import asyncio
    from mcp_qemu_lab.skill import tool_summaries
    tools = asyncio.run(tool_summaries())
    text = render(tools)
    lines = text.splitlines()
    assert lines[0] == "---" and lines[1] == "name: qemu-lab" and lines[2].startswith('description: "')
    assert lines[3] == "---" and "test" in lines[2] and "QEMU" in lines[2]
    for name, _ in tools:
        assert f"`{name}`" in text, name
    assert len(tools) >= 35 and len(lines) <= 130
    assert first_sentence("Do a. Then b.") == "Do a."


def test_install_is_idempotent_and_never_prints_token(env, capsys):
    home, cfg, exe, calls = env
    actions = Integration(cfg, exe, home=home).install()
    token = TokenStore(cfg.tokens_file).ensure_default()
    assert (home / ".claude/skills/qemu-lab/SKILL.md").read_text() == generate()
    unit = (home / ".config/systemd/user/qemu-lab.service").read_text()
    assert "ExecStart=%h/venv/bin/qemu-lab serve" in unit and "KillMode=process" in unit
    reg = json.loads((home / ".claude.json").read_text())["mcpServers"]["qemu-lab"]
    assert reg == {"type": "stdio", "command": str(exe), "args": ["mcp-stdio", "--tenant", "auto"], "env": {}}
    assert ["systemctl", "--user", "start", "qemu-lab.service"] in calls()
    assert not any(token in a for a in actions)
    n = len(calls())
    again = Integration(cfg, exe, home=home).install()  # second run: nothing to do
    assert any("already registered" in a for a in again) and any("already running" in a for a in again)
    assert not any(c[:2] == ["mcp", "add"] for c in calls()[n:])
    assert not any("restart" in c for c in calls()[n:])


def test_http_mode_and_switch_back_to_stdio(env):
    home, cfg, exe, calls = env
    Integration(cfg, exe, home=home, mode="http").install()
    token = TokenStore(cfg.tokens_file).ensure_default()
    reg = json.loads((home / ".claude.json").read_text())["mcpServers"]["qemu-lab"]
    assert reg["url"] == "http://127.0.0.1:18765/mcp" and reg["headers"]["Authorization"] == f"Bearer {token}"
    assert Integration(cfg, exe, home=home, mode="http").status()["mcp"]["mode"] == "http"
    n = len(calls())
    actions = Integration(cfg, exe, home=home).install()  # default: switch the global registration to stdio
    assert ["mcp", "remove", "-s", "user", "qemu-lab"] in calls()[n:]
    assert any("remove previous http registration" in a for a in actions)
    assert not any(token in a for a in actions)
    st = Integration(cfg, exe, home=home).status()["mcp"]
    assert st["mode"] == "stdio" and st["up_to_date"] and "--tenant auto" in st["command"]


def test_install_reregisters_changed_url_and_restarts_changed_unit(env):
    home, cfg, exe, calls = env
    Integration(cfg, exe, home=home, mode="http").install()
    cfg.http_port = 18766
    n = len(calls())
    Integration(cfg, home / "other/qemu-lab", home=home, mode="http").install()
    new = calls()[n:]
    assert ["mcp", "remove", "-s", "user", "qemu-lab"] in new
    assert any(c[:2] == ["mcp", "add"] and "http://127.0.0.1:18766/mcp" in c for c in new)
    assert ["systemctl", "--user", "restart", "qemu-lab.service"] in new


def test_dry_run_changes_nothing(env):
    home, cfg, exe, calls = env
    actions = Integration(cfg, exe, home=home, dry_run=True).install()
    assert all(a.startswith("would ") or "not" in a or "already" in a for a in actions)
    assert not (home / ".claude").exists() and not (home / ".claude.json").exists()
    assert not cfg.tokens_file.exists()
    assert not any(c[1:2] in (["start"], ["enable"]) or c[:2] == ["mcp", "add"] for c in calls())


def test_uninstall_and_status(env):
    home, cfg, exe, calls = env
    integ = Integration(cfg, exe, home=home)
    integ.install()
    st = Integration(cfg, exe, home=home).status()
    assert st["skill"]["up_to_date"] and st["service"]["up_to_date"] and st["mcp"]["up_to_date"]
    Integration(cfg, exe, home=home).uninstall(service=True)
    assert not (home / ".claude/skills/qemu-lab").exists()
    assert "qemu-lab" not in json.loads((home / ".claude.json").read_text())["mcpServers"]
    assert ["systemctl", "--user", "disable", "qemu-lab.service"] in calls()
    assert (home / ".config/systemd/user/qemu-lab.service").exists()  # unit kept, only disabled


def test_unit_outside_home_uses_absolute_path(tmp_path):
    from pathlib import Path
    assert "ExecStart=/opt/q/bin/qemu-lab serve" in unit_text(Path("/opt/q/bin/qemu-lab"), tmp_path)
