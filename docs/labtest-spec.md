# qemu-lab test protocol (labtest) — v0.3 (agreed for v1 implementation)

Status: reviewed (independent design review of v0.1, §12) and checked by the
implementer (mcp-qemu-lab, §13); §13 points are folded into the normative text.
Authors: the definition/contract was written by a downstream project with
multi-VM firewall tests (called `examplefw` in the examples) and implemented in
mcp-qemu-lab. The user guide is [labtest.md](labtest.md).

Normative words MUST / MUST NOT / SHOULD / MAY as in RFC 2119 / RFC 8174.

## 0. Goals and non-goals

1. One definition describes a test (topology, artifacts, setup, scenarios,
   checks); any agent, human or CI re-runs it the same way. Reproducibility is
   bounded by what guests download (package mirrors): the record pins image
   versions and artifact hashes; use `network: restricted|none` where possible.
2. Deterministic execution by qemu-lab — not by an LLM re-interpreting steps.
3. Results at three levels: L0 verdict (passed/failed), L1 TAP 14 stream,
   L2 run record (JSON) with converters to JUnit XML and CTRF.
4. Fail closed: anything not verified is `fail` or `error`, or a `skip` that is
   visible in every result level; never a silent pass.

Non-goals (v1): GUI/screen-driven tests (agents may still drive them manually,
but that is not a labtest result), performance benchmarks, resuming runs across
daemon restarts.

```mermaid
flowchart LR
  subgraph client["client front-end (CLI / stdio proxy, runs as the user in the project)"]
    def["labtest.yaml / .json"] --> fe["parse · validate · resolve artifacts<br/>inside git toplevel · hash · bundle"]
    fe2["write reports to dest<br/>(only if git-ignored)"]
  end
  fe -- "resolved definition (JSON) + artifact bundle" --> eng
  subgraph daemon["qemu-lab daemon (never opens tenant host paths, never runs host commands)"]
    eng["runner engine<br/>run-owned VMs · QGA only"] --> rec[("run dir: record, TAP, evidence")]
  end
  eng -- "QGA exec / file / copy" --> vms["VMs lt-&lt;run&gt;-&lt;name&gt;<br/>lab network lt-&lt;run&gt;-&lt;net&gt;"]
  vms -- "TAP 14 on stdout (tap steps)" --> eng
  rec --> fe2
```

## 1. Architecture: client front-end and daemon engine (normative)

* The **front-end** (qemu-lab CLI and the stdio proxy, both running as the user
  in the project) parses the definition, validates it, resolves every
  `artifacts[].from` inside the **git toplevel** (rejects `..`, symlinks that
  leave it, non-regular files, globs matching ≠ 1 file), computes SHA-256,
  packs an artifact bundle (tar) and submits `{definition (JSON), bundle}`.
  It also writes reports to a project `dest` (§8.4). Bundles are not sent inside
  JSON messages: the front-end requests an upload slot (`run_prepare` → slot id,
  max size), streams the tar in chunks over the daemon socket and then submits
  `{definition, slot}`; the daemon reads only its own slot files.
* The **daemon engine** accepts only that resolved JSON plus the bundle. It MUST
  NOT open a tenant-supplied host path, MUST NOT run host processes, and talks to
  guests only over QGA and the serial console — never over the guest network
  (this is why lock-out tests cannot lock out the runner).
* Front-end and daemon run as the same uid: "the daemon never opens tenant
  paths" is a design rule (keeps HTTP-token tenants and remote use safe), **not**
  a privilege boundary — nothing may rely on it as one.
* **HTTP-token tenants** (no project root): inline definition only; artifacts
  only from admin-configured `[shares]`.
* There is no host build step. Building is the caller's job
  (`make arch-pkg && qemu-lab test run …`); the record pins artifact hashes.

## 2. Definition format

* Data model: JSON, validated with **JSON Schema draft 2020-12**
  (`labtest-v1.schema.json`, `$id` versioned, `additionalProperties: false`
  everywhere). Canonical file: `labtest.json`.
* `labtest.yaml` is accepted by the front-end as a **restricted YAML subset**:
  YAML 1.2 core schema semantics, no anchors/aliases/tags, no duplicate keys;
  scalars that YAML 1.1 would reinterpret (`on`, `no`, `0644`, `1:30`) MUST be
  quoted — the front-end rejects them unquoted. The daemon receives JSON only.
* Durations: `^[0-9]+(ms|s|m|h)$`. Timestamps: RFC 3339, UTC.
* Ids (`id` of VMs, networks, steps, scenarios, matrix entries):
  `^[a-z][a-z0-9-]{0,30}$`, unique within their scope; every step and check has
  an `id` (stable result ids).
