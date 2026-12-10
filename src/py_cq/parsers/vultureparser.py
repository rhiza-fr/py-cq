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

An unused parameter of a method is dropped when a base method has the same
parameter, since an override must accept it. Bases from installed libraries
count too: the parser runs ``py_cq/pysym.py`` under the target's
``.venv`` interpreter (or cq's own when it has none) to read their
signatures, without importing anything.

The parser counts violations and converts the count into a logistic-variant
score stored under the ``dead_code`` metric key.
"""

import ast
import json
import re
import subprocess  # nosec B404: runs pysym under the target's own interpreter
import sys
from fnmatch import fnmatchcase
from pathlib import Path

from py_cq import pysym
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


def _param_lines(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[int]:
    """Return the lines of *fn*'s parameters."""
    a = fn.args
    return {
        x.lineno
        for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg]
        if x is not None
    }


def _is_stub(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True if *fn*'s body only declares it: ``...``, ``pass`` or ``raise NotImplementedError``.

    Abstract, Protocol and default no-op hook methods name parameters for
    their overrides and callers, not to use them. A docstring may come first.
    """
    body = fn.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body:
        return True
    if len(body) != 1:
        return False
    stmt = body[0]
    if isinstance(stmt, ast.Pass):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
        return stmt.value.value is Ellipsis
    if isinstance(stmt, ast.Raise) and stmt.exc is not None:
        exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
        return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"
    return False


def _implicitly_used_lines(path: str) -> tuple[set[int], set[int]]:
    """Return ``(variable_lines, definition_lines)`` used without being named.

    Variables: typed class-body fields, enum members (looked up by value or
    iterated), ``__exit__``/``__aexit__`` parameters (fixed by the protocol)
    and parameters of stub methods and @overload variants (they declare an
    interface, see ``_is_stub``).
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
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if _is_stub(stmt):
                        variables.update(_param_lines(stmt))
                elif (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                ) or (enum and isinstance(stmt, ast.Assign)):
                    variables.add(stmt.lineno)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.name in ("__exit__", "__aexit__")
            or any(_decorator_name(d).endswith("overload") for d in node.decorator_list)
        ):
            variables.update(_param_lines(node))
    return variables, definitions


def _module_of(path: Path) -> tuple[str, Path]:
    """Return the dotted module name of *path* and the sys.path entry it imports from."""
    parts = [] if path.stem == "__init__" else [path.stem]
    parent = path.parent
    while (parent / "__init__.py").is_file():
        parts.insert(0, parent.name)
        parent = parent.parent
    return ".".join(parts), parent


def _imported(tree: ast.Module, module: str, file: Path) -> dict[str, str]:
    """Map the names *tree* imports to their dotted import path."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            src = pysym._absolute(module, file, node)
            names.update({a.asname or a.name: f"{src}.{a.name}" for a in node.names})
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    names[a.asname] = a.name
                else:
                    top = a.name.split(".")[0]
                    names[top] = top
    return names


def _override_candidates(path: str) -> tuple[dict[tuple[int, str], list[str]], Path]:
    """Map each method parameter, as ``(line, name)``, to the base methods it may override.

    Bases are named by dotted path: through the file's imports, or as a class
    of this module. Also returns the sys.path entry the file imports from.
    """
    file = Path(path)
    module, root = _module_of(file)
    try:
        tree = get_source(path).tree
    except OSError:
        return {}, root
    if not isinstance(tree, ast.Module):
        return {}, root
    imported = _imported(tree, module, file)
    local = {n.name for n in tree.body if isinstance(n, ast.ClassDef)}
    found: dict[tuple[int, str], list[str]] = {}
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        bases = []
        for base in cls.bases:
            head, _, rest = pysym._dotted(base).partition(".")
            if head in imported:
                bases.append(".".join(filter(None, [imported[head], rest])))
            elif head in local and not rest:
                bases.append(f"{module}.{head}")
        for fn in cls.body:
            if bases and isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = fn.args
                for arg in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
                    found[(arg.lineno, arg.arg)] = [f"{b}.{fn.name}" for b in bases]
    return found, root


def _project_python(project_path: str) -> str:
    """Return the target's venv interpreter, else cq's own (it still knows the standard library)."""
    venv = Path(project_path or ".") / ".venv"
    for exe in (venv / "Scripts" / "python.exe", venv / "bin" / "python"):
        if exe.is_file():
            return str(exe)
    return sys.executable


def _base_params(
    python: str, symbols: set[str], path: set[Path]
) -> dict[str, list[str] | None]:
    """Return pysym's parameter names for each of *symbols*, looked up under *python*."""
    request = json.dumps(
        {"path": sorted(str(p) for p in path), "symbols": sorted(symbols)}
    )
    try:
        result = subprocess.run(  # nosec B603: fixed argv, no shell
            [python, "-I", pysym.__file__, "--params"],
            input=request,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        out = json.loads(result.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _required_by_base(files: dict[str, list], project_path: str) -> None:
    """Drop unused parameters that a base method also has: an override must accept them.

    vulture reports them as unused variables, but removing one breaks the
    override. Bases are resolved with pysym under the target's interpreter, so
    bases from installed libraries count as well as the project's own.
    """
    pending = []
    symbols: set[str] = set()
    base_dir = Path(project_path or ".")
    path = {base_dir, base_dir / "src"}
    for file, issues in files.items():
        if not any(i["type"] == "unused variable" for i in issues):
            continue
        candidates, root = _override_candidates(resolve_path(project_path, file))
        path.add(root)
        for issue in issues:
            bases = candidates.get((issue["line"], issue["name"]), [])
            if issue["type"] == "unused variable" and bases:
                pending.append((file, issue, bases))
                symbols.update(bases)
    if not pending:
        return
    params = _base_params(_project_python(project_path), symbols, path)
    for file, issue, bases in pending:
        if any(issue["name"] in (params.get(b) or ()) for b in bases):
            files[file].remove(issue)
            if not files[file]:
                del files[file]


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
        _required_by_base(files, raw_result.project_path)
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
