"""TAP 14 parser (testanything.org, version 14) with the labtest rules of TEST-PROTOCOL §6."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import yaml

POINT = re.compile(r"^(not ok|ok)\b(?:\s+([0-9]+))?(?:\s*-)?\s*(.*)$")
PLAN = re.compile(r"^1\.\.([0-9]+)(?:\s*#\s*(.*))?$")
DIRECTIVE = re.compile(r"(?<!\\)#\s*(SKIP|TODO)\S*(?:\s+(.*))?$", re.IGNORECASE)
MAX_YAML = 64 * 1024
MAX_DEPTH = 8


@dataclass
class Point:
    ok: bool
    number: int
    description: str
    directive: str | None = None  # "skip" | "todo"
    reason: str | None = None
    diag: dict | None = None
    subtest: TapDoc | None = None


@dataclass
class TapDoc:
    points: list[Point] = field(default_factory=list)
    plan: int | None = None
    skip_all: str | None = None
    problems: list[str] = field(default_factory=list)
    bailed: str | None = None
    name: str | None = None

    @property
    def ok(self) -> bool:
        return (not self.problems and not self.bailed
                and all(p.ok or p.directive == "todo" for p in self.points)
                and all(p.subtest is None or p.subtest.ok for p in self.points))


def failing_description(line: str) -> str | None:
    """Description of a top-level `not ok` line that counts as a failure (not TODO), else None."""
    m = POINT.match(line.rstrip())
    if not m or m.group(1) != "not ok":
        return None
    rest = m.group(3) or ""
    dm = DIRECTIVE.search(rest)
    if dm and dm.group(1).lower() == "todo":
        return None
    return _unescape((rest[:dm.start()] if dm else rest).strip()) or f"#{m.group(2) or '?'}"


def _unescape(text: str) -> str:
    return re.sub(r"\\([\\#])", r"\1", text)


def _depth(obj, d: int = 0) -> int:
    if isinstance(obj, dict):
        return max([d] + [_depth(v, d + 1) for v in obj.values()])
    if isinstance(obj, list):
        return max([d] + [_depth(v, d + 1) for v in obj])
    return d


def _safe_yaml(text: str) -> tuple[dict | None, str | None]:
    if len(text) > MAX_YAML:
        return None, "YAML diagnostics too large"
    try:
        for ev in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(ev, yaml.AliasEvent) or getattr(ev, "anchor", None):
                return None, "YAML anchors/aliases are not allowed in diagnostics"
        data = yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))  # noqa: S506
    except yaml.YAMLError as e:
        return None, f"bad YAML diagnostics: {getattr(e, 'problem', e)}"
    if data is not None and not isinstance(data, dict):
        return None, "YAML diagnostics must be a mapping"
    if data and _depth(data) > MAX_DEPTH:
        return None, "YAML diagnostics nested too deeply"
    return data, None


def _parse_block(lines: list[str], indent: int, need_version: bool) -> TapDoc:
    doc = TapDoc()
    i, n = 0, len(lines)
    pad = " " * indent
    seen_version = not need_version
    plan_at = None
    pending_sub: TapDoc | None = None
    while i < n:
        raw = lines[i]
        if not raw.startswith(pad) and raw.strip():
            i += 1
            continue
        line = raw[indent:]
        stripped = line.rstrip()
        if i == 0 and need_version:
            if stripped != "TAP version 14":
                doc.problems.append("first line must be 'TAP version 14'")
            seen_version = True
            i += 1
            continue
        if stripped.startswith("    "):
            # subtest: lines indented by 4 more, optionally starting with "# Subtest: <name>"
            block = []
            while i < n and (lines[i][indent:].startswith("    ") or not lines[i].strip()):
                block.append(lines[i][indent + 4:] if lines[i].strip() else "")
                i += 1
            name = None
            if block and block[0].startswith("# Subtest"):
                name = block[0].split(":", 1)[1].strip() if ":" in block[0] else None
                block = block[1:]
            pending_sub = _parse_block(block, 0, need_version=False)
            pending_sub.name = name
            if pending_sub.bailed:
                doc.bailed = pending_sub.bailed
                break
            continue
        if stripped.startswith("Bail out!"):
            doc.bailed = stripped[len("Bail out!"):].strip() or "bailed out"
            break
        m = PLAN.match(stripped)
        if m:
            if doc.plan is not None:
                doc.problems.append("more than one plan")
            doc.plan = int(m.group(1))
            plan_at = len(doc.points)
            if doc.plan == 0:
                skip = re.match(r"(?i)skip\S*\s*(.*)", m.group(2) or "")
                doc.skip_all = (skip.group(1) if skip else "") or "skipped (1..0)"
            i += 1
            continue
        m = POINT.match(stripped)
        if m:
            ok = m.group(1) == "ok"
            number = int(m.group(2)) if m.group(2) else len(doc.points) + 1
            rest = m.group(3) or ""
            directive = reason = None
            dm = DIRECTIVE.search(rest)
            if dm:
                directive = dm.group(1).lower()
                reason = (dm.group(2) or "").strip() or None
                rest = rest[:dm.start()]
            point = Point(ok, number, _unescape(rest.strip()), directive, reason)
            if pending_sub is not None:
                point.subtest = pending_sub
                pending_sub = None
            i += 1
            # YAML diagnostics block directly after the point
            if i < n and lines[i][indent:].rstrip() == "  ---":
                j = i + 1
                body = []
                while j < n and lines[j][indent:].rstrip() != "  ...":
                    body.append(lines[j][indent + 2:])
                    j += 1
                if j >= n:
                    doc.problems.append(f"unterminated YAML block after point {number}")
                    i = n
                else:
                    point.diag, problem = _safe_yaml("\n".join(body))
                    if problem:
                        doc.problems.append(f"point {number}: {problem}")
                    i = j + 1
            doc.points.append(point)
            continue
        i += 1  # comments, pragmas, empty and unknown lines are ignored (TAP 14)
    if not seen_version:
        doc.problems.append("missing 'TAP version 14'")
    _check_plan(doc, plan_at)
    return doc


def _check_plan(doc: TapDoc, plan_at: int | None) -> None:
    if doc.bailed:
        return
    if doc.plan is None:
        doc.problems.append("missing plan (1..N)")
        return
    if plan_at not in (0, len(doc.points)):
        doc.problems.append("plan must be at the start or the end")
    if doc.skip_all is not None and doc.points:
        doc.problems.append("1..0 with test points")
    nums = [p.number for p in doc.points]
    if len(nums) != doc.plan and doc.skip_all is None:
        doc.problems.append(f"planned {doc.plan} test points, got {len(nums)}")
    dup = sorted({x for x in nums if nums.count(x) > 1})
    if dup:
        doc.problems.append(f"duplicate test numbers {dup}")
    bad = [x for x in nums if x < 1 or x > doc.plan]
    if bad and doc.skip_all is None:
        doc.problems.append(f"test numbers out of range {bad}")
    for p in doc.points:
        if p.subtest is not None:
            sub_ok = p.subtest.ok
            if sub_ok != (p.ok or p.directive == "todo"):
                doc.problems.append(f"point {p.number}: status does not match its subtest")


def parse(text: str) -> TapDoc:
    lines = text.replace("\r\n", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        doc = TapDoc()
        doc.problems.append("empty TAP stream")
        return doc
    return _parse_block(lines, 0, need_version=True)


@dataclass
class TapResult:
    """One counted result derived from a TAP point (leaf points only; subtests are flattened)."""

    name: str
    status: str  # pass | fail | skip | todo | error
    reason: str | None = None
    unexpected: bool = False
    measure: dict | None = None
    diag: dict | None = None


def results(doc: TapDoc, prefix: str = "") -> list[TapResult]:
    out: list[TapResult] = []
    if doc.skip_all is not None and not doc.problems:
        return [TapResult(prefix.rstrip("/") or "(all)", "skip", doc.skip_all)]
    for p in doc.points:
        name = f"{prefix}{p.description or f'#{p.number}'}"
        if p.subtest is not None:
            out += results(p.subtest, name + "/")
            continue
        lt = (p.diag or {}).get("labtest") if isinstance(p.diag, dict) else None
        measure = None
        if isinstance(lt, dict) and isinstance(lt.get("measure"), dict):
            measure = {k: v for k, v in lt["measure"].items()
                       if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool)}
        if p.directive == "skip":
            status, reason = "skip", p.reason or "skipped"
        elif p.directive == "todo":
            status, reason = ("pass", p.reason) if p.ok else ("todo", p.reason or "todo")
        else:
            status = "pass" if p.ok else "fail"
            reason = None
            if not p.ok and isinstance(lt, dict) and ("expected" in lt or "got" in lt):
                reason = f"expected {lt.get('expected')!r}, got {lt.get('got')!r}"
        out.append(TapResult(name, status, reason, unexpected=p.ok and p.directive == "todo",
                             measure=measure or None, diag=p.diag))
    for prob in doc.problems:
        out.append(TapResult(f"{prefix}TAP stream", "fail", prob))
    if doc.bailed:
        out.append(TapResult(f"{prefix}Bail out", "error", doc.bailed))
    return out
