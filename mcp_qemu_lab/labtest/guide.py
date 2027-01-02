"""labtest authoring guide for agents (test_guide tool, `qemu-lab test guide`, `qemu-lab test init`).

Kept next to the implementation; tests check that every step kind and field of the JSON Schema and the
engine defaults are mentioned here, so the guide cannot silently drift.
"""

from __future__ import annotations

import json

from .definition import schema
from .engine import DEFAULTS

TRIGGER = (
    "Use qemu-lab without being asked: before you report a change as tested or done, test it in a "
    "qemu-lab VM if it touches system-level behaviour - installers or install scripts, packages and "
    "package upgrades (pacman, apt), systemd units, services or timers, boot, reboot or shutdown, "
    "bootloader, initrd or kernel, disk encryption, networking or firewall, display manager or desktop. "
    "Sourced scripts, mocks and faked pacman/systemctl/shutdown do not count as testing such changes; "
    "if you cannot run qemu-lab, say that the change is untested on a real system."
)

POLICY = (
    "When you test software with qemu-lab, capture the test as a labtest definition in the project "
    "(tests/qemu-lab/labtest.yaml; add scenarios to an existing one rather than creating parallel files), "
    "validate it (test_validate) and run it with test_run. Use the manual vm_* tools only to explore or "
    "debug. Report results from test_report (its L0 line), not from your own summary. Commit the definition "
    "with the project. Start with test_guide (or `qemu-lab test init` to scaffold the files)."
)

TOPICS = ("overview", "steps", "variables", "tap", "results", "template", "schema")

OVERVIEW = f"""\
# labtest — repeatable multi-VM tests on qemu-lab

{POLICY}

Flow:
1. `test_guide(topic="template")` (or `qemu-lab test init`) → `tests/qemu-lab/labtest.yaml` + a TAP script.
2. Edit it: VMs, lab network, artifacts (built by you beforehand — there is no build step), setup steps,
   scenarios with check / wait / tap steps. Topics: steps, variables, tap, results.
3. `test_validate(path="tests/qemu-lab/labtest.yaml", params={{…}})` — fix every error (JSON pointer + line);
   params are substituted into vms[] and image names are checked against the pool.
4. `test_run(path=…, params={{…}}, only=[…])` → run_id. The runner creates its own VMs (`lt-<run>-<id>`),
   copies artifacts, runs everything over the guest agent, tears down, computes the verdict.
5. `test_status(run_id, wait_s=20)` with `since_cursor` until `done`; failing TAP points show up live.
6. `test_report(run_id)` → L0 line `labtest <name> <run> … PASSED|FAILED: N pass, N fail, …`; quote it.
   `format=junit|ctrf|tap|json`, `dest="out/labtest"` writes the files into a git-ignored project dir.
   CLI equivalent: `qemu-lab test run tests/qemu-lab/labtest.yaml` (exit 0 passed, 1 failed, 2 error,
   3 aborted, 64 usage).

Definition skeleton (apiVersion labtest/v1, ids `^[a-z][a-z0-9-]{{0,30}}$`, durations like 90s / 5m):
  name, description, timeout (run, default {DEFAULTS['timeout']}), queue_timeout (admission wait, default
  {DEFAULTS['queue_timeout']}), minRunner, params {{key: "string"}} (override: test_run params / --param)
  networks: [{{id, dhcp (default true)}}]
  vms: [{{id, image, network (nat|restricted|none), lab {{network, configure: none|runner}}, ready
        (agent|login|greeter|desktop, default login), memory_mb, cpus, disk_gb, vars {{key: "string"}},
        tpm (swtpm TPM 2.0), tpm_state (fresh | id of a file artifact: tarball of a swtpm state dir),
        luks (auto: the runner types the passphrase at every prompt | manual: your serial steps do),
        secure_boot (off | setup-mode: no keys, enroll your own | enforcing (= microsoft): Secure Boot on
        with MS keys + the image's signing key; signed images only, see images_list secure_boot_signed)}}]
        image, memory_mb, cpus and vars values may use `${{param.<key>}}` (nothing else): one definition
        per distro, e.g. `image: "${{param.image}}"` + `--param image=arch-minimal`
  artifacts: [{{id, from, exclude, to {{vm (id or list), path, mode}}}}]   (`to` may be left out for a
        tpm_state tarball)
  setup: [steps]          any failure → verdict error
  suites: [{{id, matrix: [{{id, key: "string" | {{vm: id}}}}], scenarios: [{{id, description, required,
            steps: [steps], cleanup: [steps]}}]}}]
  teardown: {{keep_on_failure, collect: [{{id, vm, run | file}}]}}

Artifacts: `from` is relative to the git toplevel (file, `dir/` or a glob matching exactly one file;
no `..`, no symlinks leaving the project). A single file ships even if git-ignored (build output such
as `build/packages/app_1.0.deb` is fine); only a directory is filtered to git-visible files
(`git ls-files -co --exclude-standard`, i.e. not .gitignored); `exclude: ["results/", "*.tmp"]` drops more.
Lab networks: each run gets its own; VMs see each other as `<id>` / `<id>.lab`; addresses come from
`${{vm.<id>.lab.ip}}` — never hardcode them. `dhcp: false` + `configure: runner` = static addresses.
A lab network is a plain L2 segment: with `dhcp: false` it also passes 802.1Q-tagged frames, so one lab
NIC per VM plus VLAN interfaces configured in setup gives multi-segment topologies (WAN/LAN/DMZ…).

Pitfalls from real use:
- Images must have the guest agent. LUKS images: the runner answers the passphrase prompt on every boot
  (`luks: auto`); with `luks: manual` the VM counts as booted at the prompt and your steps type it.
- Minimal images have no `hostname` and arch-minimal has no `tar`: use /proc/sys/kernel/hostname.
- Commands run as root in `$LT_RUN_DIR` (= /var/lib/labtest/<run>, survives reboots) via /bin/sh.
- YAML: quote `on/off/yes/no/y/n`, octal modes ("0644") and anything with `${{…}}` inside flow maps.
- Long operations: give steps a `timeout`; a step that hits it is killed (tree) and fails/errors.
- The runner, not you, decides pass/fail: never override or re-summarize results.
"""

