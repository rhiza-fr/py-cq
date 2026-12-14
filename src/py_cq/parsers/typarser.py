"""Parses output from the ty type checker into a standardized ToolResult.

This module defines :class:`TyParser`, an implementation of
:class:`~.AbstractParser` that converts the raw stdout produced by
``ty check --output-format concise`` into a :class:`~.ToolResult`.

The concise output format is one diagnostic per line::

    <file>:<line>:<col>: <severity>[<code>] <message>

followed by a summary line ``Found N diagnostic`` or ``All checks passed!``.
Errors count more heavily than warnings toward the score."""

import os
import re
import subprocess  # nosec B404: only for its exception types
from collections.abc import Callable
from pathlib import Path

from py_cq.config import load_pyproject
from py_cq.execution_engine import _run_command
from py_cq.localtypes import AbstractParser, RawResult, ToolResult
from py_cq.parsers.common import (
    extract_first_issue,
    find_enclosing_function,
    format_issue_header,
    format_source_context,
    pysym_batch,
    resolve_path,
    score_logistic_variant,
)

_DIAG_RE = re.compile(r"^(.+):(\d+):\d+:\s+(error|warning)\[([^\]]+)\] (.+)$")
_EXPECTED_FOUND_RE = re.compile(r"Expected `([^`]+)`, found `([^`]+)`")


def _format_invalid_argument_type(file: str, line: int, message: str) -> str:
    """Format a ty 'invalid-argument-type' diagnostic for LLM consumption.

    Includes hint text when ty reports ``Unknown`` as the found type.

    Args:
        file: Resolved file path.
        line: Line number of the diagnostic.
        message: The diagnostic message from ty.

    Returns:
        Markdown-formatted issue report with fix hints.
    """
    display_msg = re.sub(r": (Expected `)", r":\n\1", message)
    base = format_issue_header(
        file, line, "invalid-argument-type", display_msg
    ) + format_source_context(file, line)
    m = _EXPECTED_FOUND_RE.search(message)
    if not m or "Unknown" not in m.group(2):
        return base
    enclosing = find_enclosing_function(file, line)
    note = "\n\n`Unknown` means ty cannot infer this argument's type - the variable has no annotation."
    if enclosing:
        note += (
            f" Trace the argument back to its source and annotate its type:{enclosing}"
        )
    else:
        note += " Annotate the variable's type or cast the argument explicitly."
    return base + note


_TYPE_NAME_RE = re.compile(r"Object of type `([^`]+)` is not callable")
_MODULE_RE = re.compile(r"Submodule `([^`]+)`")
_IMPORT_MODULE_RE = re.compile(r"Cannot resolve imported module `([^`]+)`")


def _format_call_non_callable(file: str, line: int, message: str) -> str:
    """Format a ty 'call-non-callable' diagnostic for LLM consumption.

    Provides fix advice about incomplete type stubs and Callable annotations.

    Args:
        file: Resolved file path.
        line: Line number of the diagnostic.
        message: The diagnostic message from ty.

    Returns:
        Markdown-formatted issue report with fix hints.
    """
    base = format_issue_header(
        file, line, "call-non-callable", message
    ) + format_source_context(file, line, context=3, count=8)
    m = _TYPE_NAME_RE.search(message)
    type_name = f"`{m.group(1)}`" if m else "this type"
    return base + (
        f"\n\nty cannot see a `__call__` declaration on {type_name} - common when a library's "
        f"type stubs are incomplete. Fix: annotate the variable as `Callable[..., <ReturnType>]`, "
        f"or suppress with `# type: ignore[call-non-callable]` if the call is correct at runtime."
    )


def _format_possibly_missing_submodule(file: str, line: int, message: str) -> str:
    """Format a ty 'possibly-missing-submodule' diagnostic for LLM consumption.

    Advises adding an explicit import for the submodule before attribute access.

    Args:
        file: Resolved file path.
        line: Line number of the diagnostic.
        message: The diagnostic message from ty.

    Returns:
        Markdown-formatted issue report with fix hints.
    """
    base = format_issue_header(
        file, line, "possibly-missing-submodule", message
    ) + format_source_context(file, line, context=1, count=3)
    m = _MODULE_RE.search(message)
    submodule = m.group(1) if m else "the submodule"
    return (
        base
        + f"\n\nFix: add `import <package>.{submodule}` before accessing it as an attribute."
    )


_MEMBER_RE = re.compile(r"Module `([^`]+)` has no member `([^`]+)`")
_NO_NAME_RE = re.compile(r"^Error: no '(.+?)' in (\S+) \((.+?)\)(?:; close: (.+))?$")
# ty 0.x called a missing module unresolved-import; ty 1.x splits it into
# import-not-found and missing-module-member.
_IMPORT_CODES = {"unresolved-import", "import-not-found", "missing-module-member"}
# The distribution name at the start of a PEP 508 requirement.
_REQ_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _ticked(names: str) -> str:
    """Return a comma-separated name list with each name in backticks."""
    return ", ".join(f"`{n.strip()}`" for n in names.split(","))


