"""Parses output from vulture dead-code detector into a standardized ToolResult.

Vulture is invoked with ``--min-confidence 61`` (or the project's
``[tool.vulture] min_confidence``), producing one text line
per unused symbol::

    src/foo.py:10: unused function 'bar' (60% confidence)

60% is the confidence vulture gives unused functions, classes, methods and
variables, so the default only reports unused imports, unused arguments and
unreachable code. A project that sets 60 gets the rest. At that level vulture cannot see dynamic use, so the LLM message for a
finding below 80% says how to keep the symbol instead of deleting it.

Typed fields in a class body (``name: type`` or ``name: type = value``) are
dropped: pydantic models, dataclasses, TypedDicts, NamedTuples and attrs
classes read them through the class, never by name, so vulture always
reports them as unused variables. Mock setup attributes (``return_value``,
``side_effect``, ``__enter__``, ``__exit__``), ``mock_*`` patch parameters
and pydantic's ``model_config`` are dropped for the same reason.

The parser counts violations and converts the count into a logistic-variant
score stored under the ``dead_code`` metric key.
"""

import ast
import re
from fnmatch import fnmatchcase

from py_cq.localtypes import AbstractParser, RawResult, ToolResult
from py_cq.parsers.common import (
    extract_first_issue,
    format_source_context,
    resolve_path,
    score_logistic_variant,
)
from py_cq.source_file import get_source

_LINE_RE = re.compile(r"^(.+):(\d+): (unused \S+) '(.+)' \((\d+)% confidence\)$")

# Names vulture cannot see being used: mock setup (``m.return_value = ...``),
# context-manager mocks, and pydantic's ``model_config`` class attribute.
_IDIOM_NAMES = {
    "unused attribute": {"return_value", "side_effect", "__enter__", "__exit__"},
    "unused variable": {"model_config"},
}

# Decorators that register a function or class with a framework (CLI, web
# routes, fixtures, hooks, validators, templates, LLM tools). Matched here
# rather than passed as --ignore-decorators, because a CLI flag replaces the
# project's own [tool.vulture] ignore_decorators instead of adding to it.
_FRAMEWORK_DECORATORS = (
    "@*.command",
    "@*.callback",
    "@*.route",
    "@*.get",
    "@*.post",
    "@*.put",
    "@*.delete",
    "@*.patch",
    "@*fixture",
    "@*.task",
    "@*hookimpl",
    "@*validator",
    "@*.errorhandler",
    "@*.template_filter",
    "@*.context_processor",
    "@tool",
    "@*.tool",
)
_DEFINITIONS = {"unused function", "unused method", "unused class", "unused property"}
_AST_CHECKED = _DEFINITIONS | {"unused variable"}

_CERTAIN = 80
_KEEP_HINT = (
    "\n\nRemove it if nothing uses it. If it is public API or is used dynamically,"
    ' keep it and add `"{name}"` to `ignore_names` under `[tool.vulture]` in'
    " `pyproject.toml`."
)


def _is_enum(node: ast.ClassDef) -> bool:
    """Return True if a base class name ends in Enum or Flag (Enum, StrEnum, IntFlag, ...)."""
    for base in node.bases:
        name = base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
        if name.endswith(("Enum", "Flag")):
            return True
    return False


def _decorator_name(decorator: ast.expr) -> str:
    """Return ``@a.b.c`` for a decorator, as vulture names it."""
    if isinstance(decorator, ast.Call):
        decorator = decorator.func
    parts = []
    while isinstance(decorator, ast.Attribute):
        parts.append(decorator.attr)
        decorator = decorator.value
    if not isinstance(decorator, ast.Name):
        return "@"
    parts.append(decorator.id)
    return "@" + ".".join(reversed(parts))


def _implicitly_used_lines(path: str) -> tuple[set[int], set[int]]:
    """Return ``(variable_lines, definition_lines)`` used without being named.

    Variables: typed class-body fields, enum members (looked up by value or
    iterated) and ``__exit__``/``__aexit__`` parameters (fixed by the protocol).
    Definitions: functions and classes registered by a framework decorator.
    """
    try:
        tree = get_source(path).tree
    except OSError:
        return set(), set()
    if tree is None:
        return set(), set()
    variables: set[int] = set()
    definitions: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ) and any(
            fnmatchcase(_decorator_name(d), pattern)
            for d in node.decorator_list
            for pattern in _FRAMEWORK_DECORATORS
        ):
            # vulture reports a decorated definition at its first decorator.
            definitions.update({node.lineno, node.decorator_list[0].lineno})
        if isinstance(node, ast.ClassDef):
            enum = _is_enum(node)
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                ) or (enum and isinstance(stmt, ast.Assign)):
                    variables.add(stmt.lineno)
        # TODO: also drop parameters an override must accept because its base method
        # has them (e.g. `call` in `on_before_tool` overriding coreloop's AgentHooks).
        # vulture reports them as unused variables. py-cq-agent works around this in
        # verify.excused_vulture by resolving the base signature in the project's venv
        # (py_cq_agent/pysym.py); here it would need the same lookup, for bases from
        # installed libraries as well as from the project itself.
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name in ("__exit__", "__aexit__")
        ):
            variables.update(arg.lineno for arg in node.args.args)
    return variables, definitions


class VultureParser(AbstractParser):
    """Parses raw text output from ``vulture`` into a ToolResult."""

    def parse(self, raw_result: RawResult) -> ToolResult:
        """Parses the raw text output from vulture."""
        files: dict[str, list] = {}
        for line in (raw_result.stdout or "").splitlines():
            m = _LINE_RE.match(line)
            if m:
                kind, name = m.group(3), m.group(4)
                # mock_* variables are @patch parameters the test must accept.
                if name in _IDIOM_NAMES.get(kind, ()) or (
                    kind == "unused variable" and name.startswith("mock_")
                ):
                    continue
                path = m.group(1).replace("\\", "/")
                files.setdefault(path, []).append(
                    {
                        "line": int(m.group(2)),
                        "type": m.group(3),
                        "name": m.group(4),
                        "confidence": int(m.group(5)),
                    }
                )
        for path, issues in list(files.items()):
            if not any(i["type"] in _AST_CHECKED for i in issues):
                continue
            variables, definitions = _implicitly_used_lines(
                resolve_path(raw_result.project_path, path)
            )
            kept = [
                i
                for i in issues
                if not (
                    (i["type"] == "unused variable" and i["line"] in variables)
                    or (i["type"] in _DEFINITIONS and i["line"] in definitions)
                )
            ]
            if kept:
                files[path] = kept
            else:
                del files[path]
        count = sum(len(v) for v in files.values())
        score = score_logistic_variant(count, scale_factor=15)
        return ToolResult(raw=raw_result, metrics={"dead_code": score}, details=files)

    def format_llm_message(
        self, tr: ToolResult, *, context_lines: int = 15, limit: int = 1
    ) -> str:
        """Formats the LLM message from the ToolResult."""
        result = extract_first_issue(tr.details)
        if result is None:
            return "vulture reported issues (no details available)"
        file, issue = result
        line = issue.get("line", "?")
        kind = issue.get("type", "unused")
        name = issue.get("name", "")
        confidence = issue.get("confidence", "?")
        message = f"{file}:{line} - **{kind}** `{name}` ({confidence}% confidence){format_source_context(file, line, count=context_lines)}"
        if isinstance(confidence, int) and confidence < _CERTAIN:
            message += _KEEP_HINT.format(name=name)
        return message
