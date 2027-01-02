"""Step/scenario semantics of the engine with scripted jobs (no VMs)."""

import types


from mcp_qemu_lab.labtest.engine import Engine, JobResult, Limits, Run
from mcp_qemu_lab.labtest.results import verdict
from mcp_qemu_lab.labtest.yamlload import load_yaml


class FakeVM:
    def __init__(self, name):
        self.name, self.id, self.destroyed, self.booted_at = name, name, False, 1.0
        self.meta = {"manifest": {"version": "v1"}, "lab": None}
        self.spec = types.SimpleNamespace(nat_mac=None, network="none")
        self.files = {}
        self.serial_log = types.SimpleNamespace(size=lambda: 0)

    async def guest_run(self, argv, timeout=30, stdin=None):
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    async def guest_file_read(self, path, max_bytes):
        return self.files[path], False

    async def guest_file_write(self, path, data, append=False, mode=None, wait_agent_s=0, create_parents=False,
                               owner=None):
        self.files[path] = data
        return len(data)


class Script:
    """Maps a substring of the command to a JobResult (first match wins); records env per call."""

    def __init__(self, rules):
        self.rules, self.calls = rules, []

    async def __call__(self, run, vm_id, command, env, timeout, on_output=None, **kw):
        self.calls.append((vm_id, command, dict(env)))
        for needle, res in self.rules:
            if needle in command:
                return res
        return JobResult(0, "", "")


def make(tmp_path, text, rules, **runkw):
    defn, _ = load_yaml(text)
    eng = Engine(types.SimpleNamespace(cfg=types.SimpleNamespace(max_file_transfer_mb=64)), None, Limits())
    eng._event = _noop
    eng._persist = lambda run: None
    eng._job = Script(rules)
    run = Run("ab12cd34", "t", defn, tmp_path, dict(defn.get("params") or {}), runkw.get("only"),
              runkw.get("fail_on_skip", False), False, {}, None, "0" * 64, None)
    run.vms = {v["id"]: FakeVM(v["id"]) for v in defn["vms"]}
    run.prepared = set(run.vms)
    return eng, run


async def _noop(*a, **k):
    return None


async def run_all(eng, run):
    for vm in run.vms:
        await eng._refresh_facts(run, vm)
    if await eng._setup(run):
        await eng._suites(run)
    return {r["id"]: r["status"] for r in run.results}, verdict(run.results, run.aborted, run.exit_reason)


DEF = """apiVersion: labtest/v1
name: t
vms: [{id: a, image: x}, {id: b, image: x}]
setup:
  - id: gen
    vm: [a, b]
    run: gen
    capture: {K: {regex: '^K=(.*)$'}, F: {file: /f, secret: true}}
suites:
  - id: s
    matrix: [{id: one, t: {vm: a}}, {id: two, t: {vm: b}}]
    scenarios:
      - id: c
        required: %s
        steps:
          - id: p
            check: {vm: a, run: 'echo ${m.t.id}', env: {KA: "${capture.gen.a.K}", F: "${capture.gen.b.F}"}}
          - id: q
            check: {vm: a, run: 'failing-${m.id}', expect: {exit: [0, 3]}}
          - id: r
            check: {vm: a, run: never}
        cleanup:
          - {id: z, vm: a, run: 'cleanup-${m.id}'}
      - id: d
        steps:
          - id: x
            check: {vm: b, run: 'true'}
"""


async def test_failure_semantics_captures_and_cleanup(tmp_path):
    rules = [("gen", JobResult(0, "noise\nK=key-1\n", "")), ("failing-one", JobResult(1, "", "boom")),
             ("cleanup-two", JobResult(2, "", ""))]
    eng, run = make(tmp_path, DEF % "false", rules)
    for v in run.vms.values():
        v.files["/f"] = b"s3cret"
    got, (v, _) = await run_all(eng, run)
    assert got["s[one]/c/p"] == "pass" and got["s[one]/c/q"] == "fail" and got["s[one]/c/r"] == "skip"
    assert got["s[one]/c/cleanup/z"] == "pass" and got["s[one]/d/x"] == "pass"
    # entry two: q exits 0 (passes), cleanup fails → error, the entry stops: d/x skipped
    assert got["s[two]/c/q"] == "pass" and got["s[two]/c/cleanup/z"] == "error" and got["s[two]/c/cleanup"] == "error"
    assert got["s[two]/d/x"] == "skip"
    assert v == "error"  # cleanup error dominates the fail
    env = next(e for vm, cmd, e in eng._job.calls if cmd.startswith("echo a"))
    assert env == {"KA": "key-1", "F": "s3cret"}
    assert run.captures_record["gen.a.K"] == "key-1" and run.captures_record["gen.b.F"] == {"secret": True,
                                                                                             "length": 6}
    assert "s3cret" in run.secrets


async def test_required_scenario_turns_skips_into_failures(tmp_path):
    eng, run = make(tmp_path, DEF % "true", [("gen", JobResult(0, "K=k\n", "")),
                                             ("failing", JobResult(1, "", ""))])
    for v in run.vms.values():
        v.files["/f"] = b"x"
    got, (v, _) = await run_all(eng, run)
    r = next(x for x in run.results if x["id"] == "s[one]/c/r")
    assert r["status"] == "fail" and r["reason"].startswith("required scenario: prior step")
    assert v == "failed"


