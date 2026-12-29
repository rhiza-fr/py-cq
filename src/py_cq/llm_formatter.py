"""Format the most important code quality defect as a markdown prompt for LLM consumption."""

import ast
import functools
import hashlib
import os
import sys
import warnings
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import cast

from py_cq.localtypes import CombinedToolResults, Fingerprint, ToolConfig, ToolResult
from py_cq.parsers.common import extract_first_issue


def _severity(score: float, config: ToolConfig) -> int:
    """Return 0 (error), 1 (warning), or 2 (ok) for a given score and tool config."""
    if score < config.error_threshold:
        return 0
    if score < config.warning_threshold:
        return 1
    return 2


_SCORE_KEYS = ("bug_free", "simplicity", "mi")
_FAILING = ("FAILED", "ERROR")
# CompileParser nests its details: {"failed_files": {file: {"line": ..., ...}}}.
_COMPILE_KEY = "failed_files"


def _worst_score(d: dict) -> float:
    """Return the lowest per-item score in d and its nested dicts (radon-cc/mi/hal details)."""
    scores = [
        float(v)
        for k, v in d.items()
        if k in _SCORE_KEYS and isinstance(v, (int, float))
    ]
    scores += [_worst_score(v) for v in d.values() if isinstance(v, dict)]
    return min(scores, default=1.0)


def _single_issue_slices(
    tr: ToolResult,
    limit: int,
    silence: list[str] | None = None,
    project_root: Path | None = None,
) -> list[ToolResult]:
    """Return up to `limit` ToolResults each containing one issue from tr.details.

    Returns empty list (not [tr]) when silence specs filter out all issues."""
    silence_set = {
        s if "::" in s else s.replace("\\", "/").removeprefix("./")
        for s in silence or []
    }
    slices: list[ToolResult] = []
    has_list = any(isinstance(v, list) for v in tr.details.values())

    if has_list:
        for file, issues in tr.details.items():
            if isinstance(issues, list):
                for issue in _mark_repeats(file, issues, project_root):
                    candidate = ToolResult(
                        raw=tr.raw,
                        metrics=tr.metrics,
                        details={file: [issue]},
                        project_path=tr.project_path,
                    )
                    if _silenced(
                        tr.raw.tool_name, candidate, project_root, silence_set
                    ):
                        continue
                    slices.append(candidate)
                if len(slices) >= limit:
                    break
    else:
        # Non-list details: sort so files with failures (pytest-style) come first, then by coverage ascending
        def _dict_sort_key(v: object) -> tuple[int, float, float]:
            if not isinstance(v, dict):
                return (0, 0.0, 1.0)
            d = cast("dict[str, object]", v)
            failures = sum(
                1
                for val in d.values()
                if isinstance(val, str) and val in ("FAILED", "ERROR")
            )
            cov_val = d.get("coverage", 0)
            coverage = float(cov_val) if isinstance(cov_val, (int, float, str)) else 0.0
            return (-failures, coverage, _worst_score(d))

        items = sorted(tr.details.items(), key=lambda x: _dict_sort_key(x[1]))
        for file, data in items:
            # pytest-style: one slice per failing test, so none hides behind another.
            failing = (
                [k for k, v in data.items() if v in _FAILING]
                if isinstance(data, dict)
                else []
            )
            if file == _COMPILE_KEY and isinstance(data, dict):
                failing = list(data)
            for part in [{k: data[k]} for k in failing] or [data]:
                candidate = ToolResult(
                    raw=tr.raw,
                    metrics=tr.metrics,
                    details={file: part},
                    project_path=tr.project_path,
                )
                if _silenced(tr.raw.tool_name, candidate, project_root, silence_set):
                    continue
                slices.append(candidate)
            if len(slices) >= limit:
                break
    return slices[:limit] or ([] if silence_set else [tr])


