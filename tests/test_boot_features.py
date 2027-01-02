"""Round-12 features without VMs: TPM/LUKS/secure-boot definitions, serial steps, LUKS prompt detection,
TPM state seeding, Microsoft vars, `qemu-lab cp` parsing, doctor PATH/HTTP checks, the plugin launcher."""

import io
import json
import socket
import stat
import subprocess
import sys
import tarfile
import types
from pathlib import Path

import pytest

from mcp_qemu_lab import doctor, firmware
from mcp_qemu_lab.cli import parse_cp
from mcp_qemu_lab.labtest.definition import validate
from mcp_qemu_lab.labtest.engine import Engine, Limits, Run
from mcp_qemu_lab.labtest.yamlload import load_yaml
from mcp_qemu_lab.qemu import VMSpec, build_cmdline
from mcp_qemu_lab.serial import ExpectResult
from mcp_qemu_lab.store import Store
from mcp_qemu_lab.vm import VM, VMError

REPO = Path(__file__).resolve().parent.parent
HOST = {"tpm": True, "secure_boot_modes": {"off": True, "setup-mode": True, "microsoft": False}}
BASE = """apiVersion: labtest/v1
name: t
vms:
  - {id: box, image: debian-minimal-luks, tpm: true, luks: manual, secure_boot: setup-mode}
"""


def errs(text, host=HOST):
    d, lines = load_yaml(text)
    return validate(d, lines, host=host)


def test_boot_chain_fields_validate():
    assert errs(BASE) == []
    e = errs(BASE, host={"tpm": False, "secure_boot_modes": HOST["secure_boot_modes"]})
    assert e[0]["pointer"] == "/vms/0/tpm" and "qemu-lab setup" in e[0]["message"] and e[0]["line"] == 4
    e = errs(BASE.replace("setup-mode", "microsoft"))
    assert e[0]["pointer"] == "/vms/0/secure_boot" and "not available" in e[0]["message"]
    assert errs(BASE.replace("luks: manual", "luks: maybe"))  # enum
    assert errs(BASE, host=None) == []  # daemon not reachable: host checks skipped


def test_tpm_state_artifact_rules():
    ok = BASE.replace("tpm: true,", "tpm: true, tpm_state: st,") + "artifacts:\n  - {id: st, from: state.tar}\n"
    assert errs(ok) == []
    assert "no `to`" in errs(BASE + "artifacts:\n  - {id: st, from: state.tar}\n")[0]["message"]
    assert "fresh or the id" in errs(BASE.replace("tpm: true,", "tpm: true, tpm_state: nope,"))[0]["message"]
    assert "needs tpm" in errs(BASE.replace("tpm: true,", "tpm_state: fresh,"))[0]["message"]


SERIAL = BASE + """setup:
  - {id: p, serial_expect: {vm: box, regex: 'passphrase for', from: run-start, timeout: 3m}}
  - {id: w, serial_write: {vm: box, text: "${vm.box.luks.passphrase}", secret: true}}
suites:
  - id: s
    scenarios:
      - id: c
        steps:
          - {id: t, exec: {vm: box, run: "true"}}
          - {id: a, serial_expect: {vm: box, regex: 'x', absent: true, from: t}}
"""


def test_serial_steps_validate():
    assert errs(SERIAL) == []
    for bad, needle in (("from: t}", "from: later}"), ("regex: 'x'", "regex: '(x'"), ("vm: box, regex: 'x'",
                                                                                     "vm: other, regex: 'x'")):
        e = errs(SERIAL.replace(bad, needle))
        assert e, needle
    assert any("earlier step" in x["message"] for x in errs(SERIAL.replace("from: t}", "from: later}")))
    assert any("invalid regex" in x["message"] for x in errs(SERIAL.replace("regex: 'x'", "regex: '(x'")))


class SerialVM:
    """Fake VM: serial_expect over a scripted log, serial_write recorder."""

    def __init__(self, log: bytes):
        self.log, self.writes = log, []
        self.serial_log = types.SimpleNamespace(size=lambda: len(self.log))

    async def serial_expect(self, regex, timeout, cursor):
        import re
        m = re.compile(regex.encode(), re.M).search(self.log, cursor)
        if m:
            return ExpectResult(True, m.end(), m.group(0).decode())
        return ExpectResult(False, len(self.log), before=self.log[cursor:].decode())

    async def serial_write(self, data):
        self.writes.append(data)
        return len(self.log)