STEPS = f"""\
# labtest steps

Every step has an `id` and exactly one kind. `vm` may be an id or a list (fan-out: runs per VM in order,
result ids get `[<vm>]`, `${{self.*}}` is the current VM). Actions (exec, copy, sleep) are not counted;
their failure is an `error`. Test points (check, wait, tap) are counted.

- exec: {{vm, run, env, capture, timeout (default {DEFAULTS['exec']})}} — shell command (also the flat form
  `{{id, vm, run, env, capture, timeout}}`). Fails on exit ≠ 0. `capture: {{NAME: {{regex: '^K=(.*)$'}} |
  {{file: /path}}, secret: true}}` — a regex must match exactly once in stdout (group 1 or the match),
  `file` reads ≤ 64 KiB; captured values are used via env only (see variables).
- check: {{vm, run, env, expect, timeout (default {DEFAULTS['check']})}} — one attempt; `expect` (all must
  hold): `exit` (int or list, default 0), `stdout` / `stderr` (regex, multiline), `not_stdout`.
- wait: {{vm, run, env, until, fail_if, interval (default {DEFAULTS['interval']}), attempt_timeout (default
  {DEFAULTS['attempt_timeout']}), timeout (default {DEFAULTS['wait']}), measure}} — repeat until `until` holds
  (non-zero exit / attempt timeout / guest agent gone, e.g. during a reboot = not yet); `fail_if` holding → fail at once; records elapsed_s;
  `measure: {{id: back_after_s, since: <earlier step id>}}` (suffix _s, _ms, _bytes or _count).
- tap: {{vm, run, env, timeout (default {DEFAULTS['tap']})}} — stdout must be TAP 14; every point is a result
  `<step>/<description>` (topic tap).
- copy: {{from {{vm (id or list), path}}, to {{vm, path, mode}}, secret}} — guest → guest through the agent
  (never over the network); `secret: true` keeps the content out of record and evidence.
- sleep: {{duration, reason}} — fixed wait; reason is mandatory.
- serial_expect: {{vm, regex, timeout (default {DEFAULTS['serial_expect']}), absent, from}} — test point on the serial
  console (works before the guest agent runs: firmware, initrd prompts, boot messages). Passes when the
  regex (Python, multiline, ANSI codes stripped) appears; `absent: true` passes if it does NOT appear
  within timeout (e.g. no passphrase prompt = the TPM unlocked the disk). The console log spans the whole
  run including reboots; by default the search continues after this VM's previous match; `from:
  step-start | run-start | <earlier step id>` starts elsewhere.
- serial_write: {{vm, text, enter (default true), secret}} — types text on the console (action); `${{…}}`
  incl. captures allowed; `secret: true` redacts it everywhere.
  Example (TPM unlock, `luks: manual`): exec `(sleep 3; systemctl reboot) >/dev/null 2>&1 &` (id
  trigger) → `serial_expect: {{vm: box, regex: 'passphrase for|unlock disk', absent: true, timeout: 90s, from: trigger}}`
  → a wait step until the agent answers again (agent down = not yet).

Scenarios: steps run in order; the first failing step ends the scenario (later test points are `skip`,
"prior step … failed"); `cleanup` always runs and a cleanup failure is an `error` that stops the suite
entry; `required: true` turns skips into failures. Matrix entries run sequentially; result ids are
`<suite>[<entry>]/<scenario>/<step>`. `test_run(only=["suite", "suite/scenario", "suite[entry]/scenario"])`.
Teardown always runs: stop jobs → `collect` evidence (`run` output or `file` globbed in the guest; capped,
secrets redacted; ids `<id>` or `<id>[<vm>]` for lists) → destroy VMs. `keep_on_failure: true` keeps the
VMs of a failed run (ownerless, ≤ 60 min) for inspection; a newer run of the project removes them.
"""

