"""Which top-level request-body fields a call certainly sends.

A change to one body field (removed, retyped, narrowed) reaches only the calls that send
it. This module reads, from Python's `ast`, the top-level keys a call's body has when the
source shows them for sure, and None otherwise:

- an HTTP call (`requests`/`httpx` style): the keys of a dict literal passed as `json=`
  or `data=`, directly, through `json.dumps(...)`, or through a name the call's function
  binds once to a dict literal and reads only in this call (`url_values` binding rules).
  A call with no body argument sends no field. Positional data, `content=`, `files=`, a
  `**` anywhere, a non-literal key or any other expression make the body unknown;
- an SDK call: its keyword argument names (a trailing `_`, as in `from_`, dropped), since
  SDKs send their keyword arguments as body fields; a `*` or `**` makes it unknown.

A form key keeps its top-level name: `payment_method_types[0]` counts as
`payment_method_types`. Unknown means the caller keeps the site: a missed breakage costs
more than a site the fix finds nothing to change in.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import Literal

from apimend.tools.url_values import FunctionNames, function_chains

_Function = ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda

CallStyle = Literal["verb", "generic", "sdk"]
# The positional arguments an HTTP call may have before its body would be one: `post(url)`,
# `request(method, url)`.
_POSITIONAL = {"verb": 1, "generic": 2}
_BODY_ARGS = frozenset({"json", "data"})
_OPAQUE_BODY_ARGS = frozenset({"content", "files"})
_NEWLINE = re.compile(r"\r\n|\r|\n")

Keys = frozenset[str] | None


def body_keys(source: str, calls: Sequence[tuple[int, int, CallStyle]]) -> list[Keys]:
    """For each `(line, column, style)` (1-based; the column counts characters, as the
    scanner does), the top-level body fields the call certainly sends, or None."""
    try:
        module = ast.parse(source)
    # Hostile sources exhaust the parser rather than fail to parse; null bytes raise.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return [None for _ in calls]
    # The scanner counts characters, `ast` counts UTF-8 bytes: map each wanted column to
    # its byte offset, one pass per line, so many calls on one long line stay linear.
    lines = _NEWLINE.split(source)
    by_line: dict[int, list[int]] = {}
    for line, column, _ in calls:
        by_line.setdefault(line, []).append(column)
    offsets: dict[tuple[int, int], tuple[int, int]] = {}
    for line, columns in by_line.items():
        if not 0 < line <= len(lines):
            continue
        text, done, size = lines[line - 1], 0, 0
        for column in sorted(set(columns)):
            size += len(text[done : column - 1].encode("utf-8"))
            done = column - 1
            offsets[(line, size)] = (line, column)
    at: dict[tuple[int, int], list[ast.Call]] = {}
    for node in ast.walk(module):
        if isinstance(node, ast.Call):
            position = offsets.get((node.lineno, node.col_offset))
            if position is not None:
                at.setdefault(position, []).append(node)
    chains = function_chains(module, [line for line, _, _ in calls])
    names: dict[int, tuple[FunctionNames, Counter[str]]] = {}

    def function(f: _Function) -> tuple[FunctionNames, Counter[str]]:
        if id(f) not in names:
            # Every occurrence of each name, nested scopes included: a closure that
            # mutates or rebinds the dict shows up here.
            seen = Counter(n.id for n in ast.walk(f) if isinstance(n, ast.Name))
            names[id(f)] = (FunctionNames(f), seen)
        return names[id(f)]

    def local_dict(line: int, name: str) -> ast.Dict | None:
        """The dict literal `name` holds at the call: bound once in the call's function,
        not in an outer one, and seen nowhere in the function but there and in the call."""
        functions = chains.get(line, [])
        if not functions:
            return None
        inner, seen = function(functions[-1])
        if inner.counts[name] != 1 or seen[name] != 2:
            return None
        if any(function(f)[0].counts[name] for f in functions[:-1]):
            return None
        value = inner.assigned.get(name)
        return value if isinstance(value, ast.Dict) else None

    results: list[Keys] = []
    for line, column, style in calls:
        call = _the_call(at.get((line, column), []), style)
        if call is None:
            results.append(None)
        elif style == "sdk":
            results.append(_keyword_names(call))
        else:
            results.append(_http_keys(call, style, lambda name, line=line: local_dict(line, name)))

    return results


def _the_call(candidates: list[ast.Call], style: CallStyle) -> ast.Call | None:
    """The scanned call among the calls starting at its position: `f(...).g()` starts
    where `f(...)` does. An HTTP call is `name.method(...)`, an SDK call a dotted name."""
    matches = [c for c in candidates if _dotted(c.func, sdk=style == "sdk")]
    return matches[0] if len(matches) == 1 else None


def _dotted(func: ast.expr, *, sdk: bool) -> bool:
    if not sdk:
        return isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name)
    while isinstance(func, ast.Attribute):
        func = func.value
    return isinstance(func, ast.Name)


def _keyword_names(call: ast.Call) -> Keys:
    if any(isinstance(a, ast.Starred) for a in call.args):
        return None
    if any(k.arg is None for k in call.keywords):
        return None
    return frozenset(_field(k.arg.rstrip("_") or k.arg) for k in call.keywords if k.arg)


def _http_keys(
    call: ast.Call, style: CallStyle, local_dict: Callable[[str], ast.Dict | None]
) -> Keys:
    if len(call.args) > _POSITIONAL[style] or any(isinstance(a, ast.Starred) for a in call.args):
        return None
    keys: set[str] = set()
    for keyword in call.keywords:
        if keyword.arg is None or keyword.arg in _OPAQUE_BODY_ARGS:
            return None
        if keyword.arg in _BODY_ARGS:
            found = _dict_keys(keyword.value, local_dict)
            if found is None:
                return None
            keys |= found
    return frozenset(keys)


def _dict_keys(expr: ast.expr, local_dict: Callable[[str], ast.Dict | None]) -> Keys:
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Attribute)
        and isinstance(expr.func.value, ast.Name)
        and (expr.func.value.id, expr.func.attr) == ("json", "dumps")
        and len(expr.args) == 1
        and all(k.arg is not None for k in expr.keywords)
    ):
        expr = expr.args[0]
    if isinstance(expr, ast.Name):
        bound = local_dict(expr.id)
        if bound is None:
            return None
        expr = bound
    if not isinstance(expr, ast.Dict):
        return None
    keys: set[str] = set()
    for key in expr.keys:
        # A None key is `**mapping`.
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return None
        keys.add(_field(key.value))
    return frozenset(keys)


def _field(key: str) -> str:
    return key.split("[", 1)[0]
