"""Tests for execution_engine."""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

from py_cq.execution_engine import (
    _build_exclude_str,
    _dep_in_venv,
    _find_project_root,
    run_tools,
)
from py_cq.localtypes import RawResult, ToolConfig, ToolResult


def _fake_config(name="fake", order=1):
    """Create a fake ToolConfig for testing purposes."""

    class FakeParser:
        """Fake parser for testing."""

        def __init__(self, parser_config=None):
            """Initialize FakeParser."""

        def parse(self, raw):
            """Parse the raw output."""
            return ToolResult(metrics={"score": 1.0}, raw=raw)

    return ToolConfig(
        name=name,
        command="echo hi",
        parser_class=FakeParser,
        order=order,
        warning_threshold=0.7,
        error_threshold=0.5,
    )


# --- _find_project_root ---


def test_find_project_root_direct(tmp_path):
    """Test that _find_project_root returns the tmp_path when pyproject.toml is present."""
    (tmp_path / "pyproject.toml").write_text("")
    py_file = tmp_path / "foo.py"
    py_file.write_text("")
    assert _find_project_root(py_file) == tmp_path


def test_find_project_root_nested(tmp_path):
    """Test finding project root when nested inside directories."""
    (tmp_path / "pyproject.toml").write_text("")
    sub = tmp_path / "src" / "pkg"
    sub.mkdir(parents=True)
    py_file = sub / "mod.py"
    py_file.write_text("")
    assert _find_project_root(py_file) == tmp_path


def test_find_project_root_not_found(tmp_path, monkeypatch):
    """Test that _find_project_root returns tmp_path when no project root is found in parents."""
    sub = tmp_path / "orphan"
    sub.mkdir()
    py_file = sub / "foo.py"
    py_file.write_text("")
    # Patch Path.parents so the walk never escapes tmp_path into the real project tree
    from pathlib import Path

    real_parents = Path.parents.fget
    monkeypatch.setattr(
        Path,
        "parents",
        property(
            lambda self: [
                p for p in real_parents(self) if str(p).startswith(str(tmp_path))
            ]
        ),
    )
    result = _find_project_root(py_file)
    assert result is None


# --- run_tools ---


def test_run_tools_returns_results():
    """Test that run_tools returns the expected results."""
    cfg = _fake_config()
    fake_raw = RawResult(tool_name="fake", stdout="hi")
    with patch("py_cq.execution_engine.run_tool", return_value=fake_raw):
        results = run_tools([cfg], ".")
    assert len(results) == 1
    assert results[0].metrics["score"] == 1.0


def test_run_tools_sorted_by_order():
    """Test that tools are executed in the order specified by their config."""
    cfg_low = _fake_config("low", order=10)
    cfg_high = _fake_config("high", order=1)
    fake_raw_low = RawResult(tool_name="low", stdout="")
    fake_raw_high = RawResult(tool_name="high", stdout="")

    def fake_run_tool(
        config, path, excludes=None, *, precomputed_hash=None, project_tag=None
    ):
        """Mock implementation of run_tool."""
        return fake_raw_low if config.name == "low" else fake_raw_high

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        results = run_tools([cfg_low, cfg_high], ".")
    assert results[0].raw.tool_name == "high"
    assert results[1].raw.tool_name == "low"


def test_run_tools_exception_is_logged():
    """Test that exceptions during tool execution are logged."""
    cfg = _fake_config()
    with (
        patch("py_cq.execution_engine.run_tool", side_effect=RuntimeError("boom")),
        patch("py_cq.execution_engine.log") as mock_log,
    ):
        results = run_tools([cfg], ".")
    assert results == []
    mock_log.error.assert_called_once()


def _lock_writing_run_tool(lock):
    """Return a run_tool stub that writes *lock*, as ``uv run`` does in a target."""

    def fake_run_tool(config, path, excludes=None, **kwargs):
        """Write the lockfile and return an empty result."""
        lock.write_text("generated")
        return RawResult(tool_name=config.name, stdout="")

    return fake_run_tool