def engine_run(tmp_path, text, vm):
    defn, _ = load_yaml(text)
    eng = Engine(types.SimpleNamespace(cfg=types.SimpleNamespace(max_file_transfer_mb=64)), None, Limits())

    async def noop(*a, **k):
        return None
    eng._event = noop
    eng._persist = lambda run: None
    run = Run("ab12cd34", "t", defn, tmp_path, {}, None, False, False, {}, None, "0" * 64, None)
    run.vms = {"box": vm}
    run.facts = {"box": {"id": "box", "luks.passphrase": "pw-secret", "vars": {}}}
    run.serial_pos = {"box": 0}
    return eng, run


async def test_serial_expect_cursor_absent_and_secret_write(tmp_path):
    vm = SerialVM(b"boot\nPlease enter passphrase for disk root:\nmore\nPlease enter passphrase for disk root:\n")
    eng, run = engine_run(tmp_path, SERIAL, vm)
    ctx = eng._ctx(run)
    starts, caps = {}, {}
    steps = {s["id"]: s for s in run.defn["setup"]}
    assert await eng._step(run, steps["p"], "setup/p", ctx, starts, caps, "setup")
    first = run.serial_pos["box"]
    assert 0 < first < len(vm.log)
    again = {"id": "q", "serial_expect": {"vm": "box", "regex": "passphrase for"}}
    assert await eng._step(run, again, "q", ctx, starts, caps, "scenario")
    assert run.serial_pos["box"] > first  # continued after the previous match
    gone = {"id": "g", "serial_expect": {"vm": "box", "regex": "passphrase for", "timeout": "1s"}}
    assert not await eng._step(run, gone, "g", ctx, starts, caps, "scenario")  # nothing after the 2nd match
    absent = {"id": "n", "serial_expect": {"vm": "box", "regex": "passphrase for", "absent": True,
                                           "timeout": "1s", "from": "run-start"}}
    assert not await eng._step(run, absent, "n", ctx, starts, caps, "scenario")
    absent["serial_expect"]["regex"] = "kernel panic"
    assert await eng._step(run, absent, "n2", ctx, starts, caps, "scenario")
    assert await eng._step(run, steps["w"], "setup/w", ctx, starts, caps, "setup")
    assert vm.writes == [b"pw-secret\r"] and "pw-secret" in run.secrets
    statuses = {r["id"]: (r["status"], r["kind"]) for r in run.results}
    assert statuses["g"] == ("fail", "serial_expect") and statuses["n2"] == ("pass", "serial_expect")
    assert statuses["setup/w"] == ("pass", "serial_write")


def make_vm(tmp_path, luks=True):
    store = Store(tmp_path)
    spec = VMSpec(vm_id="v1", dir=str(tmp_path / "v1"), tpm=True)
    (tmp_path / "v1").mkdir()
    meta = {"id": "v1", "name": "v", "tenant": "t", "spec": spec.to_dict(), "expires_at": 0,
            "manifest": {"luks": luks, "luks_passphrase": "pw"}}
    return VM(meta, store)


def test_luks_prompt_pending(tmp_path):
    vm = make_vm(tmp_path)
    log = tmp_path / "v1" / "serial.log"
    log.write_bytes(b"[  2.1] systemd\nPlease enter passphrase for disk root (luks-1):")
    assert vm.luks_prompt_pending()
    vm.last_write_end = log.stat().st_size  # answered
    assert not vm.luks_prompt_pending()
    log.write_bytes(log.read_bytes() + b"\nWrong. Please enter passphrase for disk root (luks-1):")
    assert vm.luks_prompt_pending()  # re-prompted after our answer
    vm.agent_ready.set()
    assert not vm.luks_prompt_pending()
    (tmp_path / "plain").mkdir()
    assert not make_vm(tmp_path / "plain", luks=False).luks_prompt_pending()


def tar_of(files: dict) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def test_install_tpm_state(tmp_path):
    vm = make_vm(tmp_path)
    vm.install_tpm_state(tar_of({"state/tpm2-00.permall": b"abc"}))
    f = tmp_path / "v1" / "tpm" / "tpm2-00.permall"
    assert f.read_bytes() == b"abc" and stat.S_IMODE(f.stat().st_mode) == 0o600
    for bad in (tar_of({"dir/.hidden": b"x"}), b"not a tar", tar_of({})):
        with pytest.raises(VMError):
            vm.install_tpm_state(bad)


def test_secure_boot_cmdline_and_tpm():
    argv = build_cmdline(VMSpec(vm_id="a", dir="/d", secure_boot=True, tpm=True, ovmf_code="/c.fd"))
    joined = " ".join(argv)
    assert "smm=on" in joined and "cfi.pflash01,property=secure,value=on" in joined and "tpm-crb" in joined


