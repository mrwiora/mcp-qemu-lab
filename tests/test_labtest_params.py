"""${param.*} in vms[] (image, memory_mb, cpus, vars) and evidence in report `dest`."""

import asyncio
import base64
import json
import stat
import subprocess
from pathlib import Path

import pytest

from mcp_qemu_lab.labtest.definition import resolve_topology, validate
from mcp_qemu_lab.labtest.frontend import fetch_reports, validate_path, write_reports
from mcp_qemu_lab.labtest.yamlload import load_yaml

POOL = ["debian-minimal", "arch-minimal", "debian-kde"]
DEF = """apiVersion: labtest/v1
name: t
params: {fw_image: debian-minimal, mem: "2048", n: "2", suffix: minimal}
vms:
  - id: fw
    image: "${param.fw_image}"
    memory_mb: "${param.mem}"
    cpus: "${param.n}"
    vars: {tag: "img=${param.fw_image}"}
  - {id: lit, image: "arch-${param.suffix}", memory_mb: 1024}
suites:
  - id: s
    scenarios:
      - id: c
        steps:
          - {id: x, check: {vm: fw, run: "true"}}
"""


def load(text=DEF):
    return load_yaml(text)


def test_defaults_and_overrides_are_substituted():
    data, lines = load()
    assert validate(data, lines, images=POOL) == []
    out, errs = resolve_topology(data, {"fw_image": "arch-minimal", "n": "4"}, lines, POOL)
    assert errs == []
    fw, lit = out["vms"]
    assert (fw["image"], fw["memory_mb"], fw["cpus"], fw["vars"]) == ("arch-minimal", 2048, 4,
                                                                     {"tag": "img=arch-minimal"})
    assert (lit["image"], lit["memory_mb"]) == ("arch-minimal", 1024)
    assert data["vms"][0]["image"] == "${param.fw_image}"  # input untouched


@pytest.mark.parametrize("params,pointer,needle", [
    ({"fw_image": "debian-minmal"}, "/vms/0/image", "not in the pool"),
    ({"fw_image": "../etc"}, "/vms/0/image", "not a valid image name"),
    ({"mem": "lots"}, "/vms/0/memory_mb", "integer 256..1048576"),
    ({"mem": "128"}, "/vms/0/memory_mb", "integer 256..1048576"),
    ({"n": "0"}, "/vms/0/cpus", "integer 1..256"),
    ({"nope": "x"}, "/params", "unknown param"),
])
def test_errors_after_substitution_name_the_param(params, pointer, needle):
    data, lines = load()
    errs = validate(data, lines, params=params, images=POOL)
    assert len(errs) == 1 and errs[0]["pointer"] == pointer and needle in errs[0]["message"], errs
    if pointer.startswith("/vms/0"):
        assert errs[0]["line"] == {"image": 6, "memory_mb": 7, "cpus": 8}[pointer.rsplit("/", 1)[1]]
        if "pool" in needle or "integer" in needle:
            assert "${param." in errs[0]["message"]


def test_literal_unknown_image_is_reported_when_pool_known():
    data, lines = load(DEF.replace('image: "arch-${param.suffix}"', "image: ubuntu-minimal"))
    assert validate(data, lines) == []  # pool unknown: not checked
    errs = validate(data, lines, images=POOL)
    assert errs[0]["pointer"] == "/vms/1/image" and "ubuntu-minimal" in errs[0]["message"]


@pytest.mark.parametrize("bad,needle", [
    ('image: "${vm.lit.id}"', "the only reference allowed is ${param."),
    ('image: "${param.undeclared}"', "undeclared param"),
    ('memory_mb: "${run.id}"', "integer or exactly"),  # schema: integer or exactly ${param.x}
    ('memory_mb: "1${param.mem}"', "integer or exactly"),
    ('vars: {tag: "${capture.x.Y}"}', "may only use ${param.*}"),
])
def test_only_params_allowed_in_vms(bad, needle):
    text = DEF.replace('    image: "${param.fw_image}"\n', f"    {bad}\n    image: debian-minimal\n", 1) \
        if bad.startswith(("memory", "vars")) else DEF.replace('image: "${param.fw_image}"', bad, 1)
    if bad.startswith("memory"):
        text = text.replace('    memory_mb: "${param.mem}"\n', "", 1)
    if bad.startswith("vars"):
        text = text.replace('    vars: {tag: "img=${param.fw_image}"}\n', "", 1)
    data, lines = load(text)
    errs = validate(data, lines, images=POOL)
    assert errs and any(needle in e["message"] for e in errs), errs


def test_schema_still_rejects_bad_literals():
    data, lines = load(DEF.replace('memory_mb: "${param.mem}"', "memory_mb: 100"))
    assert any("minimum" in e["message"] for e in validate(data, lines))


def test_validate_path_with_params(tmp_path):
    p = tmp_path / "t.yaml"
    p.write_text(DEF)
    res = validate_path(p, {"fw_image": "nope"}, POOL)
    assert not res["valid"] and res["errors"][0]["line"] == 6
    assert validate_path(p, {"fw_image": "debian-kde"}, POOL)["valid"]
    assert "note" in validate_path(p)  # pool unknown: said so


# ---- dest: evidence ------------------------------------------------------------------------------

class FakeDaemon:
    def __init__(self, record: dict, evidence: dict[str, bytes]):
        self.record, self.evidence, self.calls = record, evidence, []

    async def call(self, method, **kw):
        self.calls.append((method, kw))
        if method == "test_report":
            return {"content": json.dumps(self.record) if kw["format"] == "json" else f"<{kw['format']}>"}
        if method == "test_evidence":
            return {"path": kw["path"], "content_b64": base64.b64encode(self.evidence[kw["path"]]).decode()}
        raise AssertionError(method)


def test_dest_gets_evidence_files_0600(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    rec = {"evidence": [{"id": "journal", "vm": "fw", "path": "evidence/journal.txt"},
                        {"id": "x[a]", "vm": "a", "path": "evidence/x-a.txt"}]}
    d = FakeDaemon(rec, {"evidence/journal.txt": b"log \xff line\n", "evidence/x-a.txt": b"a\n"})
    files = asyncio.run(fetch_reports(d, "t", {}, "run1"))
    written = write_reports(root / "out", files)
    out = root / "out"
    assert (out / ".gitignore").read_text() == "*\n"  # guard: dest was not ignored
    assert (out / "evidence/journal.txt").read_bytes() == b"log \xff line\n"
    assert stat.S_IMODE((out / "evidence/journal.txt").stat().st_mode) == 0o600
    assert stat.S_IMODE((out / "evidence").stat().st_mode) == 0o700
    assert {Path(w).relative_to(out).as_posix() for w in written} >= {
        "record.json", "results.tap", "junit.xml", "ctrf.json", "evidence/journal.txt", "evidence/x-a.txt"}
    assert [c[1]["path"] for c in d.calls if c[0] == "test_evidence"] == ["evidence/journal.txt", "evidence/x-a.txt"]


def test_write_reports_refuses_escaping_names(tmp_path):
    from mcp_qemu_lab.labtest.frontend import FrontendError
    with pytest.raises(FrontendError):
        write_reports(tmp_path / "o", {"evidence/../../x": b"x"})
    assert not (tmp_path / "x").exists()
