"""qemu-lab setup planner and runner, and doctor's KVM checks (no real sudo, no real host changes)."""

import subprocess
from pathlib import Path

import pytest

from mcp_qemu_lab import doctor
from mcp_qemu_lab.doctor import Check, KvmState, kvm_checks
from mcp_qemu_lab.setup import HostFacts, Options, Refused, Setup, plan

ALL_KEYS = ("qemu", "qemu-devices", "qemu-img", "ovmf", "ovmf-secboot", "mkosi-tools", "subids", "git",
            "swtpm", "passt")
PKG = {"qemu": ("qemu",), "qemu-devices": ("qemu",), "qemu-img": ("qemu",), "ovmf": ("ovmf",),
       "ovmf-secboot": ("ovmf",), "mkosi-tools": ("mkosi",), "git": ("git",), "swtpm": ("swtpm",),
       "passt": ("passt",)}


def facts(fam="arch", kvm="ok", failing=(), images=("debian-minimal",), current=None):
    checks = {k: Check(k, k not in failing, "", key=k, packages=PKG.get(k, ())) for k in ALL_KEYS}
    return HostFacts(fam, "alice", KvmState(kvm, "kvm", 990, "alice"), checks, list(images), "/opt/bin/qemu-lab",
                     current if current is not None else {"claude": True, "claude-service": True, "pi": True})


def argvs(actions):
    return [a.argv for a in actions if a.argv]


def test_fully_set_up_host_plans_nothing():
    actions, notes = plan(facts(), Options())
    assert argvs(actions) == [] and any("already in the pool" in n for n in notes)


def test_new_host_plans_everything_in_order():
    f = facts(kvm="no-group", failing=ALL_KEYS, images=(), current={})
    actions, notes = plan(f, Options(agent="both"))
    cmds = argvs(actions)
    assert cmds[0] == ["sudo", "usermod", "-aG", "kvm", "alice"]
    assert cmds[1] == ["sudo", "pacman", "-S", "--needed", "qemu-base", "qemu-img", "edk2-ovmf", "bubblewrap",
                       "shadow", "git"]
    assert cmds[2] == ["sudo", "pacman", "-S", "--needed", "swtpm", "passt"] and actions[2].optional
    assert cmds[3][:2] == ["sudo", "usermod"] and "--add-subuids" in cmds[3]
    assert cmds[4] == ["/opt/bin/qemu-lab", "images", "build", "debian", "minimal"]
    assert cmds[5] == ["/opt/bin/qemu-lab", "integration", "install", "claude"]
    assert cmds[6] == ["/opt/bin/qemu-lab", "integration", "install", "pi"]
    w = actions[0].warning
    assert "WARNING" in w and "alice" in w and "group kvm" in w and "hardware-accelerated" in w and "log out" in w
    assert "estimate" in actions[4].info.lower() and "GB" in actions[4].info
    assert any("systemctl --user restart qemu-lab" in n for n in notes)


def test_kvm_group_comes_from_the_device():
    f = facts(kvm="no-group")
    f.kvm = KvmState("no-group", "libvirt-kvm", 36, "alice")
    assert argvs(plan(f, Options())[0])[0] == ["sudo", "usermod", "-aG", "libvirt-kvm", "alice"]


@pytest.mark.parametrize("fam,head", [("debian", ["sudo", "apt", "install"]), ("fedora", ["sudo", "dnf", "install"]),
                                      ("suse", ["sudo", "zypper", "install"])])
def test_package_manager_per_family(fam, head):
    cmd = argvs(plan(facts(fam=fam, failing=("qemu", "ovmf")), Options())[0])[0]
    assert cmd[:3] == head and len(cmd) > 3


def test_missing_kvm_is_explained_not_fixed():
    actions, _ = plan(facts(kvm="missing"), Options())
    assert argvs(actions) == [] and "BIOS/UEFI" in actions[0].info and "kvm_intel" in actions[0].info


def test_pending_group_tells_to_relogin():
    actions, notes = plan(facts(kvm="pending"), Options())
    assert argvs(actions) == [] and any("log out" in n for n in notes)


def test_images_all_and_none_and_plugin():
    acts = plan(facts(images=("debian-minimal",)), Options(images="all"))[0]
    builds = [a.argv[3:] for a in acts if a.argv and "build" in a.argv]
    assert len(builds) == 5 and ["arch", "kde"] in builds and ["debian", "minimal", "--luks"] in builds
    acts = plan(facts(images=(), failing=("mkosi-tools",)), Options(images="none"))[0]
    assert argvs(acts) == []  # no build → no build tools
    acts = plan(facts(current={}), Options(plugin=True))[0]
    assert argvs(acts) == [["/opt/bin/qemu-lab", "integration", "install", "claude", "--service-only"]]
    assert "/plugin install qemu-lab@mcp-qemu-lab" in acts[-1].info


