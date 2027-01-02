"""labtest v1 definitions: JSON Schema (draft 2020-12) + static reference checks.

Errors are dicts {pointer, line, message}; `line` comes from the YAML loader's pointer map (None for JSON).
"""

from __future__ import annotations

import copy
import functools
import json
import re
from dataclasses import dataclass, field
from importlib import resources

import jsonschema
import regex

from ..firmware import UNSIGNED_HINT

RUNNER_VERSION = "1.0.0"
SAFE_VALUE = re.compile(r"^[A-Za-z0-9_.:/@+%=,-]*$")
REF = re.compile(r"\$\{([^{}]*)\}")
DURATION = re.compile(r"^([0-9]+)(ms|s|m|h)$")
VM_FACTS = {"id", "image_version", "lab.ip", "lab.mac", "lab.nic", "lab.subnet", "nat.nic", "luks.passphrase"}
STEP_KINDS = ("exec", "check", "wait", "tap", "copy", "sleep", "serial_expect", "serial_write")
TEST_POINT_KINDS = ("check", "wait", "tap", "serial_expect")
SERIAL_FROM = ("step-start", "run-start")
TPM_MISSING = "swtpm is not installed on the host: `qemu-lab setup` can install it"
IMAGE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VM_FIELD_PTR = re.compile(r"^/vms/[0-9]+/(image|memory_mb|cpus)$")
VM_INT_LIMITS = {"memory_mb": (256, 1024 * 1024), "cpus": (1, 256)}  # host capacity is checked at admission


@functools.cache
def schema() -> dict:
    return json.loads(resources.files(__package__).joinpath("labtest-v1.schema.json").read_text())


@functools.cache
def record_schema() -> dict:
    return json.loads(resources.files(__package__).joinpath("labtest-run-v1.schema.json").read_text())


def parse_duration(text: str) -> float:
    m = DURATION.match(text)
    if not m:
        raise ValueError(f"bad duration {text!r}")
    n, unit = int(m.group(1)), m.group(2)
    return n * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]


def ptr(*parts) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def line_of(pointer: str, lines: dict[str, int]) -> int | None:
    p = pointer
    while True:
        if p in lines:
            return lines[p]
        if not p:
            return None
        p = p.rsplit("/", 1)[0]


def step_kind(step: dict) -> tuple[str, dict]:
    """→ (kind, body). The flat form {id, vm, run, …} is an exec."""
    for k in STEP_KINDS:
        if k in step:
            return k, step[k]
    return "exec", {k: v for k, v in step.items() if k != "id"}


def vm_list(ref) -> list[str]:
    return [ref] if isinstance(ref, str) else list(ref)


# ---- schema --------------------------------------------------------------------------------------

def _schema_errors(data, lines) -> list[dict]:
    validator = jsonschema.Draft202012Validator(schema(), format_checker=jsonschema.FormatChecker())
    out = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        best = jsonschema.exceptions.best_match([err]) if err.context else err
        if err.context:  # oneOf: report the most relevant branch error
            best = min(err.context, key=lambda e: (-len(e.absolute_path), len(e.message)))
        message = best.message
        inst = err.instance
        if err.validator == "oneOf" and isinstance(inst, dict) and "id" in inst and \
                ("run" in inst or "vm" in inst or any(k in inst for k in STEP_KINDS) or len(inst) > 1):
            kinds = [k for k in STEP_KINDS if k in inst]
            extra = sorted(set(inst) - {"id", "vm", "run", "env", "capture", "timeout", *STEP_KINDS})
            if len(kinds) > 1:
                message = f"step {inst['id']!r} has several kinds {kinds}; use exactly one"
            elif extra and not kinds:
                message = (f"step {inst['id']!r}: unknown key(s) {extra}; a step is one of {list(STEP_KINDS)} "
                           "or the flat exec form {id, vm, run, env, capture, timeout}")
            elif best.absolute_path == err.absolute_path or not kinds:
                message = f"step {inst['id']!r}: {best.message}"
        p = ptr(*best.absolute_path)
        m = VM_FIELD_PTR.match(p)
        if m and best.validator == "pattern":
            message = (f"{best.instance!r}: {m.group(1)} " + (
                "must be a pool image name; the only reference allowed is ${param.<key>}" if m.group(1) == "image"
                else "must be an integer or exactly \"${param.<key>}\""))
        out.append({"pointer": p, "line": line_of(p, lines), "message": message})
    seen, dedup = set(), []
    for e in out:
        key = (e["pointer"], e["message"])
        if key not in seen:
            seen.add(key)
            dedup.append(e)
    return dedup


