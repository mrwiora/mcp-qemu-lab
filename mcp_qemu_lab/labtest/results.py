"""Verdict, L0 line, L1 TAP, record validation and JUnit/CTRF converters (TEST-PROTOCOL §8)."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import datetime

import jsonschema

from .definition import record_schema

COUNTED_KINDS = {"check", "wait", "tap", "serial_expect"}
EXIT_CODES = {"passed": 0, "failed": 1, "error": 2, "aborted": 3}
CTRF_STATUS = {"pass": "passed", "fail": "failed", "skip": "skipped", "todo": "pending", "error": "other"}


def summarize(results: list[dict]) -> dict:
    s = {"pass": 0, "fail": 0, "skip": 0, "todo": 0, "error": 0}
    for r in results:
        if r["kind"] in COUNTED_KINDS or r["status"] == "error":
            s[r["status"]] += 1
    return s


def verdict(results: list[dict], aborted: bool = False, exit_reason: str | None = None) -> tuple[str, str | None]:
    """aborted > error > failed > passed; passed needs ≥ 1 pass and no fail/error."""
    s = summarize(results)
    if aborted:
        return "aborted", exit_reason or "aborted"
    if exit_reason:
        return "error", exit_reason
    if s["error"]:
        return "error", "one or more steps could not run (error)"
    if s["fail"]:
        return "failed", None
    if s["pass"] == 0:
        return "error", "no test point passed (zero executed points or everything skipped)"
    return "passed", None


def fmt_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m{s:02d}s" if h else f"{m}m{s:02d}s" if m else f"{s}s"


def l0_line(record: dict) -> str:
    s = record["summary"]
    proj = record.get("project") or {}
    commit = ""
    if proj.get("git_commit"):
        commit = f" ({proj['git_commit']}{', dirty' if proj.get('dirty') else ''})"
    errors = f", {s['error']} error" if s["error"] else ""
    reason = f" — {record['exit_reason']}" if record.get("exit_reason") else ""
    return (f"labtest {record['definition']['name']} {record['run_id']}{commit} {record['verdict'].upper()}: "
            f"{s['pass']} pass, {s['fail']} fail, {s['skip']} skip, {s['todo']} todo{errors} "
            f"({fmt_duration(record['duration_s'])}){reason}")


def validate_record(record: dict) -> list[str]:
    v = jsonschema.Draft202012Validator(record_schema())
    return [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in v.iter_errors(record)]


# ---- L1 TAP --------------------------------------------------------------------------------------

def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("#", "\\#").replace("\n", " ")


def _point(n: int, r: dict, indent: str) -> list[str]:
    st = r["status"]
    ok = "ok" if st in ("pass", "skip") else "not ok"
    directive = ""
    if st == "skip":
        directive = f" # SKIP {_esc(r.get('reason') or 'skipped')}"
    elif st == "todo":
        directive = f" # TODO {_esc(r.get('reason') or 'todo')}"
    elif r.get("unexpected"):
        directive = " # TODO unexpectedly passed"
    out = [f"{indent}{ok} {n} - {_esc(r['id'])}{directive}"]
    diag = {}
    if st in ("fail", "error") and r.get("reason"):
        diag["message"] = r["reason"]
    if st == "error":
        diag["severity"] = "error"
    if r.get("measure"):
        diag["labtest"] = {"measure": r["measure"]}
    if diag:
        out.append(f"{indent}  ---")
        out += [f"{indent}  {line}" for line in json.dumps(diag).splitlines()]
        out.append(f"{indent}  ...")
    return out


def _group_key(rid: str) -> str:
    return rid.split("/", 1)[0]


def tap_stream(record: dict) -> str:
    """One subtest per suite entry (and one for setup/run-level problems), points in result order."""
    groups: dict[str, list[dict]] = {}
    for r in record["results"]:
        if r["kind"] in COUNTED_KINDS or r["status"] == "error":
            groups.setdefault(_group_key(r["id"]), []).append(r)
    lines = ["TAP version 14"]
    n = 0
    for name, rs in groups.items():
        n += 1
        lines.append(f"    # Subtest: {_esc(name)}")
        for i, r in enumerate(rs, 1):
            lines += _point(i, r, "    ")
        lines.append(f"    1..{len(rs)}")
        bad = any(r["status"] in ("fail", "error") for r in rs)
        lines.append(f"{'not ok' if bad else 'ok'} {n} - {_esc(name)}")
    if record.get("exit_reason") and not groups:
        n += 1
        lines.append(f"not ok {n} - {_esc(record['exit_reason'])}")
    lines.append(f"1..{n}")
    return "\n".join(lines) + "\n"


# ---- JUnit (Jenkins / Ant dialect) ---------------------------------------------------------------

def _split(rid: str) -> tuple[str, str]:
    parts = rid.split("/")
    if len(parts) >= 3:
        return "/".join(parts[:2]), "/".join(parts[2:])
    return parts[0], "/".join(parts[1:]) or parts[0]


def junit(record: dict) -> str:
    counted = [r for r in record["results"] if r["kind"] in COUNTED_KINDS or r["status"] == "error"]
    root = ET.Element("testsuites", name=f"labtest {record['definition']['name']}",
                      tests=str(len(counted)), time=f"{record['duration_s']:.3f}")
    suites: dict[str, list[dict]] = {}
    for r in counted:
        suites.setdefault(_group_key(r["id"]), []).append(r)
    totals = {"failures": 0, "errors": 0, "skipped": 0}
    for name, rs in suites.items():
        fails = sum(r["status"] == "fail" for r in rs)
        errs = sum(r["status"] == "error" for r in rs)
        skips = sum(r["status"] in ("skip", "todo") for r in rs)
        totals["failures"] += fails
        totals["errors"] += errs
        totals["skipped"] += skips
        ts = ET.SubElement(root, "testsuite", name=name, tests=str(len(rs)), failures=str(fails),
                           errors=str(errs), skipped=str(skips),
                           time=f"{sum(r['duration_s'] for r in rs):.3f}", timestamp=record["started"][:19])
        for r in rs:
            classname, tname = _split(r["id"])
            tc = ET.SubElement(ts, "testcase", classname=classname, name=tname, time=f"{r['duration_s']:.3f}")
            if r.get("measure"):
                props = ET.SubElement(tc, "properties")
                for k, v in r["measure"].items():
                    ET.SubElement(props, "property", name=k, value=str(v))
            if r["status"] == "fail":
                ET.SubElement(tc, "failure", message=r.get("reason") or "failed", type="labtest.fail")
            elif r["status"] == "error":
                ET.SubElement(tc, "error", message=r.get("reason") or "error", type="labtest.error")
            elif r["status"] in ("skip", "todo"):
                ET.SubElement(tc, "skipped", message=f"{r['status']}: {r.get('reason') or ''}".strip())
            out = r.get("output") or {}
            if out.get("stdout") or out.get("stderr"):
                ET.SubElement(tc, "system-out").text = (
                    "[guest output, untrusted]\n" + (out.get("stdout") or "") + (out.get("stderr") or ""))
    for k, v in totals.items():
        root.set(k, str(v))
    ET.indent(root)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


# ---- CTRF ----------------------------------------------------------------------------------------

def _ms(ts: str | None) -> int | None:
    if not ts:
        return None
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp() * 1000)


def ctrf(record: dict) -> str:
    counted = [r for r in record["results"] if r["kind"] in COUNTED_KINDS or r["status"] == "error"]
    tests = []
    for r in counted:
        t = {"name": r["id"], "status": CTRF_STATUS[r["status"]], "duration": int(r["duration_s"] * 1000)}
        if r.get("reason"):
            t["message"] = r["reason"]
        extra = {k: r[k] for k in ("kind", "measure", "unexpected", "vm") if r.get(k) is not None}
        if extra:
            t["extra"] = extra
        tests.append(t)
    start = _ms(record["started"]) or 0
    summary = {"tests": len(tests), "passed": 0, "failed": 0, "skipped": 0, "pending": 0, "other": 0,
               "start": start, "stop": start + int(record["duration_s"] * 1000)}
    for t in tests:
        summary[t["status"]] += 1
    doc = {
        "reportFormat": "CTRF", "specVersion": "0.0.0",
        "results": {
            "tool": {"name": "labtest", "version": record["runner"]["version"]},
            "summary": summary,
            "tests": tests,
            "environment": {"appName": (record.get("project") or {}).get("name"),
                            "commit": (record.get("project") or {}).get("git_commit")},
            "extra": {"run_id": record["run_id"], "verdict": record["verdict"],
                      "exit_reason": record["exit_reason"], "definition": record["definition"]["name"]},
        },
    }
    return json.dumps(doc, indent=2) + "\n"


def render(record: dict, fmt: str) -> str:
    if fmt == "summary":
        return l0_line(record)
    if fmt == "tap":
        return tap_stream(record)
    if fmt == "json":
        return json.dumps(record, indent=2) + "\n"
    if fmt == "junit":
        return junit(record)
    if fmt == "ctrf":
        return ctrf(record)
    raise ValueError("format must be summary, tap, json, junit or ctrf")