@pytest.mark.parametrize("early_exit", [False, True])
def test_run_tools_removes_uv_lock_it_created(tmp_path, early_exit):
    """A uv.lock that did not exist before the run is removed afterwards."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    lock = tmp_path / "uv.lock"
    cfg = _fake_config()
    cfg.run_in_target_env = True
    with (
        patch("py_cq.execution_engine.shutil.which", return_value="uv"),
        patch(
            "py_cq.execution_engine.run_tool", side_effect=_lock_writing_run_tool(lock)
        ),
    ):
        run_tools([cfg], str(tmp_path), early_exit=early_exit)
    assert not lock.exists()


def test_run_tools_keeps_existing_uv_lock(tmp_path):
    """A uv.lock the project already had is left in place."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    lock = tmp_path / "uv.lock"
    lock.write_text("committed")
    cfg = _fake_config()
    cfg.run_in_target_env = True
    with (
        patch("py_cq.execution_engine.shutil.which", return_value="uv"),
        patch(
            "py_cq.execution_engine.run_tool", side_effect=_lock_writing_run_tool(lock)
        ),
    ):
        run_tools([cfg], str(tmp_path))
    assert lock.exists()


def test_run_tools_empty():
    """Test that run_tools returns an empty list when no tools are provided."""
    results = run_tools([], ".")
    assert results == []


# --- run_tools early_exit ---


def _fake_config_with_score(name, order, score, error_threshold=0.5):
    """Create a fake ToolConfig with a custom parser that returns a specific score."""

    class FakeParser:
        """A fake parser for testing purposes."""

        def __init__(self, parser_config=None, _score=score):
            """Initialize the fake parser."""
            self._score = _score

        def parse(self, raw):
            """Parse the raw output."""
            return ToolResult(metrics={"score": self._score}, raw=raw)

    return ToolConfig(
        name=name,
        command="echo hi",
        parser_class=FakeParser,
        order=order,
        warning_threshold=0.7,
        error_threshold=error_threshold,
    )


def test_run_tools_early_exit_stops_on_error():
    """When a tool returns an error-level score, subsequent tools must not run."""
    cfg1 = _fake_config_with_score("first", order=1, score=0.0)  # error
    cfg2 = _fake_config_with_score("second", order=2, score=1.0)  # ok
    cfg3 = _fake_config_with_score("third", order=3, score=1.0)  # ok

    called = []

    def fake_run_tool(
        config, path, excludes=None, *, precomputed_hash=None, project_tag=None
    ):
        called.append(config.name)
        return RawResult(tool_name=config.name, stdout="")

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        results = run_tools([cfg1, cfg2, cfg3], ".", early_exit=True)

    assert called == ["first"]
    assert len(results) == 1
    assert results[0].raw.tool_name == "first"


def test_run_tools_early_exit_continues_past_warning():
    """A warning-level result should not trigger early exit."""
    cfg1 = _fake_config_with_score(
        "first", order=1, score=0.6
    )  # warning (0.5 < 0.6 < 0.7)
    cfg2 = _fake_config_with_score("second", order=2, score=1.0)  # ok

    called = []

    def fake_run_tool(
        config, path, excludes=None, *, precomputed_hash=None, project_tag=None
    ):
        called.append(config.name)
        return RawResult(tool_name=config.name, stdout="")

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        results = run_tools([cfg1, cfg2], ".", early_exit=True)

    assert called == ["first", "second"]
    assert len(results) == 2


def test_run_tools_early_exit_exception_breaks_loop():
    """An exception from _run_and_parse during early_exit stops the loop."""
    cfg1 = _fake_config_with_score("first", order=1, score=1.0)
    cfg2 = _fake_config_with_score("second", order=2, score=1.0)

    call_count = [0]

    def fake_run_tool(
        config, path, excludes=None, *, precomputed_hash=None, project_tag=None
    ):
        call_count[0] += 1
        if call_count[0] == 2:
            raise RuntimeError("parser exploded")
        return RawResult(tool_name=config.name, stdout="")

    with (
        patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool),
        patch("py_cq.execution_engine.log"),
    ):
        results = run_tools([cfg1, cfg2], ".", early_exit=True)

    assert len(results) == 1
    assert results[0].raw.tool_name == "first"


