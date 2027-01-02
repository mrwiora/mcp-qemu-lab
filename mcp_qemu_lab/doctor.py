"""`qemu-lab doctor`: check host prerequisites and print distribution-specific fixes.

The checks are also the input of `qemu-lab setup` (setup.py), which turns failing ones into commands.
"""

from __future__ import annotations

import grp
import os
import pwd
import shutil
import stat
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from .firmware import discover

PACKAGES = {  # package names per distribution family
    "qemu": {"arch": "qemu-base qemu-img", "debian": "qemu-system-x86 qemu-utils", "fedora": "qemu-kvm qemu-img",
             "suse": "qemu-x86 qemu-tools"},
    "ovmf": {"arch": "edk2-ovmf", "debian": "ovmf", "fedora": "edk2-ovmf", "suse": "qemu-ovmf-x86_64"},
    "mkosi": {"arch": "bubblewrap shadow", "debian": "bubblewrap uidmap", "fedora": "bubblewrap shadow-utils",
              "suse": "bubblewrap shadow"},
    "git": {"arch": "git", "debian": "git", "fedora": "git", "suse": "git"},
    "swtpm": {"arch": "swtpm", "debian": "swtpm", "fedora": "swtpm", "suse": "swtpm"},
    "passt": {"arch": "passt", "debian": "passt", "fedora": "passt", "suse": "passt"},
    "virtio-vga": {"arch": "qemu-hw-display-virtio-vga", "debian": "qemu-system-x86",
                   "fedora": "qemu-device-display-virtio-vga", "suse": "qemu-hw-display-virtio-vga"},
}
INSTALL = {"arch": ["pacman", "-S", "--needed"], "debian": ["apt", "install"], "fedora": ["dnf", "install"],
           "suse": ["zypper", "install"]}
REQUIRED_DEVICES = ("VGA", "virtio-blk-pci", "virtio-net-pci", "qemu-xhci", "usb-tablet", "usb-kbd",
                    "virtio-serial-pci", "virtio-rng-pci")
SETUP_HINT = "guided fix: qemu-lab setup   (qemu-lab setup --dry-run only shows the commands)"
RELOGIN = ("log out of every session and back in (or reboot): group changes only reach new logins, "
           "including the systemd user manager")


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    required: bool = True
    key: str = ""  # stable id for `qemu-lab setup`
    packages: tuple[str, ...] = ()  # PACKAGES keys that fix it


@dataclass
class KvmState:
    """How the user relates to /dev/kvm: ok | missing | pending (in the group, this login not yet) |
    no-group | denied (in the group and this login, still no access)."""

    state: str
    group: str | None = None
    gid: int | None = None
    user: str = ""
    session_groups: list[int] = field(default_factory=list)


def current_user() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return os.environ.get("USER", str(os.getuid()))


def kvm_state(dev: Path = Path("/dev/kvm")) -> KvmState:
    user = current_user()
    if not dev.exists():
        return KvmState("missing", user=user)
    st = dev.stat()
    gid = st.st_gid
    try:
        group = grp.getgrgid(gid).gr_name
        members = grp.getgrgid(gid).gr_mem
    except KeyError:
        group, members = str(gid), []
    if os.access(dev, os.R_OK | os.W_OK):
        return KvmState("ok", group, gid, user)
    try:
        primary = pwd.getpwnam(user).pw_gid
    except KeyError:
        primary = None
    in_db = user in members or primary == gid
    session = os.getgroups()
    if not in_db:
        return KvmState("no-group", group, gid, user, session)
    return KvmState("pending" if gid not in session else "denied", group, gid, user, session)


def distro_family(os_release: str | None = None) -> str:
    """arch | debian (also Ubuntu) | fedora (also RHEL-likes) | suse; debian when unknown."""
    if os_release is None:
        try:
            os_release = Path("/etc/os-release").read_text()
        except OSError:
            return "debian"
    ids = " ".join(line.split("=", 1)[1].strip('"').lower() for line in os_release.splitlines()
                   if line.startswith(("ID=", "ID_LIKE=")))
    if "arch" in ids:
        return "arch"
    if "suse" in ids:
        return "suse"
    if any(x in ids for x in ("fedora", "rhel", "centos")):
        return "fedora"
    return "debian"


