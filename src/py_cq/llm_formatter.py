"""Format the most important code quality defect as a markdown prompt for LLM consumption."""

import functools
import hashlib
import os
import sys
from pathlib import Path
from typing import cast

from py_cq.localtypes import CombinedToolResults, Fingerprint, ToolConfig, ToolResult


def _severity(score: float, config: ToolConfig) -> int:
    """Return 0 (error), 1 (warning), or 2 (ok) for a given score and tool config."""
    if score < config.error_threshold:
        return 0
    if score < config.warning_threshold:
        return 1
    return 2


_SCORE_KEYS = ("bug_free", "simplicity", "mi")
_FAILING = ("FAILED", "ERROR")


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
    silence_set = set(silence or [])
    slices: list[ToolResult] = []
    has_list = any(isinstance(v, list) for v in tr.details.values())

    if has_list:
        for file, issues in tr.details.items():
            if isinstance(issues, list):
                for issue in issues:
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
    """Return True if the slice's fingerprint, current or legacy, is in silence."""
    return bool(silence) and any(
        _fingerprint_from_slice(tool_name, tr, project_root, legacy) in silence
        for legacy in (False, True)
    )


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


def _fingerprint_from_slice(
    tool_name: str,
    tr: ToolResult,
    project_root: Path | None = None,
    legacy: bool = False,
) -> str:
    """Return fingerprint string for a single-issue ToolResult slice.

    ``legacy`` gives the pre-0.5.1 form, with the line number in place of
    the line anchor, so older fingerprints still match.
    """
    root = project_root.resolve() if project_root else None
    project_str = root.as_posix() if root else ""
    for file, issues in tr.details.items():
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
            code = first.get("code", "") if isinstance(first, dict) else ""
            fp = Fingerprint(
                tool=tool_name, project=project_str, path=path_str, line=line, code=code
            )
        elif isinstance(issues, dict):
            str_vals = [v for v in issues.values() if isinstance(v, str)]
            if str_vals and all(v not in _FAILING for v in str_vals):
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
) -> dict:
    """Like format_for_llm but returns a dict with id, ids, file, project, and message for automation use.

    ``id`` is the first issue's fingerprint; ``ids`` has one per issue shown (``limit``).
    """
    message = format_for_llm(
        tool_configs,
        combined,
        cq_invocation,
        context_lines,
        hint,
        limit,
        silence,
        project_root,
        min_severity,
    )
    project = project_root.as_posix() if project_root else None
    result = _select_top_issue(
        tool_configs, combined, limit, silence or [], project_root, min_severity
    )
    if result is None:
        return {
            "id": None,
            "ids": [],
            "file": None,
            "project": project,
            "message": message,
        }
    worst, slices, _, _, _ = result
    ids = [
        _fingerprint_from_slice(worst.raw.tool_name, s, project_root) for s in slices
    ]
    issue_id = ids[0]
    raw_file = next(iter(slices[0].details), "")
    if project_root and raw_file:
        try:
            file: str | None = (
                Path(raw_file).resolve().relative_to(project_root).as_posix() or None
            )
        except ValueError:
            file = Path(raw_file).as_posix() or None
    else:
        file = Path(raw_file).as_posix() or None
    return {
        "id": issue_id,
        "ids": ids,
        "file": file,
        "project": project,
        "message": message,
    }
