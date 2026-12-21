import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcp_qemu_lab.labtest.definition import schema, validate
from mcp_qemu_lab.labtest.engine import DEFAULTS
from mcp_qemu_lab.labtest.guide import CHECKS_SH, POLICY, TOPICS, guide, template
from mcp_qemu_lab.labtest.yamlload import load_yaml

QL = Path(sys.executable).parent / "qemu-lab"


def test_template_is_valid():
    data, lines = load_yaml(template("demo"))
    assert validate(data, lines) == []
    kinds = {next(k for k in ("wait", "check", "tap") if k in st) for st in data["suites"][0]["scenarios"][0]["steps"]}
    assert kinds == {"wait", "check", "tap"} and data["setup"] and data["teardown"]["collect"]
    assert data["artifacts"][0]["from"].endswith("/") and len(data["vms"]) == 2 and data["networks"]
    assert "$LABTEST_LIB" in CHECKS_SH and "lt_done" in CHECKS_SH


def all_text() -> str:
    return "\n".join(guide(t) for t in TOPICS if t != "schema")


def test_guide_mentions_every_schema_field_and_default():
    """Keeps the guide in sync with the schema: every property name of the definition schema appears."""
    text = all_text()
    names = set()

    def walk(node):
        if isinstance(node, dict):
            for k, v in (node.get("properties") or {}).items():
                names.add(k)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    walk(schema())
    names -= {"resolved", "kind", "sha256", "size", "files"}  # front-end internal
    missing = sorted(n for n in names if n not in text)
    assert missing == [], missing
    for kind in ("exec", "check", "wait", "tap", "copy", "sleep"):
        assert f"- {kind}:" in guide("steps")
    for key in ("exec", "check", "wait", "tap", "interval", "attempt_timeout"):
        assert DEFAULTS[key] in guide("steps"), key
    assert "hostname" in guide("overview") and "LUKS" in guide("overview") and "ready" in guide("overview")


def test_topics_are_compact_and_policy_is_shared():
    for t in TOPICS:
        if t != "schema":
            assert len(guide(t).splitlines()) < 150, t
    assert json.loads(guide("schema"))["$id"].endswith("labtest-v1.schema.json")
    from mcp_qemu_lab.mcp_server import INSTRUCTIONS
    assert POLICY in INSTRUCTIONS and POLICY in guide("overview")
    with pytest.raises(ValueError):
        guide("nope")


def test_cli_init_and_guide(tmp_path):
    proj = tmp_path / "My_Proj"
    proj.mkdir()
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    r = subprocess.run([str(QL), "test", "init"], cwd=proj, capture_output=True, text=True, env=env)
    assert r.returncode == 0, r.stderr
    d = proj / "tests" / "qemu-lab"
    assert sorted(p.name for p in d.iterdir()) == ["README.md", "checks.sh", "labtest.yaml"]
    assert (d / "checks.sh").stat().st_mode & 0o111
    assert "name: my-proj" in (d / "labtest.yaml").read_text()
    v = subprocess.run([str(QL), "test", "validate", str(d / "labtest.yaml")], cwd=proj, capture_output=True,
                       text=True, env=env)
    assert v.returncode == 0, v.stdout + v.stderr
    again = subprocess.run([str(QL), "test", "init"], cwd=proj, capture_output=True, text=True, env=env)
    assert again.returncode == 64 and "--force" in again.stderr
    assert subprocess.run([str(QL), "test", "init", "--force"], cwd=proj, env=env,
                          capture_output=True).returncode == 0
    g = subprocess.run([str(QL), "test", "guide", "variables"], capture_output=True, text=True, env=env)
    assert g.stdout == guide("variables")


async def test_vm_create_hint_once_per_session(tmp_path):
    from mcp_qemu_lab.api import CALLER, LABTEST_HINT, Api
    from mcp_qemu_lab.config import Config
    from mcp_qemu_lab.manager import Manager
    a = Api(Manager(Config(pool_dir=tmp_path / "p", state_dir=tmp_path / "s", config_dir=tmp_path / "c")))
    tok = CALLER.set({"session": "s1"})
    try:
        assert a._hint({})["hint"] == LABTEST_HINT
        assert "hint" not in a._hint({})
    finally:
        CALLER.reset(tok)
    tok = CALLER.set({"session": "s2"})
    try:
        assert "hint" in a._hint({})
    finally:
        CALLER.reset(tok)
    assert "hint" not in a._hint({})  # no session (CLI): no hint
