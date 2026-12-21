import json
from pathlib import Path

import pytest

from mcp_qemu_lab.labtest.context import Ctx, StepError, env_file, redact, substitute
from mcp_qemu_lab.labtest.definition import parse_duration, validate
from mcp_qemu_lab.labtest.yamlload import DefinitionSyntaxError, load_yaml

HERE = Path(__file__).parent / "labtest"


def errors_of(text: str) -> list[dict]:
    data, lines = load_yaml(text)
    return validate(data, lines)


BASE = """apiVersion: labtest/v1
name: t
networks: [{id: lan}, {id: st, dhcp: false}]
vms:
  - {id: a, image: debian-minimal, lab: {network: lan}, vars: {n: "1"}}
  - {id: b, image: debian-minimal}
"""


def test_spec_example_and_selftest_are_valid():
    for name in ("spec-example.yaml", "selftest.yaml"):
        data, lines = load_yaml((HERE / name).read_text())
        assert validate(data, lines) == [], name


def test_restricted_yaml():
    for bad, msg in (("a: &x 1\nb: *x\n", "anchor"), ("a: on\n", "ambiguous"), ("a: 0644\n", "ambiguous"),
                     ("a: 1:30\n", "ambiguous"), ("a: !!binary x\n", "tags"), ("a: 1\na: 2\n", "duplicate"),
                     ("- 1\n---\n- 2\n", "exactly one")):
        with pytest.raises(DefinitionSyntaxError, match=msg):
            load_yaml(bad)
    data, lines = load_yaml('a: "0644"\nb: [x, 2]\n')
    assert data == {"a": "0644", "b": ["x", 2]} and lines["/b/1"] == 2


def test_schema_errors_carry_pointer_and_line():
    errs = errors_of(BASE + "setup:\n  - id: s\n    vm: a\n    run: x\n    bogus: 1\n")
    assert errs and errs[0]["pointer"] == "/setup/0" and errs[0]["line"] == 8
    assert "unknown key" in errs[0]["message"]
    errs = errors_of(BASE.replace("name: t", "name: T!"))
    assert errs[0]["pointer"] == "/name" and errs[0]["line"] == 2
    errs = errors_of(BASE + "timeout: 5 minutes\n")
    assert errs[0]["pointer"] == "/timeout"
    assert errors_of(BASE.replace("labtest/v1", "labtest/v2"))[0]["pointer"] == "/apiVersion"


@pytest.mark.parametrize("snippet, pointer, message", [
    ("setup:\n  - {id: s, vm: c, run: x}\n", "/setup/0/vm", "unknown vm 'c'"),
    ("setup:\n  - {id: s, vm: a, run: 'echo ${capture.x.Y}'}\n", "/setup/0/run", "only be used in env"),
    ("setup:\n  - {id: s, vm: a, run: x, env: {A: '${capture.nope.Y}'}}\n", "/setup/0/env/A", "no earlier step"),
    ("setup:\n  - {id: s, vm: b, run: 'echo ${vm.b.lab.ip}'}\n", "/setup/0/run", "has no lab network"),
    ("setup:\n  - {id: s, vm: a, run: 'echo ${self.vars.zz}'}\n", "/setup/0/run", "has no var 'zz'"),
    ("setup:\n  - {id: s, vm: a, run: 'echo ${param.p}'}\n", "/setup/0/run", "undeclared param"),
    ("setup:\n  - {id: s, vm: a, run: 'echo ${m.x}'}\n", "/setup/0/run", "only available inside a suite"),
    ("setup:\n  - {id: s, vm: a, run: 'echo ${vm.a.lab.foo}'}\n", "/setup/0/run", "unknown fact"),
    ("setup:\n  - {id: s, vm: a, run: 'echo ${x}'}\n", "/setup/0/run", "unknown reference"),
    ("setup:\n  - {id: s, vm: a, run: x, capture: {K: {regex: '('}}}\n", "/setup/0/capture/K/regex", "invalid regex"),
    ("setup:\n  - {id: s, vm: a, run: x}\n  - {id: s, vm: a, run: yy}\n", "/setup/1/id", "duplicate step id"),
    ("vms2: 1\n", "", "Additional properties"),
])
def test_reference_errors(snippet, pointer, message):
    errs = errors_of(BASE + snippet)
    assert any(e["pointer"] == pointer and message in e["message"] for e in errs), errs