def _silenced(
    tool_name: str, tr: ToolResult, project_root: Path | None, silence: set[str]
) -> bool:
    """Return True if silence has the slice's file, file:line:code or fingerprint (any form)."""
    if not silence:
        return False
    forms = {
        _fingerprint_from_slice(tool_name, tr, project_root),
        _fingerprint_from_slice(tool_name, tr, project_root, repeat=""),
        _fingerprint_from_slice(tool_name, tr, project_root, legacy=True),
    }
    first = extract_first_issue(tr.details)
    if path := Fingerprint.from_string(
        _fingerprint_from_slice(tool_name, tr, project_root)
    ).path:
        forms.add(path)
        if first:
            forms.add(f"{path}:{first[1].get('line')}:{first[1].get('code')}")
    if first and "_repeat" not in first[1]:
        # Reported with its scope while the line was repeated, unique now.
        scope = _slice_scope(tr, project_root)
        forms.add(
            _fingerprint_from_slice(tool_name, tr, project_root, repeat=f"@{scope}")
        )
    return not forms.isdisjoint(silence)


def _select_top_issue(
    tool_configs: dict,
    combined: CombinedToolResults,
    limit: int,
    silence: list[str],
    project_root: Path | None = None,
    min_severity: str = "warning",
):
    """Return (worst, slices, config, parser) for the top failing tool, or None if all pass."""
    by_name = {tc.name: tc for tc in tool_configs.values()}
    failing = sorted(
        [
            tr
            for tr in combined.tool_results
            if tr.metrics
            and (cfg := by_name.get(tr.raw.tool_name))
            and min(tr.metrics.values()) < cfg.report_threshold(min_severity)
        ],
        key=lambda tr: (
            _severity(min(tr.metrics.values()), by_name[tr.raw.tool_name]),
            by_name[tr.raw.tool_name].order,
            min(tr.metrics.values()),
        ),
    )

    for candidate in failing:
        every = _single_issue_slices(candidate, sys.maxsize, silence, project_root)
        if every:
            config = by_name[candidate.raw.tool_name]
            hidden = [_failing_test_id(s) for s in every[limit:]]
            hidden = [h for h in hidden if h]
            return candidate, every[:limit], config, config.parser_class(), hidden
    return None


def _failing_test_id(tr: ToolResult) -> str:
    """Return "file::test" for a single failing-test slice, else ""."""
    for file, tests in tr.details.items():
        if isinstance(tests, dict) and len(tests) == 1:
            name, status = next(iter(tests.items()))
            if status in _FAILING:
                return f"{Path(file).as_posix()}::{name}"
    return ""


def _strip_project_root(text: str, project_path: str) -> str:
    """Make absolute paths under *project_path* in *text* relative to it.

    Tools run from the project root and detail keys are absolutized for
    reading source; the LLM works from the project root, so show them relative.
    """
    if not project_path:
        return text
    root = Path(project_path)
    for prefix in {f"{root.as_posix()}/", f"{root}{os.sep}"}:
        text = text.replace(prefix, "")
    return text


def _build_message(
    slices,
    parser,
    context_lines: int,
    limit: int,
    hint: bool,
    cq_invocation,
    hidden: list[str] | None = None,
) -> str:
    parts = [
        parser.format_llm_message(s, context_lines=context_lines, limit=limit)
        for s in slices
    ]
    n = len(parts)
    close = "Please fix only this issue." if n == 1 else f"Please fix these {n} issues."
    if hidden:
        # Without this, a reader of one failure can conclude the rest pass.
        listed = "\n".join(f"- `{h}`" for h in hidden)
        parts.append(
            f"{len(hidden)} more failing test(s), not shown"
            f" (use `--limit {n + len(hidden)}` for details):\n{listed}"
        )
    body = (
        _strip_project_root(
            "\n\n---\n\n".join(parts), slices[0].raw.project_path if slices else ""
        )
        + f"\n\n{close}"
    )
    if hint:
        if cq_invocation is None:
            cq_invocation = "cq " + " ".join(sys.argv[1:])
        body += f" After fixing, run `{cq_invocation}` to verify."
    return body


def _test_code(test_name: str) -> str:
    """Return the fingerprint code for a pytest test name."""
    return test_name.replace("::", ".")


@functools.lru_cache(maxsize=256)
def _source_lines(path: str, _mtime_ns: int) -> tuple[str, ...]:
    # Not splitlines(): it also breaks on form feeds, which linters don't count.
    return tuple(Path(path).read_text(encoding="utf-8", errors="replace").split("\n"))