def install_argv(keys, fam: str) -> list[str]:
    names: list[str] = []
    for k in keys:
        names += [n for n in PACKAGES[k][fam].split() if n not in names]
    return ["sudo", *INSTALL[fam], *names]


def install_hint(what: str, fam: str) -> str:
    return " ".join(install_argv([what], fam))


def _subid(path: str, user: str) -> bool:
    try:
        return any(line.split(":")[0] in (user, str(os.getuid())) for line in Path(path).read_text().splitlines())
    except OSError:
        return False


def subid_argv(user: str) -> list[str]:
    return ["sudo", "usermod", "--add-subuids", "100000-165535", "--add-subgids", "100000-165535", user]


def service_pid() -> int | None:
    sc = shutil.which("systemctl")
    if not sc:
        return None
    try:
        out = subprocess.run([sc, "--user", "show", "-p", "MainPID", "--value", "qemu-lab"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None
    return int(out) if out.isdigit() and out != "0" else None


def process_has_group(pid: int, gid: int) -> bool | None:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("Groups:"):
                return str(gid) in line.split()[1:]
    except OSError:
        return None
    return None


def kvm_checks(kvm: KvmState, pid: int | None) -> list[Check]:
    out = []
    if kvm.state == "ok":
        out.append(Check("KVM", True, "/dev/kvm usable", key="kvm"))
    elif kvm.state == "missing":
        out.append(Check("KVM", False, "/dev/kvm missing: hardware virtualization is off or unavailable",
                         "enable VT-x/AMD-V (SVM) in the BIOS/UEFI setup; in a VM enable nested virtualization; "
                         "check `lsmod | grep kvm` (modprobe kvm_intel or kvm_amd)", key="kvm"))
    elif kvm.state == "pending":
        out.append(Check("KVM", False, f"{kvm.user} is in group {kvm.group}, but this login session is not yet",
                         f"{RELOGIN}; `newgrp {kvm.group}` works only for one shell", key="kvm-relogin"))
    elif kvm.state == "denied":
        out.append(Check("KVM", False, f"/dev/kvm not accessible although {kvm.user} has group {kvm.group}",
                         "check the permissions of /dev/kvm (crw-rw---- root:kvm expected)", key="kvm"))
    else:
        out.append(Check("KVM", False, f"/dev/kvm not accessible: {kvm.user} is not in group {kvm.group}",
                         f"sudo usermod -aG {kvm.group} {kvm.user}   (then {RELOGIN})", key="kvm-group"))
    if pid and kvm.gid is not None and kvm.state != "missing":
        has = process_has_group(pid, kvm.gid)
        if has is False and not (Path("/dev/kvm").stat().st_mode & stat.S_IROTH):
            out.append(Check("daemon KVM access", False,
                             f"the qemu-lab service (pid {pid}) runs without group {kvm.group}: VMs would fall "
                             "back to slow emulation or fail",
                             f"{RELOGIN}, then: systemctl --user restart qemu-lab", key="service-kvm"))
        elif has:
            out.append(Check("daemon KVM access", True, f"service pid {pid} has group {kvm.group}",
                             key="service-kvm"))
    return out


def listener_pid(port: int) -> tuple[bool, int | None]:
    """(is 127.0.0.1:port / *:port listening, pid owning it if readable)."""
    inodes = set()
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(table).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            f = line.split()
            if len(f) > 9 and f[3] == "0A" and int(f[1].rsplit(":", 1)[1], 16) == port:
                inodes.add(f[9])
    if not inodes:
        return False, None
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            for fd in (proc / "fd").iterdir():
                target = os.readlink(fd)
                if target.startswith("socket:[") and target[8:-1] in inodes:
                    return True, int(proc.name)
        except OSError:
            continue
    return True, None


def http_check(cfg) -> Check:
    if not cfg.http_enabled:
        return Check("HTTP endpoint", True, "disabled (http_enabled = false)", required=False, key="http")
    port = cfg.http_port
    listening, pid = listener_pid(port)
    if not listening:
        running = Path(cfg.api_socket).exists()
        return Check("HTTP endpoint", not running,
                     f"127.0.0.1:{port} configured; " + ("nothing listens although the daemon runs (see its log)"
                                                          if running else "free (daemon not running)"),
                     "journalctl --user -u qemu-lab", required=False, key="http")
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode() if pid else ""
    except OSError:
        cmd = ""
    if "qemu-lab" in cmd and " serve" in cmd:
        return Check("HTTP endpoint", True, f"127.0.0.1:{port} (qemu-lab daemon, pid {pid})", required=False,
                     key="http")
    who = f"pid {pid}: {cmd.strip()[:60]}" if pid else "a process of another user"
    return Check("HTTP endpoint", False, f"port {port} is held by {who}, not by qemu-lab",
                 f"set http_port = <free port> in {cfg.config_dir}/config.toml (or stop that process), then "
                 "systemctl --user restart qemu-lab", required=False, key="http")


MINIMAL_PATH = "/usr/local/sbin:/usr/local/bin:/usr/bin"  # what a process started outside a login shell gets


def on_minimal_path() -> bool | None:
    """Is qemu-lab found by `sh -c 'command -v qemu-lab'` with an empty environment and a minimal PATH?"""
    try:
        r = subprocess.run(["env", "-i", f"PATH={MINIMAL_PATH}", "sh", "-c", "command -v qemu-lab"],
                           capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.returncode == 0 and bool(r.stdout.strip())


def exe_record_path() -> Path:
    base = Path(os.environ["XDG_CONFIG_HOME"]) if os.environ.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "mcp-qemu-lab" / "qemu-lab-path"


def path_check(exe: Path, found: bool | None, record: Path) -> Check:
    if found is None or found:
        return Check("qemu-lab on PATH", True, "found with a minimal PATH" if found else "could not be checked",
                     required=False, key="path")
    try:
        recorded = Path(record.read_text().strip())
    except OSError:
        recorded = None
    if recorded and os.access(recorded, os.X_OK):
        return Check("qemu-lab on PATH", True, f"not on a minimal PATH ({MINIMAL_PATH}); the Claude Code plugin "
                     f"launcher finds it via {record}", required=False, key="path")
    return Check("qemu-lab on PATH", False,
                 f"not found by processes started outside a login shell (PATH={MINIMAL_PATH}), and no recorded "
                 "path: the Claude Code plugin cannot start it",
                 "qemu-lab integration install claude --service-only   (records the path for the plugin "
                 "launcher; or set QEMU_LAB_BIN for Claude Code)", required=False, key="path")


def run_checks(cfg) -> list[Check]:
    from .integration import default_exe
    fam = distro_family()
    user = current_user()
    out: list[Check] = kvm_checks(kvm_state(), service_pid())
    out.append(path_check(default_exe(), on_minimal_path(), exe_record_path()))
    out.append(http_check(cfg))
    qemu = shutil.which(cfg.qemu_binary)
    out.append(Check("QEMU", bool(qemu), qemu or f"{cfg.qemu_binary} not found", install_hint("qemu", fam),
                     key="qemu", packages=("qemu",)))
    if qemu:
        try:
            devs = subprocess.run([qemu, "-device", "help"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.TimeoutExpired):
            devs = ""
        missing = [d for d in REQUIRED_DEVICES if f'"{d}"' not in devs]
        out.append(Check("QEMU devices", not missing, "all present" if not missing else f"missing: {missing}",
                         install_hint("qemu", fam), key="qemu-devices", packages=("qemu",)))
        vv = '"virtio-vga"' in devs
        out.append(Check("virtio-vga", vv, "available" if vv else "not available; std VGA is used (fine)",
                         install_hint("virtio-vga", fam), required=False, key="virtio-vga",
                         packages=("virtio-vga",)))
    out.append(Check("qemu-img", bool(shutil.which("qemu-img")), shutil.which("qemu-img") or "not found",
                     install_hint("qemu", fam), key="qemu-img", packages=("qemu",)))
    fw = discover()
    code_ok = Path(cfg.ovmf_code).exists() and Path(cfg.ovmf_vars).exists()
    out.append(Check("UEFI firmware", code_ok, f"{cfg.ovmf_code} (found via {fw.source})" if code_ok else
                     "OVMF not found", install_hint("ovmf", fam), key="ovmf", packages=("ovmf",)))
    sb = Path(cfg.ovmf_code_secboot).exists()
    out.append(Check("Secure Boot firmware", sb, str(cfg.ovmf_code_secboot) if sb else "not found",
                     install_hint("ovmf", fam), required=False, key="ovmf-secboot", packages=("ovmf",)))
    tools = [t for t in ("bwrap", "newuidmap", "newgidmap") if not shutil.which(t)]
    out.append(Check("image build tools", not tools, "bubblewrap and newuidmap present" if not tools else
                     f"missing {tools} (needed by `qemu-lab images build`)", install_hint("mkosi", fam),
                     required=False, key="mkosi-tools", packages=("mkosi",)))
    subids = _subid("/etc/subuid", user) and _subid("/etc/subgid", user)
    out.append(Check("subordinate ids", subids, "present in /etc/subuid and /etc/subgid" if subids else
                     f"no /etc/subuid or /etc/subgid entry for {user} (needed by image builds)",
                     " ".join(subid_argv(user)), required=False, key="subids"))
    git = shutil.which("git")
    out.append(Check("git", bool(git), "found" if git else
                     "not found (needed to fetch mkosi and for labtest artifacts)", install_hint("git", fam),
                     required=False, key="git", packages=("git",)))
    try:
        base = cfg.state_dir if Path(cfg.state_dir).exists() else Path.home()
        free = shutil.disk_usage(base).free // 2**30
    except OSError:
        free = 0
    out.append(Check("free disk", free >= 10, f"{free} GiB free for images and VM overlays",
                     "a minimal image takes ~0.6 GB, KDE ~2 GB; each VM adds only what it changes",
                     required=False, key="disk"))
    out.append(Check("swtpm (optional)", bool(shutil.which("swtpm")), "found" if shutil.which("swtpm") else
                     "not found: vm_create(tpm=true) is unavailable", install_hint("swtpm", fam), required=False,
                     key="swtpm", packages=("swtpm",)))
    out.append(Check("passt (optional)", bool(shutil.which("passt")), "found" if shutil.which("passt") else
                     "not found: user-mode NAT (slirp) is used", install_hint("passt", fam), required=False,
                     key="passt", packages=("passt",)))
    pool = Path(cfg.pool_dir)
    images = sorted(p.stem for p in pool.glob("*.json") if "@" not in p.name) if pool.is_dir() else []
    out.append(Check("images", bool(images), f"{len(images)} in {pool}" if images else f"none in {pool}",
                     "qemu-lab images build debian minimal   (or --all)", required=False, key="images"))
    return out


def report(cfg, checks: list[Check] | None = None) -> int:
    checks = checks if checks is not None else run_checks(cfg)
    for c in checks:
        mark = "ok  " if c.ok else ("FAIL" if c.required else "warn")
        print(f"[{mark}] {c.name:22} {c.detail}")
        if not c.ok and c.fix:
            print(f"       fix: {c.fix}")
    bad = [c for c in checks if c.required and not c.ok]
    fixable = [c for c in checks if not c.ok and c.key not in ("disk", "virtio-vga", "http")]
    print("\nready" if not bad else f"\n{len(bad)} required check(s) failed")
    if fixable:
        print(SETUP_HINT)
    return 1 if bad else 0
