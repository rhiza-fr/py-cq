"""Utilities for executing tools and caching their results.

This module provides helper functions to run command-line tools while
automatically caching their output.  The key capabilities are:

* ``run_tool`` - executes a single tool configuration, captures its
  stdout/stderr/return code, and records a timestamp.
* ``run_tools`` - runs many tool configurations, optionally in parallel,
  and returns the parsed results.

All functions are designed for reuse in data-processing pipelines
where tool invocations may be expensive and should be avoided
when a cached result already exists."""

import functools
import hashlib
import json
import logging
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, cast

from diskcache import Cache, JSONDisk

from py_cq.config import load_declared_excludes, load_pyproject
from py_cq.context_hash import get_context_hash
from py_cq.localtypes import RawResult, ToolConfig, ToolResult

log = logging.getLogger("cq")

_cache = Cache(
    Path.home() / ".cache" / "cq", size_limit=100 * 1024 * 1024, disk=JSONDisk
)

# Script that runs pytest under coverage for the pytest and coverage tools; see its docstring.
_PYTEST_SERIAL = str(Path(__file__).parent / "runners" / "pytest_serial.py")

_run_locks: dict[str, threading.Lock] = {}
_run_locks_guard = threading.Lock()


def _run_lock(cache_key: str) -> threading.Lock:
    """Return the lock that serialises runs of one command on one context."""
    with _run_locks_guard:
        return _run_locks.setdefault(cache_key, threading.Lock())


@functools.cache
def _uv_path() -> str | None:
    """Return the uv executable, or None. ``shutil.which`` takes ~12 ms on Windows."""
    return shutil.which("uv")


def _find_project_root(path: Path) -> Path | None:
    """Walk up from path to find the nearest directory containing pyproject.toml."""
    for parent in [path] + list(path.parents):
        candidate = parent if parent.is_dir() else parent.parent
        if (candidate / "pyproject.toml").exists():
            return candidate
    return None


def _lock_cq_may_create(tool_configs: Collection[ToolConfig], path: str) -> Path | None:
    """Return the target's ``uv.lock`` if a ``uv run`` in this run could create it.

    Tools with ``run_in_target_env`` run through ``uv run --directory``, which
    locks the target project. Returns ``None`` when the lockfile already exists
    (it belongs to the project) or no tool runs through uv.
    """
    if not any(tc.run_in_target_env for tc in tool_configs) or not _uv_path():
        return None
    root = _find_project_root(Path(path).resolve())
    if root is None or (root / "uv.lock").exists():
        return None
    return root / "uv.lock"


def _remove_generated_lock(lock: Path | None) -> None:
    """Delete a ``uv.lock`` that this run created, so the target is left as found."""
    if lock is not None and lock.exists():
        lock.unlink(missing_ok=True)
        log.debug(f"removed {lock}: created by uv run, not by the project")


def _absolutize_detail_paths(tr: ToolResult, project_path: str) -> None:
    """Make relative file keys in ``tr.details`` absolute against *project_path*.

    Tools run from the project root and print paths relative to it, while
    parsers read source files relative to cq's own working directory.
    """
    if not project_path or not isinstance(tr.details, dict):
        return
    root = Path(project_path)
    tr.details = {
        (
            (root / key).as_posix()
            if isinstance(key, str)
            and key
            and not Path(key).is_absolute()
            and (root / key).is_file()
            else key
        ): value
        for key, value in tr.details.items()
    }


def _dep_in_venv(dep: str, project_root: Path) -> bool:
    """Return True if `dep` is installed in the project's .venv."""
    venv = project_root / ".venv"
    if not venv.exists():
        return False
    for subdir in ("Scripts", "bin"):
        for suffix in ("", ".exe", ".cmd"):
            if (venv / subdir / f"{dep}{suffix}").exists():
                return True
    return False


def _compute_scan_targets(
    context_path: str,
    scan_exclude_names: list[str],
    user_excludes: list[str] | None = None,
) -> str:
    """Return space-separated quoted absolute paths for bandit-style scanning.

    When context_path is a directory, enumerates its top-level children and
    omits any whose name is in scan_exclude_names or user_excludes.  When it's
    a file, returns just that file.  Falls back to the root itself if all
    children are excluded.
    """
    root = Path(context_path).resolve()
    if not root.is_dir():
        return f'"{root}"'
    excluded = {(root / e).resolve() for e in (user_excludes or [])}
    targets = [
        str(p)
        for p in sorted(root.iterdir())
        if p.name not in scan_exclude_names and p.resolve() not in excluded
    ]
    paths = targets if targets else [str(root)]
    return " ".join(f'"{p}"' for p in paths)


