"""Release artefacts: committed skill copies, pi integration, firmware discovery, image build helpers."""

import json
import os
import stat
from pathlib import Path

import pytest

from mcp_qemu_lab import __version__, firmware, imagebuild
from mcp_qemu_lab.config import Config
from mcp_qemu_lab.doctor import distro_family
from mcp_qemu_lab.integration import PiIntegration
from mcp_qemu_lab.skill import DESCRIPTION, generate

ROOT = Path(__file__).resolve().parent.parent
REGEN = "regenerate: qemu-lab skill --agent {a} > {p}"


@pytest.mark.parametrize("agent,path", [("claude", "plugins/qemu-lab/skills/qemu-lab/SKILL.md"),
                                        ("pi", "pi/skills/qemu-lab/SKILL.md")])
def test_committed_skill_copies_are_current(agent, path):
    assert (ROOT / path).read_text() == generate(agent), REGEN.format(a=agent, p=path)


def test_pi_skill_is_agent_neutral_and_within_spec():
    pi = generate("pi")
    assert "Claude" not in pi and "CLAUDE_PLUGIN_ROOT" not in pi and "/reload" in pi
    assert len(DESCRIPTION) <= 1024 and "\n" not in DESCRIPTION


def test_versions_agree():
    assert json.loads((ROOT / "package.json").read_text())["version"] == __version__
    assert json.loads((ROOT / "plugins/qemu-lab/.claude-plugin/plugin.json").read_text())["version"] == __version__
    server = json.loads((ROOT / "server.json").read_text())
    assert server["version"] == __version__ and server["packages"][0]["version"] == __version__


def test_pi_install_merges_mcp_json_and_keeps_other_servers(tmp_path):
    home = tmp_path / "home"
    mcp = home / ".pi/agent/mcp.json"
    mcp.parent.mkdir(parents=True)
    mcp.write_text('{"mcpServers": {"other": {"command": "x"}}, "keep": 1}')
    cfg = Config(pool_dir=tmp_path / "pool", state_dir=tmp_path / "state", config_dir=home / ".cfg")
    exe = home / "bin/qemu-lab"
    PiIntegration(cfg, exe, home=home).install(service=False)
    data = json.loads(mcp.read_text())
    assert data["keep"] == 1 and data["mcpServers"]["other"] == {"command": "x"}
    entry = data["mcpServers"]["qemu-lab"]
    assert entry["command"] == str(exe) and entry["args"] == ["mcp-stdio", "--tenant", "auto"]
    assert entry["exposure"] == "direct" and entry["timeout"] == 120
    assert json.loads((mcp.parent / "mcp.json.bak").read_text())["mcpServers"] == {"other": {"command": "x"}}
    assert (home / ".pi/agent/skills/qemu-lab/SKILL.md").read_text() == generate("pi")
    again = PiIntegration(cfg, exe, home=home).install(service=False)
    assert any("already in" in a for a in again)
    st = PiIntegration(cfg, exe, home=home).status()
    assert st["skill"]["up_to_date"] and st["mcp"]["up_to_date"]
    PiIntegration(cfg, exe, home=home).uninstall()
    data = json.loads(mcp.read_text())
    assert "qemu-lab" not in data["mcpServers"] and "other" in data["mcpServers"]
    assert not (home / ".pi/agent/skills/qemu-lab").exists()


def test_firmware_descriptor_parsing(tmp_path, monkeypatch):
    code, nv, sb = (tmp_path / n for n in ("CODE.fd", "VARS.fd", "SB.fd"))
    for f in (code, nv, sb):
        f.write_bytes(b"x")
    d = tmp_path / "fw"
    d.mkdir()

    def desc(exe, feats):
        return {"interface-types": ["uefi"], "mapping": {"device": "flash", "executable": {"filename": str(exe),
                "format": "raw"}, "nvram-template": {"filename": str(nv), "format": "raw"}},
                "targets": [{"architecture": "x86_64", "machines": ["pc-q35-*"]}], "features": feats}
    (d / "50-secure.json").write_text(json.dumps(desc(sb, ["secure-boot", "requires-smm"])))
    (d / "60-plain.json").write_text(json.dumps(desc(code, ["acpi-s3"])))
    (d / "40-qcow2.json").write_text(json.dumps({**desc(code, []), "mapping": {"device": "flash",
                                     "executable": {"filename": str(code), "format": "qcow2"}}}))
    monkeypatch.setattr(firmware, "DESCRIPTOR_DIRS", (d,))
    firmware.discover.cache_clear()
    try:
        fw = firmware.discover()
        assert (fw.code, fw.vars, fw.secboot_code, fw.source) == (str(code), str(nv), str(sb), "descriptor")
    finally:
        firmware.discover.cache_clear()


def test_distro_family():
    assert distro_family('ID=arch\n') == "arch"
    assert distro_family('ID=ubuntu\nID_LIKE=debian\n') == "debian"
    assert distro_family('ID="fedora"\n') == "fedora"
    assert distro_family('ID=rocky\nID_LIKE="rhel centos fedora"\n') == "fedora"


def test_manifest_matches_build_sh_contract():
    m = imagebuild.manifest("debian-minimal-luks", "debian", "minimal", True, "20261221-1200", "pw")
    assert m["memory_mb"] == 2048 and m["luks_passphrase"] == "pw" and m["display"] is False
    k = imagebuild.manifest("arch-kde", "arch", "kde", False, "v", None)
    assert k["memory_mb"] == 4096 and k["display"] is True and k["luks_passphrase"] is None


def test_prepare_workdir_copies_recipes_with_modes(tmp_path, monkeypatch):
    src = tmp_path / "site-packages" / "recipes"
    (src / "mkosi.conf.d").mkdir(parents=True)
    (src / "build.sh").write_text("#!/bin/sh\n")
    (src / "luks-passphrase").write_text("pw\n")
    (src / "mkosi.conf.d/10-x.conf").write_text("[Match]\n")
    (src / "__init__.py").write_text("")
    monkeypatch.setattr(imagebuild, "recipes_source", lambda: src)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    work = imagebuild.prepare_workdir(log=lambda *_: None)
    assert work == tmp_path / "data/mcp-qemu-lab/images"
    assert stat.S_IMODE((work / "luks-passphrase").stat().st_mode) == 0o600
    assert os.access(work / "build.sh", os.X_OK) and (work / "mkosi.conf.d/10-x.conf").exists()
    assert not (work / "__init__.py").exists()


def test_packaged_recipes_are_complete():
    src = imagebuild.recipes_source()
    for rel in ("mkosi.conf", "build.sh", "luks-passphrase", "mkosi.finalize", "mkosi.profiles/kde",
                "mkosi.profiles/luks", "repart/luks", "repart/plain", "mkosi.extra"):
        assert (src / rel).exists(), rel