* `apiVersion: labtest/v1`. Additive changes stay v1; an older runner rejects a
  newer v1 file with unknown keys — intended fail-closed behaviour; `minRunner`
  states the required runner version.

## 3. Definition (v1)

Example: examplefw's suite in v1 form (guest-driven scenarios, see §3.5).

```yaml
apiVersion: labtest/v1
minRunner: "1.0"
name: examplefw-firewall
description: Controller + Arch (package) and Debian (install.sh) firewalls
timeout: 75m                         # whole run, excluding admission queueing
queue_timeout: 10m                   # waiting for capacity for the whole topology

params:                              # strings; --param key=value overrides
  forwarder: "9.9.9.9"

networks:
  - id: lan
    dhcp: true                       # lab DHCP; false = static (see vms[].lab.configure)

vms:
  - id: ctl
    image: arch-minimal              # MUST have qga: true; LUKS images are rejected in v1
    network: nat
    lab: { network: lan, configure: none }
    ready: login
  - id: fwa
    image: arch-minimal
    network: nat
    lab: { network: lan, configure: none }
    vars: { branch: fw-arch, n: "3" }            # ${vm.fwa.vars.branch} / ${self.vars.n}
  - id: fwd
    image: debian-minimal
    network: nat
    lab: { network: lan, configure: none }
    vars: { branch: fw-deb, n: "4" }

artifacts:                           # resolved by the front-end inside the git toplevel
  - id: pkg
    from: "packaging/arch/out/examplefw-0.1.0-1-x86_64.pkg.tar.zst"
    to: { vm: fwa, path: "${run.dir}/examplefw.pkg.tar.zst", mode: "0644" }
  - id: src
    from: "dist/examplefw-src.tar.gz"
    to: { vm: fwd, path: "${run.dir}/examplefw-src.tar.gz" }
  - id: lab
    from: "tests/qemu-lab/"          # directory → one tar, unpacked at path
    to: { vm: [ctl, fwa, fwd], path: "${run.dir}/lab/" }

setup:                               # ordered; any failure → run verdict error
  - id: install-arch
    vm: fwa
    run: pacman -U --noconfirm "$LT_RUN_DIR/examplefw.pkg.tar.zst"
    timeout: 5m
  - id: install-deb
    vm: fwd
    run: cd "$LT_RUN_DIR" && tar xzf examplefw-src.tar.gz && cd examplefw && packaging/install.sh
    timeout: 10m
  - id: ctl-setup
    vm: ctl
    run: '"$LT_RUN_DIR/lab/ctl-setup.sh" "$NIC" fd00:77::2/64'
    env: { NIC: "${vm.ctl.lab.nic}" }
    capture:                         # exactly one match required, else the step fails
      SIGNING_PUB: { regex: '^SIGNING_PUB=(.*)$' }
      ADMIN_PUB:   { regex: '^ADMIN_PUB=(.*)$' }
      HOST_PUB:    { regex: '^HOST_PUB=(.*)$' }
  - id: fw-setup
    vm: [fwa, fwd]                   # fan-out, sequential in v1; ${self.*} = current VM
    run: >-
      "$LT_RUN_DIR/lab/fw-setup.sh" "$CTL_IP" "$CTL_HOSTKEY" "$SIGNER" "$ADMIN"
      "$BRANCH" "$IP4" "fd00:77::$N"
    env:                             # captures reach commands ONLY via env (§4)
      CTL_IP: "${vm.ctl.lab.ip}"
      CTL_HOSTKEY: "${capture.ctl-setup.HOST_PUB}"
      SIGNER: "${capture.ctl-setup.SIGNING_PUB}"
      ADMIN: "${capture.ctl-setup.ADMIN_PUB}"
      BRANCH: "${self.vars.branch}"
      IP4: "${self.lab.ip}"
      N: "${self.vars.n}"
    capture:
      DEPLOY_PUB: { regex: '^DEPLOY_PUB=(.*)$' }      # per VM: ${capture.fw-setup.fwa.DEPLOY_PUB}
  - id: tokens
    copy:                            # guest → guest via QGA, never via the host project
      from: { vm: [fwa, fwd], path: /etc/examplefw/api-token }
      to:   { vm: ctl, path: "/root/tokens/${self.id}", mode: "0600" }
      secret: true                   # content never enters record or evidence
  - id: certs
    copy:
      from: { vm: [fwa, fwd], path: /etc/examplefw/tls.crt }
      to:   { vm: ctl, path: "/root/certs/${self.id}.crt" }
  - id: deploy-keys
    vm: ctl
    run: >-
      printf 'restrict,command="git-ro" %s\n' "$K1" "$K2" > /srv/git/.ssh/authorized_keys &&
      chown fwgit /srv/git/.ssh/authorized_keys && chmod 600 /srv/git/.ssh/authorized_keys
    env:
      K1: "${capture.fw-setup.fwa.DEPLOY_PUB}"
      K2: "${capture.fw-setup.fwd.DEPLOY_PUB}"
  - id: start
    vm: [fwa, fwd]
    run: systemctl enable --now examplefw-boot.service examplefw.service

suites:
  - id: firewall
    matrix:                          # entries run sequentially in v1 (§3.4)
      - { id: arch,   target: { vm: fwa } }
      - { id: debian, target: { vm: fwd } }
    scenarios:
      - id: all
        required: true               # a skip of this scenario counts as fail
        steps:
          - id: run
            tap:                     # guest script speaking TAP 14 (§6)
              vm: ctl
              run: >-
                "$LT_RUN_DIR/lab/run-scenarios.sh" "$NAME" "$IP" "$N" "$BRANCH" "unbound fail2ban"
              env:
                NAME: "${m.target.id}"
                IP: "${m.target.lab.ip}"
                N: "${m.target.vars.n}"
                BRANCH: "${m.target.vars.branch}"
              timeout: 40m
        cleanup: []

teardown:                            # always runs (also after errors, cancel, run timeout)
  keep_on_failure: false             # true: VMs survive for inspection (§7.3)
  collect:                           # evidence (§8.3); be specific, evidence is sensitive
    - { id: agent-journal, vm: [fwa, fwd], run: "journalctl -u examplefw -u examplefw-boot -u 'examplefw-rollback*' --no-pager -o short-precise" }
    - { id: results, vm: ctl, file: "/root/results-*.log" }
```

