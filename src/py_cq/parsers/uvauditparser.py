"""Parses output from ``uv audit`` into a standardized ToolResult.

``uv audit --output-format json`` checks the packages pinned in ``uv.lock``
against the OSV advisory database and prints a JSON report on stdout.

Only advisories with a fix version are counted: those are the ones an upgrade
resolves. The same vulnerability is often listed once per advisory database
(GHSA, PYSEC), so entries that alias one already seen for a package are
dropped. The count becomes a logistic-variant score stored under the
``dependencies`` metric key.

When ``uv.lock`` forks a package by environment (for example an old release
pinned for older Pythons because the fixed release dropped them), the issue
records the markers of the vulnerable pin and of the other pins, so the LLM
message can point at ``requires-python`` instead of an upgrade that cannot
work.

When no report can be read (``uv`` missing, no ``pyproject.toml`` or
``uv.lock``, no network) the tool reports no metric instead of a failing one.
"""

import json
import logging
import tomllib
from pathlib import Path

from py_cq.localtypes import AbstractParser, RawResult, ToolResult
from py_cq.parsers.common import extract_first_issue, score_logistic_variant

log = logging.getLogger("cq")

_LOCKFILE = "uv.lock"


class UvAuditParser(AbstractParser):
    """Parses raw JSON output from ``uv audit`` into a ToolResult."""

    def parse(self, raw_result: RawResult) -> ToolResult:
        """Parses the raw ``uv audit`` JSON report into a ToolResult."""
        try:
            vulnerabilities = json.loads(raw_result.stdout)["vulnerabilities"]
        except (ValueError, KeyError, TypeError):
            reason = (raw_result.stderr or "").strip().splitlines()[-1:]
            log.warning(
                "uv audit produced no report (return_code=%s), skipping: %s",
                raw_result.return_code,
                reason[0] if reason else "no output",
            )
            return ToolResult(raw=raw_result)

        forks = _lock_forks(raw_result.project_path)
        seen: set[tuple[str, str]] = set()
        issues: list[dict] = []
        for vuln in vulnerabilities:
            fix_versions = [str(v) for v in vuln.get("fix_versions") or []]
            if not fix_versions:
                continue
            dependency = vuln.get("dependency") or {}
            package = dependency.get("name", "")
            ids = {vuln.get("id", ""), *(vuln.get("aliases") or [])}
            if any((package, i) in seen for i in ids):
                continue
            seen.update((package, i) for i in ids)
            version = dependency.get("version", "")
            issue = {
                "code": vuln.get("id", ""),
                "package": package,
                "version": version,
                "fix_versions": fix_versions,
                "message": vuln.get("summary") or "",
                "link": vuln.get("link") or "",
            }
            pins = forks.get(package, {})
            if version in pins:
                issue["markers"] = pins[version]
                issue["other_pins"] = {v: m for v, m in pins.items() if v != version}
            issues.append(issue)

        score = score_logistic_variant(len(issues), scale_factor=5)
        details = {_LOCKFILE: issues} if issues else {}
        return ToolResult(
            raw=raw_result, metrics={"dependencies": score}, details=details
        )

    def format_llm_message(
        self, tr: ToolResult, *, context_lines: int = 15, limit: int = 1
    ) -> str:
        """Formats the first vulnerable dependency into an LLM-friendly message."""
        result = extract_first_issue(tr.details)
        if result is None:
            return "uv audit reported issues (no details available)"
        file, issue = result
        package = issue.get("package", "")
        fixed = ", ".join(issue.get("fix_versions", []))
        message = (
            f"{file} - {issue.get('code', '')}: **{package} {issue.get('version', '')}** "
            f"has a known vulnerability: {issue.get('message', '')}\n\n"
            f"Fixed in {fixed}. "
        )
        markers = issue.get("markers")
        if markers:
            others = "; ".join(
                f"{package} {v} for {_join(m)}"
                for v, m in issue.get("other_pins", {}).items()
            )
            message += (
                f"{file} pins {package} {issue.get('version', '')} only for "
                f"{_join(markers)}; it also pins {others}. "
                f"`uv lock --upgrade-package {package}` cannot remove this pin: "
                "no newer release resolves for those environments. "
            )
            if "python" in _join(markers):
                message += (
                    "Raise `requires-python` in pyproject.toml to exclude them, "
                    "then run `uv lock`."
                )
            else:
                message += "Stop supporting those environments, then run `uv lock`."
        else:
            message += f"Upgrade with `uv lock --upgrade-package {package}`."
        link = issue.get("link")
        return f"{message}\n\n{link}" if link else message


def _join(markers: list[str]) -> str:
    """Formats lock markers as one inline-code alternative list."""
    return " or ".join(f"`{m}`" for m in markers)


def _lock_forks(project_path: str) -> dict[str, dict[str, list[str]]]:
    """Maps each package ``uv.lock`` pins at several versions to {version: markers}.

    Returns an empty dict when the lockfile is missing or unreadable.
    """
    try:
        lock = tomllib.loads(
            (Path(project_path or ".") / _LOCKFILE).read_text(encoding="utf-8")
        )
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    pins: dict[str, dict[str, list[str]]] = {}
    for pkg in lock.get("package", []):
        markers = pkg.get("resolution-markers")
        if markers:
            pins.setdefault(pkg["name"], {})[pkg["version"]] = list(markers)
    return {name: v for name, v in pins.items() if len(v) > 1}