def test_run_tools_early_exit_false_runs_all_despite_error():
    """Without early_exit, all tools run even when one errors."""
    cfg1 = _fake_config_with_score("first", order=1, score=0.0)  # error
    cfg2 = _fake_config_with_score("second", order=2, score=1.0)  # ok

    called = []

    def fake_run_tool(
        config, path, excludes=None, *, precomputed_hash=None, project_tag=None
    ):
        called.append(config.name)
        return RawResult(tool_name=config.name, stdout="")

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        results = run_tools([cfg1, cfg2], ".", early_exit=False)

    assert set(called) == {"first", "second"}
    assert len(results) == 2


# --- run_tool (cache miss path) ---


def test_run_tool_cache_miss_calls_subprocess(tmp_path):
    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="echo",
        command="echo {context_path}",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )
    mock_result = MagicMock()
    mock_result.stdout = "hello"
    mock_result.stderr = ""
    mock_result.returncode = 0

    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        result = run_tool(cfg, str(tmp_path))
    mock_sub.assert_called_once()
    assert result.tool_name == "echo"
    assert result.stdout == "hello"


@pytest.mark.parametrize(
    ("stdout", "returncode", "cached"),
    [
        ("", 1, False),  # command not found, or offline: retry next run
        ("  \n", 127, False),
        ("", 0, True),  # a clean tool may print nothing
        ("report", 1, True),  # a failing tool with output is a real result
    ],
)
def test_run_tool_does_not_cache_failed_run_without_output(
    tmp_path, stdout, returncode, cached
):
    """A run that failed without output (tool missing) is not cached."""
    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="missing",
        command="missing {context_path}",
        parser_class=MagicMock,
        order=1,
    )
    mock_result = MagicMock(stdout=stdout, stderr="not found", returncode=returncode)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch("py_cq.execution_engine.subprocess.run", return_value=mock_result),
    ):
        result = run_tool(cfg, str(tmp_path))
    assert result.return_code == returncode
    assert mock_cache.set.called is cached


def test_run_tool_cache_hit_skips_subprocess(tmp_path):
    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="echo",
        command="echo {context_path}",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )
    cached = RawResult(tool_name="echo", stdout="cached!")
    # Build the cache key the same way run_tool does
    from pathlib import Path

    from py_cq.context_hash import get_context_hash

    input_path_posix = Path(str(tmp_path)).as_posix().rstrip("/")
    command = cfg.command.format(
        context_path=str(tmp_path),
        abs_context_path=str(tmp_path),
        input_path_posix=input_path_posix,
        python=sys.executable,
        exclude="",
    )
    cache_key = f"{tmp_path}|{command}:{get_context_hash(str(tmp_path))}"
    fake_cache = {cache_key: cached.to_dict()}

    with (
        patch("py_cq.execution_engine._cache", fake_cache),
        patch("py_cq.execution_engine.subprocess.run") as mock_sub,
    ):
        result = run_tool(cfg, str(tmp_path))
    mock_sub.assert_not_called()
    assert result.stdout == "cached!"


# --- run_tool: run_in_target_env ---


def test_run_tool_target_env_uv_not_found(tmp_path):
    """When uv is not on PATH, python stays as sys.executable."""
    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="check",
        command="{python} -m check {context_path}",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
        run_in_target_env=True,
    )
    mock_result = MagicMock(stdout="ok", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch("py_cq.execution_engine.shutil.which", return_value=None),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(tmp_path))
    # uv not found -> python stays as sys.executable
    called_cmd = mock_sub.call_args[0][0]
    assert sys.executable in called_cmd


@pytest.mark.parametrize("uv", [None, "uv"])
def test_run_tool_test_target_omitted_for_run_dir(tmp_path, uv):
    """{test_target} is empty for the run directory so pytest honours testpaths."""
    from py_cq.execution_engine import run_tool

    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text("x = 1\n")
    cfg = ToolConfig(
        name="check",
        command="run [{test_target}]",
        parser_class=MagicMock,
        order=1,
        run_in_target_env=True,
    )
    mock_result = MagicMock(stdout="ok", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch("py_cq.execution_engine.shutil.which", return_value=uv),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(tmp_path))
        assert mock_sub.call_args[0][0] == "run []"
        run_tool(cfg, str(tmp_path / "pkg" / "m.py"))
        assert mock_sub.call_args[0][0] != "run []"