def _normalize(name: str) -> str:
    """Return *name* normalized as PEP 503 does for distribution names."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _declared_optional(module: str, project_path: str) -> str:
    """Return the `uv sync` flag that installs *module*, if pyproject declares it optionally.

    Looks in ``[project.optional-dependencies]`` and ``[dependency-groups]`` for a
    requirement whose name matches *module*. Returns "" when none does.
    """
    data = load_pyproject(Path(project_path))
    sections = [
        ("--extra", data.get("project", {}).get("optional-dependencies", {})),
        ("--group", data.get("dependency-groups", {})),
    ]
    want = _normalize(module)
    for flag, table in sections:
        for name, reqs in table.items():
            for req in reqs:
                m = isinstance(req, str) and _REQ_NAME_RE.match(req)
                if m and _normalize(m.group(0)) == want:
                    return f"{flag} {name}"
    return ""


def uninstalled_optional_note(details: dict, project_root: str) -> str:
    """Return a one-line note when ty's unresolved imports are declared optional deps.

    Args:
        details: The ty ``ToolResult.details``, diagnostics keyed by file.
        project_root: The target project's root, holding its pyproject.toml.

    Returns:
        The note, or "" when no unresolved import is a declared extra or group.
    """
    modules: dict[str, int] = {}
    for diags in details.values():
        for d in diags:
            m = _IMPORT_MODULE_RE.search(d.get("message", ""))
            if m and d.get("code") in {"import-not-found", "unresolved-import"}:
                top = m.group(1).split(".")[0]
                modules[top] = modules.get(top, 0) + 1
    found = [mod for mod in modules if _declared_optional(mod, project_root)]
    if not found:
        return ""
    count = sum(modules[mod] for mod in found)
    return (
        f"note: ty: {count} import{'s' if count > 1 else ''} from uninstalled extras or"
        f" groups ({', '.join(found)}). Run `uv sync --all-extras --all-groups`."
    )


def _import_diagnosis(symbol: str, project_path: str) -> str:
    """Say why *symbol* cannot be imported, from a pysym lookup in the target's environment.

    Returns "" when the lookup cannot run.
    """
    text = pysym_batch(project_path, "--lookup", {symbol}).get(symbol)
    if not isinstance(text, str) or not text:
        return ""
    first = text.splitlines()[0]
    if first.startswith("Error: no module "):
        top = symbol.split(".")[0]
        sync = _declared_optional(top, project_path)
        if sync:
            kind = "extra" if sync.startswith("--extra") else "dependency group"
            return (
                f"`{top}` is declared in the project's `{sync.split()[1]}` {kind} but"
                f" is not installed in the project's environment. Install it with"
                f" `uv sync {sync}` (or `uv sync --all-extras --all-groups`). Do not"
                " move it into the main dependencies: this is an environment problem,"
                " not a code defect."
            )
        close = first.partition("; close: ")[2]
        note = f"`{top}` is not installed in the project's environment."
        if close:
            note += f" Similar module names there: {_ticked(close)}."
        return note + (
            " If it is a typo, fix the import. If it is a third-party package, add it"
            " to the project's dependencies (its distribution name can differ from the"
            " import name). If it is the project's own module, check its path."
        )
    m = _NO_NAME_RE.match(first)
    if m:
        name, module, where, close = m.groups()
        note = f"`{module}` exists ({where}) but has no `{name}`."
        if close:
            note += f" Similar names there: {_ticked(close)}."
        return note + (
            " Fix the name, or check whether the installed version still provides it."
        )
    if first.startswith("Error: "):
        return f"Looking it up in the project's environment: {first.removeprefix('Error: ')}."
    return (
        f"`{symbol}` does exist in the project's environment ({first}), so ty is not"
        " searching that environment. Check ty's `environment.python` and"
        " `environment.extra-paths` settings."
    )


def _format_import(
    file: str, line: int, code: str, message: str, project_path: str
) -> str:
    """Format a ty missing-module or missing-member diagnostic for LLM consumption.

    Looks the import up in the target's environment to say whether the module
    is not installed, or is installed without that name, with similar names.

    Args:
        file: Resolved file path.
        line: Line number of the diagnostic.
        code: The ty rule (see ``_IMPORT_CODES``).
        message: The diagnostic message from ty.
        project_path: The target project's root, to find its interpreter.

    Returns:
        Markdown-formatted issue report with fix hints.
    """
    base = format_issue_header(file, line, code, message) + format_source_context(
        file, line, context=1, count=3
    )
    member = _MEMBER_RE.search(message)
    module = _IMPORT_MODULE_RE.search(message)
    symbol = (
        f"{member.group(1)}.{member.group(2)}"
        if member
        else module.group(1)
        if module
        else ""
    )
    note = _import_diagnosis(symbol, project_path) if symbol else ""
    if not note:
        shown = f"`{symbol}`" if symbol else "the module"
        note = (
            f"{shown} cannot be found. Check whether it has been renamed or deleted. "
            "If it is no longer needed, remove the import. "
            "If the module exists but is not installed, add it to your dependencies."
        )
    return f"{base}\n\n{note}"


# Call errors whose full ty output shows the callee: its definition, the
# parameter, or every overload, from the project or a library's stubs.
_CALL_CODES = {
    "invalid-argument-type",
    "missing-argument",
    "unknown-argument",
    "too-many-positional-arguments",
    "no-matching-overload",
    "parameter-already-assigned",
}
_FULL_HEADER_RE = re.compile(r"^(?:error|warning)\[([^\]]+)\]: ")
_FULL_AT_RE = re.compile(r"^\s*--> (.+):(\d+):\d+$")


def _full_notes(full: str, file: str, line: int, code: str, project_path: str) -> str:
    """Return the ``info:`` part of the block for *code* at *file*:*line* in ty's full output."""
    target = Path(file).resolve()
    blocks: list[list[str]] = []
    for text in full.splitlines():
        if _FULL_HEADER_RE.match(text):
            blocks.append([])
        if blocks:
            blocks[-1].append(text)
    for block in blocks:
        header = _FULL_HEADER_RE.match(block[0])
        at = _FULL_AT_RE.match(block[1]) if len(block) > 1 else None
        if not header or not at or header.group(1) != code or int(at.group(2)) != line:
            continue
        if Path(resolve_path(project_path, at.group(1))).resolve() != target:
            continue
        start = next((i for i, t in enumerate(block) if t.startswith("info:")), None)
        return "\n".join(block[start:]).rstrip() if start is not None else ""
    return ""