def test_fanout_captures_and_scopes():
    ok = BASE + """setup:
  - id: gen
    vm: [a, b]
    run: x
    capture: {K: {regex: 'K=(.*)'}}
  - id: use
    vm: a
    run: yy
    env: {A: "${capture.gen.a.K}", B: "${capture.gen.b.K}"}
suites:
  - id: s
    matrix: [{id: one, t: {vm: a}, word: hi}, {id: two, t: {vm: a}, word: ho}]
    scenarios:
      - id: c
        steps:
          - id: p
            exec: {vm: a, run: x, capture: {V: {file: /tmp/v}}}
          - id: q
            check: {vm: a, run: 'echo ${m.word} ${m.t.lab.ip} ${m.id}', env: {V: "${capture.p.V}"}}
          - id: w
            wait: {vm: a, run: x, measure: {id: back_s, since: p}}
        cleanup:
          - {id: z, vm: a, run: x, env: {V: "${capture.p.V}"}}
      - id: d
        steps:
          - id: r
            check: {vm: a, run: x, env: {V: "${capture.p.V}"}}
"""
    errs = errors_of(ok)
    assert len(errs) == 1 and errs[0]["pointer"].endswith("/scenarios/1/steps/0/check/env/V"), errs
    bad = ok.replace("${capture.gen.a.K}", "${capture.gen.K}")
    assert any("fans out" in e["message"] for e in errors_of(bad))
    bad = ok.replace("${m.word}", "${m.t}")
    assert any("binds a vm" in e["message"] for e in errors_of(bad))


def test_configure_runner_needs_static_network():
    errs = errors_of(BASE.replace("lab: {network: lan}", "lab: {network: lan, configure: runner}"))
    assert errs[0]["pointer"] == "/vms/0/lab/configure"
    assert errors_of(BASE.replace("lab: {network: lan}", "lab: {network: st, configure: runner}")) == []


def test_durations():
    assert parse_duration("1500ms") == 1.5 and parse_duration("2m") == 120 and parse_duration("1h") == 3600
    with pytest.raises(ValueError):
        parse_duration("5 minutes")


def ctx(**kw):
    facts = {"a": {"id": "a", "lab.ip": "10.77.1.2", "vars": {"n": "3", "bad": "x; rm -rf /"}}}
    return Ctx("ab12cd34", "/var/lib/labtest/ab12cd34", {"p": "v"}, facts, **kw)


def test_substitution_and_charset():
    c = ctx(matrix={"id": "e1", "t": {"vm": "a"}, "w": "word"}, captures=[{"gen": {None: {"K": "k; evil"}}}])
    assert substitute("${run.dir}/x ${vm.a.lab.ip} ${param.p} ${m.t.lab.ip} ${m.w} ${m.id}", c) == \
        "/var/lib/labtest/ab12cd34/x 10.77.1.2 v 10.77.1.2 word e1"
    assert substitute("${self.vars.n}", c.with_self("a")) == "3"
    with pytest.raises(StepError, match="not allowed in run/paths"):
        substitute("echo ${vm.a.vars.bad}", c)
    assert substitute("${vm.a.vars.bad}", c, env=True) == "x; rm -rf /"
    assert substitute("${capture.gen.K}", c, env=True) == "k; evil"
    with pytest.raises(StepError, match="only allowed in env"):
        substitute("${capture.gen.K}", c)
    with pytest.raises(StepError, match="did not pass"):
        substitute("${capture.other.K}", c, env=True)


def test_env_file_quoting_and_redaction():
    text = env_file({"A": "it's $HOME `x`", "B": "plain"})
    assert text == "export A='it'\"'\"'s $HOME `x`'\nexport B='plain'\n"
    assert redact("token=abcd1234 and abcd1234", {"abcd1234", ""}) == "token=[REDACTED] and [REDACTED]"
    json.dumps(text)