def test_run_tool_target_env_uv_found_directory(tmp_path):
    """When uv is found and path is a directory, python becomes uv run."""
    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="check",
        command="{python} -m check {context_path}",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
        run_in_target_env=True,
    )
    mock_result = MagicMock(stdout="ok", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    fake_uv = "/usr/bin/uv"
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch("py_cq.execution_engine.shutil.which", return_value=fake_uv),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(tmp_path))
    called_cmd = mock_sub.call_args[0][0]
    assert "uv" in called_cmd
    assert "run" in called_cmd


def test_run_tool_target_env_uv_found_file(tmp_path):
    """When uv is found and path is a file, project root is found."""
    from py_cq.execution_engine import run_tool

    (tmp_path / "pyproject.toml").write_text("")
    py_file = tmp_path / "foo.py"
    py_file.write_text("x = 1")
    cfg = ToolConfig(
        name="check",
        command="{python} -m check {context_path}",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
        run_in_target_env=True,
    )
    mock_result = MagicMock(stdout="ok", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    fake_uv = "/usr/bin/uv"
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch("py_cq.execution_engine.shutil.which", return_value=fake_uv),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(py_file))
    called_cmd = mock_sub.call_args[0][0]
    assert "uv" in called_cmd


def test_run_tool_target_env_with_extra_deps(tmp_path):
    """Extra deps are included in the uv command as --with flags."""
    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="check",
        command="{python} -m check {context_path}",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
        run_in_target_env=True,
        extra_deps=["pytest", "coverage"],
    )
    mock_result = MagicMock(stdout="ok", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    fake_uv = "/usr/bin/uv"
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch("py_cq.execution_engine.shutil.which", return_value=fake_uv),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(tmp_path))
    called_cmd = mock_sub.call_args[0][0]
    assert "--with pytest" in called_cmd
    assert "--with coverage" in called_cmd


# --- parallel execution ---


def test_run_tools_parallel_returns_all_results_sorted():
    """Parallel execution returns all results sorted by .order."""
    configs = [_fake_config(f"t{i}", order=i) for i in range(4, 0, -1)]  # order 4,3,2,1

    def fake_run_tool(
        config, path, excludes=None, *, precomputed_hash=None, project_tag=None
    ):
        return RawResult(tool_name=config.name, stdout="")

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        results = run_tools(configs, ".", max_workers=4)

    assert len(results) == 4
    orders = [r.raw.tool_name for r in results]
    assert orders == ["t1", "t2", "t3", "t4"]


# --- skip_if: parallel cancel-in-flight ---


def _coverage_like_config(parser_class):
    """A coverage-like tool that declares skip_if='pytest'."""
    return ToolConfig(
        name="coverage",
        command="echo hi",
        parser_class=parser_class,
        order=6,
        warning_threshold=0.7,
        error_threshold=0.5,
        skip_if="pytest",
    )


def test_run_tools_cancels_dependent_when_dependency_fails():
    """A failing pytest fires the coverage cancel event (mid-run termination)."""
    import threading

    pytest_cfg = _fake_config_with_score("pytest", order=5, score=0.0)  # below 0.5
    cov_cfg = _coverage_like_config(
        _fake_config_with_score("coverage", 6, 1.0).parser_class
    )

    cov_cancelled = threading.Event()
    cov_ran_fully = threading.Event()

    def fake_run_tool(
        config,
        path,
        excludes=None,
        *,
        precomputed_hash=None,
        project_tag=None,
        cancel_event=None,
    ):
        if config.name == "pytest":
            return RawResult(tool_name="pytest", stdout="")
        # coverage runs in parallel and waits to see if it gets cancelled
        if cancel_event is not None and cancel_event.wait(timeout=2.0):
            cov_cancelled.set()
            return RawResult(tool_name="coverage")  # empty, as the real engine returns
        cov_ran_fully.set()
        return RawResult(tool_name="coverage", stdout="ran")

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        run_tools([pytest_cfg, cov_cfg], ".")

    assert cov_cancelled.is_set()
    assert not cov_ran_fully.is_set()


