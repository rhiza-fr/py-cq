"""ty import diagnostics are explained with a pysym lookup in the target's environment."""

from pathlib import Path

import pytest

from py_cq.localtypes import RawResult, ToolResult
from py_cq.parsers.typarser import TyParser, uninstalled_optional_note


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


@pytest.mark.parametrize(
    ("toml", "flag"),
    [
        (
            '[project.optional-dependencies]\nsrv = ["Nosuchpkg-XYZ>=1"]\n',
            "--extra srv",
        ),
        (
            '[dependency-groups]\ndev = [{include-group = "x"}, "nosuchpkg_xyz"]\n',
            "--group dev",
        ),
    ],
)
def test_module_declared_optional_suggests_uv_sync(project: Path, toml: str, flag: str):
    (project / "pyproject.toml").write_text(toml, encoding="utf-8")
    msg = _message(
        project,
        "import-not-found",
        "Cannot resolve imported module `nosuchpkg_xyz.sub`",
    )
    assert f"`uv sync {flag}`" in msg
    assert "Do not move it into the main dependencies" in msg
    assert "add it to the project's dependencies" not in msg


def test_uninstalled_optional_note(project: Path):
    (project / "pyproject.toml").write_text(
        '[project.optional-dependencies]\nsrv = ["mcp>=2"]\n', encoding="utf-8"
    )
    diag = "Cannot resolve imported module `{}`"
    details = {
        "a.py": [
            {"code": "import-not-found", "message": diag.format("mcp")},
            {"code": "import-not-found", "message": diag.format("mcp.client")},
            {"code": "import-not-found", "message": diag.format("other")},
        ]
    }
    note = uninstalled_optional_note(details, str(project))
    assert note.startswith(
        "note: ty: 2 imports from uninstalled extras or groups (mcp)."
    )
    assert uninstalled_optional_note({"a.py": details["a.py"][2:]}, str(project)) == ""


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
