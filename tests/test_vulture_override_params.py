"""VultureParser keeps unused parameters that an override must accept."""

import subprocess
import sys
from pathlib import Path

from py_cq.localtypes import RawResult
from py_cq.parsers.vultureparser import VultureParser


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _vulture(project: Path) -> RawResult:
    out = subprocess.run(
        [sys.executable, "-m", "vulture", ".", "--min-confidence", "61"],
        cwd=project,
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    return RawResult(tool_name="vulture", stdout=out, project_path=str(project))


def _names(tr) -> set[str]:
    return {i["name"] for issues in tr.details.values() for i in issues}


def test_override_params_are_kept(tmp_path: Path):
    _write(
        tmp_path / "src/pkg/__init__.py",
        "",
    )
    _write(
        tmp_path / "src/pkg/base.py",
        "class Base:\n    def run(self, item, *, flag=False):\n        ...\n",
    )
    _write(
        tmp_path / "src/pkg/impl.py",
        "import logging\n"
        "\n"
        "from .base import Base\n"
        "\n"
        "\n"
        "class Impl(Base):\n"
        "    def run(self, item, *, flag=False, extra=None):\n"
        "        return 1\n"
        "\n"
        "    def other(self, y):\n"
        "        return 2\n"
        "\n"
        "\n"
        "class Handler(logging.Handler):\n"
        "    def emit(self, record):\n"
        "        return None\n"
        "\n"
        "\n"
        "class Local:\n"
        "    def f(self, a):\n"
        "        return 0\n"
        "\n"
        "\n"
        "class Sub(Local):\n"
        "    def f(self, a):\n"
        "        return 3\n",
    )
    _write(
        tmp_path / "src/pkg/absolute.py",
        "import pkg.base\n"
        "\n"
        "\n"
        "class Abs(pkg.base.Base):\n"
        "    def run(self, item, *, flag=False):\n"
        "        return 4\n",
    )
    tr = VultureParser().parse(_vulture(tmp_path))
    found = {
        (Path(f).name, i["line"], i["name"])
        for f, issues in tr.details.items()
        for i in issues
    }
    # Local.f's own unused parameter stays; the overrides' are dropped, and
    # Base.run's because it is a stub.
    assert found == {
        ("impl.py", 7, "extra"),
        ("impl.py", 10, "y"),
        ("impl.py", 20, "a"),
    }


def test_no_override_no_lookup(tmp_path: Path, monkeypatch):
    _write(tmp_path / "m.py", "def f(unused):\n    return 1\n")

    def fail(*_args, **_kwargs):
        raise AssertionError("pysym should not run")

    monkeypatch.setattr("py_cq.parsers.vultureparser._base_params", fail)
    tr = VultureParser().parse(_vulture(tmp_path))
    assert _names(tr) == {"unused"}


def test_lookup_failure_keeps_findings(tmp_path: Path, monkeypatch):
    _write(
        tmp_path / "m.py",
        "import logging\n\n\nclass H(logging.Handler):\n    def emit(self, record):\n        return None\n",
    )
    monkeypatch.setattr(
        "py_cq.parsers.vultureparser._project_python", lambda _p: str(tmp_path / "nope")
    )
    tr = VultureParser().parse(_vulture(tmp_path))
    assert _names(tr) == {"record"}


def test_stub_method_and_overload_params_are_kept(tmp_path: Path):
    _write(
        tmp_path / "m.py",
        "from typing import Protocol, overload\n"
        "\n"
        "\n"
        "class Hooks(Protocol):\n"
        "    def a(self, p1): ...\n"
        "\n"
        "    def b(self, p2):\n"
        '        """Called on b."""\n'
        "\n"
        "    def c(self, p3):\n"
        "        raise NotImplementedError\n"
        "\n"
        "    def d(self, p4):\n"
        "        pass\n"
        "\n"
        "    def e(self, p5):\n"
        "        return 1\n"
        "\n"
        "\n"
        "@overload\n"
        "def f(p6: int) -> int: ...\n"
        "@overload\n"
        "def f(p6: str) -> str: ...\n"
        "def f(p6):\n"
        "    return 0\n"
        "\n"
        "\n"
        "def g(p7):\n"
        "    pass\n",
    )
    tr = VultureParser().parse(_vulture(tmp_path))
    found = {(i["line"], i["name"]) for v in tr.details.values() for i in v}
    # Only the real implementations' unused parameters stay.
    assert found == {(16, "p5"), (24, "p6"), (28, "p7")}