### 3.1 Topology

* `vms[].lab.configure`: `none` (guest manages its lab NIC itself — required
  for systems under test that own their network config) or `runner` (on a
  `dhcp: false` network the runner applies the reserved address with a
  systemd-networkd drop-in matched by MAC, as documented by qemu-lab). The
  address is always exposed as `${vm.<id>.lab.ip}`; subnets are allocated per
  run, so scripts MUST take addresses from variables, never hardcode them.
* Real names are namespaced: VM `lt-<run_id>-<id>`, lab network
  `lt-<run_id>-<id>`. The logical id is the guest hostname and the name in the
  lab `/etc/hosts` block. Runs never share a segment with each other or with
  manually created VMs. The runner sets the guest hostname to the logical id
  (images ship a static one); the lab `/etc/hosts` block carries it as an alias.
* `${vm.<id>.lab.nic}` (guest interface name) is resolved via QGA by MAC after
  the VM is ready, and again after every reboot.
* Admission is for the **whole topology** (atomic reservation of the summed
  RAM/vCPU/disk inside qemu-lab's admission lock): the run waits up to `queue_timeout`
  for capacity for all VMs at once (not counted against `timeout`); expiry →
  verdict `error`.

### 3.2 Steps (v1)

Actions (failure = scenario `error`, not a counted test point):

| step | meaning |
|---|---|
| `exec` (`vm`, `run`, `env`, `capture`, `timeout`) | shell command via QGA as a background job + polling (never a blocking exec); killed with its process tree on timeout. `vm` may be a list (fan-out, sequential in v1). |
| `copy` (`from`, `to`, `mode`, `secret`) | guest → guest file copy via QGA (≤ `max_file_transfer_mb`) |
| `sleep` (`duration`, `reason`) | fixed wait; `reason` is mandatory |

Test points (counted, §8.1):

| step | meaning |
|---|---|
| `check` (`vm`, `run`, `env`, `expect`) | assertion; MUST NOT change state by convention |
| `wait` (`vm`, `run`, `until`, `fail_if`, `interval`, `attempt_timeout`, `timeout`, `measure`) | repeat `run` until `until` holds. Non-zero exit or attempt timeout = "not yet". `fail_if` → fail immediately. Records `elapsed_s`; `measure: {id: back_after_s, since: <step-id>}` records time since the start of an earlier step. |
| `tap` (`vm`, `run`, `env`, `timeout`) | guest script whose **stdout is TAP 14 only** (§6); each test point becomes a counted sub-result |

`expect` / `until` / `fail_if` operators (all listed must hold): `exit`
(int or list, default 0), `stdout` / `stderr` (regex, multiline, matched
against at most 1 MiB), `not_stdout`. Structured matching is done in the
guest (`jq -e …`), not by the runner.

### 3.3 Scenario semantics

* Scenarios of a suite entry run sequentially in file order.
* The first failing step ends the scenario; remaining steps are `skip`
  ("prior step failed"). `cleanup` steps always run; a cleanup failure sets the
  scenario to `error` and stops the suite entry (VM state unknown).
* Timeouts: step timeout inside a scenario → `fail` (test point) or `error`
  (action); in setup/teardown → `error`; run timeout or cancel → `aborted`.
  The output so far is attached.
* A guest reboot during an `exec`/`check`/`tap` invalidates the job → `error`.
* `required: true` on a scenario: a skip counts as `fail`.

### 3.4 Matrix and scoping

* Every matrix entry has an `id`; keys MAY bind a VM (`target: {vm: fwa}`),
  then `${m.target.*}` resolves like `${vm.fwa.*}` (no nested `${…}`).
* v1: entries run **sequentially**. (Parallel entries are deferred; when added
  they will require that no two concurrently running entries touch the same VM
  with state-changing steps.)
* Scopes: run → suite entry → scenario; captures and step ids resolve innermost
  first. Result ids: `<suite>[<entry>]/<scenario>/<step>`.

### 3.5 Native vs guest-driven scenarios

v1 deliberately keeps timing-heavy logic (outage monitors, reboot detection,
"back after N s") inside guest scripts, which report via TAP 14 (§6). Native
`monitor`, `wait_reboot` and `power` steps are specified in §11 (deferred).

## 4. Variables and secrets

Substitution only (`${…}`), no expressions, no nesting.

| source | examples | allowed in |
|---|---|---|
| runner facts | `vm.<id>.lab.ip/.mac/.nic/.subnet`, `vm.<id>.nat.nic`, `vm.<id>.id`, `vm.<id>.image_version`, `self.*` (fan-out), `m.*`, `run.id`, `run.dir` (= `/var/lib/labtest/<run_id>` in the guest; survives guest reboots) | `run`, paths, `env` |
| `vm.<id>.vars.*`, `self.vars.*`, `param.*` | `branch`, `n` | `run`, paths, `env` |
| captures `capture.<step>.NAME`, `capture.<step>.<vm>.NAME` | keys, ids | **`env` only** |

* Values substituted into `run:` or paths MUST match `^[A-Za-z0-9_.:/@+%=,-]*$`;
  otherwise the step is `error`. A capture reference inside `run:` is a
  definition error. This prevents shell injection from guest-produced values.
* `env` is delivered as a 0600 file in `${run.dir}` read by the runner's
  wrapper — never via argv — because qemu-lab persists command lines
  (`execs[pid].command` in VM metadata) and the guest process list is visible.
  The wrapper also exports `LT_RUN_DIR`, `LT_RUN_ID`, `LT_VM`, `LABTEST_LIB`.
* Static validation (before any VM exists): every reference names a declared
  VM, var, param, matrix key, or a capture produced by an earlier step on every
  path. Run time: a capture whose producing step did not pass makes the
  consumer `error`; a capture regex with 0 or > 1 matches fails the producer.
  `capture: {file: /path}` captures a file's content (≤ 64 KiB).
* `secret: true` (on captures and copies): the value is never written to the
  record, TAP or evidence — the record stores only `{secret: true, length}` —
  and every secret value is redacted by exact match from all evidence and
  guest output. Evidence is still to be treated as sensitive.

## 5. Agent interface (normative split)

* An agent MAY: write the definition, `test_validate`, `test_run`, poll
  `test_status`, read `test_report`, inspect kept VMs.
* An agent MUST NOT be needed to: shuttle values between VMs, measure time,
  decide skips, compute the verdict, tear down. There is **no tool to set or
  override a result**; an agent's summary is not a result.
* Guest output returned by `test_status`/`test_report` is untrusted data:
  capped, marked as guest output, structured results first, logs only on request.

## 6. Guest result stream: TAP 14

Guest scripts in `tap` steps emit TAP 14 (testanything.org, TAP version 14):

* stdout is TAP only; logs go to stderr (QGA separates the streams).
  `labtest.sh` reserves the TAP fd so tool output cannot be misparsed.
* First line `TAP version 14`. A plan (`1..N`) at the start or the end is
  required; `1..0 # SKIP <reason>` skips the whole stream. Missing plan, fewer
  or more points than planned, duplicate or out-of-range numbers → `fail`.
* Test points `ok N - desc` / `not ok N - desc`; directives `# SKIP`, `# TODO`
  (case-insensitive). `#` and `\` in descriptions MUST be escaped (`\#`, `\\`).
* YAML diagnostics directly after a test point, indented 2 spaces, between
  `---` and `...`. labtest's extensions are namespaced under `labtest:`:
  `labtest: { measure: { outage_s: 13 }, expected: "...", got: "...", evidence: [/path] }`.
  The runner parses it with a safe loader (no anchors/aliases/tags; depth and
  size caps).
* Subtests: 4-space indentation, optional `# Subtest: <name>`, closed by the
  parent test point, whose status MUST match the subtest result.
* `Bail out!` → `error`, the step stops.
* Script exit code ≠ 0 with all points `ok` → `fail` ("script error").
* `not ok # TODO` → status `todo` (not a failure); `ok # TODO` → `pass` with
  `unexpected: true`, shown in L0.

Helper `labtest.sh` (POSIX sh, shipped by qemu-lab, copied to
`${run.dir}/labtest.sh`, path exported as `LABTEST_LIB`; nothing is installed
into the system under test):

```sh
. "$LABTEST_LIB"            # prints "TAP version 14", moves stdout to the TAP fd
lt_ok   "S0 baseline applied"
lt_fail "B outage observed" expected=">0 s" got="0 s"
lt_skip "M DoT forwarding" "lab egress blocks 853"
lt_ok   "B self-healed" outage_s=13          # key=value → labtest.measure
lt_done                                      # trailing plan 1..N
```

## 7. Lifecycle, isolation, resources

### 7.1 Run-owned VMs

* A run belongs to the **tenant**, not to the session that started it: it
  continues if that session ends, and any session of the tenant may
  `test_status`/`test_report`/`test_cancel` it.
* VMs of a run have `owner = {run: <run_id>}`: exempt from the session-end and
  idle rules; TTL set at creation to the remaining run timeout + grace, so the
  existing reaper destroys them even if the runner dies.
* Not adoptable. While the run is active, mutating per-VM tools from sessions
  are refused; read-only tools (`vm_info`, `screenshot`, `serial_read`) work.
  `vm_destroy_mine` does not touch them; `test_cancel` does.

### 7.2 Teardown

Always runs. Order: stop jobs → `collect` → destroy VMs and lab networks.
There is no option to skip teardown.

### 7.3 keep_on_failure

If the verdict is not `passed` and `keep_on_failure: true`, VMs are handed to
the tenant as ordinary, ownerless VMs (adoptable, idle rule applies, TTL ≤ 60 min)
— the starting session may be gone. At most one kept run per
tenant: a new run first destroys the previously kept VMs.

### 7.4 Limits (admin config, like `max_vm_*`)

Caps that protect the daemon, with generous defaults: steps, captured output
per step (truncated with a marker), evidence bytes per run, bundle size,
`runs/` disk quota, `runs_keep_days` (14). VMs per run and concurrent runs per
tenant are optional (default unlimited; admission is resource-based, as for all
qemu-lab VMs). Tenant regexes (`expect`, `capture`) use a regex engine with a
per-match timeout (Python `regex` package, `timeout=`), on input capped at 1 MiB,
in a thread executor — the daemon event loop never blocks (Python `re` has no
timeout). Runs are tenant-scoped: another tenant's run id
is "no such run".

### 7.5 Daemon restart (v1)

`qemu-lab drain` refuses new runs, waits for active ones and then exits — use
it for deploys. An unplanned daemon restart ends active runs with verdict
`error` ("daemon restarted").
On start, the daemon reconciles: collects evidence from VMs labelled with the
run, then destroys them. Resume is deferred.

## 8. Results

### 8.1 Counting and verdict

* Test points: `check`, `wait`, and every TAP point of `tap` steps (later also
  monitor checks and `wait_reboot`). Actions are not counted; their failure is
  an `error` of the scenario.
* Statuses: `pass`, `fail`, `skip` (reason required), `error` (could not run:
  definition, setup, infrastructure, action failure), `todo`. Aligned with CTRF
  (`passed`, `failed`, `skipped`, `pending` ≙ todo, `other` ≙ error).
* Verdict precedence: `aborted` > `error` > `failed` > `passed`. `passed`
  requires ≥ 1 `pass` and no `fail`/`error`. Zero executed points, or an
  `--only` filter matching nothing → `error`. Skips never pass silently: they
  are counted in L0; `required: true` or `--fail-on-skip` turns them into failures.
* No retries in v1. If retries are added later, a pass after a retry is reported
  as `flaky`, never as a plain pass.

### 8.2 Levels

**L0** — one line + status:
`labtest examplefw-firewall 7f3a (e3c2cfe, dirty) FAILED: 46 pass, 1 fail, 1 skip, 0 todo (12m31s)`
CLI exit codes: `0` passed, `1` failed, `2` error, `3` aborted, `64` usage
(sysexits EX_USAGE). `qemu-lab test run` blocks by default (`--detach` returns
the run id). Over MCP the verdict is a field of `test_status`/`test_report`.

**L1** — TAP 14: one subtest per suite entry, emitted when the entry completes
(TAP is sequential); guest TAP nested as subtests. Live progress is a separate
event list in `test_status`, not TAP.

**L2** — run record, `labtest-run/v1` (JSON Schema 2020-12):

```json
{
  "schema": "labtest-run/v1",
  "run_id": "7f3a…", "verdict": "failed", "exit_reason": null,
  "runner": { "version": "1.0.0" },
  "definition": { "name": "examplefw-firewall", "path": "tests/qemu-lab/labtest.yaml", "sha256": "…",
                  "params": { "forwarder": "9.9.9.9" }, "only": null },
  "project": { "name": "examplefw", "git_commit": "e3c2cfe", "dirty": true },
  "lab": { "version": "…", "host": { "kvm": true, "lab_networks": true } },
  "started": "2026-12-21T02:25:43Z", "duration_s": 751,
  "vms": [ { "id": "fwa", "image": "arch-minimal", "image_version": "20261221-0126",
             "lab": { "ip": "10.77.1.3", "mac": "52:54:01:a6:5c:70" } } ],
  "artifacts": [ { "id": "pkg", "from": "packaging/arch/out/examplefw-0.1.0-1-x86_64.pkg.tar.zst", "sha256": "…" } ],
  "captures": { "ctl-setup.SIGNING_PUB": "ssh-ed25519 AAAA…", "tokens": { "secret": true, "length": 64 } },
  "results": [
    { "id": "firewall[arch]/all/run/B self-healed", "status": "pass", "duration_s": 41.2,
      "measure": { "outage_s": 13 }, "reason": null,
      "evidence": [ { "id": "agent-journal-fwa", "path": "evidence/agent-journal-fwa.txt", "sha256": "…" } ] }
  ],
  "summary": { "pass": 46, "fail": 1, "skip": 1, "todo": 0, "error": 0 }
}
```

* Measures: `name_<unit>` suffix convention (`_s`, `_ms`, `_bytes`, `_count`),
  numbers only, in TAP and record alike.
* The record MUST NOT contain absolute host paths, usernames, image credentials
  or LUKS passphrases. Evidence paths are relative to the run dir.

### 8.3 Evidence

`teardown.collect` entries (command output or files, globbed in the guest),
capped per item and per run, redacted (§4), stored as files with SHA-256 in the
record. Run dir mode 0700, files 0600; persisted capture values used during the
run are deleted at the end.

### 8.4 Converters and export (front-end)

* JUnit XML — pinned dialect: the Jenkins JUnit plugin / Ant schema
  (`testsuites > testsuite > testcase`): `fail` → `<failure>`, `error` →
  `<error>`, `skip`/`todo` → `<skipped message=…>`, measures → `<properties>`,
  logs → `<system-out>`.
* CTRF JSON (ctrf.io): statuses as in §8.1, labtest data in `extra`.
* Markdown report (deferred).
* `test_report(dest=…)` / `--dest`: the front-end writes only if
  `git check-ignore` confirms `dest` is ignored, or creates `dest/.gitignore`
  containing `*` itself.

## 9. Interfaces

MCP tools (the stdio proxy handles definition/bundle/dest on the client side):

| tool | purpose |
|---|---|
| `run_prepare()` (front-end internal) | upload slot for the artifact bundle |
| `test_validate(path \| definition)` | schema + reference check, no VMs; errors with JSON pointer and source line |
| `test_run(path \| definition, params?, only?, keep_on_failure?, fail_on_skip?)` | start a run (background); returns `run_id` |
| `test_status(run_id, since_cursor?, wait_s?)` | state, progress events, verdict when done; `wait_s` long-polls (bounded below the MCP call timeout) |
| `test_report(run_id, format=summary\|tap\|json\|junit\|ctrf, dest?)` | results |
| `test_cancel(run_id)` | stop and tear down → `aborted` |
| `test_list()` | this tenant's runs |

CLI: `qemu-lab test validate|run|status|report|cancel|list` (same engine), e.g.
`qemu-lab test run tests/qemu-lab/labtest.yaml --only firewall/all --param forwarder=1.1.1.1`.

## 10. v1 scope (qemu-lab implementation order)

1. Front-end/daemon split, JSON Schema, restricted-YAML front-end, `test_validate`.
2. Run-namespaced topology, run-owned lifecycle with TTL backstop, whole-topology admission.
3. Artifact bundle, `copy` (incl. `secret`), per-VM `vars`, `self.*`, `env`-only captures.
4. Steps `exec`, `check`, `wait`, `tap`, `sleep`; background jobs, kill on timeout.
5. Sequential matrix and scenarios, `cleanup`, failure semantics (§3.3).
6. Teardown + `collect`, `keep_on_failure` (one per tenant).
7. Verdict rules, L0 + exit codes, L1 TAP, L2 record; JUnit/CTRF converters in the CLI.
8. MCP tools + CLI; daemon restart = `error` + reconcile.
9. `labtest.sh`.

Implementation order and dependencies (`jsonschema`, `PyYAML` front-end only;
`regex` in the daemon): §13.2.

## 11. Deferred (specified direction, not v1)

* `monitor` — background probe job on a VM (`run:` probe first, e.g. `ssh … true`;
  `tcp`/`icmp`/`dns`/`http` later); samples `{t, up, rtt_ms}` on the probing VM's
  monotonic clock; window `since: <step-id>`; stats `down_total_s` (sum of
  intervals first-fail → next-good, resolution ± one period), `down_longest_s`,
  `final: up` with `up_for`; min samples, sample cap; dies with the VM → `error`.
  No host-side probes (the host has no address on lab switches).
* `wait_reboot` — runner records `/proc/sys/kernel/random/boot_id` of every VM
  at each step start; `wait_reboot: {vm, since: <step-id>, ready: login}` passes
  when the boot id differs from the one at `since`. `power` only for
  runner-initiated actions.
* `snapshot`, `serial`, parallel matrix (with conflict validation),
  `depends_on` (with `--only` pulling dependencies in), `skip_if`/`only_on`,
  retries/`flaky`, run resume after daemon restart, Markdown report, regex
  `redact:` lists, LUKS unlock.

## 12. Review log

v0.1 → v0.2, independent review (adopt with changes). Finding → change:

| finding | change |
|---|---|
| B1 daemon would read host paths / run host commands / write reports | §1 front-end/daemon split; `build:` removed; `dest` only via front-end + git-ignore check |
| B2 examplefw setup not expressible (PEM/secret transfer, per-VM args) | `copy` step, `capture.file`, per-VM `vars`, `self.*`, fan-out captures |
| B3 substitution into `run:` = injection + secret leak via persisted argv | captures only via `env` file; charset check for substituted facts |
| B4 parallel matrix on a shared VM unsafe | matrix sequential in v1, entry ids, scoping |
| B5 names not namespaced per run | `lt-<run>-<id>` names, per-run subnets |
| B6 conflicts with session/idle/TTL lifecycle | run-owned VMs §7.1, TTL backstop, teardown always |
| M1 static vs runtime variable checks, nested `${}` | §4 rules, matrix VM binding |
| M2 who configures lab addresses | `lab.configure: none\|runner`; `ipv6` key dropped |
| M3 reboot race | `wait_reboot` with boot-id baseline (deferred §11); reboot invalidates jobs |
| M4 monitor semantics | specified in §11, deferred; no host probes |
| M5 wait details | `attempt_timeout`, `fail_if`, non-zero = not yet, `elapsed_s`, `measure.since` |
| M6 failure semantics | §3.3 |
| M7 verdict/counting | §8.1, exit codes §8.2 |
| M8 TAP 14 details | §6 rewritten (version line, plan, YAML, subtests, Bail out, escaping, stdout-only) |
| M9 format/dependencies, JUnit dialects, CTRF | §2 JSON Schema + restricted YAML; §8.4 pinned JUnit dialect, CTRF |
| M10 secrets/evidence | length-only, exact-value redaction, no credentials, 0600 |
| M11 DoS/resources | §7.4 caps, regex worker, whole-topology admission |
| M12 restart resume | v1: `error` + reconcile |
| M13 agent interface | `wait_s`, untrusted output, normative split §5 |
| m1–m11, nits | `json` operator, `file` step, `severity` dropped; helper in `${run.dir}`; qga/LUKS stated; exact artifact names; reproducibility bounded; ids everywhere; exit 64 |

## 13. Implementer notes (mcp-qemu-lab, 2026-12-21)

Verdict: **adopt v0.2 with the changes below.** Nothing conflicts with the
architecture; the points are about where things run, safe defaults and
consistency with decisions already taken in qemu-lab.

### 13.1 Checked against the current architecture

* **§1 front-end split via the stdio proxy — fits.** The proxy already runs as
  the user in the project (tenant = git toplevel), so it is the natural place for
  parsing, artifact resolution, hashing and report writing. Two changes:
  * Bundles MUST NOT travel inside JSON-RPC/JSON-lines messages (size). The
    front-end asks the daemon for an upload slot (`run_prepare` → slot id +
    max size), streams the tar in chunks over the daemon socket, then submits
    `{definition, slot}`. The daemon only reads its own slot files.
  * Proxy and daemon run as the same uid, so "the daemon never opens tenant
    paths" is a design rule that keeps HTTP-token tenants and future remote use
    safe, not a privilege boundary. State that in §1 so nobody relies on it as
    one.
* **§7.1 run ownership vs session/idle rules — fits** `lifecycle.py` as a third
  owner kind: `owner = {run: id}` is exempt from idle and session-end rules, not
  adoptable, TTL = remaining run timeout + grace (reaper backstop). Additions:
  * A run belongs to the **tenant**, not to the session that started it: the
    run continues if that session ends; any session of the tenant may
    `test_status/report/cancel`.
  * §7.3 keep_on_failure: hand kept VMs to the tenant as ordinary, *ownerless*
    VMs (adoptable, idle rule applies), because the starting session may be gone.
  * Mutating per-VM tools on run VMs are refused with a clear error naming the
    run; read-only tools allowed — as specified.
* **§7.4 regex worker — use the `regex` package instead of a killable worker.**
  It supports `timeout=` per match natively; combined with the 1 MiB input cap
  and running the engine's matching in a thread executor, the daemon event loop
  never blocks. Simpler and cheaper than a process pool; same guarantees.
* **§7.4 limits — align with the user's decision** (VM count limits were removed;
  admission is resource-based only). Keep caps that protect the daemon (steps,
  output/evidence bytes, bundle size, `runs/` disk quota, retention) with
  generous defaults; make "VMs per run" and "concurrent runs per tenant"
  optional (default: unlimited, admission decides).
