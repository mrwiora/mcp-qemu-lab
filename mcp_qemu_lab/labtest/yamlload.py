"""Restricted YAML front-end loader (YAML 1.2 core semantics) with JSON-pointer → line mapping.

Rejected: anchors, aliases, explicit tags, duplicate keys, non-string keys, and plain scalars that YAML
1.1 would read differently (yes/no/on/off/y/n, 0644, 1:30) — those must be quoted.
"""

from __future__ import annotations

import json
import re

import yaml

_NULL = re.compile(r"^(?:~|null|Null|NULL|)$")
_BOOL = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_INT = re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$")
_FLOAT = re.compile(r"^[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?$")
_YAML11_BOOL = re.compile(r"^(?:y|n|yes|no|on|off)$", re.IGNORECASE)
_LEADING_ZERO = re.compile(r"^[-+]?0[0-9_]+$")
_SEXAGESIMAL = re.compile(r"^[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?$")
_OTHER_NUM = re.compile(r"^[-+]?0[oxb][0-9a-fA-F_]+$|^[-+]?\.(?:inf|Inf|INF|nan|NaN|NAN)$")


class DefinitionSyntaxError(ValueError):
    def __init__(self, message: str, line: int | None = None, pointer: str = ""):
        super().__init__(message)
        self.line = line
        self.pointer = pointer

    def as_dict(self) -> dict:
        return {"pointer": self.pointer, "line": self.line, "message": str(self)}


def _ptr(parts: list) -> str:
    return "".join("/" + str(p).replace("~", "~0").replace("/", "~1") for p in parts)


def _check_events(text: str) -> None:
    for ev in yaml.parse(text, Loader=yaml.SafeLoader):
        line = ev.start_mark.line + 1 if ev.start_mark else None
        if isinstance(ev, yaml.AliasEvent):
            raise DefinitionSyntaxError("YAML aliases are not allowed", line)
        if getattr(ev, "anchor", None):
            raise DefinitionSyntaxError("YAML anchors are not allowed", line)
        if isinstance(ev, yaml.ScalarEvent):
            explicit = ev.tag is not None and not any(ev.implicit)
        elif isinstance(ev, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
            explicit = ev.tag is not None and not ev.implicit
        else:
            explicit = False
        if explicit:
            raise DefinitionSyntaxError(f"YAML tags are not allowed ({ev.tag})", line)


def _scalar(node: yaml.ScalarNode, path: list):
    line = node.start_mark.line + 1
    v = node.value
    if node.style is not None:  # quoted or block scalar: always a string
        return v
    if _NULL.match(v):
        return None
    if _BOOL.match(v):
        return v.lower() == "true"
    if _YAML11_BOOL.match(v) or _LEADING_ZERO.match(v) or _SEXAGESIMAL.match(v) or _OTHER_NUM.match(v):
        raise DefinitionSyntaxError(f"ambiguous unquoted scalar {v!r}: quote it", line, _ptr(path))
    if _INT.match(v):
        return int(v)
    if _FLOAT.match(v):
        return float(v)
    return v


def _convert(node, path: list, lines: dict):
    lines[_ptr(path)] = node.start_mark.line + 1
    if isinstance(node, yaml.ScalarNode):
        return _scalar(node, path)
    if isinstance(node, yaml.SequenceNode):
        return [_convert(n, path + [i], lines) for i, n in enumerate(node.value)]
    if isinstance(node, yaml.MappingNode):
        out: dict = {}
        for knode, vnode in node.value:
            if not isinstance(knode, yaml.ScalarNode):
                raise DefinitionSyntaxError("mapping keys must be strings", knode.start_mark.line + 1, _ptr(path))
            key = knode.value
            if key in out:
                raise DefinitionSyntaxError(f"duplicate key {key!r}", knode.start_mark.line + 1, _ptr(path))
            out[key] = _convert(vnode, path + [key], lines)
        return out
    raise DefinitionSyntaxError("unsupported YAML node", node.start_mark.line + 1, _ptr(path))


def load_yaml(text: str) -> tuple[object, dict[str, int]]:
    """→ (data, {json pointer: line}). Raises DefinitionSyntaxError."""
    try:
        _check_events(text)
        docs = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        raise DefinitionSyntaxError(f"YAML syntax error: {getattr(e, 'problem', e)}",
                                    mark.line + 1 if mark else None) from None
    if len(docs) != 1 or docs[0] is None:
        raise DefinitionSyntaxError("expected exactly one YAML document")
    lines: dict[str, int] = {}
    return _convert(docs[0], [], lines), lines


def load_json(text: str) -> tuple[object, dict[str, int]]:
    """JSON with duplicate-key rejection (no line map beyond the error position)."""
    def hook(pairs):
        keys = [k for k, _ in pairs]
        dup = {k for k in keys if keys.count(k) > 1}
        if dup:
            raise DefinitionSyntaxError(f"duplicate key {sorted(dup)[0]!r}")
        return dict(pairs)
    try:
        return json.loads(text, object_pairs_hook=hook), {}
    except json.JSONDecodeError as e:
        raise DefinitionSyntaxError(f"JSON syntax error: {e.msg}", e.lineno) from None


def load_definition_text(text: str, filename: str = "labtest.yaml") -> tuple[object, dict[str, int]]:
    if filename.endswith(".json") or text.lstrip().startswith("{"):
        return load_json(text)
    return load_yaml(text)
