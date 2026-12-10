"""ty call errors carry ty's own notes on the callee, from its full output."""

import os
import sys
from pathlib import Path

import pytest

from py_cq.execution_engine import _run_command
from py_cq.localtypes import RawResult, ToolResult
from py_cq.parsers.typarser import TyParser, _callee_notes, _full_notes

FULL = """\
error[missing-argument]: No argument provided for required parameter `a` of function `f`
  --> m.py:3:1
   |
3 | f()
   | ^^^
info: Parameter declared here
 --> m.py:1:7
  |
1 | def f(a: int) -> int:
  |       ^^^^^^

error[missing-argument]: No argument provided for required parameter `a` of function `f`
  --> other.py:3:1
   |
info: elsewhere

Found 2 diagnostics
"""


def test_full_notes_picks_the_matching_block(tmp_path: Path):
    notes = _full_notes(
        FULL, str(tmp_path / "m.py"), 3, "missing-argument", str(tmp_path)
    )
    assert notes.startswith("info: Parameter declared here")
    assert "def f(a: int) -> int:" in notes
    assert "elsewhere" not in notes
    assert (
        _full_notes(FULL, str(tmp_path / "m.py"), 4, "missing-argument", str(tmp_path))
        == ""
    )
    assert (
        _full_notes(FULL, str(tmp_path / "m.py"), 3, "unknown-argument", str(tmp_path))
        == ""
    )


def _check(project: Path) -> ToolResult:
    command = f'"{sys.executable}" -m ty check --output-format concise --color never "{project}"'
    stdout, _, code, _ = _run_command(command, dict(os.environ), None, project)
    raw = RawResult(
        tool_name="ty",
        command=command,
        stdout=stdout,
        return_code=code,
        project_path=str(project),
    )
    return TyParser().parse(raw)


def test_call_error_message_shows_the_callee(tmp_path: Path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "p"\nversion = "0"\n', encoding="utf-8"
    )
    (tmp_path / "m.py").write_text(
        'def local(a: int, *, b: str = "") -> int:\n    return a\n\n\nlocal(1, c=3)\n',
        encoding="utf-8",
    )
    msg = TyParser().format_llm_message(_check(tmp_path))
    assert "unknown-argument" in msg
    assert "ty's notes on the callee:" in msg
    assert 'def local(a: int, *, b: str = "") -> int:' in msg


def test_no_notes_without_a_concise_command(tmp_path: Path):
    (tmp_path / "m.py").write_text("def f(a): ...\n\n\nf()\n", encoding="utf-8")
    tr = ToolResult(
        metrics={"type_check": 0.5},
        details={
            str(tmp_path / "m.py"): [
                {
                    "line": 4,
                    "code": "missing-argument",
                    "severity": "error",
                    "message": "No argument",
                }
            ]
        },
        raw=RawResult(),
        project_path=str(tmp_path),
    )
    assert "notes on the callee" not in TyParser().format_llm_message(tr)


FULL_PATHS = """\
warning[missing-argument]: No argument
  --> {path}:3:1
info: the {label} one

error[missing-argument]: header only
"""


@pytest.mark.parametrize(
    "shown",
    ["src/pkg/m.py", "src\\pkg\\m.py", "ABS"],
    ids=["posix-relative", "windows-relative", "absolute"],
)
def test_full_notes_matches_any_path_form(tmp_path: Path, shown: str):
    target = tmp_path / "src" / "pkg" / "m.py"
    target.parent.mkdir(parents=True)
    target.write_text("", encoding="utf-8")
    path = str(target) if shown == "ABS" else shown
    if "\\" in path and os.sep != "\\":
        pytest.skip("backslash paths are Windows-only")
    full = FULL_PATHS.format(path=path, label=shown)
    notes = _full_notes(full, str(target), 3, "missing-argument", str(tmp_path))
    assert notes == f"info: the {shown} one"


def test_no_notes_when_ty_cannot_rerun(tmp_path: Path, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("ty gone")

    monkeypatch.setattr("py_cq.parsers.typarser._run_command", boom)
    tr = ToolResult(
        metrics={"type_check": 0.5},
        details={},
        raw=RawResult(command="ty check --output-format concise ."),
        project_path=str(tmp_path),
    )
    assert _callee_notes(tr, str(tmp_path / "m.py"), 1, "missing-argument") == ""