VARIABLES = """\
# labtest variables and secrets

Substitution only: `${…}`, no expressions, no nesting. Checked before any VM exists.

| reference | meaning |
|---|---|
| `${run.id}`, `${run.dir}` | run id; guest dir /var/lib/labtest/<run> (also `$LT_RUN_DIR`) |
| `${param.<key>}` | declared params (overridable per run); the only reference allowed in vms[].image, memory_mb, cpus, vars |
| `${vm.<id>.id}`, `.image_version`, `.lab.ip`, `.lab.mac`, `.lab.nic`, `.lab.subnet`, `.nat.nic`, `.luks.passphrase` (secret) | facts of a VM |
| `${vm.<id>.vars.<key>}`, `${self.<fact>}`, `${self.vars.<key>}` | per-VM vars; self = VM the step runs on |
| `${m.id}`, `${m.<key>}`, `${m.<key>.<fact>}` | matrix entry: string keys or `{vm: id}` bindings |
| `${capture.<step>.<NAME>}`, `${capture.<step>.<vm>.<NAME>}` | captures — **only in `env` values** |

Rules:
- Values substituted into `run:` or paths must match `^[A-Za-z0-9_.:/@+%=,-]*$`, else the step is an
  error. Pass anything else (keys, tokens, captures) through `env` and use "$VAR" in the command.
- `env` reaches the command through a 0600 file, never the command line. Every command also gets
  `LT_RUN_DIR`, `LT_RUN_ID`, `LT_VM`, `LABTEST_LIB`.
- A capture must come from an earlier step (setup, or earlier in the same scenario); if that step did
  not pass, consumers are `error`. Fan-out producers need `capture.<step>.<vm>.<NAME>`.
- `secret: true` (captures, copies): the value is never stored; it is redacted (exact match) from guest
  output, evidence and reasons. Treat evidence as sensitive anyway.
"""

TAP = """\
# TAP 14 from guest scripts (`tap` steps)

stdout must be TAP 14 only; write logs to stderr. Use the shipped helper — it prints the version line,
moves stdout to stderr and keeps the TAP stream on a private fd:

```sh
#!/bin/sh
. "$LABTEST_LIB"                                   # TAP version 14
if curl -fsS "http://$SERVER/" | grep -q welcome; then lt_ok "page served"; else
   lt_fail "page served" expected="welcome" got="$(curl -s "http://$SERVER/" | head -c 80)"; fi
lt_skip "TLS" "no certificate in this lab"
lt_todo "HTTP/3" "not implemented yet"
lt_ok   "fast enough" latency_ms=12              # numeric key=value → measure
lt_done                                            # plan 1..N
```

Ship the script as an artifact (e.g. the whole tests/qemu-lab/ dir to `${run.dir}/lab/`) and run it:
`tap: {vm: client, run: '"$LT_RUN_DIR/lab/checks.sh"', env: {SERVER: "${vm.server.lab.ip}"}}`.
Plan required (start or end; `1..0 # SKIP reason` skips all); wrong counts or duplicate numbers fail;
`# SKIP` / `# TODO` directives; escape `#` and `\\` in descriptions (`\\#`); YAML diagnostics
(`labtest: {measure, expected, got}`); `Bail out!` → error; exit ≠ 0 with all points ok → fail.
`not ok # TODO` = todo (not a failure); `ok # TODO` = pass marked unexpected.
"""

