# labtest — declarative multi-VM tests on qemu-lab

labtest runs a test **definition** (YAML or JSON) on throwaway qemu-lab VMs and computes the result
itself: the runner creates the topology, places artifacts, runs setup, scenarios and checks over the
guest agent, tears everything down and writes a result at three levels — an L0 verdict line, a TAP 14
stream and a JSON run record (plus JUnit XML and CTRF). Agents start runs and read results; they never
compute or override them.

Normative spec: [labtest-spec.md](labtest-spec.md) (v0.3). This page is the user guide;
"Deviations and decisions" at the end lists where the implementation had to decide.

## Quick start

```sh
qemu-lab test validate tests/qemu-lab/labtest.yaml          # schema + references, no VMs (exit 0 / 64)
qemu-lab test run tests/qemu-lab/labtest.yaml --dest out/labtest
qemu-lab test run tests/labtest/param-image.yaml --param image=arch-minimal   # same test, other distro
#  … live progress …
#  labtest selftest 64d37abe (98f2ee7, dirty) FAILED: 12 pass, 2 fail, 2 skip, 1 todo (3m41s)
#  exit code: 0 passed, 1 failed, 2 error, 3 aborted, 64 usage
qemu-lab test report 64d37abe --format junit > junit.xml
qemu-lab test list | status <run> [--wait] | cancel <run>
```

Live progress (`test_status` events and the CLI output) names failing TAP points as they happen, e.g.
`fail firewall[arch]/all/run/B outage observed` (event `{"type": "tap", "failed": [...], "untrusted": true}`;
descriptions are guest text: capped at 200 characters and redacted).

From an agent (MCP, through the per-project stdio proxy):
`test_validate(path=…)` → `test_run(path=…, params=…, only=…)` → `test_status(run_id, wait_s=20)` (repeat
with `since_cursor`) → `test_report(run_id, format="summary"|"tap"|"json"|"junit"|"ctrf", dest=…)`;
`test_cancel`, `test_list`.

The CLI and the stdio proxy are the **front-end**: they read the definition file, validate it (with
source lines), resolve `artifacts[].from` inside the project's **git toplevel**, hash and bundle them,
stream the bundle into an upload slot on the daemon socket and submit the resolved JSON. The daemon never
opens project paths and never runs host commands; it talks to guests only through the guest agent. HTTP
(token) clients can run inline JSON definitions **without artifacts** only. A `path` sent to a session
that is still on the old HTTP registration fails with "path-based definitions need the qemu-lab
front-end: restart the Claude session (the stdio registration is installed) or use the CLI `qemu-lab
test …`; HTTP clients can pass an inline `definition`".

## Agent workflow (what new agents are told)

Agents learn labtest from qemu-lab itself — no access to this repository is needed:

* **Policy** — in the MCP server instructions and the generated skill: "When you test software with
  qemu-lab, capture the test as a labtest definition in the project (tests/qemu-lab/labtest.yaml; add
  scenarios to an existing one rather than creating parallel files), validate it and run it with
  test_run. Use the manual vm_* tools only to explore or debug. Report results from test_report (its L0
  line), not from your own summary. Commit the definition with the project."
* **`test_guide(topic)`** / **`qemu-lab test guide [topic]`** — the authoring guide, generated from the
  implementation: `overview` (workflow, definition skeleton, artifacts, lab networks, pitfalls), `steps`,
  `variables`, `tap` (helper script example), `results`, `template` (a valid starter definition and guest
  script), `schema` (the JSON Schema). A unit test checks that every schema field and every default
  appears in the guide.
* **`qemu-lab test init [--dir tests/qemu-lab] [--force]`** — writes `labtest.yaml` (2 VMs on a lab
  network, a directory artifact, setup exec, wait, check, tap and teardown collect; it validates as is),
  `checks.sh` (TAP via `labtest.sh`) and a README; refuses to overwrite without `--force`.
* **Nudge** — the first `vm_create` of an MCP session returns `hint: "For a repeatable test, write a
  labtest definition (test_guide, qemu-lab test init) and run it with test_run."` (once per session; not
  for run-owned VMs).