class Recorder:
    def __init__(self, rc=0):
        self.calls, self.rc = [], rc

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, self.rc)


def new_host():
    return facts(kvm="no-group", failing=("qemu", "ovmf"), images=(), current={})


def test_dry_run_executes_nothing_and_needs_no_tty():
    rec, out = Recorder(), []
    s = Setup(Options(dry_run=True), runner=rec, ask=lambda _: pytest.fail("asked"), out=out.append,
              isatty=lambda: False)
    actions, notes = s.run(new_host())
    s.summary(actions, notes)
    text = "\n".join(out)
    assert rec.calls == [] and "$ sudo usermod -aG kvm alice" in text and "dry run" in text
    assert "WARNING" in text and "planned: 4 command(s)" in text


def test_refuses_without_tty_and_without_yes():
    rec = Recorder()
    with pytest.raises(Refused, match="not a terminal"):
        Setup(Options(), runner=rec, isatty=lambda: False, out=lambda _: None).run(new_host())
    assert rec.calls == []


def test_sudo_only_after_yes():
    rec, answers = Recorder(), iter(["", "n", "y", "yes"])
    s = Setup(Options(), runner=rec, ask=lambda _: next(answers), out=lambda _: None, isatty=lambda: True)
    actions, notes = s.run(new_host())
    # 4 commands: usermod (Enter = no), packages (n), build (y), integration (yes)
    assert rec.calls == [["/opt/bin/qemu-lab", "images", "build", "debian", "minimal"],
                         ["/opt/bin/qemu-lab", "integration", "install", "claude"]]
    assert not any(c[0] == "sudo" for c in rec.calls) and len(s.skipped) == 2


def test_yes_runs_everything_and_reports_relogin():
    rec, out = Recorder(), []
    s = Setup(Options(yes=True), runner=rec, ask=lambda _: pytest.fail("asked"), out=out.append,
              isatty=lambda: False)
    actions, notes = s.run(new_host())
    s.summary(actions, notes)
    assert rec.calls[0] == ["sudo", "usermod", "-aG", "kvm", "alice"] and len(rec.calls) == 4
    assert "NEXT: log out" in "\n".join(out) and "newgrp" in "\n".join(out)


def test_failed_command_is_reported():
    s = Setup(Options(yes=True), runner=Recorder(rc=1), out=lambda _: None)
    s.run(facts(failing=("qemu",)))
    assert s.failed == ["install host packages (qemu)"]


# ---- doctor KVM checks ----------------------------------------------------------------------------

def test_kvm_checks_states(monkeypatch):
    fix = {c.key: c for c in kvm_checks(KvmState("no-group", "kvm", 990, "alice"), None)}
    assert fix["kvm-group"].fix.startswith("sudo usermod -aG kvm alice")
    pend = kvm_checks(KvmState("pending", "kvm", 990, "alice"), None)[0]
    assert pend.key == "kvm-relogin" and "log out" in pend.fix and "newgrp kvm" in pend.fix
    miss = kvm_checks(KvmState("missing", user="alice"), None)[0]
    assert not miss.ok and "BIOS/UEFI" in miss.fix


def test_service_without_kvm_group(monkeypatch, tmp_path):
    monkeypatch.setattr(doctor, "process_has_group", lambda pid, gid: False)
    dev = tmp_path / "kvm"
    dev.write_text("")
    dev.chmod(0o660)
    real = Path

    def fake_path(p, *a):
        return dev if p == "/dev/kvm" else real(p, *a)
    monkeypatch.setattr(doctor, "Path", fake_path)
    checks = {c.key: c for c in kvm_checks(KvmState("ok", "kvm", 990, "alice"), 4242)}
    svc = checks["service-kvm"]
    assert not svc.ok and "4242" in svc.detail and "systemctl --user restart qemu-lab" in svc.fix
    monkeypatch.setattr(doctor, "process_has_group", lambda pid, gid: True)
    assert {c.key: c for c in kvm_checks(KvmState("ok", "kvm", 990, "alice"), 4242)}["service-kvm"].ok


def test_report_mentions_setup(capsys):
    doctor.report(None, [Check("QEMU", False, "missing", "sudo pacman -S qemu-base", key="qemu")])
    out = capsys.readouterr().out
    assert "fix: sudo pacman -S qemu-base" in out and "qemu-lab setup" in out


def test_path_not_found_offers_ensurepath_only_as_convenience(monkeypatch):
    f = facts()
    f.exe = str(Path.home() / ".local" / "bin" / "qemu-lab")
    f.pipx = True
    f.checks["path"] = Check("qemu-lab on PATH", False, "", "qemu-lab integration install claude --service-only",
                             key="path")
    actions, notes = plan(f, Options())
    ens = [a for a in actions if a.argv == ["pipx", "ensurepath"]]
    assert ens and ens[0].optional and any("records its path" in n for n in notes)
