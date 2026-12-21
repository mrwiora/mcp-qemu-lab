import json
import xml.etree.ElementTree as ET

from mcp_qemu_lab.labtest.results import ctrf, junit, l0_line, summarize, tap_stream, validate_record, verdict
from mcp_qemu_lab.labtest.tap import parse, results as tap_results


def R(id, status, kind="check", **kw):
    return {"id": id, "kind": kind, "status": status, "duration_s": 1.0, "reason": kw.pop("reason", None), **kw}


def test_verdict_precedence():
    assert verdict([R("a", "pass")]) == ("passed", None)
    assert verdict([R("a", "pass"), R("b", "fail")])[0] == "failed"
    assert verdict([R("a", "pass"), R("b", "fail"), R("c", "error", kind="exec")])[0] == "error"
    assert verdict([R("a", "fail")], aborted=True)[0] == "aborted"
    assert verdict([])[0] == "error"  # zero executed points
    assert verdict([R("a", "skip", reason="x")])[0] == "error"  # nothing passed
    assert verdict([R("a", "pass"), R("x", "pass", kind="exec")])[0] == "passed"
    assert verdict([R("a", "pass")], exit_reason="setup failed")[0] == "error"
    assert summarize([R("a", "pass"), R("x", "pass", kind="exec"), R("y", "error", kind="exec")]) == \
        {"pass": 1, "fail": 0, "skip": 0, "todo": 0, "error": 1}


def record(results, verdict_="failed"):
    return {
        "schema": "labtest-run/v1", "run_id": "7f3a0000", "verdict": verdict_, "exit_reason": None,
        "runner": {"version": "1.0.0"},
        "definition": {"name": "demo", "path": "tests/labtest.yaml", "sha256": "0" * 64, "params": {},
                       "only": None},
        "project": {"name": "p", "git_commit": "e3c2cfe", "dirty": True},
        "lab": {"version": "0.1.0", "host": {"kvm": True}},
        "started": "2026-12-21T02:25:43Z", "finished": "2026-12-21T02:38:14Z", "duration_s": 751,
        "vms": [{"id": "a", "image": "debian-minimal", "image_version": "1", "lab": None}],
        "artifacts": [], "captures": {"gen.K": "x", "tok": {"secret": True, "length": 32}},
        "results": results, "evidence": [], "summary": summarize(results), "warnings": [],
    }


def sample():
    return [R("s[a]/c/one", "pass", measure={"x_s": 1.5}), R("s[a]/c/two", "fail", reason="exit code 1"),
            R("s[b]/c/run/t1", "skip", kind="tap", reason="n/a"), R("s[b]/c/run/t2", "todo", kind="tap"),
            R("setup/inst", "error", kind="exec", reason="exit 2"), R("s[a]/c/x", "pass", kind="exec")]


def test_record_schema_and_l0():
    rec = record(sample())
    assert validate_record(rec) == []
    assert l0_line(rec) == "labtest demo 7f3a0000 (e3c2cfe, dirty) FAILED: 1 pass, 1 fail, 1 skip, 1 todo, 1 error (12m31s)"
    bad = dict(rec, definition=dict(rec["definition"], path="/home/user/x.yaml"))
    assert validate_record(bad)  # absolute host paths are rejected
    assert validate_record(dict(rec, captures={"t": {"secret": True}}))


def test_tap_l1_roundtrips_through_our_parser():
    text = tap_stream(record(sample()))
    doc = parse(text)
    assert not doc.problems and len(doc.points) == 3  # entries s[a], s[b], setup
    rs = tap_results(doc)
    assert ("s[a]/s[a]/c/two", "fail") in [(r.name, r.status) for r in rs]
    assert {r.status for r in rs} == {"pass", "fail", "skip", "todo", "error"} - {"error"} | {"fail"}


def test_junit_and_ctrf():
    rec = record(sample())
    root = ET.fromstring(junit(rec))
    assert root.tag == "testsuites" and root.get("failures") == "1" and root.get("errors") == "1"
    cases = root.findall(".//testcase")
    assert len(cases) == 5
    two = next(c for c in cases if c.get("name") == "two")
    assert two.get("classname") == "s[a]/c" and two.find("failure").get("message") == "exit code 1"
    assert next(c for c in cases if c.get("name") == "one").find("properties/property").get("name") == "x_s"
    doc = json.loads(ctrf(rec))
    s = doc["results"]["summary"]
    assert (s["tests"], s["passed"], s["failed"], s["skipped"], s["pending"], s["other"]) == (5, 1, 1, 1, 1, 1)
    assert doc["results"]["extra"]["verdict"] == "failed"
