"""Integration test: vulture does not report names that frameworks call by convention."""

import json

from typer.testing import CliRunner

from py_cq.cli import app

runner = CliRunner()

_FILES = {
    "pyproject.toml": (
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        "[tool.vulture]\nmin_confidence = 60\n"
    ),
    "demo/__init__.py": "",
    "demo/core.py": "def never_called():\n    return 1\n",
    # asv benchmark suite: methods and attributes discovered by asv
    "benchmarks/bench_core.py": (
        "class Suite:\n"
        "    param_names = ['n']\n"
        "\n"
        "    def time_core(self, n):\n"
        "        pass\n"
        "\n"
        "    def peakmem_core(self, n):\n"
        "        pass\n"
        "\n"
        "    def track_size(self, n):\n"
        "        return n\n"
    ),
    # alembic migration: hooks and metadata read by alembic
    "migrations/versions/abc123_init.py": (
        'revision = "abc123"\n'
        "down_revision = None\n"
        "branch_labels = None\n"
        "depends_on = None\n"
        "\n"
        "def upgrade():\n"
        "    pass\n"
        "\n"
        "def downgrade():\n"
        "    pass\n"
    ),
    # Sphinx configuration read by Sphinx
    "doc/conf.py": 'project = "demo"\nhtml_theme = "alabaster"\n',
    # pytest and unittest names collected by the runners
    "tests/test_core.py": (
        "import pytest\n"
        "from unittest import TestCase\n"
        "\n"
        "pytestmark = pytest.mark.slow\n"
        "\n"
        "class TestCore:\n"
        "    def testSame(self):\n"
        "        pass\n"
        "\n"
        "class CoreTests(TestCase):\n"
        "    def setUp(self):\n"
        "        pass\n"
        "\n"
        "    def tearDown(self):\n"
        "        pass\n"
    ),
    "tests/conftest.py": "def pytest_runtest_setup():\n    pass\n",
}


def _reported(tmp_path, files):
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    result = runner.invoke(
        app, ["check", str(tmp_path), "--only", "vulture", "-o", "json"]
    )
    (vulture,) = json.loads(result.output)
    return sorted(
        (path.replace("\\", "/").split(tmp_path.name + "/", 1)[-1], item["name"])
        for path, items in vulture["details"].items()
        for item in items
    )


def test_vulture_ignores_framework_entry_points(tmp_path):
    """Only the genuinely unused function is reported.

    asv finds suite classes by scanning the benchmark directory, so no name
    rule can cover them; the class is still reported.
    """
    assert _reported(tmp_path, _FILES) == [
        ("benchmarks/bench_core.py", "Suite"),
        ("demo/core.py", "never_called"),
    ]


def test_project_ignore_names_still_apply(tmp_path):
    """cq's --ignore-names must not replace [tool.vulture] ignore_names."""
    files = {
        "pyproject.toml": (
            '[project]\nname = "demo"\nversion = "0.1.0"\n'
            '[tool.vulture]\nignore_names = ["plugin_*"]\nmin_confidence = 60\n'
        ),
        "demo/__init__.py": "",
        "demo/core.py": (
            "def plugin_hook():\n    return 1\n\ndef never_called():\n    return 1\n"
        ),
    }
    assert _reported(tmp_path, files) == [("demo/core.py", "never_called")]


def test_default_min_confidence_skips_60_percent(tmp_path):
    """By default only findings above 60% (here the unused import) are reported."""
    files = {
        "pyproject.toml": '[project]\nname = "demo"\nversion = "0.1.0"\n',
        "demo/__init__.py": "",
        "demo/core.py": "import os\n\ndef never_called():\n    return 1\n",
    }
    assert _reported(tmp_path, files) == [("demo/core.py", "os")]
    # _FILES sets min_confidence = 60, which reports never_called too.