def _line_anchor(path: Path, line: object) -> str:
    """Return "h" + a hash of the stripped source line, so edits above it keep the id.

    Falls back to the line number when the line can't be read.
    """
    legacy = str(line)
    try:
        n = int(legacy)
        if n < 1:
            return legacy
        text = _source_lines(str(path), path.stat().st_mtime_ns)[n - 1]
    except (ValueError, OSError, IndexError):
        return legacy
    return "h" + hashlib.blake2s(text.strip().encode(), digest_size=4).hexdigest()


@functools.lru_cache(maxsize=256)
def _scopes(path: str, mtime_ns: int) -> tuple[tuple[int, int, str], ...] | None:
    """Return (first line, last line, qualified name) per def/class, outermost first.

    None when the file isn't parseable Python.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse("\n".join(_source_lines(path, mtime_ns)))
    except (SyntaxError, ValueError, RecursionError):
        return None
    found: list[tuple[int, int, str]] = []

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = prefix
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                found.append((child.lineno, child.end_lineno or child.lineno, name))
            visit(child, name)

    visit(tree, "")
    return tuple(found)


def _line_scope(path: Path, line: object) -> str:
    """Return the innermost def/class around line, "module" outside any, "" if unknown."""
    try:
        n = int(str(line))
        scopes = _scopes(str(path), path.stat().st_mtime_ns)
    except (ValueError, OSError, RecursionError):
        return ""
    if scopes is None:
        return ""
    return next((name for a, b, name in reversed(scopes) if a <= n <= b), "module")


def _detail_path(file: str, project_root: Path | None) -> Path:
    """Return the path of a details key, which is absolute or relative to the root."""
    return (project_root.resolve() / file).resolve() if project_root else Path(file)


def _slice_scope(tr: ToolResult, project_root: Path | None) -> str:
    """Return the scope of a single-issue slice's flagged line."""
    first = extract_first_issue(tr.details)
    if first is None:
        return ""
    return _line_scope(_detail_path(first[0], project_root), first[1].get("line"))


def _mark_repeats(file: str, issues: list, project_root: Path | None) -> list:
    """Give issues in one file that would share a fingerprint a distinguishing "_repeat".

    It is the enclosing scope ("@Class.method"), then "#2", "#3"... within that scope.
    """
    path = _detail_path(file, project_root)
    keys = [
        (_line_anchor(path, i["line"]), i.get("code"))
        if isinstance(i, dict) and i.get("line")
        else None
        for i in issues
    ]
    counts = Counter(keys)
    seen: Counter = Counter()
    marked = []
    for key, issue in zip(keys, issues, strict=True):
        if key is not None and counts[key] > 1:
            scope = _line_scope(path, issue["line"])
            seen[key, scope] += 1
            n = seen[key, scope]
            repeat = f"@{scope}" if scope else ""
            if n > 1 or not scope:
                repeat += f"#{n}"
            issue = {**issue, "_repeat": repeat}
        marked.append(issue)
    return marked


def _still_reported(
    fp: Fingerprint, tr: ToolResult, project_root: Path | None = None
) -> bool:
    """Return True if a single-issue slice may be the line issue fp identifies.

    "#n" is ignored: fixing one repeat renumbers the others in its scope, so
    none of them counts as fixed until all are.
    """
    anchor, _, scope = fp.line.partition("#")[0].partition("@")
    current = _fingerprint_from_slice(
        fp.tool, tr, project_root, legacy=not anchor.startswith("h"), repeat=""
    )
    if Fingerprint.from_string(current) != replace(fp, line=anchor):
        return False
    return not scope or _slice_scope(tr, project_root) in ("", scope)