def test_run_tools_does_not_cancel_dependent_when_dependency_passes():
    """A passing pytest leaves coverage to run to completion in parallel."""
    import threading

    pytest_cfg = _fake_config_with_score("pytest", order=5, score=1.0)  # passes
    cov_cfg = _coverage_like_config(
        _fake_config_with_score("coverage", 6, 1.0).parser_class
    )

    cov_ran_fully = threading.Event()

    def fake_run_tool(
        config,
        path,
        excludes=None,
        *,
        precomputed_hash=None,
        project_tag=None,
        cancel_event=None,
    ):
        if config.name == "pytest":
            return RawResult(tool_name="pytest", stdout="")
        if cancel_event is not None and cancel_event.wait(timeout=0.5):
            return RawResult(tool_name="coverage")
        cov_ran_fully.set()
        return RawResult(tool_name="coverage", stdout="ran")

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        run_tools([pytest_cfg, cov_cfg], ".")

    assert cov_ran_fully.is_set()


# --- _run_command cancellation ---


def test_run_command_runs_normally_without_cancel_event():
    import os

    from py_cq.execution_engine import _run_command

    cmd = f"{sys.executable} -c \"print('hi')\""
    stdout, _stderr, rc, cancelled = _run_command(cmd, dict(os.environ), None)
    assert cancelled is False
    assert rc == 0
    assert "hi" in stdout


def test_run_command_precancelled_event_skips_launch():
    import os
    import threading

    from py_cq.execution_engine import _run_command

    ev = threading.Event()
    ev.set()
    stdout, _stderr, _rc, cancelled = _run_command("echo hi", dict(os.environ), ev)
    assert cancelled is True
    assert stdout == ""


def test_run_command_terminates_running_process_on_cancel():
    """A long-running command is killed promptly when the cancel event fires."""
    import os
    import threading
    import time

    from py_cq.execution_engine import _run_command

    ev = threading.Event()
    cmd = f'{sys.executable} -c "import time; time.sleep(30)"'
    threading.Timer(0.2, ev.set).start()
    t0 = time.perf_counter()
    _stdout, _stderr, _rc, cancelled = _run_command(cmd, dict(os.environ), ev)
    elapsed = time.perf_counter() - t0
    assert cancelled is True
    assert elapsed < 10  # would be ~30s if not terminated


# --- _dep_in_venv Windows/Unix path ---


def test_dep_in_venv_scripts_dir(tmp_path):
    """On Windows, Scripts/ subdir is checked."""
    venv = tmp_path / ".venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "ruff.exe").write_text("")
    assert _dep_in_venv("ruff", tmp_path)


def test_dep_in_venv_bin_dir(tmp_path):
    """On Unix, bin/ subdir is checked."""
    venv = tmp_path / ".venv"
    bin_dir = venv / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "ruff").write_text("")
    assert _dep_in_venv("ruff", tmp_path)


def test_dep_in_venv_not_present(tmp_path):
    """Returns False when venv does not exist."""
    assert not _dep_in_venv("ruff", tmp_path)


def test_dep_in_venv_venv_exists_but_dep_absent(tmp_path):
    """Returns False when .venv exists but the executable is not inside it."""
    venv = tmp_path / ".venv" / "Scripts"
    venv.mkdir(parents=True)
    assert not _dep_in_venv("notreal", tmp_path)


# --- _build_exclude_str ---


def test_build_exclude_str_single_entry():
    result = _build_exclude_str(" --exclude {path}", ["src/bad.py"])
    assert "--exclude src/bad.py" in result


def test_build_exclude_str_multiple_entries():
    result = _build_exclude_str(" --exclude {path}", ["a.py", "b.py"])
    assert "--exclude a.py" in result
    assert "--exclude b.py" in result


def test_build_exclude_str_empty_excludes():
    assert _build_exclude_str(" --exclude {path}", []) == ""


def test_build_exclude_str_no_format():
    assert _build_exclude_str("", ["a.py"]) == ""


def test_run_tool_exclude_appears_in_command(tmp_path):
    """Excludes passed to run_tool are injected into the subprocess command string."""
    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="check",
        command="mytool {context_path} {exclude}",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
        exclude_format=" --ignore {path}",
    )
    mock_result = MagicMock(stdout="", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(tmp_path), excludes=["demo"])
        cfg.excludes = ["big.py", "demo"]
        run_tool(cfg, str(tmp_path), excludes=["demo"])
    without_own, with_own = (call[0][0] for call in mock_sub.call_args_list)
    assert "--ignore demo" in without_own
    assert "big.py" not in without_own
    assert with_own.endswith("--ignore demo --ignore big.py")


# --- run_tool real subprocess invocation ---