def _callee_notes(tr: ToolResult, file: str, line: int, code: str) -> str:
    """Return ty's notes on the callee of a call error, by re-running ty with full output.

    ty's concise output drops them: where the function is defined, the
    parameter, and the overloads it tried. Returns "" when they cannot be had.
    """
    command = tr.raw.command if tr.raw else ""
    if "--output-format concise" not in command:
        return ""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH")
    }
    cwd = Path(tr.project_path) if tr.project_path else None
    try:
        stdout, _, _, _ = _run_command(
            command.replace("--output-format concise", "--output-format full"),
            env,
            None,
            cwd,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    notes = _full_notes(stdout, file, line, code, tr.project_path)
    return f"\n\nty's notes on the callee:\n```text\n{notes}\n```" if notes else ""


_CUSTOM_FORMAT: dict[str, Callable[[str, int, str], str]] = {
    "call-non-callable": _format_call_non_callable,
    "invalid-argument-type": _format_invalid_argument_type,
    "possibly-missing-submodule": _format_possibly_missing_submodule,
}


class TyParser(AbstractParser):
    """Parses raw output from ``ty check`` into a structured ToolResult."""

    def parse(self, raw_result: RawResult) -> ToolResult:
        files: dict[str, list] = {}
        seen: set[tuple[str, int, str]] = set()
        weighted = 0
        for line in (raw_result.stdout or "").splitlines():
            m = _DIAG_RE.match(line)
            if m:
                path = m.group(1).replace("\\", "/")
                lineno = int(m.group(2))
                code = m.group(4)
                severity = m.group(3)
                key = (path, lineno, code)
                if key in seen:
                    continue
                seen.add(key)
                files.setdefault(path, []).append(
                    {
                        "line": lineno,
                        "code": code,
                        "severity": severity,
                        "message": m.group(5),
                    }
                )
                weighted += 3 if severity == "error" else 1

        score = score_logistic_variant(weighted, scale_factor=10)
        return ToolResult(
            raw=raw_result,
            metrics={"type_check": score},
            details=files,
            project_path=raw_result.project_path,
        )

    def format_llm_message(
        self, tr: ToolResult, *, context_lines: int = 15, limit: int = 1
    ) -> str:
        """Return a markdown description of the most important ty defect.

        Delegates to a custom formatter when the code has a registered handler
        in ``_CUSTOM_FORMAT`` (e.g. ``call-non-callable``, ``invalid-argument-type``),
        otherwise falls back to the standard header + source context format.

        Args:
            tr: The parsed tool result containing details and raw output.
            context_lines: Number of source context lines to show.
            limit: Maximum number of issues to display (unused - always 1).

        Returns:
            Markdown-formatted issue description.
        """
        result = extract_first_issue(tr.details)
        if result is None:
            return "ty reported issues (no details available)"
        file, issue = result
        line = issue.get("line", "?")
        code = issue.get("code", "")
        message = issue.get("message", "")
        resolved_file = resolve_path(tr.project_path, file)
        if code in _IMPORT_CODES and isinstance(line, int):
            return _format_import(resolved_file, line, code, message, tr.project_path)
        fmt_fn = _CUSTOM_FORMAT.get(code)
        if fmt_fn and isinstance(line, int):
            text = fmt_fn(resolved_file, line, message)
        else:
            text = format_issue_header(
                resolved_file, line, code, message
            ) + format_source_context(resolved_file, line, count=context_lines)
        if code in _CALL_CODES and isinstance(line, int):
            text += _callee_notes(tr, resolved_file, line, code)
        return text
