"""Real QEMU/KVM boots. Run with: pytest -m integration -s"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from mcp_qemu_lab.config import Config
from mcp_qemu_lab.manager import DevBoot, Manager
from mcp_qemu_lab.screen import png_size

pytestmark = pytest.mark.integration

POOL = Path(os.environ.get("QEMU_LAB_TEST_POOL", Path(__file__).resolve().parent.parent / "pool"))
KERNEL, INITRD = Path("/boot/vmlinuz-linux"), Path("/boot/initramfs-linux.img")
IMAGE = os.environ.get("QEMU_LAB_TEST_IMAGE", "debian-minimal")


@pytest.fixture
async def manager(tmp_path):
    m = Manager(Config(pool_dir=POOL, state_dir=tmp_path / "state", config_dir=tmp_path / "cfg"))
    await m.start()
    yield m
    await m.destroy_all()
    await m.stop()


async def shell(vm, cmd: str, pattern: str, timeout: float = 30):
    cursor = await vm.serial_write(cmd.encode() + b"\r")
    r = await vm.serial_expect(pattern, timeout, cursor)
    assert r.matched, f"{cmd!r}: no {pattern!r} in {r.before[-500:]!r}"
    return r


@pytest.mark.skipif(not KERNEL.exists() or not INITRD.exists(), reason="host kernel not readable")
async def test_dev_kernel_boot_serial_screen_reset_destroy(manager):
    vm = await manager.create("t1", None, memory_mb=512, cpus=1, dev_boot=DevBoot(
        str(KERNEL), str(INITRD), "console=ttyS0 rdinit=/bin/sh"))
    vm_dir = Path(vm.spec.dir)
    assert vm.qemu_alive() and (vm_dir / "qmp.sock").exists()
    assert (await vm.serial_expect(r"# $", 30, None)).matched
    r = await shell(vm, "echo hello-$((6*7))", r"hello-(\d+)")
    assert r.groups == ("42",)
    png, w, h, _ = await vm.screenshot()
    assert png_size(png) == (w, h) and w > 0
    cursor = vm.serial_log.size()
    assert await vm.power("reset") == "running"
    r = await vm.serial_expect(r"job control turned off", 30, cursor)  # the shell starts again
    assert r.matched
    pid = vm.meta["qemu_pid"]
    await manager.destroy(None, vm.id)
    assert not vm_dir.exists() and not Path(f"/proc/{pid}").exists()


@pytest.mark.skipif(not (POOL / f"{IMAGE}.qcow2").exists(), reason=f"pool image {IMAGE} missing")
async def test_pool_image_full_cycle(manager):
    base = (POOL / f"{IMAGE}.qcow2").resolve()
    base_mtime = base.stat().st_mtime
    vm = await manager.create("t1", IMAGE, ttl_minutes=15)
    assert vm.meta["backing_file"] == str(base)
    man = vm.meta["manifest"]
    assert (await vm.serial_expect(r"login: ?$", 180, None)).matched

    # serial login + command (getty probes the terminal right after printing the prompt)
    await asyncio.sleep(2)
    await vm.serial_write(man["user"].encode() + b"\r")
    assert (await vm.serial_expect(r"[Pp]assword: ?$", 30, None)).matched
    await vm.serial_write(man["password"].encode() + b"\r")
    assert (await vm.serial_expect(r"\$ ?$", 30, None)).matched
    r = await shell(vm, "echo serial-$((40+2)) $(id -un)", r"serial-42 (\w+)")
    assert r.groups == (man["user"],)

    # guest agent
    assert (await vm.guest_ping())["ok"]
    out = await vm.guest_exec("uname -s", 30)
    assert out["exit_code"] == 0 and out["stdout"].strip() == "Linux"

    # keyboard on the graphical console (tty1): log in as root and write a file
    png, w, h, _ = await vm.screenshot()
    assert (w, h) == (1280, 800)
    await vm.type_text("root\n")
    await asyncio.sleep(2)
    await vm.type_text(man["root_password"] + "\n")
    await asyncio.sleep(3)
    await vm.type_text("echo 'Hello, World! #1 ~/x' > /root/typed.txt\n")
    await asyncio.sleep(2)
    out = await vm.guest_exec("cat /root/typed.txt", 30)
    assert out["stdout"] == "Hello, World! #1 ~/x\n", out

    # pointer: events must reach the USB tablet
    await vm.guest_exec("(timeout 4 cat /dev/input/by-id/*Tablet*-event-mouse > /tmp/ev 2>&1 &)", 10)
    for x, y in ((10, 10), (640, 400), (1279, 799)):
        await vm.click(x, y)
    await vm.scroll(100, 100, "down", 2)
    await vm.drag(100, 100, 300, 300)
    await asyncio.sleep(4)
    out = await vm.guest_exec("wc -c < /tmp/ev", 10)
    assert int(out["stdout"].strip()) > 0, out

    # disk changes survive a guest reboot and a hard reset
    await vm.guest_exec("echo persisted > /root/marker && sync", 30)
    cursor = vm.serial_log.size()
    await vm.guest_exec("(sleep 1; systemctl reboot) >/dev/null 2>&1 &", 10)
    assert (await vm.serial_expect(r"login: ?$", 180, cursor)).matched
    assert vm.qemu_alive()
    assert (await vm.guest_exec("cat /root/marker", 60))["stdout"] == "persisted\n"
    cursor = vm.serial_log.size()
    await vm.power("reset")
    assert (await vm.serial_expect(r"login: ?$", 180, cursor)).matched
    assert (await vm.guest_exec("cat /root/marker", 60))["stdout"] == "persisted\n"

    # snapshots (RAM + disk + UEFI vars)
    await vm.snapshot("save", "clean")
    assert [s["tag"] for s in await vm.snapshot("list")] == ["clean"]
    await vm.guest_exec("rm /root/marker && sync", 30)
    await vm.snapshot("load", "clean")
    assert (await vm.guest_exec("cat /root/marker", 60))["stdout"] == "persisted\n"
    await vm.snapshot("delete", "clean")
    assert await vm.snapshot("list") == []

    # poweroff / start keeps the overlay; destroy removes everything
    await vm.power("poweroff")
    assert await vm.status() == "off"
    cursor = vm.serial_log.size()
    assert await vm.power("start") == "running"
    assert (await vm.serial_expect(r"login: ?$", 180, cursor)).matched
    vm_dir = Path(vm.spec.dir)
    await manager.destroy("t1", vm.id)
    assert not vm_dir.exists()
    assert base.stat().st_mtime == base_mtime  # base image never written
