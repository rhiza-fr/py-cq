"""Library API for py-cq. Instantiate CQ with a project root, then call methods."""

import copy
import sys
from importlib import import_module
from pathlib import Path

from py_cq.config import load_user_config
from py_cq.execution_engine import _cache, run_tools
from py_cq.llm_formatter import (
    _COMPILE_KEY,
    _FAILING,
    _fingerprint_from_slice,
    _select_top_issue,
    _single_issue_slices,
    _still_reported,
    _test_code,
    format_for_llm_json,
)
from py_cq.localtypes import CombinedToolResults, Fingerprint, ToolConfig, ToolResult
from py_cq.metric_aggregator import aggregate_metrics
from py_cq.tool_registry import tool_registry

_KNOWN_PARSER_CLASSES = frozenset(
    {
        "CompileParser",
        "RuffParser",
        "TyParser",
        "BanditParser",
        "PytestParser",
        "CoverageParser",
        "ComplexityParser",
        "MaintainabilityParser",
        "HalsteadParser",
        "VultureParser",
        "InterrogateParser",
        "ExitCodeParser",
        "LineCountParser",
        "RegexCountParser",
    }
)


def _apply_user_config(
    base: dict[str, ToolConfig], user_cfg: dict
) -> dict[str, ToolConfig]:
    """Return a modified copy of base with user overrides applied.

    Raises ValueError on invalid config (caller wraps for CLI context).
    """
    registry = {k: copy.copy(v) for k, v in base.items()}
    for tool_id in user_cfg.get("disable", []):
        registry.pop(tool_id, None)
    for tool_id, thresholds in user_cfg.get("thresholds", {}).items():
        if tool_id in registry:
            if "warning" in thresholds:
                registry[tool_id].warning_threshold = float(thresholds["warning"])
            if "error" in thresholds:
                registry[tool_id].error_threshold = float(thresholds["error"])
    for tool_id, tool_data in user_cfg.get("tools", {}).items():
        if tool_id in base:
            available = ", ".join(sorted(base))
            raise ValueError(
                f"[tool.cq.tools.{tool_id}] is a built-in tool and cannot be redefined via pyproject.toml. "
                f"Use [tool.cq.thresholds.{tool_id}] to adjust thresholds instead. "
                f"Available: {available}"
            )
        try:
            parser_name = tool_data["parser"]
        except KeyError:
            raise ValueError(
                f"[tool.cq.tools.{tool_id}] missing required field 'parser'"
            )
        if parser_name not in _KNOWN_PARSER_CLASSES:
            allowed = ", ".join(sorted(_KNOWN_PARSER_CLASSES))
            raise ValueError(
                f"[tool.cq.tools.{tool_id}] unknown parser {parser_name!r}. "
                f"Allowed parsers: {allowed}"
            )
        try:
            module = import_module(f"py_cq.parsers.{parser_name.lower()}")
            parser_class = getattr(module, parser_name)
            registry[tool_id] = ToolConfig(
                name=tool_id,
                command=tool_data["command"],
                parser_class=parser_class,
                order=tool_data["order"],
                warning_threshold=tool_data["warning_threshold"],
                error_threshold=tool_data["error_threshold"],
                run_in_target_env=tool_data.get("run_in_target_env", False),
                extra_deps=tool_data.get("extra_deps", []),
                parser_config=tool_data.get("parser_config", {}),
                exclude_format=tool_data.get("exclude_format", ""),
            )
        except (KeyError, ImportError, AttributeError) as e:
            raise ValueError(f"[tool.cq.tools.{tool_id}] {e}")
    for tool_id, paths in user_cfg.get("excludes", {}).items():
        if not isinstance(paths, list):
            raise ValueError(  # noqa: TRY004 - callers catch ValueError
                f"[tool.cq.excludes] {tool_id} must be a list of paths"
            )
        if tool_id in registry:
            registry[tool_id].excludes = paths
    return registry