def _build_exclude_str(
    exclude_format: str,
    excludes: list[str],
    base: Path | None = None,
    **extra_vars: str,
) -> str:
    """Builds an exclude string from a list of excludes and a format string.

    Relative excludes resolve against *base* (the directory the tool runs
    in), falling back to the current directory. ``{dotted_path}`` is the
    path with ``/`` replaced by ``.``, for regex-based flags that must match
    both separators.
    """

    if not exclude_format or not excludes:
        return ""
    parts = []
    for exc in excludes:
        resolved = ((base or Path.cwd()) / exc).resolve()
        # shlex.quote prevents shell injection via exclude paths
        parts.append(
            exclude_format.format(
                path=shlex.quote(exc),
                abs_posix_path=shlex.quote(resolved.as_posix()),
                abs_native_path=shlex.quote(str(resolved)),
                dotted_path=shlex.quote(Path(exc).as_posix().replace("/", ".")),
                **{k: shlex.quote(v) for k, v in extra_vars.items()},
            )
        )
    return "".join(parts)


def _tool_table(project_root: Path, table: str) -> dict:
    """Return ``[tool.<table>]`` from the project's pyproject, or {} if absent."""
    if not table:
        return {}
    return load_pyproject(project_root).get("tool", {}).get(table, {})


def _project_min_confidence(project_root: Path, table: str) -> int:
    """Return ``[tool.<table>] min_confidence`` from the project's pyproject, or 61.

    The CLI flag overrides the project's own setting, so cq passes the project's
    value. The default 61 skips the 60% findings (unused functions, classes,
    methods, variables, attributes), which are often used dynamically.
    """
    value = _tool_table(project_root, table).get("min_confidence", 61)
    return value if isinstance(value, int) and 0 <= value <= 100 else 61


def _project_excludes(project_root: Path, table: str, key: str = "exclude") -> str:
    """Return ``,pat1,pat2`` from ``[tool.<table>] <key>`` in the project's pyproject.

    A tool's CLI flag (``--exclude``, ``--ignore-names``) replaces the list in
    its own config, so cq appends the project's patterns to its defaults
    instead. Patterns containing a double quote are dropped; the list is
    double-quoted in the command template.
    """
    patterns = _tool_table(project_root, table).get(key, [])
    if not isinstance(patterns, list):
        return ""
    return "".join(f",{p}" for p in patterns if isinstance(p, str) and '"' not in p)


def _terminate_process_tree(proc: "subprocess.Popen") -> None:
    """Best-effort kill of a shell subprocess and all its children, cross-platform.

    ``shell=True`` spawns a shell that spawns ``uv``/``python``, so killing the
    immediate child is not enough - the whole tree must go.
    """
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )  # nosec
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            proc.kill()


def _run_command(
    command: str,
    run_env: dict,
    cancel_event: threading.Event | None,
    cwd: Path | None = None,
) -> tuple[str, str, int, bool]:
    """Run *command* in a shell from *cwd* and return ``(stdout, stderr, returncode, cancelled)``.

    When *cancel_event* fires mid-run the process tree is terminated and
    ``cancelled`` is True (captured output is discarded). With no event this is
    a plain blocking ``subprocess.run`` (no poll overhead for the common path).
    """
    if cancel_event is None:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            shell=True,
            encoding="utf-8",
            errors="replace",
            env=run_env,
            cwd=cwd,
            check=False,
        )  # nosec
        return result.stdout, result.stderr, result.returncode, False
    if cancel_event.is_set():
        return "", "", -1, True
    popen_kwargs: dict[str, Any] = {}
    if sys.platform != "win32":
        # New session/process group so os.killpg reaches the shell's children.
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=True,
        encoding="utf-8",
        errors="replace",
        env=run_env,
        cwd=cwd,
        **popen_kwargs,
    )  # nosec
    # Poll so a cancel signal can terminate a still-running command.
    while True:
        try:
            stdout, stderr = proc.communicate(timeout=0.1)
            return stdout, stderr, proc.returncode, False
        except subprocess.TimeoutExpired:
            if cancel_event.is_set():
                _terminate_process_tree(proc)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:  # pragma: no cover
                    proc.kill()
                return "", "", proc.returncode or -1, True


