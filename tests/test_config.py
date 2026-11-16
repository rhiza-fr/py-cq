"""Tests for load_user_config and _apply_user_config."""

from py_cq.cli import _apply_user_config
from py_cq.config import load_declared_excludes, load_user_config
from py_cq.localtypes import ToolConfig


def _cfg(name: str, order: int = 1) -> ToolConfig:
    """Create a default ToolConfig."""
    return ToolConfig(
        name=name,
        command="",
        parser_class=object,
        order=order,
        warning_threshold=0.7,
        error_threshold=0.5,
    )


def _base() -> dict[str, ToolConfig]:
    """Return the base configuration."""
    return {"ruff": _cfg("ruff", 3), "coverage": _cfg("coverage", 6)}


# --- load_user_config ---


def test_load_no_pyproject(tmp_path):
    """Test that load_user_config returns an empty dict when no pyproject.toml is present."""
    assert load_user_config(tmp_path) == {}


def test_load_no_cq_section(tmp_path):
    """Test loading config when no cq section is present."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    assert load_user_config(tmp_path) == {}


def test_load_disable(tmp_path):
    """Test that the disable option is correctly loaded from the config file."""
    (tmp_path / "pyproject.toml").write_text('[tool.cq]\ndisable = ["coverage"]\n')
    assert load_user_config(tmp_path) == {"disable": ["coverage"]}


def test_load_thresholds(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        "[tool.cq.thresholds.ruff]\nwarning = 0.95\nerror = 0.85\n"
    )
    cfg = load_user_config(tmp_path)
    assert cfg["thresholds"]["ruff"]["warning"] == 0.95
    assert cfg["thresholds"]["ruff"]["error"] == 0.85


def test_load_file_path_reads_parent(tmp_path):
    """Test that load_user_config reads parent directory config file."""
    (tmp_path / "pyproject.toml").write_text('[tool.cq]\ndisable = ["ruff"]\n')
    py_file = tmp_path / "foo.py"
    py_file.write_text("")
    assert load_user_config(py_file) == {"disable": ["ruff"]}


# --- _apply_user_config ---


def test_apply_empty():
    """Test that applying an empty user config does not remove any base configs."""
    result = _apply_user_config(_base(), {})
    assert set(result) == {"ruff", "coverage"}


def test_apply_disable():
    """Test that disable rule works correctly."""
    result = _apply_user_config(_base(), {"disable": ["coverage"]})
    assert "coverage" not in result
    assert "ruff" in result


def test_apply_disable_unknown_is_noop():
    """Test that applying a disable for an unknown rule is a no-op."""
    result = _apply_user_config(_base(), {"disable": ["nonexistent"]})
    assert set(result) == {"ruff", "coverage"}


def test_apply_thresholds():
    """Test that user-defined thresholds are correctly applied."""
    result = _apply_user_config(
        _base(), {"thresholds": {"ruff": {"warning": 0.95, "error": 0.85}}}
    )
    assert result["ruff"].warning_threshold == 0.95
    assert result["ruff"].error_threshold == 0.85
    assert result["coverage"].warning_threshold == 0.7  # unchanged


def test_load_tools_key(tmp_path):
    """Test that tools key is correctly loaded from configuration."""

    (tmp_path / "pyproject.toml").write_text(
        "[tool.cq.tools.mycheck]\n"
        'parser = "RuffParser"\n'
        'command = "ruff check {context_path}"\n'
        "order = 99\n"
        "warning_threshold = 0.8\n"
        "error_threshold = 0.6\n"
    )
    cfg = load_user_config(tmp_path)
    assert "tools" in cfg
    assert "mycheck" in cfg["tools"]
    assert cfg["tools"]["mycheck"]["parser"] == "RuffParser"
    assert cfg["tools"]["mycheck"]["order"] == 99


def test_load_context_lines(tmp_path):
    """Test loading context_lines from user config."""
    (tmp_path / "pyproject.toml").write_text("[tool.cq]\ncontext_lines = 5\n")
    assert load_user_config(tmp_path) == {"context_lines": 5}


def test_load_exclude(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[tool.cq]\nexclude = ["demo", "docs"]\n')
    assert load_user_config(tmp_path) == {"exclude": ["demo", "docs"]}


def test_apply_does_not_mutate_base():
    base = _base()
    _apply_user_config(
        base, {"disable": ["ruff"], "thresholds": {"coverage": {"warning": 0.99}}}
    )
    assert "ruff" in base
    assert base["coverage"].warning_threshold == 0.7


# --- load_declared_excludes ---


def test_declared_excludes_from_ruff_lists(tmp_path):
    """Plain existing paths from [tool.ruff] lists are kept; globs and missing paths are dropped."""
    (tmp_path / "sample-files").mkdir()
    (tmp_path / "gen").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "_version.py").write_text("")
    (tmp_path / "pyproject.toml").write_text(
        "[tool.ruff]\n"
        'exclude = ["sample-files/", "*.pyi", "missing"]\n'
        'extend-exclude = ["pkg/_version.py"]\n'
        "[tool.ruff.lint]\n"
        'exclude = ["gen"]\n'
    )
    assert load_declared_excludes(tmp_path) == [
        "gen",
        "pkg/_version.py",
        "sample-files",
    ]


def test_declared_excludes_from_black_regex(tmp_path):
    """Path alternatives in black's verbose exclude regex become plain paths."""
    (tmp_path / "tests" / "data").mkdir(parents=True)
    (tmp_path / "profiling").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        "[tool.black]\n"
        "extend-exclude = '''\n"
        "/(\n"
        "    # specific to Black\n"
        "    tests/data/\n"
        "    | profiling/\n"
        ")\n"
        "'''\n"
    )
    assert load_declared_excludes(tmp_path) == ["profiling", "tests/data"]


def test_declared_excludes_ignore_mypy_and_root(tmp_path):
    """mypy excludes are about type checking only; '.' would exclude everything."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        '[tool.mypy]\nexclude = ["docs"]\n[tool.ruff]\nexclude = [".", "/"]\n'
    )
    assert load_declared_excludes(tmp_path) == []


def test_declared_excludes_without_pyproject(tmp_path):
    assert load_declared_excludes(tmp_path) == []
