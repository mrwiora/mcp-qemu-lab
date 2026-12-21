from mcp_qemu_lab.labtest.tap import parse, results


def statuses(text, prefix=""):
    return [(r.name, r.status) for r in results(parse(text), prefix)]


def test_spec_example_with_diagnostics_and_directives():
    text = """TAP version 14
ok 1 - S0 baseline applied
not ok 2 - B outage observed
  ---
  labtest:
    expected: ">0 s"
    got: "0 s"
  ...
ok 3 - M DoT forwarding # SKIP lab egress blocks 853
ok 4 - B self-healed
  ---
  labtest:
    measure: {outage_s: 13}
  ...
not ok 5 - known bug # TODO fix later
ok 6 - fixed already # todo
1..6
"""
    rs = results(parse(text))
    assert [(r.name, r.status) for r in rs] == [
        ("S0 baseline applied", "pass"), ("B outage observed", "fail"), ("M DoT forwarding", "skip"),
        ("B self-healed", "pass"), ("known bug", "todo"), ("fixed already", "pass")]
    assert rs[1].reason == "expected '>0 s', got '0 s'"
    assert rs[2].reason == "lab egress blocks 853"
    assert rs[3].measure == {"outage_s": 13}
    assert rs[5].unexpected and not rs[4].unexpected


def test_plan_problems_fail():
    assert ("TAP stream", "fail") in statuses("TAP version 14\nok 1 - a\n")  # no plan
    assert ("TAP stream", "fail") in statuses("TAP version 14\n1..3\nok 1 - a\nok 2 - b\n")  # too few
    assert ("TAP stream", "fail") in statuses("TAP version 14\n1..2\nok 1 - a\nok 1 - b\n")  # duplicate
    assert ("TAP stream", "fail") in statuses("TAP version 14\n1..2\nok 1 - a\nok 3 - b\n")  # out of range
    assert ("TAP stream", "fail") in statuses("ok 1 - a\n1..1\n")  # no version line
    assert ("TAP stream", "fail") in statuses("TAP version 14\nok 1\n1..1\nok 2\n")  # plan in the middle
    assert statuses("TAP version 14\n1..1\nok - unnumbered\n") == [("unnumbered", "pass")]
    assert statuses("") == [("TAP stream", "fail")]


def test_skip_all_and_bail_out():
    assert statuses("TAP version 14\n1..0 # SKIP no network\n") == [("(all)", "skip")]
    r = statuses("TAP version 14\n1..3\nok 1 - a\nBail out! disk full\nok 2 - b\n")
    assert r == [("a", "pass"), ("Bail out", "error")]


def test_escaping():
    r = results(parse("TAP version 14\nok 1 - a \\# not a directive \\\\ x # SKIP real\n1..1\n"))
    assert r[0].name == "a # not a directive \\ x" and r[0].status == "skip"


def test_subtests():
    text = """TAP version 14
    # Subtest: group
    ok 1 - inner a
    not ok 2 - inner b
    1..2
not ok 1 - group
ok 2 - after
1..2
"""
    assert statuses(text) == [("group/inner a", "pass"), ("group/inner b", "fail"), ("after", "pass")]
    mismatch = text.replace("not ok 1 - group", "ok 1 - group")
    assert ("TAP stream", "fail") in statuses(mismatch)


def test_yaml_safety():
    alias = "TAP version 14\nok 1 - a\n  ---\n  x: &a 1\n  y: *a\n  ...\n1..1\n"
    assert ("TAP stream", "fail") in statuses(alias)
    unterminated = "TAP version 14\nok 1 - a\n  ---\n  x: 1\n1..1\n"
    assert ("TAP stream", "fail") in statuses(unterminated)
    bad_measure = "TAP version 14\nok 1 - a\n  ---\n  labtest: {measure: {x_s: nope, y_s: 2}}\n  ...\n1..1\n"
    assert results(parse(bad_measure))[0].measure == {"y_s": 2}


def test_prefix_and_comments():
    assert statuses("TAP version 14\n# comment\npragma +strict\n1..1\nok 1 - x\n", "s[e]/c/run/") == [
        ("s[e]/c/run/x", "pass")]


def test_failing_description_for_live_progress():
    from mcp_qemu_lab.labtest.tap import failing_description as fd
    assert fd("not ok 3 - B outage observed") == "B outage observed"
    assert fd("not ok 4 - known # TODO later") is None
    assert fd("not ok 5 - skipped # SKIP n/a") == "skipped"
    assert fd("ok 1 - fine") is None and fd("not ok 7") == "#7" and fd("noise") is None
    assert fd("not ok 2 - a \\# b") == "a # b"