async def test_setup_failure_is_an_error_and_capture_must_match_once(tmp_path):
    eng, run = make(tmp_path, DEF % "false", [("gen", JobResult(0, "K=1\nK=2\n", ""))])
    for v in run.vms.values():
        v.files["/f"] = b"x"
    got, (v, reason) = await run_all(eng, run)
    assert got["setup/gen[a]"] == "error" and v == "error" and "setup step 'gen'" in reason
    assert "2 matches" in next(x["reason"] for x in run.results if x["id"] == "setup/gen[a]")


async def test_only_filter_and_fail_on_skip(tmp_path):
    rules = [("gen", JobResult(0, "K=k\n", "")), ("failing", JobResult(0, "", ""))]
    eng, run = make(tmp_path, DEF % "false", rules, only=["s[two]/d"])
    for v in run.vms.values():
        v.files["/f"] = b"x"
    got, (v, _) = await run_all(eng, run)
    assert [k for k in got if k.startswith("s[")] == ["s[two]/d/x"] and v == "passed"
    eng, run = make(tmp_path, DEF % "false", rules, only=["nope"])
    for vm in run.vms.values():
        vm.files["/f"] = b"x"
    _, (v, reason) = await run_all(eng, run)
    assert v == "error" and "matched no scenario" in reason


async def test_timeouts_and_wait(tmp_path):
    text = """apiVersion: labtest/v1
name: t
vms: [{id: a, image: x}]
suites:
  - id: s
    scenarios:
      - id: c
        steps:
          - id: act
            exec: {vm: a, run: slow-exec}
          - id: chk
            check: {vm: a, run: 'true'}
      - id: d
        steps:
          - id: start
            check: {vm: a, run: 'true'}
          - id: w
            wait: {vm: a, run: probe, until: {stdout: ready}, fail_if: {stdout: broken}, interval: 1ms,
                   timeout: 5s, measure: {id: up_s, since: start}}
"""
    outputs = iter([JobResult(1, "", ""), JobResult(0, "not yet", ""), JobResult(0, "ready", "")])

    class Seq(Script):
        async def __call__(self, run, vm_id, command, env, timeout, on_output=None, **kw):
            if command == "probe":
                return next(outputs)
            if command == "slow-exec":
                return JobResult(None, "partial", "", timed_out=True)
            return JobResult(0, "", "")
    eng, run = make(tmp_path, text, [])
    eng._job = Seq([])
    got, (v, _) = await run_all(eng, run)
    assert got["s/c/act"] == "error" and got["s/c/chk"] == "skip"  # action timeout = error, rest skipped
    w = next(x for x in run.results if x["id"] == "s/d/w")
    assert w["status"] == "pass" and "up_s" in w["measure"] and w["elapsed_s"] >= 0
    assert v == "error"
    act = next(x for x in run.results if x["id"] == "s/c/act")
    assert act["output"]["stdout"] == "partial" and act["output"]["untrusted"]


COLLECT = """apiVersion: labtest/v1
name: t
vms: [{id: fwa, image: x}, {id: fwd, image: x}]
teardown:
  collect:
    - {id: agent-journal, vm: fwa, run: journal}
    - {id: logs, vm: [fwa, fwd], file: /var/log/x}
"""


async def test_collect_ids_suffix_vm_only_for_lists(tmp_path):
    eng, run = make(tmp_path, COLLECT, [("journal", JobResult(0, "j", ""))])
    (tmp_path / "evidence").mkdir()
    await eng._collect(run)
    assert [(e["id"], e["path"]) for e in run.evidence] == [
        ("agent-journal", "evidence/agent-journal.txt"),
        ("logs[fwa]", "evidence/logs-fwa.txt"), ("logs[fwd]", "evidence/logs-fwd.txt")]


async def test_tap_progress_reports_failing_points(tmp_path):
    text = """apiVersion: labtest/v1
name: t
vms: [{id: a, image: x}]
suites:
  - id: s
    scenarios:
      - id: c
        steps:
          - id: run
            tap: {vm: a, run: script}
"""
    eng, run = make(tmp_path, text, [])
    events = []

    async def record(run_, etype, **data):
        events.append((etype, data))
    eng._event = record
    run.secrets.add("hunter2")
    full = "TAP version 14\nok 1 - a\nnot ok 2 - B outage hunter2\nnot ok 3 - later # TODO x\n1..3\n"

    class Streaming(Script):
        async def __call__(self, run_, vm_id, command, env, timeout, on_output=None):
            await on_output("TAP version 14\nok 1 - a\n")
            await on_output("TAP version 14\nok 1 - a\nnot ok 2 - B outage hunter2\n")
            await on_output(full)
            return JobResult(0, full, "")
    eng._job = Streaming([])
    await run_all(eng, run)
    taps = [d for t, d in events if t == "tap"]
    assert taps[0] == {"id": "s/c/run", "points": 1}
    assert taps[1] == {"id": "s/c/run", "points": 2, "failed": ["B outage [REDACTED]"], "untrusted": True}
    assert taps[2] == {"id": "s/c/run", "points": 3}  # TODO is not a failure