def test_microsoft_vars(tmp_path, monkeypatch):
    plain = tmp_path / "VARS.fd"
    plain.write_bytes(b"plain")
    monkeypatch.setattr(firmware, "enrolled_vars_shipped", lambda: None)
    monkeypatch.setattr(firmware, "virt_fw_vars", lambda: None)
    with pytest.raises(firmware.FirmwareError, match="virt-firmware"):
        firmware.microsoft_vars(plain, tmp_path / "cache")
    tool = tmp_path / "virt-fw-vars"
    tool.write_text('#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done\necho enrolled > "$out"\n')
    tool.chmod(0o755)
    monkeypatch.setattr(firmware, "virt_fw_vars", lambda: str(tool))
    out = firmware.microsoft_vars(plain, tmp_path / "cache")
    assert out.read_text() == "enrolled\n" and firmware.microsoft_vars(plain, tmp_path / "cache") == out
    monkeypatch.setattr(firmware, "enrolled_vars_shipped", lambda: "/usr/share/OVMF/OVMF_VARS_4M.ms.fd")
    assert str(firmware.microsoft_vars(plain, tmp_path / "cache")).endswith("ms.fd")


def test_parse_cp():
    assert parse_cp("a.deb", "box:/tmp/") == ("up", "box", "/tmp/", "a.deb")
    assert parse_cp("box:/var/log/x", ".") == ("down", "box", "/var/log/x", ".")
    for a, b in (("a", "b"), ("box:/x", "vm2:/y"), ("box:rel", "a")):
        with pytest.raises(ValueError):
            parse_cp(a, b)


def test_version_flag():
    from mcp_qemu_lab import __version__
    # The interpreter running the tests has the package installed (CI has no .venv in the repo).
    r = subprocess.run([sys.executable, "-m", "mcp_qemu_lab.cli", "--version"], capture_output=True, text=True)
    assert r.stdout.strip() == f"qemu-lab {__version__}"


def test_path_check(tmp_path):
    exe = tmp_path / "bin" / "qemu-lab"
    assert doctor.path_check(exe, True, tmp_path / "rec").ok
    c = doctor.path_check(exe, False, tmp_path / "rec")
    assert not c.ok and "--service-only" in c.fix and "QEMU_LAB_BIN" in c.fix
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (tmp_path / "rec").write_text(f"{exe}\n")
    c = doctor.path_check(exe, False, tmp_path / "rec")
    assert c.ok and "launcher finds it" in c.detail


def test_http_check_reports_foreign_listener(tmp_path):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen()
    port = s.getsockname()[1]
    try:
        cfg = types.SimpleNamespace(http_enabled=True, http_port=port, api_socket=tmp_path / "none.sock",
                                    config_dir=tmp_path)
        c = doctor.http_check(cfg)
        assert not c.ok and f"port {port} is held by" in c.detail and "http_port" in c.fix
    finally:
        s.close()
    assert doctor.http_check(types.SimpleNamespace(http_enabled=False)).detail.startswith("disabled")


LAUNCHER = REPO / "plugins" / "qemu-lab" / "scripts"


def test_launcher_first_script_is_directory_compliant():
    text = (LAUNCHER / "qemu-lab-mcp").read_text()
    body = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
    assert body.strip() == 'exec sh "${CLAUDE_PLUGIN_ROOT}/scripts/find-qemu-lab"'
    for word in ("npx", "uvx", "pipx", "bun", "~", "`", "$(", "*", "<<"):
        assert word not in text, word


def test_launcher_lookup_order(tmp_path):
    home = tmp_path / "home"
    fake = tmp_path / "rec-bin" / "qemu-lab"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\necho \"recorded $*\"\n")
    fake.chmod(0o755)
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/bin", "HOME": str(home), "CLAUDE_PLUGIN_ROOT": str(LAUNCHER.parent)}

    def run(**extra):
        return subprocess.run(["sh", str(LAUNCHER / "qemu-lab-mcp")], env={**env, **extra}, capture_output=True,
                              text=True)
    r = run()
    assert r.returncode == 127 and r.stderr.strip().startswith("qemu-lab not found") and "QEMU_LAB_BIN" in r.stderr
    (home / ".config" / "mcp-qemu-lab").mkdir(parents=True)
    (home / ".config" / "mcp-qemu-lab" / "qemu-lab-path").write_text(f"{fake}\n")
    assert run().stdout.strip() == "recorded mcp-stdio --tenant auto"
    pipx = home / ".local/share/pipx/venvs/mcp-qemu-lab/bin/qemu-lab"
    pipx.parent.mkdir(parents=True)
    pipx.write_text("#!/bin/sh\necho pipx\n")
    pipx.chmod(0o755)
    (home / ".config" / "mcp-qemu-lab" / "qemu-lab-path").unlink()
    assert run().stdout.strip() == "pipx"
    other = tmp_path / "explicit"
    other.write_text("#!/bin/sh\necho explicit\n")
    other.chmod(0o755)
    assert run(QEMU_LAB_BIN=str(other)).stdout.strip() == "explicit"


