"""Real VMs: LUKS in labtest (auto + manual via serial steps), Secure Boot modes, TPM, `qemu-lab cp`.

pytest -m integration -s tests/test_boot_features_integration.py
"""

from __future__ import annotations

import json
import shutil

import pytest

from mcp_qemu_lab.labtest.results import validate_record

from test_labtest_integration import POOL, REPO, Daemon, qemu_pids  # noqa: F401 (fixture helpers)

pytestmark = pytest.mark.integration
LABTEST = REPO / "tests" / "labtest"
EFIVAR = "/sys/firmware/efi/efivars/{}-8be4df61-93ca-11d2-aa0d-00e098032b8c"


@pytest.fixture
def daemon(tmp_path):
    d = Daemon(tmp_path)
    d.start()
    yield d
    d.stop()
    assert qemu_pids(d.state) == []


def need(*images):
    missing = [i for i in images if not (POOL / f"{i}.qcow2").exists()]
    if missing:
        pytest.skip(f"images missing: {missing}")


def run_def(d: Daemon, name: str, tmp_path, expect_rc=0) -> dict:
    out = tmp_path / f"out-{name}"
    r = d.cli("test", "run", str(LABTEST / f"{name}.yaml"), "--dest", str(out))
    print(r.stdout[-2500:], r.stderr[-800:])
    assert r.returncode == expect_rc, r.stdout + r.stderr
    rec = json.loads((out / "record.json").read_text())
    validate_record(rec)
    for f in out.rglob("*"):
        if f.is_file():
            assert b"qemu-lab-luks" not in f.read_bytes(), f  # the passphrase never reaches reports
    return rec


def test_luks_auto_and_setup_mode(daemon, tmp_path):
    need("debian-minimal-luks", "arch-minimal-luks")
    rec = run_def(daemon, "luks-auto", tmp_path)
    assert rec["summary"]["fail"] == 0 and rec["summary"]["pass"] == 11
    vms = {v["id"]: v for v in rec["vms"]}
    assert vms["deb"]["luks"] == "auto" and vms["arch"]["secure_boot"] == "setup-mode"


def test_luks_manual_with_serial_steps(daemon, tmp_path):
    need("debian-minimal-luks")
    rec = run_def(daemon, "luks-manual", tmp_path)
    ids = {r["id"]: r["status"] for r in rec["results"]}
    assert ids["serial/reboot/nobody-answers"] == "pass" and ids["serial/reboot/login-prompt"] == "pass"
    assert rec["vms"][0]["luks"] == "manual"


def test_tpm_labtest(daemon, tmp_path):
    need("debian-minimal")
    if not shutil.which("swtpm"):
        r = daemon.cli("test", "validate", str(LABTEST / "tpm.yaml"))
        assert r.returncode == 64 and "swtpm is not installed" in r.stderr, r.stderr
        pytest.skip("swtpm not installed (validation error checked)")
    rec = run_def(daemon, "tpm", tmp_path)
    assert rec["vms"][0]["tpm"] is True


async def wait_serial(client, vm: str, regex: str, timeout: float) -> dict:
    return await client.call("serial_expect", vm=vm, regex=regex, timeout_s=timeout, cursor=0)


async def test_secure_boot_modes_and_cp(daemon, tmp_path):
    need("debian-minimal")
    c = daemon.client()
    host = await c.call("host_info")
    assert host["secure_boot_modes"]["setup-mode"] and host["http"] == "disabled"
    v = await c.call("vm_create", image="debian-minimal", name="sb-setup", network="none",
                     secure_boot="setup-mode", wait_for_agent=True)
    assert v["secure_boot_mode"] == "setup-mode"
    r = await c.call("guest_exec", vm="sb-setup", timeout_s=30, command="for v in SecureBoot SetupMode; do "
                     f"od -An -t u1 -j4 -N1 {EFIVAR.format('$v')}; done")
    assert r["stdout"].split() == ["0", "1"], r
    # qemu-lab cp both ways (CLI, binary)
    blob = tmp_path / "blob.bin"
    blob.write_bytes(bytes(range(256)) * 1000)
    up = daemon.cli("cp", str(blob), "sb-setup:/opt/x/blob.bin", "-p", "--mode", "0600", "--owner", "user")
    assert up.returncode == 0, up.stderr
    r = await c.call("guest_exec", vm="sb-setup", timeout_s=30, command="stat -c '%a %U %s' /opt/x/blob.bin")
    assert r["stdout"].split() == ["600", "tester", "256000"]
    down = daemon.cli("cp", "sb-setup:/opt/x/blob.bin", str(tmp_path / "back.bin"))
    assert down.returncode == 0 and (tmp_path / "back.bin").read_bytes() == blob.read_bytes()
    await c.call("vm_destroy", vm="sb-setup")


SB_CHECK = (f"od -An -t u1 -j4 -N1 {EFIVAR.format('SecureBoot')} | tr -d ' '; "
            "bootctl status 2>/dev/null | grep -m1 'Secure Boot:'")


@pytest.mark.parametrize("image", ["debian-minimal", "arch-minimal", "debian-minimal-luks"])
async def test_secure_boot_enforcing_boots_signed_images(daemon, image):
    need(image)
    c = daemon.client()
    host = await c.call("host_info")
    if not host["secure_boot_modes"]["enforcing"]:
        pytest.skip("virt-fw-vars (virt-firmware) not installed")
    if image not in host["secure_boot_signed_images"]:
        pytest.skip(f"{image} in the pool is not signed for Secure Boot (rebuild the images)")
    v = await c.call("vm_create", image=image, name="sb", network="none", secure_boot="enforcing",
                     luks_autounlock=image.endswith("-luks"), wait_for_agent=True, agent_timeout_s=300)
    assert v["secure_boot_mode"] == "microsoft" and v["boot_state"] == "agent_ready", v
    r = await c.call("guest_exec", vm="sb", timeout_s=30, command=SB_CHECK)
    print(image, r["stdout"].strip().replace("\n", " | "))
    lines = r["stdout"].splitlines()
    assert lines[0].strip() == "1" and "Secure Boot: enabled" in lines[1], r
    await c.call("vm_destroy", vm="sb")


async def test_secure_boot_enforcing_refuses_unsigned_images(daemon, tmp_path):
    need("debian-minimal-native")
    c = daemon.client()
    with pytest.raises(Exception, match="not signed for Secure Boot"):
        await c.call("vm_create", image="debian-minimal-native", name="sbn", network="none", secure_boot="enforcing")
    d = tmp_path / "proj"
    d.mkdir()
    (d / "t.yaml").write_text("apiVersion: labtest/v1\nname: t\nvms:\n"
                              "  - {id: a, image: debian-minimal-native, secure_boot: microsoft}\n")
    r = daemon.cli("test", "validate", str(d / "t.yaml"))
    assert r.returncode == 64 and "not signed for Secure Boot" in r.stderr, r.stderr


def test_secureboot_tpm_labtest(daemon, tmp_path):
    need("debian-minimal-luks")
    if not shutil.which("swtpm") or not shutil.which("virt-fw-vars"):
        pytest.skip("needs swtpm and virt-fw-vars")
    rec = run_def(daemon, "secureboot-tpm", tmp_path)
    assert rec["summary"]["fail"] == 0 and rec["vms"][0]["secure_boot"] == "enforcing"