* **§3.1 whole-topology admission** — implement as an atomic reservation of the
  summed RAM/vCPU/disk of all run VMs inside the existing admission lock, with
  queueing up to `queue_timeout`.
* **§3.1 names** — `lt-<run8>-<id>` fits the VM name limit (48). The lab
  `/etc/hosts` block will carry the **logical id** as an alias next to the real
  name; the runner sets the guest hostname to the logical id via QGA
  (`hostnamectl`), since images ship a static hostname.
* **§3.2 exec/check/wait/tap** map onto the existing background job API
  (wrapper writes stdout/stderr to files, job map persisted). Needed additions:
  an env-file argument for the wrapper (0600, never argv), streaming reads of
  stdout for TAP progress, and process-tree kill on step timeout (exists).
* **`${run.dir}` location** — use `/var/lib/labtest/<run>` in the guest, not
  `/run`, so it survives guest reboots during a run (tmpfs would lose artifacts).
* **§7.5 restart** — matches the existing graceful shutdown (in-flight waits
  return `interrupted`). Addition: `qemu-lab drain` (refuse new runs, wait for
  active ones, then exit) so deploys don't turn every active run into `error`.
* **§6 TAP** — parse in the daemon (needs a safe YAML loader for diagnostics:
  PyYAML `CSafeLoader` with alias/tag rejection and size/depth caps).