def test_integration_records_exe(tmp_path, monkeypatch):
    from mcp_qemu_lab.config import Config
    from mcp_qemu_lab.integration import Integration
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("PATH", "/nonexistent")  # no systemctl / claude: nothing real is touched
    home = tmp_path / "home"
    cfg = Config(pool_dir=tmp_path / "p", state_dir=tmp_path / "s", config_dir=home / ".config/mcp-qemu-lab")
    exe = tmp_path / "venv/bin/qemu-lab"
    Integration(cfg, exe, home=home).install(service_only=True)
    rec = home / ".config/mcp-qemu-lab/qemu-lab-path"
    assert rec.read_text() == f"{exe}\n" and stat.S_IMODE(rec.stat().st_mode) == 0o644
    Integration(cfg, exe, home=home).uninstall()
    assert not rec.exists()


def test_json_schemas_load():
    for f in ("labtest-v1.schema.json", "labtest-run-v1.schema.json"):
        json.loads((REPO / "mcp_qemu_lab/labtest" / f).read_text())


PEM = "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----\n"


def test_enforcing_vars_add_image_cert_and_cache_per_cert(tmp_path, monkeypatch):
    plain = tmp_path / "VARS.fd"
    plain.write_bytes(b"plain")
    log = tmp_path / "calls"
    tool = tmp_path / "virt-fw-vars"
    tool.write_text(f'#!/bin/sh\necho "$@" >> {log}\nwhile [ $# -gt 0 ]; do case $1 in -o) out=$2;; '
                    '--add-db) cert=$3;; esac; shift; done\ncat "$cert" > "$out"\n')
    tool.chmod(0o755)
    monkeypatch.setattr(firmware, "virt_fw_vars", lambda: str(tool))
    monkeypatch.setattr(firmware, "enrolled_vars_shipped", lambda: "/shipped/ms.fd")  # ignored with a cert
    a = firmware.microsoft_vars(plain, tmp_path / "cache", PEM)
    assert a.read_text() == PEM and a.name.startswith("OVMF_VARS.enforcing.")
    args = log.read_text().split()
    assert "--enroll-microsoft" in args and "--secure-boot" in args
    assert args[args.index("--add-db") + 1] == firmware.QEMU_LAB_DB_OWNER
    assert firmware.microsoft_vars(plain, tmp_path / "cache", PEM) == a  # cached
    assert len(log.read_text().splitlines()) == 1
    b = firmware.microsoft_vars(plain, tmp_path / "cache", PEM.replace("fake", "other"))
    assert b != a and not list((tmp_path / "cache").glob(".cert*"))  # temp cert removed
    with pytest.raises(firmware.FirmwareError, match="PEM"):
        firmware.microsoft_vars(plain, tmp_path / "cache", "garbage")
    assert str(firmware.microsoft_vars(plain, tmp_path / "cache")) == "/shipped/ms.fd"  # no cert: fallback


def test_enforcing_refused_for_unsigned_images_in_labtest():
    host = {**HOST, "secure_boot_modes": {**HOST["secure_boot_modes"], "microsoft": True, "enforcing": True},
            "secure_boot_signed_images": ["debian-minimal"]}
    text = "apiVersion: labtest/v1\nname: t\nvms:\n  - {id: a, image: %s, secure_boot: enforcing}\n"
    d, lines = load_yaml(text % "debian-minimal-native")
    e = validate(d, lines, images=["debian-minimal", "debian-minimal-native"], host=host)
    assert e[0]["pointer"] == "/vms/0/secure_boot" and "not signed for Secure Boot" in e[0]["message"]
    d, lines = load_yaml(text % "debian-minimal")
    assert validate(d, lines, images=["debian-minimal"], host=host) == []
    assert firmware.canonical_secure_boot("enforcing") == "microsoft"


async def test_manager_refuses_enforcing_for_unsigned(tmp_path):
    from mcp_qemu_lab.config import Config
    from mcp_qemu_lab.manager import Manager
    pool = tmp_path / "pool"
    pool.mkdir()
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(pool / "img.qcow2"), "64M"], check=True)
    (pool / "img.json").write_text(json.dumps({"name": "img", "distro": "debian", "role": "minimal",
                                               "firmware": "uefi", "qga": True}))
    code = tmp_path / "code.fd"
    code.write_bytes(b"x")
    m = Manager(Config(pool_dir=pool, state_dir=tmp_path / "s", config_dir=tmp_path / "c", ovmf_code_secboot=code,
                       min_free_disk_mb=0))
    with pytest.raises(VMError, match="img is not signed for Secure Boot"):
        await m.create("t", "img", secure_boot="enforcing")
    assert m.pool.get("img").summary()["secure_boot_signed"] is False