def test_run_tool_captures_stdout(tmp_path):
    """run_tool actually invokes subprocess and captures stdout."""
    from diskcache import Cache, JSONDisk

    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="fake",
        command="{python} -c \"print('hello')\"",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )
    test_cache = Cache(str(tmp_path / "cache"), disk=JSONDisk)
    with patch("py_cq.execution_engine._cache", test_cache):
        result = run_tool(cfg, str(tmp_path))
    assert result.stdout.strip() == "hello"
    assert result.return_code == 0
    assert result.tool_name == "fake"
    assert result.timestamp != ""


def test_run_tool_captures_nonzero_exit(tmp_path):
    """run_tool records non-zero exit codes."""
    from diskcache import Cache, JSONDisk

    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="fake",
        command='{python} -c "import sys; sys.exit(42)"',
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )
    test_cache = Cache(str(tmp_path / "cache"), disk=JSONDisk)
    with patch("py_cq.execution_engine._cache", test_cache):
        result = run_tool(cfg, str(tmp_path))
    assert result.return_code == 42


def test_run_tool_result_is_cached(tmp_path):
    """Second call with identical inputs returns cached result (same timestamp)."""
    from diskcache import Cache, JSONDisk

    from py_cq.execution_engine import run_tool

    cfg = ToolConfig(
        name="fake",
        command="echo hi",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )
    test_cache = Cache(str(tmp_path / "cache"), disk=JSONDisk)
    with patch("py_cq.execution_engine._cache", test_cache):
        r1 = run_tool(cfg, str(tmp_path))
        r2 = run_tool(cfg, str(tmp_path))
    assert r1.timestamp == r2.timestamp


def test_run_tool_cache_invalidated_on_content_change(tmp_path):
    """Changing file content (size) changes the cache key and forces a new subprocess call."""
    import subprocess as real_subprocess

    from diskcache import Cache, JSONDisk

    from py_cq.execution_engine import run_tool

    py_file = tmp_path / "module.py"
    py_file.write_text("x = 1")
    cfg = ToolConfig(
        name="fake",
        command="echo check",
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )
    test_cache = Cache(str(tmp_path / "cache"), disk=JSONDisk)
    with (
        patch("py_cq.execution_engine._cache", test_cache),
        patch(
            "py_cq.execution_engine.subprocess.run", wraps=real_subprocess.run
        ) as mock_sub,
    ):
        run_tool(cfg, str(py_file))
        # Write different-length content so size changes -> new hash -> cache miss
        py_file.write_text("x = 2\ny = 3\n")
        run_tool(cfg, str(py_file))
    # Two subprocess calls prove both were cache misses
    assert mock_sub.call_count == 2


# --- run_tool working directory ---

_PRINT_CWD = (
    '"{python}" -c "import os, sys; print(os.getcwd()); '
    'print(os.path.abspath(sys.argv[1]))" "{context_path}"'
)


def _cwd_config():
    return ToolConfig(
        name="cwd",
        command=_PRINT_CWD.replace("{python}", sys.executable),
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )


def _no_cache():
    cache = MagicMock()
    cache.get = MagicMock(return_value=None)
    return patch("py_cq.execution_engine._cache", cache)


def test_run_tool_runs_in_project_root_given_relative_path(tmp_path, monkeypatch):
    """Tools run from the target project root, so they read its config (not the caller's)."""
    from py_cq.execution_engine import run_tool

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "pyproject.toml").write_text("[project]\nname = 'p'\n")
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.chdir(other)
    with _no_cache():
        result = run_tool(_cwd_config(), "../proj")
    cwd, target = result.stdout.splitlines()
    assert cwd == str(proj)
    assert target == str(proj)


def test_run_tool_file_target_runs_in_its_project_root(tmp_path, monkeypatch):
    """A single-file target runs from the nearest pyproject.toml above it."""
    from py_cq.execution_engine import run_tool

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'p'\n")
    src = tmp_path / "src"
    src.mkdir()
    (src / "m.py").write_text("x = 1\n")
    monkeypatch.chdir(src)
    with _no_cache():
        result = run_tool(_cwd_config(), "m.py")
    cwd, target = result.stdout.splitlines()
    assert cwd == str(tmp_path)
    assert target == str(src / "m.py")


