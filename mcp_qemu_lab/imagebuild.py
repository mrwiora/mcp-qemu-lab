"""`qemu-lab images build`: build pool images from the bundled mkosi recipes (works from a pip install).

Same result as images/build.sh in a source checkout: <pool>/<name>@<version>.qcow2 + .json manifest and the
<name>.qcow2 / .json symlinks switched atomically (running VMs keep their versioned file).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import time
from importlib import resources
from pathlib import Path

MKOSI_TAG = "v27.1"
MKOSI_MIN = (27, 0)
MKOSI_REPO = "https://github.com/systemd/mkosi"
DISTROS = ("debian", "arch")
ROLES = ("minimal", "kde")
MATRIX = [("debian", "minimal", False), ("debian", "minimal", True), ("debian", "kde", False),
          ("arch", "minimal", False), ("arch", "minimal", True), ("arch", "kde", False)]
EXECUTABLES = ("build.sh", "smoke-test.py", "mkosi.finalize", "mkosi.postinst.chroot",
               "mkosi.profiles/kde/kde.postinst.chroot", "mkosi.profiles/native/native.postinst.chroot",
               "mkosi.extra/usr/lib/qemu-lab/growroot")
# Kept across recipe refreshes: build caches, and the Secure Boot signing key (must stay stable).
BUILD_STATE = ("mkosi.cache", "mkosi.tools", "mkosi.output", "mkosi.tools.manifest", ".build.lock",
               "mkosi.key", "mkosi.crt")


class BuildError(Exception):
    pass


def data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "mcp-qemu-lab"


def recipes_source() -> Path:
    """The mkosi recipes: the package data (pip install) or images/ of a source checkout."""
    return Path(str(resources.files("mcp_qemu_lab.recipes")))


def _version(mkosi: str) -> tuple[int, ...] | None:
    try:
        out = subprocess.run([mkosi, "--version"], capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+)(?:\.(\d+))?", out)
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def _log(msg: str) -> None:
    print(msg, flush=True)  # interleaves correctly with mkosi output


def find_mkosi(log=_log) -> str:
    """$MKOSI, a source checkout's .tools/mkosi, mkosi on PATH (>= 27), else a pinned clone."""
    if os.environ.get("MKOSI"):
        return os.environ["MKOSI"]
    checkout = recipes_source().parent / ".tools" / "mkosi" / "bin" / "mkosi"
    if checkout.exists():
        return str(checkout)
    on_path = shutil.which("mkosi")
    if on_path and (_version(on_path) or (0,)) >= MKOSI_MIN:
        return on_path
    clone = data_home() / "mkosi"
    binary = clone / "bin" / "mkosi"
    if not binary.exists():
        if not shutil.which("git"):
            raise BuildError("mkosi >= 27 is needed: install it (e.g. `pipx install git+https://github.com/"
                             f"systemd/mkosi@{MKOSI_TAG}`) or install git so qemu-lab can fetch it")
        log(f"==> fetching mkosi {MKOSI_TAG} into {clone}")
        clone.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", "clone", "--depth", "1", "--branch", MKOSI_TAG, MKOSI_REPO, str(clone)],
                           capture_output=True, text=True)
        if r.returncode:
            raise BuildError(f"cloning mkosi failed: {r.stderr.strip()}")
    return str(binary)


def prepare_workdir(log=_log) -> Path:
    """A writable build directory with the recipes (modes fixed). A checkout builds in place."""
    src = recipes_source()
    if os.access(src, os.W_OK) and (src / "build.sh").exists() and "site-packages" not in src.parts:
        work = src  # source checkout: keep its mkosi cache and tools tree
    else:
        work = data_home() / "images"
        work.mkdir(parents=True, exist_ok=True)
        for item in work.iterdir():  # refresh the recipes, keep caches and the tools tree
            if item.name not in BUILD_STATE:
                shutil.rmtree(item) if item.is_dir() and not item.is_symlink() else item.unlink()
        for path in src.rglob("*"):
            rel = path.relative_to(src)
            if rel.parts[0] in BUILD_STATE or "__pycache__" in rel.parts or rel.name == "__init__.py":
                continue
            target = work / rel
            if path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
    for rel in EXECUTABLES:  # package data loses file modes
        p = work / rel
        if p.exists():
            p.chmod(0o755)
    (work / "luks-passphrase").chmod(0o600)  # mkosi insists
    return work


