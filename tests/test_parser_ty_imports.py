"""ty import diagnostics are explained with a pysym lookup in the target's environment."""

from pathlib import Path

import pytest

from py_cq.localtypes import RawResult, ToolResult
from py_cq.parsers.typarser import TyParser


@pytest.fixture
def project(tmp_path: Path) -> Path:
    pkg = tmp_path / "src" / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "mod.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (tmp_path / "m.py").write_text("import x\n", encoding="utf-8")
    return tmp_path


def _message(project: Path, code: str, message: str) -> str:
    tr = ToolResult(
        metrics={"type_check": 0.5},
        details={
            str(project / "m.py"): [
                {"line": 1, "code": code, "severity": "error", "message": message}
            ]
        },
        raw=RawResult(),
        project_path=str(project),
    )
    return TyParser().format_llm_message(tr)


def test_missing_member_lists_similar_names(project: Path):
    msg = _message(
        project, "missing-module-member", "Module `pkg.mod` has no member `rn`"
    )
    assert "`pkg.mod` exists" in msg and "has no `rn`" in msg
    assert "Similar names there: `run`" in msg


def test_missing_submodule_lists_similar_submodules(project: Path):
    msg = _message(
        project, "import-not-found", "Cannot resolve imported module `pkg.mdo`"
    )
    assert "`pkg` exists" in msg and "`mod`" in msg


def test_module_not_installed(project: Path):
    msg = _message(
        project, "import-not-found", "Cannot resolve imported module `nosuchpkg_xyz`"
    )
    assert "`nosuchpkg_xyz` is not installed in the project's environment" in msg
    assert "add it to the project's dependencies" in msg


def test_module_present_points_at_ty_environment(project: Path):
    msg = _message(
        project, "unresolved-import", "Cannot resolve imported module `pkg.mod`"
    )
    assert "does exist in the project's environment" in msg
    assert "environment.python" in msg


def test_falls_back_when_lookup_cannot_run(project: Path, monkeypatch):
    monkeypatch.setattr(
        "py_cq.parsers.common.project_python", lambda _p: str(project / "nope")
    )
    msg = _message(
        project, "import-not-found", "Cannot resolve imported module `pkg.mdo`"
    )
    assert "`pkg.mdo` cannot be found" in msg and "renamed or deleted" in msg