def test_run_tool_cache_key_includes_working_directory(tmp_path):
    """Results depend on the working directory, so it is part of the cache key."""
    from py_cq.execution_engine import run_tool

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'p'\n")
    cache = MagicMock()
    cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", cache),
        patch(
            "py_cq.execution_engine.subprocess.run",
            return_value=MagicMock(stdout="x", stderr="", returncode=0),
        ),
    ):
        run_tool(_cwd_config(), str(tmp_path))
    assert cache.get.call_args[0][0].startswith(f"{tmp_path}|")


def test_absolutize_detail_paths_resolves_relative_file_keys(tmp_path):
    """Relative file keys printed by a tool run in the project root become absolute."""
    from py_cq.execution_engine import _absolutize_detail_paths

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text("x = 1\n")
    tr = ToolResult(
        raw=RawResult(),
        details={
            "src/m.py": [1],
            "tests/test_m.py::test_a": "PASSED",
            "missing.py": [2],
        },
    )
    _absolutize_detail_paths(tr, tmp_path.as_posix())
    assert tr.details == {
        f"{tmp_path.as_posix()}/src/m.py": [1],
        "tests/test_m.py::test_a": "PASSED",
        "missing.py": [2],
    }


def test_run_tool_appends_project_tool_excludes(tmp_path):
    """[tool.<table>] exclude patterns are appended, since a CLI flag replaces them."""
    from py_cq.execution_engine import run_tool

    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n\n[tool.vulture]\nexclude = ["*/gen/*", "build", \'bad"q\']\n'
    )
    cfg = ToolConfig(
        name="vulture",
        command='scan --exclude ".venv{project_excludes}"',
        parser_class=MagicMock,
        order=1,
        project_exclude_table="vulture",
    )
    mock_result = MagicMock(stdout="", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(tmp_path))
        assert mock_sub.call_args[0][0] == 'scan --exclude ".venv,*/gen/*,build"'
        cfg.project_exclude_table = ""
        run_tool(cfg, str(tmp_path))
        assert mock_sub.call_args[0][0] == 'scan --exclude ".venv"'


# --- declared excludes ---


def test_build_exclude_str_resolves_against_base(tmp_path):
    """Absolute exclude paths resolve against the project root, not cq's cwd."""
    result = _build_exclude_str(
        " -x {abs_posix_path} -y {dotted_path}", ["tests/data"], base=tmp_path
    )
    assert f" -x {(tmp_path / 'tests' / 'data').resolve().as_posix()}" in result
    assert " -y tests.data" in result


def test_compile_exclude_matches_whole_path_components(tmp_path):
    """Excluding `build` skips build/ and src/build/, not src/rebuild/."""
    import re

    from py_cq.tool_registry import tool_registry

    fmt = tool_registry["compile"].exclude_format
    regex = _build_exclude_str(fmt, ["build"], base=tmp_path)
    if os.name == "nt":  # cmd.exe keeps backslashes as they are
        hits, misses = (
            [r"C:\p\build\a.py", r"C:\p\src\build\a.py"],
            [r"C:\p\rebuild\a.py"],
        )
    else:  # sh turns \\ into \ inside the command's double quotes
        regex = regex.replace("\\\\", "\\")
        hits, misses = ["build/a.py", "/p/src/build/a.py"], ["/p/rebuild/a.py"]
    rx = re.compile(".*venv|\\.claude" + regex)
    assert all(rx.search(p) for p in hits)
    assert not any(rx.search(p) for p in [*misses, "/p/build_tools/a.py"])


def _run_and_capture(cfg, path, excludes=None):
    from py_cq.execution_engine import run_tool

    mock_result = MagicMock(stdout="", stderr="", returncode=0)
    mock_cache = MagicMock()
    mock_cache.get = MagicMock(return_value=None)
    with (
        patch("py_cq.execution_engine._cache", mock_cache),
        patch(
            "py_cq.execution_engine.subprocess.run", return_value=mock_result
        ) as mock_sub,
    ):
        run_tool(cfg, str(path), excludes=excludes)
    return mock_sub.call_args[0][0]