* **§2 restricted YAML** — PyYAML with a custom resolver that rejects YAML 1.1
  booleans/octals/sexagesimals unless quoted, plus duplicate-key and
  anchor/alias/tag rejection. JSON Schema validation with `jsonschema`
  (draft 2020-12). Both only in the front-end.
* **LUKS images rejected in v1** — fine; `ready: login` on LUKS would need the
  serial unlock step (deferred, §11).

### 13.2 v1 implementation plan (order)

1. **Definition & validation:** JSON Schema `labtest-v1.schema.json`, restricted
   YAML loader, static reference checks (JSON pointer + source line),
   `test_validate` (MCP + CLI). No VMs.
2. **Runs infrastructure:** run store (`runs/<id>/`, 0700), run-owned lifecycle
   in `lifecycle.py`, namespaced VMs and per-run lab networks (hostname + alias),
   whole-topology admission with queue, teardown, restart reconcile, `drain`.
3. **Transfer:** upload slots + chunked bundle streaming from the front-end,
   artifact placement (files and directory tars), guest→guest `copy` incl.
   `secret`, env-file wrapper, `labtest.sh` shipped to `${run.dir}`.
4. **Steps & semantics:** `exec`, `check`, `wait`, `tap`, `sleep`; captures with
   the `regex` package (timeouts, caps); substitution and charset rules;
   scenarios, sequential matrix, `cleanup`, failure semantics (§3.3); TAP 14
   parser with a conformance test set (spec examples, malformed plans, subtests,
   Bail out, escaping).
5. **Results:** verdict rules, L0 + exit codes, L1 TAP emitter, L2 record with its
   own JSON Schema, evidence `collect` + exact-match redaction, retention;
   JUnit/CTRF converters and `dest` (git-ignore check) in the front-end.
6. **Interfaces & docs:** MCP `test_*` tools (`test_status` long-poll below the
   MCP call timeout), CLI `qemu-lab test …`, docs, generated skill section.
7. **Verification:** unit tests per module; integration with real VMs; an
   in-repo self-test suite (2 VMs, lab network, exec/check/wait/tap/copy,
   secret redaction, timeout, cancel, keep_on_failure); examplefw's suite as the
   external end-to-end acceptance test.

Rough size: comparable to the current server (~3–4k lines incl. tests).