## Example (the in-repo self-test, `tests/labtest/selftest.yaml`, shortened)

```yaml
apiVersion: labtest/v1
minRunner: "1.0"
name: selftest
timeout: 25m                     # whole run, excluding the admission queue
queue_timeout: 5m                # wait this long for RAM/vCPUs for the whole topology
params: { greeting: hello }      # --param greeting=hi overrides

networks:
  - { id: lan, dhcp: true }
vms:
  - { id: srv, image: debian-minimal, lab: { network: lan }, vars: { port: "7001" } }
  - { id: cli, image: arch-minimal,   lab: { network: lan } }

artifacts:                       # relative to the git toplevel; a trailing / = directory
  - { id: files, from: tests/labtest/selftest-files/, to: { vm: [srv, cli], path: "${run.dir}/files/" } }
  - { id: note,  from: tests/labtest/selftest-files/note.txt, to: { vm: srv, path: /opt/selftest/note.txt, mode: "0640" } }

setup:                           # any failure → verdict error
  - id: secret-gen
    vm: srv
    run: head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n' > /root/secret.txt && echo "TOKEN_ID=tok-$(hostname)"
    capture:
      TOKEN_ID: { regex: '^TOKEN_ID=(.*)$' }            # exactly one match required
      SECRET:   { file: /root/secret.txt, secret: true } # never stored; redacted everywhere
  - id: share-secret
    copy: { from: { vm: srv, path: /root/secret.txt }, to: { vm: cli, path: /root/got-secret.txt, mode: "0600" }, secret: true }
  - id: use-env
    vm: cli
    run: 'echo "$TOKEN" > /root/token.txt'
    env: { TOKEN: "${capture.secret-gen.TOKEN_ID}" }   # captures reach commands only via env

suites:
  - id: basic
    scenarios:
      - id: checks
        steps:
          - id: hostname
            check: { vm: cli, run: cat /proc/sys/kernel/hostname, expect: { stdout: '^cli$' } }
          - id: server-up
            wait: { vm: cli, run: echo | nc -w 2 srv.lab 7001, until: { stdout: pong }, interval: 2s,
                    timeout: 2m, measure: { id: server_up_s, since: hostname } }
          - id: demo
            tap: { vm: cli, run: '"$LT_RUN_DIR/files/tap-demo.sh"' }
  - id: matrix
    matrix: [ { id: s, target: { vm: srv } }, { id: c, target: { vm: cli } } ]
    scenarios:
      - id: reach
        steps:
          - id: ping
            check: { vm: srv, run: "ping -c1 -W3 ${m.target.lab.ip}" }

teardown:
  keep_on_failure: false
  collect:
    - { id: env-echo, vm: cli, run: "cat /root/token.txt /root/got-secret.txt" }
    - { id: notes, vm: srv, file: "/opt/selftest/*.txt" }
```

## Definition reference (v1)

* **Format.** JSON Schema 2020-12 (`mcp_qemu_lab/labtest/labtest-v1.schema.json`, `additionalProperties:
  false` everywhere). YAML is a restricted subset: no anchors, aliases, tags or duplicate keys; values YAML
  1.1 would read differently (`yes`, `on`, `0644`, `1:30`, also `y`/`n`) must be quoted. Ids match
  `^[a-z][a-z0-9-]{0,30}$`; durations `^[0-9]+(ms|s|m|h)$`.
* **vms[]**: `id`, `image` (must have the guest agent), `network`
  (nat/restricted/none), `lab: {network, configure: none|runner}`, `ready` (agent/login/greeter/desktop,
  default login), `memory_mb`, `cpus`, `disk_gb`, `vars`, and the boot-chain options below. `image`, `memory_mb`, `cpus` and `vars` values
  may contain `${param.<key>}` (and literal text) — no other references. Params (defaults from `params:`
  plus `--param` / `test_run(params=…)` overrides) are substituted before validation of the topology:
  the image must be a valid name that exists in the pool, `memory_mb` an integer 256..1048576, `cpus`
  1..256; errors name the param, e.g. `/vms/0/image: vm 'fw': image 'debian-minmal' (from
  ${param.fw_image}) is not in the pool (available: …)`. `test validate --param k=v` /
  `test_validate(params=…)` check the same (image names only when the daemon is reachable). One definition
  then covers several distros:

  ```yaml
  params: { image: debian-minimal, mem: "2048" }
  vms:
    - { id: fw, image: "${param.image}", memory_mb: "${param.mem}" }
  ```

  The record keeps the params used and, per VM, the resolved `image`, `image_version`, `memory_mb`, `cpus`.
  Real names are `lt-<run>-<id>`; the guest hostname
  is set to the logical id and the lab `/etc/hosts` block carries `<id>` and `<id>.lab` as aliases.
  `configure: runner` (only on `dhcp: false` networks) writes a systemd-networkd file matched by MAC and
  applies the reserved address.