# ---- static references ---------------------------------------------------------------------------

@dataclass
class Scope:
    """What a step may reference."""

    self_vms: list[str] | None = None  # fan-out / current VM
    matrix: list[dict] | None = None  # entries of the surrounding suite
    captures: dict[str, list[str] | None] = field(default_factory=dict)  # step id -> vms (None = single)
    capture_names: dict[str, set[str]] = field(default_factory=dict)
    steps: set[str] = field(default_factory=set)  # earlier step ids (for measure.since)


class _Checker:
    def __init__(self, d: dict, lines: dict, host: dict | None = None):
        self.d, self.lines, self.errors, self.host = d, lines, [], host
        self.vms = {v["id"]: v for v in d.get("vms", [])}
        self.nets = {n["id"]: n for n in d.get("networks", [])}
        self.params = set((d.get("params") or {}).keys())

    def err(self, pointer: str, message: str) -> None:
        self.errors.append({"pointer": pointer, "line": line_of(pointer, self.lines), "message": message})

    def unique(self, items: list, base: str, what: str) -> None:
        seen = set()
        for i, it in enumerate(items):
            if it.get("id") in seen:
                self.err(base + ptr(i, "id"), f"duplicate {what} id {it['id']!r}")
            seen.add(it.get("id"))

    def vm_exists(self, ref, pointer: str) -> None:
        for v in vm_list(ref):
            if v not in self.vms:
                self.err(pointer, f"unknown vm {v!r}")

    # ${…} references
    def check_text(self, text: str, pointer: str, scope: Scope, env: bool) -> None:
        if "${" in text and REF.sub("", text).count("${"):
            self.err(pointer, "malformed or nested ${…} reference")
        for m in REF.finditer(text):
            self.check_ref(m.group(1), pointer, scope, env)

    def check_vm_fact(self, vm: str | None, rest: list[str], ref: str, pointer: str) -> None:
        fact = ".".join(rest)
        if rest[:1] == ["vars"]:
            if len(rest) != 2:
                self.err(pointer, f"bad reference ${{{ref}}}")
            elif vm and rest[1] not in (self.vms[vm].get("vars") or {}):
                self.err(pointer, f"${{{ref}}}: vm {vm!r} has no var {rest[1]!r}")
            return
        if fact not in VM_FACTS:
            self.err(pointer, f"${{{ref}}}: unknown fact {fact!r} (known: {', '.join(sorted(VM_FACTS))}, vars.*)")
            return
        if vm and fact.startswith("lab.") and not self.vms[vm].get("lab"):
            self.err(pointer, f"${{{ref}}}: vm {vm!r} has no lab network")
        if vm and fact == "nat.nic" and self.vms[vm].get("network") == "none":
            self.err(pointer, f"${{{ref}}}: vm {vm!r} has network none")

    def check_ref(self, ref: str, pointer: str, scope: Scope, env: bool) -> None:
        parts = ref.split(".")
        head = parts[0]
        if head == "run":
            if parts[1:] not in (["id"], ["dir"]):
                self.err(pointer, f"bad reference ${{{ref}}} (run.id, run.dir)")
        elif head == "param":
            if len(parts) != 2 or parts[1] not in self.params:
                self.err(pointer, f"${{{ref}}}: undeclared param")
        elif head == "vm":
            if len(parts) < 3 or parts[1] not in self.vms:
                self.err(pointer, f"${{{ref}}}: unknown vm")
            else:
                self.check_vm_fact(parts[1], parts[2:], ref, pointer)
        elif head == "self":
            if not scope.self_vms:
                self.err(pointer, f"${{{ref}}}: self.* is only available in steps that run on a vm")
            elif len(parts) < 2:
                self.err(pointer, f"bad reference ${{{ref}}}")
            else:
                for vm in scope.self_vms:
                    self.check_vm_fact(vm, parts[1:], ref, pointer)
        elif head == "m":
            self.check_matrix_ref(parts, ref, pointer, scope)
        elif head == "capture":
            if not env:
                self.err(pointer, f"${{{ref}}}: captures may only be used in env values (never in run or paths)")
                return
            self.check_capture_ref(parts, ref, pointer, scope)
        else:
            self.err(pointer, f"unknown reference ${{{ref}}}")

    def check_matrix_ref(self, parts: list[str], ref: str, pointer: str, scope: Scope) -> None:
        if not scope.matrix:
            self.err(pointer, f"${{{ref}}}: m.* is only available inside a suite with a matrix")
            return
        if len(parts) < 2:
            self.err(pointer, f"bad reference ${{{ref}}}")
            return
        key = parts[1]
        if key == "id":
            if len(parts) != 2:
                self.err(pointer, f"bad reference ${{{ref}}}")
            return
        for entry in scope.matrix:
            if key not in entry:
                self.err(pointer, f"${{{ref}}}: matrix entry {entry.get('id')!r} has no key {key!r}")
                return
            val = entry[key]
            if isinstance(val, dict):
                if len(parts) < 3:
                    self.err(pointer, f"${{{ref}}}: {key!r} binds a vm; use ${{m.{key}.<fact>}}")
                    return
                if val["vm"] in self.vms:
                    self.check_vm_fact(val["vm"], parts[2:], ref, pointer)
            elif len(parts) != 2:
                self.err(pointer, f"${{{ref}}}: {key!r} is a string in entry {entry.get('id')!r}")
                return

    def check_capture_ref(self, parts: list[str], ref: str, pointer: str, scope: Scope) -> None:
        if len(parts) not in (3, 4) or parts[1] not in scope.captures:
            self.err(pointer, f"${{{ref}}}: no earlier step {parts[1] if len(parts) > 1 else ''!r} "
                              "produces captures on every path")
            return
        vms = scope.captures[parts[1]]
        names = scope.capture_names[parts[1]]
        if vms is None:
            if len(parts) != 3:
                self.err(pointer, f"${{{ref}}}: step {parts[1]!r} runs on one vm: use capture.<step>.<NAME>")
            elif parts[2] not in names:
                self.err(pointer, f"${{{ref}}}: step {parts[1]!r} captures no {parts[2]!r}")
        else:
            if len(parts) != 4 or parts[2] not in vms:
                self.err(pointer, f"${{{ref}}}: step {parts[1]!r} fans out over {vms}: "
                                  "use capture.<step>.<vm>.<NAME>")
            elif parts[3] not in names:
                self.err(pointer, f"${{{ref}}}: step {parts[1]!r} captures no {parts[3]!r}")

    def check_vm_params(self, vm: dict, base: str) -> None:
        """vms[].image / memory_mb / cpus / vars values: literal text plus ${param.*} only."""
        fields = [(k, vm[k]) for k in ("image", "memory_mb", "cpus") if isinstance(vm.get(k), str)]
        fields += [(f"vars/{k}", v) for k, v in (vm.get("vars") or {}).items()]
        for key, text in fields:
            pointer = f"{base}/{key}"
            if "${" in text and REF.sub("", text).count("${"):
                self.err(pointer, "malformed or nested ${…} reference")
            for m in REF.finditer(text):
                parts = m.group(1).split(".")
                if parts[0] != "param" or len(parts) != 2:
                    self.err(pointer, f"${{{m.group(1)}}}: vms[].{key.split('/')[0]} may only use ${{param.*}} "
                                      "(resolved before the VMs start)")
                elif parts[1] not in self.params:
                    self.err(pointer, f"${{{m.group(1)}}}: undeclared param")

    def check_serial_regex(self, pattern: str, pointer: str) -> None:
        try:
            re.compile(pattern, re.MULTILINE)
        except re.error as e:
            self.err(pointer, f"invalid regex: {e}")

    def check_vm_devices(self, i: int, vm: dict, artifacts: dict) -> None:
        base = f"/vms/{i}"
        if vm.get("tpm") and self.host is not None and not self.host.get("tpm"):
            self.err(f"{base}/tpm", TPM_MISSING)
        state = vm.get("tpm_state")
        if state is not None:
            if not vm.get("tpm"):
                self.err(f"{base}/tpm_state", "tpm_state needs tpm: true")
            elif state != "fresh" and state not in artifacts:
                self.err(f"{base}/tpm_state", f"tpm_state must be fresh or the id of an artifact (got {state!r})")
        sb = vm.get("secure_boot")
        modes = (self.host or {}).get("secure_boot_modes")
        if sb and sb != "off" and modes is not None and not modes.get(sb):
            self.err(f"{base}/secure_boot", f"secure_boot {sb} is not available on this host (see host_info."
                                            "secure_boot_modes; enforcing/microsoft needs virt-firmware)")

    def check_regex(self, pattern: str, pointer: str) -> None:
        try:
            regex.compile(pattern, regex.MULTILINE)
        except regex.error as e:
            self.err(pointer, f"invalid regex: {e}")

    # steps
    def check_steps(self, steps: list, base: str, scope: Scope, produce: bool = True) -> None:
        for i, step in enumerate(steps):
            p = base + ptr(i)
            kind, body = step_kind(step)
            if kind in ("exec", "check", "wait", "tap"):
                self.vm_exists(body["vm"], p + ("/vm" if kind == "exec" and "exec" not in step else f"/{kind}/vm"))
                self.check_body(step, kind, body, p, scope)
            elif kind in ("serial_expect", "serial_write"):
                self.vm_exists(body["vm"], f"{p}/{kind}/vm")
                if kind == "serial_write":
                    # typed on the console, not run by a shell: every reference incl. captures is allowed
                    self.check_text(body["text"], f"{p}/{kind}/text", Scope([body["vm"]], scope.matrix,
                                    scope.captures, scope.capture_names, scope.steps), env=True)
                else:
                    self.check_serial_regex(body["regex"], f"{p}/{kind}/regex")
                    frm = body.get("from")
                    if frm and frm not in SERIAL_FROM and frm not in scope.steps:
                        self.err(f"{p}/{kind}/from", f"from must be step-start, run-start or an earlier step id "
                                                     f"(got {frm!r})")
            elif kind == "copy":
                self.vm_exists(body["from"]["vm"], p + "/copy/from/vm")
                self.vm_exists(body["to"]["vm"], p + "/copy/to/vm")
                s2 = Scope(vm_list(body["from"]["vm"]), scope.matrix, scope.captures, scope.capture_names,
                           scope.steps)
                self.check_text(body["from"]["path"], p + "/copy/from/path", s2, env=False)
                self.check_text(body["to"]["path"], p + "/copy/to/path", s2, env=False)
            if produce and kind == "exec" and body.get("capture"):
                scope.captures[step["id"]] = vm_list(body["vm"]) if isinstance(body["vm"], list) else None
                scope.capture_names[step["id"]] = set(body["capture"])
            scope.steps.add(step["id"])

    def check_body(self, step: dict, kind: str, body: dict, p: str, scope: Scope) -> None:
        bp = p if kind == "exec" and "exec" not in step else f"{p}/{kind}"
        s2 = Scope(vm_list(body["vm"]), scope.matrix, scope.captures, scope.capture_names, scope.steps)
        self.check_text(body["run"], bp + "/run", s2, env=False)
        for k, v in (body.get("env") or {}).items():
            self.check_text(v, f"{bp}/env/{k}", s2, env=True)
        for name, cap in (body.get("capture") or {}).items():
            if "regex" in cap:
                self.check_regex(cap["regex"], f"{bp}/capture/{name}/regex")
            else:
                self.check_text(cap["file"], f"{bp}/capture/{name}/file", s2, env=False)
        for op in ("expect", "until", "fail_if"):
            for k in ("stdout", "stderr", "not_stdout"):
                if k in (body.get(op) or {}):
                    self.check_regex(body[op][k], f"{bp}/{op}/{k}")
        if kind == "wait" and body.get("measure") and body["measure"]["since"] not in scope.steps:
            self.err(f"{bp}/measure/since", f"measure.since must name an earlier step "
                                            f"(got {body['measure']['since']!r})")
        for k in ("timeout", "interval", "attempt_timeout"):
            if k in body:
                parse_duration(body[k])

    def run(self) -> list[dict]:
        d = self.d
        self.unique(d.get("vms", []), "/vms", "vm")
        self.unique(d.get("networks", []), "/networks", "network")
        self.unique(d.get("artifacts", []), "/artifacts", "artifact")
        self.unique(d.get("suites", []), "/suites", "suite")
        arts = {a["id"]: a for a in d.get("artifacts", [])}
        tpm_arts = {vm.get("tpm_state") for vm in d.get("vms", [])}
        for i, vm in enumerate(d.get("vms", [])):
            self.check_vm_params(vm, f"/vms/{i}")
            self.check_vm_devices(i, vm, arts)
            lab = vm.get("lab")
            if lab:
                if lab["network"] not in self.nets:
                    self.err(f"/vms/{i}/lab/network", f"unknown network {lab['network']!r}")
                elif lab.get("configure") == "runner" and self.nets[lab["network"]].get("dhcp", True):
                    self.err(f"/vms/{i}/lab/configure", "configure: runner needs a network with dhcp: false")
        base = Scope(self_vms=None)
        for i, a in enumerate(d.get("artifacts", [])):
            if "to" not in a:
                if a["id"] not in tpm_arts:
                    self.err(f"/artifacts/{i}", f"artifact {a['id']!r} has no `to` and no vm uses it as tpm_state")
                continue
            self.vm_exists(a["to"]["vm"], f"/artifacts/{i}/to/vm")
            self.check_text(a["to"]["path"], f"/artifacts/{i}/to/path",
                            Scope(vm_list(a["to"]["vm"])), env=False)
        setup = d.get("setup", [])
        self.unique(setup, "/setup", "step")
        self.check_steps(setup, "/setup", base)
        for si, suite in enumerate(d.get("suites", [])):
            self.unique(suite["scenarios"], f"/suites/{si}/scenarios", "scenario")
            if suite.get("matrix"):
                self.unique(suite["matrix"], f"/suites/{si}/matrix", "matrix entry")
                for mi, entry in enumerate(suite["matrix"]):
                    for k, v in entry.items():
                        if isinstance(v, dict):
                            self.vm_exists(v["vm"], f"/suites/{si}/matrix/{mi}/{k}/vm")
            for ci, sc in enumerate(suite["scenarios"]):
                steps, cleanup = sc["steps"], sc.get("cleanup", [])
                self.unique(steps + cleanup, f"/suites/{si}/scenarios/{ci}/steps", "step")
                scope = Scope(None, suite.get("matrix"), dict(base.captures), dict(base.capture_names),
                              set(base.steps))
                self.check_steps(steps, f"/suites/{si}/scenarios/{ci}/steps", scope)
                self.check_steps(cleanup, f"/suites/{si}/scenarios/{ci}/cleanup", scope)
        for i, c in enumerate((d.get("teardown") or {}).get("collect", [])):
            self.vm_exists(c["vm"], f"/teardown/collect/{i}/vm")
            s2 = Scope(vm_list(c["vm"]))
            for k in ("run", "file"):
                if k in c:
                    self.check_text(c[k], f"/teardown/collect/{i}/{k}", s2, env=False)
        self.unique((d.get("teardown") or {}).get("collect", []), "/teardown/collect", "collect")
        for k in ("timeout", "queue_timeout"):
            if k in d:
                parse_duration(d[k])
        if d.get("minRunner") and _vt(d["minRunner"]) > _vt(RUNNER_VERSION):
            self.err("/minRunner", f"definition needs runner {d['minRunner']}, this is {RUNNER_VERSION}")
        return self.errors