class CQ:
    """Run code quality checks against a project root.

    Config is loaded once at construction from pyproject.toml [tool.cq].
    All methods return data objects; formatting is left to the caller.

    Example::

        cq = CQ(".")
        for issue in cq.check_llm_json(limit=3):  # [{"id": ..., "message": ..., ...}]
            fixed = cq.is_fixed(issue["id"])
    """

    def __init__(
        self,
        path: str | Path,
        *,
        skip: list[str] | None = None,
        only: list[str] | None = None,
        exclude: list[str] | None = None,
        workers: int = 0,
        clear_cache: bool = False,
    ) -> None:
        self.path = Path(path)
        self._workers = workers

        user_cfg = load_user_config(self.path)
        self._context_lines: int = int(user_cfg.get("context_lines", 15))
        self._tools = _apply_user_config(tool_registry, user_cfg)
        self._registry = self._tools

        if self.path.is_file():
            self._registry = {
                k: v for k, v in self._registry.items() if not v.skip_for_file
            }

        if only:
            keep = set(only)
            unknown = keep - set(self._registry)
            if unknown:
                raise ValueError(
                    f"Unknown tool(s): {', '.join(sorted(unknown))}. Available: {', '.join(sorted(self._registry))}"
                )
            self._registry = {k: v for k, v in self._registry.items() if k in keep}
        if skip:
            drop = set(skip)
            unknown = drop - set(self._registry)
            if unknown:
                raise ValueError(
                    f"Unknown tool(s): {', '.join(sorted(unknown))}. Available: {', '.join(sorted(self._registry))}"
                )
            self._registry = {k: v for k, v in self._registry.items() if k not in drop}

        config_excludes: list[str] = user_cfg.get("exclude", [])
        self._excludes = list(dict.fromkeys(config_excludes + (exclude or [])))
        self._project_root = (
            self.path.resolve() if self.path.is_dir() else self.path.resolve().parent
        )

        if clear_cache:
            _cache.clear()

    def raw(
        self,
        *,
        early_exit: bool = False,
        order: str = "severity",
        min_severity: str = "warning",
    ) -> list[ToolResult]:
        """Run all tools and return parsed results before aggregation."""
        return run_tools(
            self._registry.values(),
            str(self.path),
            self._workers,
            early_exit=early_exit,
            order=order,
            excludes=self._excludes,
            min_severity=min_severity,
        )

    def check(self) -> CombinedToolResults:
        """Run all tools and return aggregated results."""
        return aggregate_metrics(str(self.path), self.raw())

    def _raw_for_llm(
        self, silence: list[str], order: str, min_severity: str
    ) -> list[ToolResult]:
        """Run tools until one has an issue to report that is not in silence."""
        results = self.raw(early_exit=True, order=order, min_severity=min_severity)
        if silence and not _select_top_issue(
            self._registry,
            aggregate_metrics(str(self.path), results),
            1,
            silence,
            self._project_root,
            min_severity,
        ):
            # Early exit stopped at a phase whose only issues are silenced.
            # Re-run all tools to surface issues in later phases.
            results = self.raw(order=order, min_severity=min_severity)
        return results

    def check_llm_json(
        self,
        *,
        limit: int = 1,
        silence: list[str] | None = None,
        hint: bool = False,
        order: str = "severity",
        min_severity: str = "warning",
    ) -> list[dict]:
        """Return the top ``limit`` defects, one dict per issue; [] when there are none.

        Keys: id, tool, file, line, code, title, message (as ``-o llm-json`` prints).

        Stops running tools after the first issue (early_exit) for speed.
        ``order="phase"`` selects the first issue of the earliest non-clean
        phase (dependency order); ``"severity"`` (default) selects the most
        severe issue first. ``min_severity`` ("error", "warning" or "all")
        is the lowest severity reported.
        """
        _silence = silence or []
        results = self._raw_for_llm(_silence, order, min_severity)
        combined = aggregate_metrics(str(self.path), results)
        return format_for_llm_json(
            self._registry,
            combined,
            context_lines=self._context_lines,
            hint=hint,
            limit=limit,
            silence=_silence,
            project_root=self._project_root,
            min_severity=min_severity,
        )

    def is_fixed(self, fingerprint: str, min_severity: str = "warning") -> bool:
        """Return True if the fingerprinted issue is no longer present.

        Fingerprint format: ``tool::project::path[::line[::code]]``  (as returned by check_llm_json).
        ``line`` is an anchor on the flagged line's text (``h`` + 8 hex digits), so
        edits elsewhere in the file don't make the issue look fixed; a plain line
        number (fingerprints from before 0.5.1) is still accepted.

        Uses the fingerprint project's config (thresholds, excludes, user
        tools), so it agrees with check_llm_json over the same scope. Pass the
        same ``min_severity`` as check_llm_json: a file- or tool-level issue
        counts as fixed once the tool's score is no longer reportable at it.
        """
        fp = Fingerprint.from_string(fingerprint)
        if not fp.tool:
            raise ValueError(
                f"Expected tool::project::path[::line[::code]], got: {fingerprint!r}"
            )
        project = Path(fp.project) if fp.project else None
        if project and project.is_dir() and project.resolve() != self._project_root:
            return CQ(project, workers=self._workers).is_fixed(
                fingerprint, min_severity
            )
        tc = self._tools.get(fp.tool)
        if tc is None:
            raise ValueError(f"Unknown tool: {fp.tool!r}")

        if fp.code and fp.line and fp.path and not tc.skip_for_file:
            # Specific issue: target only the affected file for a fast re-check.
            # Tools that skip single files (pytest, coverage) need the project.
            file_path = Path(fp.path)
            if not file_path.is_absolute():
                base = Path(fp.project) if fp.project else self._project_root
                file_path = (base / file_path) if base else file_path
            target = str(file_path)
        else:
            # Same scope as check_llm_json: a file-level score depends on the rest
            target = str(self.path)

        tool_results = run_tools(
            [tc],
            target,
            max_workers=1,
            early_exit=False,
            excludes=self._excludes,
            project_root=str(self.path),
        )

        if not tool_results:
            return False

        tr = tool_results[0]

        def _file_matches(detail_file: str) -> bool:
            p = Path(detail_file).as_posix()
            t = Path(fp.path).as_posix()
            return p == t or p.endswith(f"/{t}") or t.endswith(f"/{p}")

        slices = _single_issue_slices(tr, sys.maxsize, project_root=self._project_root)

        def _line_issue_gone() -> bool:
            return not any(_still_reported(fp, s, self._project_root) for s in slices)

        if fp.line and fp.code:
            return _line_issue_gone()
        if fp.code:
            # One pytest test: present while it still fails or errors.
            return not any(
                _test_code(name) == fp.code and status in _FAILING
                for f, tests in tr.details.items()
                if _file_matches(f) and isinstance(tests, dict)
                for name, status in tests.items()
            )
        if not tr.metrics:
            return False
        if min(tr.metrics.values()) >= tc.report_threshold(min_severity):
            return True
        if fp.line:
            return _line_issue_gone()
        # A file-level fingerprint covers every issue reported in that file.
        # Older radon-mi and compile ids don't name the file: compare in that form.
        legacy = fp.path in ("", _COMPILE_KEY)
        return fp.path not in {
            Fingerprint.from_string(
                _fingerprint_from_slice(fp.tool, s, self._project_root, legacy=legacy)
            ).path
            for s in slices
        }