* **networks[]**: `id`, `dhcp` (default true). Each run gets its own lab networks and subnets. A lab
  network is a plain L2 segment; a static one (`dhcp: false`) passes 802.1Q-tagged frames, so one lab NIC
  per VM plus VLAN interfaces configured in `setup` gives multi-segment topologies (reported by a 4-VM
  ISP/firewall/LAN/VPN suite).
* **Boot-chain options per VM** (for boot-integrity, disk-encryption and firmware tests):
  * `tpm: true` — an emulated TPM 2.0 (swtpm, `tpm-crb`). Its state lives in the VM's state directory and
    survives every guest reboot of the run. `tpm_state: fresh` (default) or the id of a file artifact:
    a tarball of a prepared swtpm state directory (regular files such as `tpm2-00.permall`, flattened;
    ≤ 16 MiB), taken from the artifact bundle — never a host path. Such an artifact may leave out `to`.
    If swtpm is not installed, validation fails: "swtpm is not installed on the host: `qemu-lab setup`
    can install it".
  * `luks: auto | manual` (LUKS images only; default auto). **auto:** the runner watches the serial
    console and answers every passphrase prompt — on the first boot and after every reboot a step causes;
    boot readiness then works as for plain images. **manual:** the runner never types; the VM counts as
    booted once the prompt waits (boot state `passphrase`), setup/scenario steps answer it with
    `serial_write` (the passphrase is available as `${vm.<id>.luks.passphrase}`), and the run
    directory/helper/facts of that VM are prepared when its agent first answers (steps that need the agent
    wait up to 5 minutes for it). The passphrase is a secret in both modes: redacted from results, the
    record, evidence and TAP.
  * `secure_boot: off | setup-mode | enforcing` (default off; `microsoft` is an alias of `enforcing`).
    **setup-mode:** the Secure Boot OVMF build (SMM) with an empty variable store — no PK, so the firmware
    is in Setup Mode (`SecureBoot=0`, `SetupMode=1`) and a test can enroll its own PK/KEK/db (the images
    disable systemd-boot's automatic key enrollment, so setup mode stays setup mode). **enforcing:**
    Secure Boot on, with the Microsoft keys **plus the image's own signing certificate** in db. The
    standard pool images are signed by the image build (systemd-boot + UKI, per-host key; manifest
    `secure_boot_signed: true` with the certificate); qemu-lab builds the variable store once per
    certificate with `virt-fw-vars --enroll-microsoft --secure-boot --add-db <qemu-lab GUID> <cert>`
    (package virt-firmware) and caches it under `<state>/firmware/`. Native images boot the
    distribution's unsigned kernel: `enforcing` is refused at validation ("image X is not signed for
    Secure Boot …; use secure_boot: setup-mode or off"). `images_list` shows `secure_boot_signed`,
    `host_info` `secure_boot_modes` and `secure_boot_signed_images`. Example combining both:
    `tests/labtest/secureboot-tpm.yaml` (enforcing + TPM-enrolled LUKS, reboot without prompt).
* **artifacts[]**: `from` (file, directory with trailing `/`, or a glob matching exactly one file; must
  stay inside the git toplevel — `..`, absolute paths and escaping symlinks are rejected), `to: {vm, path,
  mode}` (`vm` may be a list; optional for a `tpm_state` tarball), `exclude` (directories only). **A
  single file ships even if it is git-ignored** (build output such as `build/packages/app_1.0.deb` is
  the usual case); only directory artifacts are filtered by git visibility. Directories are placed file by file (modes
  kept, symlinks inside kept); guests need no `tar`. **Which files of a directory are shipped:** inside a
  git repository only what `git ls-files -co --exclude-standard -- <dir>` lists — tracked files plus
  untracked files that are not ignored — so build output and old results named in `.gitignore` never
  reach the guests; outside git, everything below the directory. `exclude: ["results/", "*.tmp"]` removes
  more: fnmatch globs matched against each path relative to the artifact root and against its parent
  directories. The record lists `files` (count), `size` and `sha256` per artifact.
* **Steps** (in `setup`, scenario `steps`, `cleanup`): every step has an `id` and exactly one kind:
  * `exec` — `{vm, run, env, capture, timeout}` (also the flat form `{id, vm, run, …}`); actions, not counted;
  * `check` — `{vm, run, env, expect, timeout}`; counted;
  * `wait` — `{vm, run, env, until, fail_if, interval, attempt_timeout, timeout, measure}`; counted; a
    non-zero exit, an attempt timeout or an unavailable guest agent (the VM is rebooting) means "not yet", so a wait can span a reboot started by the software under test (see tests/labtest/reboot-wait.yaml); `fail_if` fails at once; records `elapsed_s`, and
    `measure: {id: name_s, since: <earlier step>}` records the time since that step started;
  * `tap` — `{vm, run, env, timeout}`; stdout must be TAP 14; every point is counted (`<step>/<description>`);
  * `copy` — guest→guest file copy through the agent, `{from: {vm (list allowed), path}, to: {vm, path,
    mode}, secret}`;
  * `sleep` — `{duration, reason}`;
  * `serial_expect` — `{vm, regex, timeout (60s), absent, from}`; counted. Watches the serial console,
    so it works before the guest agent runs (firmware, initrd prompts, code screens, boot messages).
    Passes when `regex` (Python syntax, multiline, ANSI/control sequences stripped) appears within
    `timeout`; with `absent: true` it passes if the regex does **not** appear (e.g. "no passphrase
    prompt within 90 s" proves a TPM-based unlock). The console log covers the whole run, reboots
    included. Cursor: each VM has a run-level serial cursor; by default a search starts after this VM's
    previous `serial_expect` match, `from: step-start` at the start of this step, `from: run-start` at the
    beginning of the log, `from: <earlier step id>` where that step started;
  * `serial_write` — `{vm, text, enter (true), secret}`; an action: types `text` on the console (plus
    Enter). `${…}` references incl. captures are allowed (the text is not run by a shell); `secret: true`
    redacts it everywhere.
  `vm` may be a list (fan-out, sequential); results get `[<vm>]` appended and `${self.*}` is the current VM.
  Default timeouts: exec 10m, check 60s, wait 5m (interval 5s, attempt 30s), tap 30m, serial_expect 60s.

  Example — a TPM-based unlock makes the LUKS prompt unnecessary after a reboot:

  ```yaml
  vms:
    - { id: box, image: debian-minimal-luks, tpm: true, luks: manual }
  setup:
    - { id: prompt, serial_expect: { vm: box, regex: 'passphrase for', from: run-start, timeout: 3m } }
    - { id: unlock, serial_write: { vm: box, text: "${vm.box.luks.passphrase}", secret: true } }
    - { id: enroll, vm: box, run: "systemd-cryptenroll --tpm2-device=auto --unlock-key-file=… /dev/vda2" }
  suites:
    - id: tpm
      scenarios:
        - id: unlock-without-prompt
          steps:
            - { id: trigger, exec: { vm: box, run: "(sleep 3; systemctl reboot) >/dev/null 2>&1 &" } }
            - id: no-prompt
              serial_expect: { vm: box, regex: 'passphrase for', absent: true, timeout: 90s, from: trigger }
            - { id: back, wait: { vm: box, run: "true", timeout: 5m } }
  ```

  Tested examples in the repository: `tests/labtest/luks-auto.yaml`, `luks-manual.yaml`, `tpm.yaml`.
* **Operators** for `expect`/`until`/`fail_if` (all listed must hold): `exit` (int or list, default 0),
  `stdout`/`stderr` (regex, multiline, ≤ 1 MiB input, per-match timeout), `not_stdout`.
* **Variables** `${…}` (substitution only, no nesting): `run.id`, `run.dir` (`/var/lib/labtest/<run>` in
  the guest, survives reboots), `param.*`, `vm.<id>.{id, image_version, lab.ip, lab.mac, lab.nic,
  lab.subnet, nat.nic, luks.passphrase, vars.*}`, `self.*`, `m.id`, `m.<key>`, `m.<vmkey>.<fact>`, and **in `env` only**
  `capture.<step>.<NAME>` / `capture.<step>.<vm>.<NAME>`. Values substituted into `run:` or paths must
  match `^[A-Za-z0-9_.:/@+%=,-]*$` (else the step is `error`). Every reference is checked before any VM
  exists; a capture must come from an earlier step on every path.
* **Environment of every command**: the variables of `env` plus `LT_RUN_DIR`, `LT_RUN_ID`, `LT_VM`,
  `LABTEST_LIB`, delivered as a 0600 file in the run dir that the wrapper sources and deletes — never on
  the command line. The command runs in `$LT_RUN_DIR` as root.
* **Suites**: `matrix` entries (sequential) with `id` and keys that are strings or `{vm: <id>}`;
  `scenarios` run in order; the first failing step ends a scenario (later counted steps are `skip`, "prior
  step … failed"); `cleanup` always runs; a cleanup failure is an `error` and stops the suite entry;
  `required: true` turns skips in the scenario into failures. Result ids: `<suite>[<entry>]/<scenario>/<step>`.
* **teardown**: always runs (also after errors, cancel and the run timeout): stop jobs → `collect`
  evidence (command output or files, globbed in the guest; capped and redacted) → destroy VMs and lab
  networks. `keep_on_failure: true` (or `test_run(keep_on_failure=…)`): if the verdict is not `passed`
  the VMs stay as ordinary ownerless VMs of the project (idle rule, TTL ≤ 60 min); a newer run of the
  project destroys them.

## TAP 14 from guest scripts

Scripts in `tap` steps write TAP 14 to stdout (logs to stderr). The shipped helper does the bookkeeping:

```sh
#!/bin/sh
. "$LABTEST_LIB"                               # prints "TAP version 14", moves stdout to stderr
lt_ok   "S0 baseline applied"
lt_fail "B outage observed" expected=">0 s" got="0 s"
lt_skip "M DoT forwarding" "lab egress blocks 853"
lt_todo "known gap" "tracked in #12"
lt_ok   "B self-healed" outage_s=13            # numeric key=value → labtest.measure
lt_done                                        # plan 1..N
```

Rules: first line `TAP version 14`; a plan at the start or the end (`1..0 # SKIP reason` skips all);
wrong counts, duplicate or out-of-range numbers fail; `# SKIP`/`# TODO` directives; escaped `\#`, `\\`;
YAML diagnostics (safe loader, no aliases, size/depth caps) with `labtest: {measure, expected, got}`;
4-space subtests whose parent status must match; `Bail out!` → `error`; exit code ≠ 0 with all points ok
→ fail ("script error"); `not ok # TODO` → todo, `ok # TODO` → pass marked unexpected.

## Results

* **Statuses** `pass`, `fail`, `skip` (with reason), `error`, `todo`. Counted: check, wait and TAP points;
  actions only show up when they fail (`error`).
* **Verdict** `aborted` (cancel, run timeout) > `error` (setup, infrastructure, action failure, daemon
  restart, zero passed points, `--only` matching nothing) > `failed` > `passed` (≥ 1 pass, no fail/error).
  `--fail-on-skip` / `required: true` turn skips into failures.
* **L0**: `labtest <name> <run> (<commit>, dirty) VERDICT: N pass, N fail, N skip, N todo[, N error] (time)`.
* **L1**: TAP 14, one subtest per suite entry (and one for setup errors).
* **L2**: `record.json`, schema `labtest-run/v1` (`mcp_qemu_lab/labtest/labtest-run-v1.schema.json`; every
  record is validated when written): verdict, definition path (relative) + sha256 + params, project commit,
  VM image versions and lab addresses, artifact hashes, captures (secrets as `{secret: true, length}`),
  results with reasons, measures and — for failures — the guest output (marked `untrusted`, redacted,
  tail-capped), evidence files with sha256, summary, warnings. No host paths, usernames, image
  credentials or passphrases.
* **Converters**: JUnit XML in the Jenkins/Ant dialect and CTRF JSON (`format=junit|ctrf`).
  `--dest DIR` / `test_report(dest=…)` writes `record.json`, `results.tap`, `junit.xml`, `ctrf.json` and
  the evidence files the record lists (`DIR/evidence/<id>.txt`, mode 0600, paths as in the record; through
  the stdio proxy they are fetched from the daemon one by one, each within the evidence caps); the
  front-end writes only into a git-ignored directory or creates `DIR/.gitignore` containing `*`.

## Lifecycle and limits

* Runs belong to the **project tenant** (any session of the project may status/report/cancel; other
  projects see "no such run"). Run VMs are owned by the run: exempt from session-end and idle rules, TTL =
  run timeout + 15 min as a backstop; while the run is active only read-only tools work on them
  (`vm_info`, `screenshot`, `serial_read`, …).
* Admission reserves RAM/vCPUs for the **whole topology** at once and queues up to `queue_timeout`.
* Daemon caps (config): `labtest_max_steps` (2000), `labtest_step_output_kb` (1024),
  `labtest_evidence_item_kb` (1024), `labtest_evidence_run_mb` (50), `labtest_bundle_mb` (512),
  `runs_quota_mb` (2048), `runs_keep_days` (14), optional `labtest_max_vms_per_run` and
  `labtest_max_active_runs_per_tenant` (0 = unlimited). Run data: `<state>/runs/<run>/` (0700, files 0600).
* **Deploys**: `qemu-lab drain` refuses new runs, waits for active ones and stops the daemon; then
  restart the service. An unplanned restart ends active runs with verdict `error` ("daemon restarted"):
  teardown runs during shutdown, and anything left over is reconciled at the next start (evidence
  collected, VMs destroyed).

## Deviations and decisions (implementation of v0.3)

* Steps use `{id, <kind>: {…}}`; the flat `{id, vm, run, …}` form is an `exec` (as in the spec example).
* Fan-out result ids append `[<vm>]`; TAP points are `<step>/<description>`; capture record keys are
  `<step>.<NAME>` / `<step>.<vm>.<NAME>`. Evidence ids follow the same rule: `<collect id>` for a single
  VM, `<collect id>[<vm>]` when `vm` is a list (files `evidence/<id>.txt` / `evidence/<id>-<vm>.txt`).
* Default timeouts and wait interval as listed above; `ready` defaults to `login`.
* `teardown.collect` failures are **warnings** in the record, not errors (evidence is best effort).
* Unknown lines in a TAP stream are ignored (TAP 14 rule), not failures.
* Directory artifacts are unpacked by the daemon file by file via the agent (arch-minimal has no `tar`).
* HTTP (token) clients: inline JSON definitions without artifacts only (no upload path over HTTP).
* L1 TAP: guest TAP points appear as points of the suite-entry subtest (ids `<step>/<point>`), not as a
  further nested subtest; the record keeps the full structure.
* Evidence is listed run-wide in the record (`evidence[]`, with sha256), not attached per result.
* Test points (`check`/`wait`/`tap`) are allowed in `setup`; a failing one makes the run an `error`.
* `required: true` turns every skip inside that scenario into a failure.
* `vm:` fields are literal ids; a matrix binds VMs only for references (`${m.target.lab.ip}`), so a step
  cannot be "run on the matrix target" in v1.
* `self.*` is available in every step that runs on a VM (not only in fan-out steps).
* `qemu-lab test validate` exits 64 for an invalid definition; `--dest` outside a git repository is
  written as is (nothing to ignore).
* Guests: the minimal images have no `hostname` and arch-minimal has no `tar` — use
  `/proc/sys/kernel/hostname` in scripts; the runner itself needs neither.
