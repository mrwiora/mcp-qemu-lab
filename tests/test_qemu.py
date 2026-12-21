from mcp_qemu_lab.qemu import ShareSpec, VMSpec, build_cmdline


def spec(**kw):
    base = dict(vm_id="abcd1234", dir="/state/vms/abcd1234", ovmf_code="/fw/CODE.fd")
    return VMSpec(**{**base, **kw})


def opt_values(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_desktop_profile_defaults():
    argv = build_cmdline(spec())
    machine = opt_values(argv, "-machine")[0]
    assert machine.startswith("q35,accel=kvm,vmport=off") and "pflash0=fw-code" in machine and "pflash1=fw-vars" in machine
    assert opt_values(argv, "-cpu") == ["host"]
    devices = " ".join(opt_values(argv, "-device"))
    for dev in ("usb-tablet", "usb-kbd", "qemu-xhci", "virtio-blk-pci", "virtio-net-pci", "VGA,edid=on,xres=1280"):
        assert dev in devices
    assert "-S" in argv and opt_values(argv, "-action") == ["shutdown=pause"]
    assert "-nodefaults" in argv


def test_all_channels_are_unix_sockets():
    argv = build_cmdline(spec(qga=True, tpm=True))
    joined = " ".join(argv)
    assert "tcp" not in joined and "0.0.0.0" not in joined and "hostfwd" not in joined
    assert opt_values(argv, "-vnc") == ["unix:/state/vms/abcd1234/vnc.sock"]
    chardevs = opt_values(argv, "-chardev")
    assert all("path=/state/vms/abcd1234/" in c for c in chardevs)
    assert any("logfile=/state/vms/abcd1234/serial.log" in c for c in chardevs)
    assert any("org.qemu.guest_agent.0" in d for d in opt_values(argv, "-device"))
    assert "tpm-crb,tpmdev=tpm0" in opt_values(argv, "-device")


def test_overlay_and_vars_are_qcow2_blockdevs():
    import json
    nodes = {json.loads(b)["node-name"]: json.loads(b) for b in opt_values(build_cmdline(spec()), "-blockdev")}
    assert nodes["disk0"]["driver"] == "qcow2" and nodes["disk0"]["file"]["filename"].endswith("/disk.qcow2")
    assert nodes["fw-vars"]["driver"] == "qcow2"
    assert nodes["fw-code"]["read-only"] is True


def test_secure_boot_and_bios_and_tcg():
    sb = build_cmdline(spec(secure_boot=True))
    assert "smm=on" in opt_values(sb, "-machine")[0]
    assert "driver=cfi.pflash01,property=secure,value=on" in opt_values(sb, "-global")
    bios = build_cmdline(spec(firmware="bios", accel="tcg"))
    assert "pflash0" not in opt_values(bios, "-machine")[0]
    assert opt_values(bios, "-cpu") == ["max"]


def test_network_modes():
    assert "virtio-net-pci,netdev=net0" not in build_cmdline(spec(network="none"))
    assert "user,id=net0,ipv6=off,restrict=on" in build_cmdline(spec(network="restricted"))
    passt = build_cmdline(spec(net_backend="passt"))
    assert any(a.startswith("stream,id=net0") and "passt.sock" in a for a in passt)


def test_share_paths_are_escaped():
    argv = build_cmdline(spec(shares=[ShareSpec("app", "/home/u/a,b")]))
    fsdev = opt_values(argv, "-fsdev")[0]
    assert "path=/home/u/a,,b" in fsdev and "readonly=on" in fsdev


def test_spec_roundtrip():
    s = spec(shares=[ShareSpec("x", "/y", False)])
    assert VMSpec.from_dict(s.to_dict()) == s
