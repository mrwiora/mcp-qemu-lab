import json

import pytest

from mcp_qemu_lab.config import Config
from mcp_qemu_lab.images import ImageError, Pool
from mcp_qemu_lab.manager import Manager


def make_image(pool, name, version):
    real = pool / f"{name}@{version}.qcow2"
    real.write_bytes(b"x")
    link = pool / f"{name}.qcow2"
    if link.is_symlink():
        link.unlink()
    link.symlink_to(real.name)
    (pool / f"{name}.json").write_text(json.dumps({"name": name, "distro": "debian", "version": version}))


def test_pool_resolves_versioned_file(tmp_path):
    make_image(tmp_path, "deb", "1")
    img = Pool(tmp_path).get("deb")
    assert img.real_path.name == "deb@1.qcow2" and img.manifest["keymap"] == "us"
    assert [i.name for i in Pool(tmp_path).list()] == ["deb"]


def test_pool_rejects_paths_and_escapes(tmp_path):
    outside = tmp_path / "outside.qcow2"
    outside.write_bytes(b"x")
    pool = tmp_path / "pool"
    pool.mkdir()
    (pool / "evil.qcow2").symlink_to(outside)
    (pool / "evil.json").write_text("{}")
    for bad in ("../outside", "/etc/passwd", "evil", "a@1"):
        with pytest.raises(ImageError):
            Pool(pool).get(bad)


def test_pool_gc_keeps_referenced(tmp_path):
    pool = tmp_path / "pool"
    pool.mkdir()
    make_image(pool, "deb", "1")
    make_image(pool, "deb", "2")  # symlink switched; deb@1 unreferenced...
    make_image(pool, "deb", "3")
    cfg = Config(pool_dir=pool, state_dir=tmp_path / "state", config_dir=tmp_path / "cfg")
    m = Manager(cfg)
    vm_dir = cfg.vms_dir / "deadbeef"
    vm_dir.mkdir(parents=True)  # ...but deb@2 still backs a VM overlay
    (vm_dir / "meta.json").write_text(json.dumps({"backing_file": str(pool / "deb@2.qcow2")}))
    dry = m.pool_gc(dry_run=True)
    assert dry["removed"] == ["deb@1.qcow2"] and (pool / "deb@1.qcow2").exists()
    m.pool_gc(dry_run=False)
    assert not (pool / "deb@1.qcow2").exists()
    assert (pool / "deb@2.qcow2").exists() and (pool / "deb@3.qcow2").exists()