def run_tool(
    tool_config: ToolConfig,
    context_path: str,
    excludes: list[str] | None = None,
    *,
    precomputed_hash: str | None = None,
    project_tag: str | None = None,
    cancel_event: threading.Event | None = None,
) -> RawResult:
    """Runs a tool defined by its configuration and returns the execution result.

    Args:
        tool_config (ToolConfig): Configuration object containing the tool's name and a
            command template.
        context_path (str): Filesystem path that will be substituted into the command
            template via ``context_path`` formatting.

    Returns:
        RawResult: An object holding the tool name, the command that was executed,
            standard output, standard error, the process return code, and a timestamp
            of when the command finished.

    Example:
        >>> result = run_tool(my_tool_config, "/tmp/context")
        >>> result.return_code
        0"""
    python = sys.executable
    # Run from the target's project root so tools read its config (ruff's
    # target-version from requires-python, [tool.vulture], ...) rather than
    # whatever pyproject.toml sits in the caller's directory.
    resolved_context = Path(context_path).resolve()
    tool_cwd = _find_project_root(resolved_context) or (
        resolved_context if resolved_context.is_dir() else resolved_context.parent
    )
    path = str(Path(context_path))
    if not Path(path).is_absolute() and tool_cwd != Path.cwd():
        path = str(resolved_context)
    run_env = None
    project_dir = ""
    if tool_config.run_in_target_env:
        uv = _uv_path()
        if uv:
            resolved = Path(context_path).resolve()
            if resolved.is_dir():
                abs_dir = str(resolved)
                path = "."
            else:
                project_root = _find_project_root(resolved)
                abs_dir = str(project_root) if project_root else str(resolved.parent)
                path = str(resolved)
            project_dir = Path(abs_dir).as_posix()
            project_root_path = Path(abs_dir)
            missing_deps = [
                d
                for d in tool_config.extra_deps
                if not _dep_in_venv(d, project_root_path)
            ]
            # Quote deps with shlex.quote to prevent injection via extra_deps.
            # The uv path and abs_dir use standard double-quoting which is
            # compatible with both POSIX and MSYS bash on Windows.
            with_flags = " ".join(f"--with {shlex.quote(dep)}" for dep in missing_deps)
            no_sync = "--no-sync" if sys.executable.startswith(abs_dir) else ""
            python = (
                f'"{uv}" run {no_sync} --directory "{abs_dir}" {with_flags}'.strip()
            )
            # Strip venv env vars so the target project's environment is used cleanly.
            # VIRTUAL_ENV pointing to cq's own venv would cause uv to warn and can
            # corrupt the subprocess's sys.path, mixing packages from both projects.
            run_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH")
            }
    abs_context_path = str(Path(context_path).resolve())
    abs_context_path_posix = Path(context_path).resolve().as_posix()
    native_sep = os.sep
    if not project_dir:
        project_dir = tool_cwd.as_posix()
    input_path_posix = Path(context_path).as_posix().rstrip("/")
    excludes = [*(excludes or []), *tool_config.excludes]
    if tool_config.use_declared_excludes:
        excludes += load_declared_excludes(tool_cwd)
    excludes = list(dict.fromkeys(excludes))
    exclude = _build_exclude_str(
        tool_config.exclude_format,
        excludes,
        tool_cwd,
        input_path_posix=input_path_posix,
        abs_context_path_posix=abs_context_path_posix,
    )
    # Only bandit uses it, and enumerating the root is slow on Windows.
    scan_targets = (
        _compute_scan_targets(context_path, tool_config.scan_exclude_names, excludes)
        if "{scan_targets}" in tool_config.command
        else ""
    )
    # pytest ignores the project's testpaths when given a path, so pass none
    # when the target is the directory the tool runs in.
    run_dir = Path(project_dir) if tool_config.run_in_target_env else tool_cwd
    test_target = "" if resolved_context == run_dir.resolve() else f' "{path}"'

    command = tool_config.command.format(
        context_path=path,
        abs_context_path=abs_context_path,
        abs_context_path_posix=abs_context_path_posix,
        input_path_posix=input_path_posix,
        native_sep=native_sep,
        scan_targets=scan_targets,
        python=python,
        exclude=exclude,
        pytest_serial=_PYTEST_SERIAL,
        test_target=test_target,
        project_excludes=_project_excludes(tool_cwd, tool_config.project_exclude_table),
        project_ignore_names=_project_excludes(
            tool_cwd, tool_config.project_exclude_table, "ignore_names"
        ),
        project_min_confidence=_project_min_confidence(
            tool_cwd, tool_config.project_exclude_table
        ),
    )
    if precomputed_hash is not None:
        context_hash = precomputed_hash
    elif tool_config.cache_invariant == "ast":
        context_hash = get_context_hash(context_path, normalize=True)
    else:
        context_hash = get_context_hash(context_path)
    cache_key = f"{tool_cwd}|{command}:{context_hash}"

    # Tools whose commands are identical (pytest and coverage share one run)
    # must not run it twice: the first takes the lock and runs, the others wait
    # and then read its result from the cache.
    with _run_lock(cache_key):
        t_cache0 = time.perf_counter()
        cached = _cache.get(cache_key)
        t_cache = time.perf_counter() - t_cache0
        if cached is not None:
            log.debug(
                f"{tool_config.name}: [CACHE HIT] cache={t_cache * 1000:.1f}ms {command}"
            )
            raw = RawResult(**cast(dict[str, Any], cached))
            raw.tool_name = (
                tool_config.name
            )  # a shared run is cached under the first tool's name
            return raw

        # shell=True is required because commands use shell features (&&, |) and
        # variable substitution ({python} expands to a compound uv command).
        # All user-supplied values (context_path, excludes) are properly quoted
        # via shlex.quote() to prevent injection - see _build_exclude_str and
        # the uv command assembly above.
        if run_env is None:
            run_env = dict(os.environ)
        _fd, coverage_tmp = tempfile.mkstemp(prefix=".coverage.cq.")
        os.close(_fd)
        run_env["COVERAGE_FILE"] = coverage_tmp
        t_sub0 = time.perf_counter()
        try:
            stdout, stderr, return_code, cancelled = _run_command(
                command, run_env, cancel_event, tool_cwd
            )
        finally:
            # Parallel coverage leaves one data file per worker next to
            # coverage_tmp; `coverage report` deletes them, but it doesn't run
            # when the tests fail or the run is cancelled.
            for data_file in Path(coverage_tmp).parent.glob(
                f"{Path(coverage_tmp).name}*"
            ):
                data_file.unlink(missing_ok=True)
        t_sub = time.perf_counter() - t_sub0
        if cancelled:
            # A dependency (e.g. pytest) already failed, so this run is moot. Return
            # an empty result - uncached, since it was terminated, not completed -
            # and let the parser produce its skip/zero output.
            log.debug(
                f"{tool_config.name}: [CANCELLED] {tool_config.skip_if} failed; terminated after {t_sub * 1000:.0f}ms"
            )
            return RawResult(tool_name=tool_config.name)
        log.debug(
            f"{tool_config.name}: [MISS] cache={t_cache * 1000:.1f}ms tool={t_sub * 1000:.0f}ms: {command}"
        )
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        raw_result = RawResult(
            tool_name=tool_config.name,
            command=command,
            stdout=stdout,
            stderr=stderr,
            return_code=return_code,
            timestamp=timestamp,
            project_path=project_dir,
        )
        if return_code != 0 and not stdout.strip():
            # Failed without a report: the tool is missing from PATH or offline.
            # Caching this would hide real results until the files change.
            return raw_result
        _cache.set(
            cache_key, raw_result.to_dict(), expire=5 * 24 * 60 * 60, tag=project_tag
        )
        return raw_result


