"""Running pysym under the target's interpreter: venv layouts and failing subprocesses."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from py_cq.parsers import common
from py_cq.parsers.common import project_python, pysym_batch


@pytest.mark.parametrize(
    "exe", [Path(".venv", "Scripts", "python.exe"), Path(".venv", "bin", "python")]
)
def test_project_python_finds_windows_and_posix_venvs(tmp_path: Path, exe: Path):
    (tmp_path / exe).parent.mkdir(parents=True)
    (tmp_path / exe).write_bytes(b"")
    assert project_python(str(tmp_path)) == str(tmp_path / exe)


def test_project_python_falls_back_to_cqs_interpreter(tmp_path: Path):
    assert project_python(str(tmp_path)) == sys.executable
    # Only uv's .venv is recognised: a venv elsewhere is not the target's.
    (tmp_path / "venv" / "bin").mkdir(parents=True)
    (tmp_path / "venv" / "bin" / "python").write_bytes(b"")
    assert project_python(str(tmp_path)) == sys.executable


def test_batch_without_venv_still_finds_stdlib_and_project_modules(tmp_path: Path):
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text(
        "def f(a): ...\n", encoding="utf-8"
    )
    out = pysym_batch(str(tmp_path), "--params", {"pkg.f", "json.dumps"})
    assert out["pkg.f"] == ["a"] and "obj" in out["json.dumps"]


def _fake_run(**result):
    def run(*_a, **_k):
        if "raise_" in result:
            raise result["raise_"]
        return subprocess.CompletedProcess(
            [], result.get("code", 0), result.get("stdout", ""), ""
        )

    return run


@pytest.mark.parametrize(
    "fake",
    [
        _fake_run(raise_=subprocess.TimeoutExpired("python", 60)),
        _fake_run(raise_=OSError("no such interpreter")),
        _fake_run(code=1, stdout=""),
        _fake_run(code=1, stdout="Traceback (most recent call last):\n"),
        _fake_run(stdout="[1, 2]"),
    ],
    ids=["timeout", "oserror", "crash-empty", "crash-traceback", "not-a-dict"],
)
def test_batch_returns_empty_when_the_lookup_fails(tmp_path, monkeypatch, fake):
    monkeypatch.setattr(common.subprocess, "run", fake)
    assert pysym_batch(str(tmp_path), "--lookup", {"x"}) == {}


@pytest.mark.parametrize("version", ["3.10", "3.11"])
def test_pysym_runs_under_older_pythons(tmp_path: Path, version: str):
    """The target's venv may predate 3.12, where ast.TypeAlias first appeared."""
    found = subprocess.run(
        ["uv", "python", "find", "--no-project", version],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode:
        pytest.skip(f"no Python {version} installed")
    (tmp_path / "mod.py").write_text(
        "import json\n\n\ndef f(a, b=1): ...\n", encoding="utf-8"
    )
    out = subprocess.run(
        [found.stdout.strip(), "-I", common.pysym.__file__, "--params"],
        input=json.dumps({"path": [str(tmp_path)], "symbols": ["mod.f", "json.dumps"]}),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(out)["mod.f"] == ["a", "b"]


def test_batch_with_missing_interpreter(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(common, "project_python", lambda _p: str(tmp_path / "nope.exe"))
    assert pysym_batch(str(tmp_path), "--lookup", {"json"}) == {}