def _fingerprint_from_slice(
    tool_name: str,
    tr: ToolResult,
    project_root: Path | None = None,
    legacy: bool = False,
    repeat: str | None = None,
) -> str:
    """Return fingerprint string for a single-issue ToolResult slice.

    ``legacy`` gives the older form, so older fingerprints still match: the
    line number in place of the line anchor (before 0.5.1), and one id for
    every radon-mi file or every compile error (before 0.6.0). ``repeat`` overrides
    the suffix that tells repeated lines apart (see _mark_repeats).
    """
    root = project_root.resolve() if project_root else None
    project_str = root.as_posix() if root else ""
    for file, issues in tr.details.items():
        if file == _COMPILE_KEY and issues and not legacy:
            file, issues = next(iter(issues)), {}
        resolved = Path(file)
        if root:
            p = Path(file)
            resolved = (root / p).resolve() if not p.is_absolute() else p.resolve()
            try:
                path_str = resolved.relative_to(root).as_posix()
            except ValueError:
                path_str = resolved.as_posix()
        else:
            path_str = Path(file).as_posix()
        if isinstance(issues, list) and issues:
            first = issues[0]
            line = str(first.get("line", "")) if isinstance(first, dict) else ""
            if line and not legacy:
                line = _line_anchor(resolved, line)
                line += first.get("_repeat", "") if repeat is None else repeat
            code = first.get("code", "") if isinstance(first, dict) else ""
            fp = Fingerprint(
                tool=tool_name, project=project_str, path=path_str, line=line, code=code
            )
        elif isinstance(issues, dict):
            str_vals = [v for v in issues.values() if isinstance(v, str)]
            # Skip a file whose tests all pass. radon-mi's {"mi": 0.4, "rank": "C"}
            # is an issue, not a test map; legacy ids skipped it too.
            is_test_map = legacy or len(str_vals) == len(issues)
            if str_vals and is_test_map and all(v not in _FAILING for v in str_vals):
                continue
            # A single-test slice is identified by its test name; "::" would
            # split the fingerprint, so class tests use pytest's "Class.test".
            code = (
                _test_code(next(iter(issues))) if len(issues) == 1 and str_vals else ""
            )
            fp = Fingerprint(
                tool=tool_name, project=project_str, path=path_str, code=code
            )
        else:
            fp = Fingerprint(tool=tool_name, project=project_str, path="")
        return str(fp)
    return tool_name


def format_for_llm(
    tool_configs: dict,
    combined: CombinedToolResults,
    cq_invocation: str | None = None,
    context_lines: int = 15,
    hint: bool = False,
    limit: int = 1,
    silence: list[str] | None = None,
    project_root: Path | None = None,
    min_severity: str = "warning",
) -> str:
    """Return a markdown prompt describing the top `limit` defects from the worst-scoring tool."""
    result = _select_top_issue(
        tool_configs, combined, limit, silence or [], project_root, min_severity
    )
    if result is None:
        return f"# No issues found\n\nOverall score: **{combined.score:.3f} / 1.0**"
    _, slices, _, parser, hidden = result
    return _build_message(
        slices, parser, context_lines, limit, hint, cq_invocation, hidden
    )


def format_for_llm_json(
    tool_configs: dict,
    combined: CombinedToolResults,
    cq_invocation: str | None = None,
    context_lines: int = 15,
    hint: bool = False,
    limit: int = 1,
    silence: list[str] | None = None,
    project_root: Path | None = None,
    min_severity: str = "warning",
) -> list[dict]:
    """Return one flat dict per issue (up to `limit`), for JSON Lines output; [] when clean.

    ``message`` is the ``-o llm`` prompt for that issue alone. ``file``, ``line``
    and ``code`` are None when the tool doesn't report them.
    """
    result = _select_top_issue(
        tool_configs, combined, limit, silence or [], project_root, min_severity
    )
    if result is None:
        return []
    worst, slices, _, parser, _ = result
    tool = worst.raw.tool_name
    issues = []
    for s in slices:
        issue_id = _fingerprint_from_slice(tool, s, project_root)
        fp = Fingerprint.from_string(issue_id)
        first = extract_first_issue(s.details)
        issue = first[1] if first else {}
        if failed := s.details.get(_COMPILE_KEY):
            issue = next(iter(failed.values()))
        message = _build_message([s], parser, context_lines, 1, hint, cq_invocation)
        title = str(issue.get("message") or message).strip()
        issues.append(
            {
                "id": issue_id,
                "tool": tool,
                "file": fp.path or None,
                "line": issue.get("line"),
                "code": fp.code or None,
                "title": title.split("\n", 1)[0],
                "message": message,
            }
        )
    return issues
