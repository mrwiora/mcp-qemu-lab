"""Runtime ${…} substitution with the §4 rules (pure; unit tested)."""

from __future__ import annotations

from dataclasses import dataclass, field

from .definition import REF, SAFE_VALUE


class StepError(Exception):
    """A step could not run (→ status error)."""


@dataclass
class Ctx:
    run_id: str
    run_dir: str
    params: dict[str, str]
    facts: dict[str, dict]  # logical vm id -> {"id", "image_version", "lab.ip", …, "vars": {…}}
    matrix: dict | None = None  # current matrix entry
    captures: list[dict] = field(default_factory=list)  # innermost first: {step: {vm|None: {NAME: value}}}
    self_vm: str | None = None

    def with_self(self, vm: str | None) -> Ctx:
        return Ctx(self.run_id, self.run_dir, self.params, self.facts, self.matrix, self.captures, vm)


def _vm_fact(ctx: Ctx, vm: str, rest: list[str], ref: str) -> str:
    facts = ctx.facts.get(vm)
    if facts is None:
        raise StepError(f"${{{ref}}}: unknown vm {vm!r}")
    if rest[:1] == ["vars"] and len(rest) == 2:
        if rest[1] not in facts.get("vars", {}):
            raise StepError(f"${{{ref}}}: no var {rest[1]!r}")
        return facts["vars"][rest[1]]
    key = ".".join(rest)
    val = facts.get(key)
    if val is None:
        raise StepError(f"${{{ref}}}: {key} is not known for vm {vm!r}")
    return str(val)


def lookup(ref: str, ctx: Ctx, env: bool) -> str:
    parts = ref.split(".")
    head = parts[0]
    if head == "run":
        return ctx.run_id if parts[1:] == ["id"] else ctx.run_dir
    if head == "param":
        return ctx.params[parts[1]]
    if head == "vm":
        return _vm_fact(ctx, parts[1], parts[2:], ref)
    if head == "self":
        if not ctx.self_vm:
            raise StepError(f"${{{ref}}}: no current vm")
        return _vm_fact(ctx, ctx.self_vm, parts[1:], ref)
    if head == "m":
        if ctx.matrix is None:
            raise StepError(f"${{{ref}}}: no matrix entry")
        if parts[1] == "id":
            return ctx.matrix["id"]
        val = ctx.matrix[parts[1]]
        if isinstance(val, dict):
            return _vm_fact(ctx, val["vm"], parts[2:], ref)
        return val
    if head == "capture":
        if not env:
            raise StepError(f"${{{ref}}}: captures are only allowed in env")
        step = parts[1]
        for scope in ctx.captures:
            if step in scope:
                per_vm = scope[step]
                vm = parts[2] if len(parts) == 4 else None
                name = parts[-1]
                if per_vm.get(vm) is None or name not in per_vm[vm]:
                    break
                return per_vm[vm][name]
        raise StepError(f"${{{ref}}}: not available (the producing step did not pass)")
    raise StepError(f"unknown reference ${{{ref}}}")


def substitute(text: str, ctx: Ctx, env: bool = False) -> str:
    """Replace ${…}. Outside env, every substituted value must match the safe charset (no injection)."""
    def repl(m):
        ref = m.group(1)
        val = lookup(ref, ctx, env)
        if not env and not SAFE_VALUE.match(val):
            raise StepError(f"${{{ref}}} = {val[:40]!r} contains characters not allowed in run/paths "
                            "(allowed: A-Z a-z 0-9 _ . : / @ + % = , -); pass it via env instead")
        return val
    return REF.sub(repl, text)


def shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def env_file(env: dict[str, str]) -> str:
    return "".join(f"export {k}={shell_quote(v)}\n" for k, v in env.items())


def redact(text: str, secrets: set[str]) -> str:
    for s in sorted(secrets, key=len, reverse=True):
        if s:
            text = text.replace(s, "[REDACTED]")
    return text
