import base64
import time

import pytest

from mcp_qemu_lab.api import Api
from mcp_qemu_lab.config import Config
from mcp_qemu_lab.manager import Manager
from mcp_qemu_lab.qemu import VMSpec
from mcp_qemu_lab.vm import VM, VMError


class FakeVM:
    def __init__(self):
        self.writes = []

    async def guest_file_write(self, path, data, append, mode, wait, create_parents=False, owner=None):
        self.writes.append((path, data, mode))
        return len(data)


@pytest.fixture
def api(tmp_path):
    m = Manager(Config(pool_dir=tmp_path / "p", state_dir=tmp_path / "s", config_dir=tmp_path / "c",
                       max_file_transfer_mb=1))
    a = Api(m)
    fake = FakeVM()
    a._vm = lambda tenant, vm: fake  # noqa: ARG005
    return a, fake


async def test_binary_write_and_validation(api):
    a, fake = api
    blob = bytes(range(256)) * 10
    r = await a.guest_file_write("t", "vm", "/usr/local/bin/app", base64.b64encode(blob).decode(),
                                 encoding="base64", mode="0755")
    assert r["written"] == len(blob) and fake.writes[-1] == ("/usr/local/bin/app", blob, "0755")
    with pytest.raises(VMError, match="base64"):
        await a.guest_file_write("t", "vm", "/x", "not base64!!", encoding="base64")
    with pytest.raises(VMError, match="mode"):
        await a.guest_file_write("t", "vm", "/x", "a", mode="rwx")
    with pytest.raises(VMError, match="too large"):
        await a.guest_file_write("t", "vm", "/x", "a" * (2 * 2**20))


def test_booting_error_message(tmp_path):
    from mcp_qemu_lab.store import Store
    spec = VMSpec(vm_id="abcd1234", dir=str(tmp_path / "abcd1234"), qga=True)
    vm = VM({"id": "abcd1234", "name": "x", "tenant": "t", "spec": spec.to_dict(), "expires_at": 0,
             "booted_at": time.time() - 12}, Store(tmp_path))
    msg = str(vm._agent_error(Exception("timeout")))
    assert "still booting" in msg and "started 12 s ago" in msg and "wait_for_agent" in msg
    vm.agent_ready.set()
    assert str(vm._agent_error(Exception("boom"))) == "boom"


async def test_path_without_frontend_explains_what_to_do(api):
    a, _ = api
    for call in (a.test_validate("t", path="tests/x.yaml"), a.test_run("t", path="tests/x.yaml")):
        with pytest.raises(VMError, match="restart the Claude session .* `qemu-lab test …`; HTTP clients can pass"):
            await call