def test_run_tool_adds_declared_excludes_only_when_opted_in(tmp_path):
    """Paths the project excludes from ruff/black reach tools that opt in."""
    (tmp_path / "fixtures").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[tool.ruff]\nexclude = ["fixtures"]\n'
    )
    cfg = ToolConfig(
        name="t",
        command="tool{exclude}",
        parser_class=MagicMock,
        order=1,
        exclude_format=" --ignore {path}",
        use_declared_excludes=True,
    )
    assert (
        _run_and_capture(cfg, tmp_path, ["demo"])
        == "tool --ignore demo --ignore fixtures"
    )
    cfg.use_declared_excludes = False
    assert _run_and_capture(cfg, tmp_path, ["demo"]) == "tool --ignore demo"


def test_scan_targets_keep_top_level_dir_named_like_nested_exclude(tmp_path):
    """Excluding tests/data must not drop an unrelated top-level data/ directory."""
    from py_cq.execution_engine import _compute_scan_targets

    (tmp_path / "data").mkdir()
    (tmp_path / "tests" / "data").mkdir(parents=True)
    (tmp_path / "demo").mkdir()
    targets = _compute_scan_targets(str(tmp_path), [], ["tests/data", "demo"])
    assert f'"{tmp_path.resolve() / "data"}"' in targets
    assert "demo" not in targets


def test_run_tools_runs_a_shared_command_once():
    """Tools with the same command (pytest and coverage) share one run."""
    import threading
    import time

    from py_cq import execution_engine

    calls = []

    def fake_run(command, env, cancel_event, cwd):
        calls.append(command)
        time.sleep(0.2)  # long enough for both tools to be waiting at once
        return "out", "", 0, False

    a, b = _fake_config("a", 1), _fake_config("b", 2)
    started = threading.Barrier(2)
    real_run_tool = execution_engine.run_tool

    def run_tool_together(*args, **kwargs):
        started.wait()
        return real_run_tool(*args, **kwargs)

    with (
        patch("py_cq.execution_engine._run_command", side_effect=fake_run),
        patch("py_cq.execution_engine.run_tool", side_effect=run_tool_together),
    ):
        results = run_tools([a, b], ".")
    assert calls == ["echo hi"]
    assert [tr.raw.tool_name for tr in results] == ["a", "b"]
    assert [tr.raw.stdout for tr in results] == ["out", "out"]


def test_run_tool_removes_per_process_coverage_files(tmp_path):
    """Worker data files next to COVERAGE_FILE are removed even when no report combined them."""
    from pathlib import Path

    from py_cq.execution_engine import run_tool

    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'p'\n")
    make_worker_file = (
        f'"{sys.executable}" -c "import os; '
        "open(os.environ['COVERAGE_FILE'] + '.host.pid1.X', 'w').close(); "
        "print(os.environ['COVERAGE_FILE'])\""
    )
    cfg = ToolConfig(
        name="cov",
        command=make_worker_file,
        parser_class=MagicMock,
        order=1,
        warning_threshold=0.7,
        error_threshold=0.5,
    )
    with _no_cache():
        result = run_tool(cfg, str(tmp_path))
    data_file = Path(result.stdout.strip())
    assert not list(data_file.parent.glob(f"{data_file.name}*"))


@pytest.mark.parametrize(
    "min_severity,scores,expected_called",
    [
        # warning floor: stops at the first tool below warning_threshold (0.7)
        ("warning", (0.9, 0.6, 1.0), ["first", "second"]),
        # error floor: a warning-level tool is not reportable, so keep going
        ("error", (0.9, 0.6, 0.4), ["first", "second", "third"]),
        # all: any score below 1.0 is reportable
        ("all", (0.9, 0.6, 1.0), ["first"]),
    ],
)
def test_run_tools_phase_early_exit_follows_min_severity(
    min_severity, scores, expected_called
):
    """With order="phase", early exit stops at the first phase reportable at min_severity."""
    configs = [
        _fake_config_with_score(name, order=i, score=s)
        for i, (name, s) in enumerate(zip(("first", "second", "third"), scores), 1)
    ]
    called = []

    def fake_run_tool(
        config, path, excludes=None, *, precomputed_hash=None, project_tag=None
    ):
        called.append(config.name)
        return RawResult(tool_name=config.name, stdout="")

    with patch("py_cq.execution_engine.run_tool", side_effect=fake_run_tool):
        run_tools(
            configs, ".", early_exit=True, order="phase", min_severity=min_severity
        )

    assert called == expected_called