def _vt(v: str) -> tuple:
    return tuple(int(x) for x in v.split("."))


def _subst_params(text: str, params: dict[str, str]) -> tuple[str, list[str]]:
    used: list[str] = []

    def repl(m):
        used.append(m.group(1))
        return params[m.group(1).split(".", 1)[1]]
    return REF.sub(repl, text), used


def resolve_topology(data: dict, params: dict | None = None, lines: dict[str, int] | None = None,
                     images: list[str] | None = None, host: dict | None = None) -> tuple[dict, list[dict]]:
    """Substitute ${param.*} in vms[].image / memory_mb / cpus / vars (defaults from `params:` plus
    overrides) and check the results. Needs a definition that passed `validate`. → (resolved copy, errors).
    `images`: the pool's image names (None: not checked)."""
    lines = lines or {}
    errors: list[dict] = []

    def err(pointer: str, message: str) -> None:
        errors.append({"pointer": pointer, "line": line_of(pointer, lines), "message": message})
    declared = data.get("params") or {}
    params = {str(k): str(v) for k, v in (params or {}).items()}
    unknown = sorted(set(params) - set(declared))
    if unknown:
        err("/params", f"unknown param(s) {unknown} (declared: {sorted(declared)})")
        return data, errors
    effective = {**declared, **params}
    out = copy.deepcopy(data)
    for i, vm in enumerate(out.get("vms", [])):
        base = f"/vms/{i}"
        for key in ("image", "memory_mb", "cpus"):
            if not isinstance(vm.get(key), str):
                continue
            value, used = _subst_params(vm[key], effective)
            src = f" (from {', '.join('${' + u + '}' for u in used)})" if used else ""
            if key == "image":
                if not IMAGE_NAME.match(value):  # literal names are checked by the schema already
                    err(f"{base}/image", f"vm {vm['id']!r}: image {value!r}{src} is not a valid image name")
                elif images is not None and value not in images:
                    err(f"{base}/image", f"vm {vm['id']!r}: image {value!r}{src} is not in the pool "
                                         f"(available: {', '.join(sorted(images)) or 'none'})")
                vm[key] = value
                continue
            lo, hi = VM_INT_LIMITS[key]
            if not value.isdigit() or not lo <= int(value) <= hi:
                err(f"{base}/{key}", f"vm {vm['id']!r}: {key} {value!r}{src} must be an integer {lo}..{hi}")
                continue
            vm[key] = int(value)
        for k, v in (vm.get("vars") or {}).items():
            vm["vars"][k] = _subst_params(v, effective)[0]
        signed = (host or {}).get("secure_boot_signed_images")
        if vm.get("secure_boot") in ("microsoft", "enforcing") and signed is not None \
                and (images is None or vm["image"] in images) and vm["image"] not in signed:
            err(f"{base}/secure_boot", UNSIGNED_HINT.format(name=vm["image"]))
    return out, errors


def validate(data, lines: dict[str, int] | None = None, params: dict | None = None,
             images: list[str] | None = None, host: dict | None = None) -> list[dict]:
    """All problems of a definition (schema first; reference checks only on schema-valid data; then the
    topology with params substituted: defaults plus `params` overrides)."""
    lines = lines or {}
    if not isinstance(data, dict):
        return [{"pointer": "", "line": 1, "message": "a definition must be a mapping"}]
    errs = _schema_errors(data, lines)
    if errs:
        return errs
    errs = _Checker(data, lines, host).run()
    if errs:
        return errs
    return resolve_topology(data, params, lines, images, host)[1]


def count_steps(d: dict) -> int:
    n = len(d.get("setup", []))
    for s in d.get("suites", []):
        entries = max(1, len(s.get("matrix") or []))
        n += entries * sum(len(c["steps"]) + len(c.get("cleanup", [])) for c in s["scenarios"])
    return n