@functools.cache
def _cq_code_digest() -> str:
    """Return an md5 of cq's own source, so a parser change invalidates parsed results."""
    h = hashlib.md5()  # nosec
    for f in sorted(Path(__file__).parent.rglob("*.py")):
        h.update(f.read_bytes())
    return h.hexdigest()


def _parse_cached(
    tool_config: ToolConfig, raw_result: RawResult, context_hash: str, project_tag: str
) -> ToolResult:
    """Parse *raw_result*, reusing a cached ``ToolResult`` when nothing it depends on changed.

    Some parsers read the target's sources (coverage, interrogate, vulture), so
    the key includes the size+mtime *context_hash* as well as the raw output,
    the parser config and cq's own code.
    """
    parser = tool_config.parser_class(tool_config.parser_config)
    key_src = json.dumps(
        [
            raw_result.to_dict(),
            tool_config.parser_config,
            str(tool_config.parser_class),
            _cq_code_digest(),
            context_hash,
        ],
        sort_keys=True,
        default=str,
    )
    cache_key = f"parsed|{hashlib.md5(key_src.encode()).hexdigest()}"  # nosec
    cached = _cache.get(cache_key)
    if cached is not None:
        return ToolResult(
            metrics=cached["metrics"],
            details=cached["details"],
            raw=raw_result,
            project_path=cached["project_path"],
        )
    tr = parser.parse(raw_result)
    if type(tr) is ToolResult:
        _cache.set(
            cache_key,
            {
                "metrics": tr.metrics,
                "details": tr.details,
                "project_path": tr.project_path,
            },
            expire=5 * 24 * 60 * 60,
            tag=project_tag,
        )
    return tr


