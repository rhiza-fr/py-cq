"""Tests for tool_registry."""

from py_cq.tool_registry import load_tool_configs, tool_registry


def test_registry_loads_python_tools():
    """Tool registry loads tools from the python: block."""
    assert "ruff" in tool_registry
    assert "pytest" in tool_registry
    assert "bandit" in tool_registry


def test_registry_tools_have_required_fields():
    """Test that all tools in the registry have the required fields."""
    for name, tc in tool_registry.items():
        assert tc.command, f"{name} has no command"
        assert tc.parser_class is not None, f"{name} has no parser_class"
        assert isinstance(tc.order, int), f"{name} order must be int"


def test_all_parser_classes_instantiable():
    """Every parser_class can be instantiated with no parser_config argument."""
    for name, tc in tool_registry.items():
        instance = tc.parser_class()
        assert instance is not None, f"{name} parser_class failed to instantiate"


def test_all_extra_deps_are_strings():
    for name, tc in tool_registry.items():
        for dep in tc.extra_deps:
            assert isinstance(dep, str), f"{name} extra_dep {dep!r} is not a string"


def test_ruff_tools_extend_default_excludes():
    """Ruff's ``--exclude`` replaces its default list, which un-excludes ``.venv``."""
    for name in ("ruff", "ruff-format"):
        tc = tool_registry[name]
        assert " --exclude " not in tc.command, name
        assert " --exclude " not in tc.exclude_format, name
        assert "--extend-exclude .claude" in tc.command, name


def test_load_tool_configs_idempotent():
    """Calling load_tool_configs() twice returns identical registries."""
    r1 = load_tool_configs()
    r2 = load_tool_configs()
    assert set(r1.keys()) == set(r2.keys())
    for key in r1:
        assert r1[key].command == r2[key].command
        assert r1[key].order == r2[key].order


def test_bandit_uses_one_exclude_flag():
    """bandit's --exclude is single-valued: repeating it keeps only the last path."""
    tc = tool_registry["bandit"]
    assert tc.command.count("--exclude") == 1
    assert "--exclude" not in tc.exclude_format


def test_declared_excludes_opt_in():
    """Static analysers honour project excludes; tests and secret scanning do not."""
    for name in (
        "compile",
        "ruff",
        "ty",
        "bandit",
        "vulture",
        "interrogate",
        "radon-cc",
        "radon-mi",
        "radon-hal",
        "ruff-format",
    ):
        tc = tool_registry[name]
        assert tc.use_declared_excludes, name
        assert "{exclude}" in tc.command and tc.exclude_format, name
    for name in ("pytest", "coverage", "kingfisher", "uv-audit"):
        assert not tool_registry[name].use_declared_excludes, name


def test_pytest_and_coverage_share_one_run():
    """Identical commands and deps let run_tool run the test suite once for both tools."""
    pytest_cfg, coverage_cfg = tool_registry["pytest"], tool_registry["coverage"]
    assert pytest_cfg.command == coverage_cfg.command
    assert pytest_cfg.extra_deps == coverage_cfg.extra_deps
    assert pytest_cfg.cache_invariant == coverage_cfg.cache_invariant


def test_compile_uses_project_python_and_recompiles():
    """compile runs under the target's Python (syntax is version-dependent) and with -f,
    so the failure ratio does not depend on which .pyc files are already fresh."""
    tc = tool_registry["compile"]
    assert tc.run_in_target_env
    assert " -f " in tc.command
