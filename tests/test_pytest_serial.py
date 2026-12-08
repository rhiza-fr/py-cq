"""Tests for the pytest_serial runner used by the coverage tool."""

import base64
import json
import os
import runpy
import subprocess
import sys
from types import SimpleNamespace

import coverage
import pytest
from coverage.config import CoverageConfig

from py_cq.execution_engine import _PYTEST_SERIAL


def _run(monkeypatch, *, has_xdist: bool, cov=None) -> list[str]:
    """Run the script as __main__ and return the args it passed to pytest.main."""
    calls: list[list[str]] = []
    monkeypatch.setattr(sys, "argv", [_PYTEST_SERIAL, "tests", "-q"])
    monkeypatch.setattr(sys, "path", ["runner-dir", *sys.path])
    monkeypatch.setattr(pytest, "main", lambda args: calls.append(args) or 3)
    monkeypatch.setattr(
        "importlib.util.find_spec",
        lambda name: object() if has_xdist and name == "xdist" else None,
    )
    monkeypatch.setattr(coverage.Coverage, "current", staticmethod(lambda: cov))
    # A copy, so the variable the runner sets never reaches the real environment,
    # where other processes started from this worker would inherit it.
    env = {k: v for k, v in os.environ.items() if k != "COVERAGE_PROCESS_CONFIG"}
    monkeypatch.setattr(os, "environ", env)
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(_PYTEST_SERIAL, run_name="__main__")
    assert exc.value.code == 3
    return calls[0]


def test_disables_xdist_when_not_under_coverage(monkeypatch):
    assert _run(monkeypatch, has_xdist=True) == ["tests", "-q", "-n", "0"]


def test_disables_xdist_when_coverage_cannot_measure_subprocesses(monkeypatch):
    old_coverage = SimpleNamespace(config=SimpleNamespace())
    assert _run(monkeypatch, has_xdist=True, cov=old_coverage) == [
        "tests",
        "-q",
        "-n",
        "0",
    ]


def test_measures_xdist_workers_with_parallel_copy_of_config(monkeypatch):
    # A real Coverage object here would disturb the coverage run measuring this suite.
    config = CoverageConfig()
    config.run_omit = ["*/tests/*"]
    args = _run(monkeypatch, has_xdist=True, cov=SimpleNamespace(config=config))
    assert args == ["tests", "-q"]
    worker_config = json.loads(base64.b64decode(os.environ["COVERAGE_PROCESS_CONFIG"]))
    assert worker_config["parallel"] is True
    assert worker_config["run_omit"] == ["*/tests/*"]
    assert config.parallel is False


def test_passes_args_through_without_xdist(monkeypatch):
    assert _run(monkeypatch, has_xdist=False) == ["tests", "-q"]


def test_replaces_script_dir_with_cwd_on_sys_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _run(monkeypatch, has_xdist=False)
    assert sys.path[0] == str(tmp_path)
    assert "runner-dir" not in sys.path


def test_coverage_measures_code_run_in_xdist_workers(tmp_path):
    """Code that only the xdist workers execute is still reported as covered."""
    (tmp_path / "mod.py").write_text(
        "def f(x):\n    if x:\n        return 1\n    return 2\n"
    )
    (tmp_path / "test_mod.py").write_text(
        "import os\nfrom mod import f\n\n"
        "def test_a():\n    assert os.environ['PYTEST_XDIST_WORKER']\n    assert f(1) == 1\n\n"
        "def test_b():\n    assert os.environ['PYTEST_XDIST_WORKER']\n    assert f(0) == 2\n"
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}
    run = [sys.executable, "-m", "coverage", "run", _PYTEST_SERIAL]
    run += ["-q", "-n", "2", "-p", "no:cacheprovider", "test_mod.py"]
    subprocess.run(run, cwd=tmp_path, env=env, check=True, capture_output=True)
    report = subprocess.run(
        [sys.executable, "-m", "coverage", "report", "--include=mod.py"],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert report.stdout.splitlines()[-1].split()[-1] == "100%"