def run_tools(
    tool_configs: Collection[ToolConfig],
    path: str,
    max_workers: int = 0,
    early_exit: bool = False,
    order: str = "severity",
    excludes: list[str] | None = None,
    project_root: str | None = None,
    min_severity: str = "warning",
) -> list[ToolResult]:
    """Run multiple tools and return their parsed results.

    Runs each tool specified in *tool_configs* on the file or directory at
    *path*. Each tool is executed through :func:`run_tool`, and its output is
    parsed by the tool's ``parser_class`` to produce a :class:`ToolResult`.
    When *parallel* is ``True`` the tools are run concurrently with a
    :class:`concurrent.futures.ThreadPoolExecutor` limited to at most four
    workers. Exceptions raised by a tool during parallel execution are logged
    via ``log.error``; in serial mode the exception propagates to the caller.

    Args:
        tool_configs (Iterable[ToolConfig]):
            A sequence of tool configuration objects.  Each object must expose
            a ``name`` attribute, a ``parser_class`` callable, and any other
            information required by :func:`run_tool`.
        path (str):
            Path to the input file or directory that the tools should analyze.
        parallel (bool, optional):
            If ``True``, run the tools in parallel using a thread pool
            (default: ``False``).

    Returns:
        list[ToolResult]:
            A list containing the parsed results for each tool, in the same
            order as *tool_configs*.

    Raises:
        RuntimeError:
            If a non-parallel execution encounters an exception from
            :func:`run_tool` or the parser.  In parallel mode exceptions are
            logged instead of being raised.

    Example:
        >>> from mymodule import run_tools, ToolConfig
        >>> configs = [
        ...     ToolConfig(name='lint', parser_class=LintParser),
        ...     ToolConfig(name='scan', parser_class=ScanParser),
        ... ]
        >>> results = run_tools(configs, '/path/to/project', parallel=True)"""
    if not tool_configs:
        return []
    generated_lock = _lock_cq_may_create(tool_configs, path)
    t_start = time.perf_counter()
    # Fill the cache now: otherwise every worker thread hashes cq's source at once.
    _cq_code_digest()
    t_hash0 = time.perf_counter()
    root = project_root or str(Path(path).resolve())
    shared_hash = get_context_hash(root)
    log.debug(
        f"context_hash: {(time.perf_counter() - t_hash0) * 1000:.1f}ms {shared_hash}"
    )

    # Cache keys are content-based, so a changed project naturally produces new
    # keys; stale entries age out via TTL + size_limit (no blanket eviction).
    # Tools flagged cache_invariant="ast" key on the docstring-stripped AST so
    # docstring/comment/format-only edits stay cache hits. Compute it once here
    # (not lazily in the worker threads, where pytest and coverage would race
    # and each re-parse the whole tree) and only when some tool needs it.
    norm_hash = shared_hash
    if any(tc.cache_invariant == "ast" for tc in tool_configs):
        t_norm0 = time.perf_counter()
        # Per-root index of each file's (size, mtime, digest): only files
        # changed since the last run are re-parsed.
        index_key = f"norm_index|{root}"
        index = cast(dict, _cache.get(index_key) or {})
        before = dict(index)
        norm_hash = get_context_hash(root, normalize=True, index=index)
        if index != before:
            _cache.set(index_key, index, expire=5 * 24 * 60 * 60, tag=root)
        log.debug(
            f"context_hash(ast): {(time.perf_counter() - t_norm0) * 1000:.1f}ms {norm_hash}"
        )

    def _hash_for(tool_config: ToolConfig) -> str:
        return norm_hash if tool_config.cache_invariant == "ast" else shared_hash

    def _run_and_parse(
        tool_config: ToolConfig, cancel_event: threading.Event | None = None
    ) -> tuple[int, ToolResult]:
        t0 = time.perf_counter()
        # Only pass cancel_event when present so patched run_tool stubs in tests
        # (which don't declare the kwarg) keep working for non-cancellable tools.
        extra = {"cancel_event": cancel_event} if cancel_event is not None else {}
        raw_result = run_tool(
            tool_config,
            path,
            excludes,
            precomputed_hash=_hash_for(tool_config),
            project_tag=root,
            **extra,
        )
        tr = _parse_cached(tool_config, raw_result, shared_hash, root)
        _absolutize_detail_paths(tr, raw_result.project_path)
        tr.duration_s = time.perf_counter() - t0
        return tool_config.order, tr

    prioritized: list[tuple[int, ToolResult]] = []
    if early_exit:
        sorted_configs = sorted(tool_configs, key=lambda tc: tc.order)
        n_total = len(sorted_configs)
        for i, tool_config in enumerate(sorted_configs):
            try:
                prioritized.append(_run_and_parse(tool_config))
            except Exception as exc:  # noqa: BLE001 - a crashing tool must not abort the run
                log.error(
                    f"{tool_config.name} generated an exception: {exc} {exc.__traceback__}"
                )
                n_skipped = n_total - i - 1
                if n_skipped:
                    remaining = ", ".join(tc.name for tc in sorted_configs[i + 1 :])
                    log.warning(f"Early exit: skipped {n_skipped} tool(s): {remaining}")
                break
            _, tr = prioritized[-1]
            # order="phase" stops at the first phase with a reportable finding
            # (at or above min_severity), so phase order is absolute; "severity"
            # stops at the first error, which outranks anything later.
            threshold = (
                tool_config.report_threshold(min_severity)
                if order == "phase"
                else tool_config.error_threshold
            )
            if tr.metrics and min(tr.metrics.values()) < threshold:
                n_skipped = n_total - i - 1
                if n_skipped:
                    remaining = ", ".join(tc.name for tc in sorted_configs[i + 1 :])
                    log.debug(
                        f"{'Not clean' if order == 'phase' else 'Error threshold hit'} at {tool_config.name}: skipped {n_skipped} tool(s): {remaining}"
                    )
                break
        log.info(f"cq run_tools elapsed: {time.perf_counter() - t_start:.2f}s")
        _remove_generated_lock(generated_lock)
        return [tr for _, tr in sorted(prioritized)]
    configs_by_name = {tc.name: tc for tc in tool_configs}

    timings: list[tuple[int, str, float]] = []
    sorted_configs = sorted(tool_configs, key=lambda tc: tc.order)
    # A tool with skip_if gets a cancel event: it runs in parallel with its
    # dependency, and is terminated mid-run only if that dependency *fails* its
    # error threshold. Coverage declares skip_if = "pytest" so a broken pytest
    # kills the coverage run (which re-invokes pytest internally) instead of
    # letting it finish a pointless second suite execution.
    cancel_events = {
        tc.name: threading.Event()
        for tc in sorted_configs
        if tc.skip_if and tc.skip_if in configs_by_name
    }
    name_to_future: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=max_workers or len(tool_configs)) as executor:
        future_to_tool = {}
        for tc in sorted_configs:
            f = executor.submit(_run_and_parse, tc, cancel_events.get(tc.name))
            future_to_tool[f] = tc
            name_to_future[tc.name] = f

        def _cancel_on_dep_failure(
            dep_future, ev: threading.Event, dep_config: ToolConfig, name: str
        ) -> None:
            try:
                _, dep_tr = dep_future.result()
            except Exception:  # noqa: BLE001 - a crashed dep cancels nothing
                return
            if (
                dep_tr.metrics
                and min(dep_tr.metrics.values()) < dep_config.error_threshold
            ):
                log.debug(f"{name}: cancelling because {dep_config.name} failed")
                ev.set()

        for tc in sorted_configs:
            if tc.name in cancel_events:
                dep_config = configs_by_name[tc.skip_if]
                name_to_future[tc.skip_if].add_done_callback(
                    lambda fut, ev=cancel_events[tc.name], dc=dep_config, nm=tc.name: (
                        _cancel_on_dep_failure(fut, ev, dc, nm)
                    )
                )
        for future in as_completed(future_to_tool):
            tool_config = future_to_tool[future]
            try:
                tc_order, tr = future.result()
                prioritized.append((tc_order, tr))
                timings.append((tc_order, tool_config.name, tr.duration_s))
            except Exception as exc:  # noqa: BLE001 - a crashing tool must not abort the run
                log.error(f"{tool_config.name} generated an exception: {exc}")
    per_tool = ", ".join(f"{name}={dur:.2f}s" for _, name, dur in sorted(timings))
    log.debug(f"run_tools elapsed: {time.perf_counter() - t_start:.2f}s [{per_tool}]")
    _remove_generated_lock(generated_lock)
    return [tr for _, tr in sorted(prioritized)]