def manifest(name: str, distro: str, role: str, luks: bool, version: str, passphrase: str | None,
             native: bool = False, cert_pem: str | None = None) -> dict:
    initrd = "mkosi-initrd (systemd)"
    if native:
        initrd = "mkinitcpio (systemd hooks)" if distro == "arch" else "initramfs-tools"
    memory = 4096 if role == "kde" else 1536
    if luks:
        memory = max(memory, 2048)  # Argon2id key derivation in the initrd
    return {"name": name, "distro": distro, "role": role, "version": version, "firmware": "uefi",
            "secure_boot": False, "tpm": False, "display": role == "kde", "serial_console": "ttyS0",
            "luks": luks, "luks_passphrase": passphrase if luks else None, "user": "tester",
            "password": "tester", "root_password": "root", "keymap": "us", "memory_mb": memory, "cpus": 2,
            "disk_gb": 20, "qga": True, "bootloader": "systemd-boot", "initrd": initrd,
            "boot_chain": "native" if native else "uki",
            # UKI images are signed by mkosi for Secure Boot; native ones boot the distro's kernel.
            "secure_boot_signed": not native,
            **({"secure_boot_cert_pem": cert_pem} if not native and cert_pem else {})}


def ensure_signing_key(work: Path, mkosi: str, log=_log) -> None:
    """Create this host's Secure Boot image signing key once (mkosi signs systemd-boot + UKIs)."""
    key, crt = work / "mkosi.key", work / "mkosi.crt"
    if not (key.exists() and crt.exists()):
        log("==> generating the Secure Boot image signing key (mkosi.key, mkosi.crt)")
        cn = f"mcp-qemu-lab image signing key ({socket.gethostname()})"
        r = subprocess.run([mkosi, f"--genkey-common-name={cn}", "--genkey-valid-days=3650", "-f", "genkey"],
                           cwd=work)
        if r.returncode or not key.exists():
            raise BuildError("mkosi genkey failed: cannot create the Secure Boot signing key")
    key.chmod(0o600)


def _publish(pool: Path, name: str, versioned: str) -> None:
    for ext in ("qcow2", "json"):
        tmp = pool / f".{name}.{ext}.lnk"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(f"{versioned}.{ext}")
        os.replace(tmp, pool / f"{name}.{ext}")


def build_one(distro: str, role: str, luks: bool, pool: Path, work: Path, mkosi: str, log=_log,
              native: bool = False) -> Path:
    if distro not in DISTROS or role not in ROLES:
        raise BuildError(f"usage: <{'|'.join(DISTROS)}> <{'|'.join(ROLES)}> [--luks] [--native]")
    if native and role != "minimal":
        raise BuildError("the native boot chain (distribution's own kernel and initrd) is only built for minimal")
    name = f"{distro}-{role}" + ("-native" if native else "") + ("-luks" if luks else "")
    version = time.strftime("%Y%m%d-%H%M", time.gmtime())
    versioned = f"{name}@{version}"
    profiles = ((["--profile", role] if role != "minimal" else []) + (["--profile", "luks"] if luks else [])
                + (["--profile", "native"] if native else []))
    log(f"==> building {versioned} ({' '.join(profiles) or 'no profiles'})")
    r = subprocess.run([mkosi, "-d", distro, *profiles, f"--image-id={name}", "-f", "build"], cwd=work)
    if r.returncode:
        raise BuildError(f"mkosi failed with exit code {r.returncode}")
    raw = work / "mkosi.output" / f"{name}.raw"
    if not raw.exists():
        raise BuildError(f"mkosi did not produce {raw}")
    pool.mkdir(parents=True, exist_ok=True)
    tmp = pool / f".{versioned}.qcow2.tmp"
    r = subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", "-o", "cluster_size=65536",
                        str(raw), str(tmp)])
    if r.returncode:
        raise BuildError("qemu-img convert failed")
    tmp.chmod(0o444)
    os.replace(tmp, pool / f"{versioned}.qcow2")
    raw.unlink()
    passphrase = (work / "luks-passphrase").read_text().strip() if luks else None
    jtmp = pool / f".{versioned}.json.tmp"
    jtmp.write_text(json.dumps(manifest(name, distro, role, luks, version, passphrase, native,
                                           (work / "mkosi.crt").read_text() if not native else None), indent=2) + "\n")
    os.replace(jtmp, pool / f"{versioned}.json")
    _publish(pool, name, versioned)
    size = (pool / f"{versioned}.qcow2").stat().st_blocks * 512 / 2**30
    log(f"==> {pool / name}.qcow2 -> {versioned}.qcow2 ({size:.1f} GiB on disk)")
    return pool / f"{versioned}.qcow2"


def build(targets: list[tuple], pool: Path, log=_log) -> list[Path]:
    """targets: (distro, role, luks) or (distro, role, luks, native)."""
    if not shutil.which("qemu-img"):
        raise BuildError("qemu-img not found (install qemu-img / qemu-utils)")
    mkosi = find_mkosi(log)
    work = prepare_workdir(log)
    ensure_signing_key(work, mkosi, log)
    with open(work / ".build.lock", "w") as lock:  # one build at a time per build dir
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("==> waiting for another image build to finish …")
            fcntl.flock(lock, fcntl.LOCK_EX)
        return [build_one(t[0], t[1], t[2], pool, work, mkosi, log, native=bool(t[3]) if len(t) > 3 else False)
                for t in targets]