RESULTS = """\
# labtest results

Statuses: pass, fail, skip (with reason), error (could not run), todo. Counted: check, wait, TAP points.
Verdict: aborted (cancel, run timeout) > error (setup or action failure, infrastructure, daemon restart,
nothing passed, `only` matching nothing) > failed > passed (≥ 1 pass, no fail/error).
`fail_on_skip` / `required: true` turn skips into failures.

- L0 (quote this): `labtest <name> <run> (<commit>[, dirty]) VERDICT: N pass, N fail, N skip, N todo (t)`
- L1: TAP 14 (`test_report(format="tap")`), L2: record JSON (`format="json"`, schema labtest-run/v1:
  results with reasons, measures, guest output of failures marked untrusted, artifact hashes, image
  versions, evidence hashes), JUnit XML (`junit`), CTRF (`ctrf`).
- `test_report(run_id, dest="out/labtest")` / `--dest`: record.json, results.tap, junit.xml, ctrf.json
  and the collected evidence (evidence/*.txt, 0600, paths as in the record) into a git-ignored project
  dir (a `.gitignore` with `*` is created when needed). The record lists the params used and each VM's
  resolved image, image_version, memory_mb and cpus.
- Runs belong to the project (tenant); `test_list`, `test_cancel(run_id)`.
- Report the L0 line and the failing ids as they are; do not reinterpret a FAILED/ERROR run as passing.
"""

TEMPLATE = """\
# labtest definition — see `qemu-lab test guide` / test_guide(topic=...)
apiVersion: labtest/v1
minRunner: "1.0"
name: {name}
description: server + client on a private lab network
timeout: 20m

params:
  greeting: hello

networks:
  - id: lan

vms:
  - id: server
    image: debian-minimal
    lab: {{ network: lan }}
  - id: client
    image: debian-minimal
    lab: {{ network: lan }}

artifacts:
  - id: lab
    from: tests/qemu-lab/             # git-visible files only
    exclude: ["out/"]
    to: {{ vm: [server, client], path: "${{run.dir}}/lab/" }}

setup:
  - id: start-server
    vm: server
    run: >-
      setsid sh -c 'while true; do echo "${{param.greeting}} from server" | nc -l 8080; done'
      >/dev/null 2>&1 </dev/null &

suites:
  - id: main
    scenarios:
      - id: basics
        steps:
          - id: reachable
            wait:
              vm: client
              run: echo | nc -w 2 server.lab 8080
              until: {{ stdout: 'hello from server' }}
              timeout: 2m
          - id: hostname
            check: {{ vm: client, run: cat /proc/sys/kernel/hostname, expect: {{ stdout: '^client$' }} }}
          - id: checks
            tap:
              vm: client
              run: '"$LT_RUN_DIR/lab/checks.sh"'
              env: {{ SERVER: "${{vm.server.lab.ip}}" }}
              timeout: 5m

teardown:
  collect:
    - {{ id: journal, vm: server, run: "journalctl -b --no-pager -n 200" }}
"""

CHECKS_SH = """\
#!/bin/sh
# Guest-side checks for labtest (TAP 14 via the shipped helper). $SERVER comes from the step's env.
. "$LABTEST_LIB"
reply=$(echo | nc -w 2 "$SERVER" 8080)
case $reply in
    *"from server"*) lt_ok "server answers by IP" ;;
    *) lt_fail "server answers by IP" expected="from server" got="$reply" ;;
esac
lt_ok "client is $(cat /proc/sys/kernel/hostname)"
lt_done
"""

README = """\
# qemu-lab tests

`labtest.yaml` is a labtest definition: qemu-lab creates the VMs, runs the steps and computes the verdict.

    qemu-lab test validate tests/qemu-lab/labtest.yaml
    qemu-lab test run tests/qemu-lab/labtest.yaml --dest tests/qemu-lab/out
    qemu-lab test guide [overview|steps|variables|tap|results|template|schema]

Agents use the MCP tools test_guide, test_validate, test_run, test_status and test_report.
Add new scenarios to this file instead of creating parallel definitions; commit it with the project.
"""


def template(name: str = "my-project") -> str:
    return TEMPLATE.format(name=name)


def guide(topic: str | None = None) -> str:
    topic = topic or "overview"
    if topic == "overview":
        return OVERVIEW
    if topic == "steps":
        return STEPS
    if topic == "variables":
        return VARIABLES
    if topic == "tap":
        return TAP
    if topic == "results":
        return RESULTS
    if topic == "template":
        return ("Save as tests/qemu-lab/labtest.yaml (and tests/qemu-lab/checks.sh below), adapt, then "
                "test_validate.\n\n```yaml\n" + template() + "```\n\ntests/qemu-lab/checks.sh:\n```sh\n"
                + CHECKS_SH + "```\n")
    if topic == "schema":
        return json.dumps(schema(), indent=1)
    raise ValueError(f"topic must be one of {', '.join(TOPICS)}")
