"""Tests for pysym: symbol lookup by dotted path without importing."""

import json
import subprocess
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

import pytest

from py_cq import pysym


@pytest.fixture
def lib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pkg = tmp_path / "lib"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(
        "from .hooks import Hooks\nfrom .base import *\n", encoding="utf-8"
    )
    (pkg / "base.py").write_text(
        "class Base:\n"
        "    def run(self, x: int) -> str:\n"
        '        """Run it."""\n'
        "        if x < 0:\n"
        "            raise ValueError(x)\n"
        "        return str(x)\n",
        encoding="utf-8",
    )
    (pkg / "hooks.py").write_text(
        "from .base import Base\n\ntype Decision = str | None\n\n\nclass Hooks(Base):\n    async def on_tool(self, name: str) -> str | None:\n        return None\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    return pkg


def test_follows_relative_reexport(lib: Path):
    out = pysym.lookup("lib.Hooks.on_tool")
    assert "lib.hooks.Hooks.on_tool" in out
    assert "async def on_tool(self, name: str) -> str | None" in out


def test_follows_base_classes_and_lists_raises(lib: Path):
    out = pysym.lookup("lib.Hooks.run")
    assert "lib.base.Base.run" in out
    assert "def run(self, x: int) -> str" in out
    assert "raises: ValueError" in out


def test_star_import_and_close_names(lib: Path):
    assert "class Base" in pysym.lookup("lib.Base")
    assert pysym.lookup("lib.Hook").startswith(
        "Error:"
    ) and "close: Hooks" in pysym.lookup("lib.Hook")
    assert pysym.lookup("nosuchpkg.x").startswith("Error: no module 'nosuchpkg'")


def test_type_alias(lib: Path):
    assert "type Decision = str | None" in pysym.lookup("lib.hooks.Decision")


def test_compiled_module_is_present_without_source(lib: Path):
    (lib / f"fast{EXTENSION_SUFFIXES[0]}").write_bytes(b"")
    assert "compiled, no source or stub" in pysym.lookup("lib.fast")
    out = pysym.lookup("lib.fast.speed")
    assert (
        not out.startswith("Error:") and "lib.fast.speed" in out and "compiled" in out
    )


def test_compiled_module_reads_its_stub(lib: Path):
    (lib / f"fast{EXTENSION_SUFFIXES[0]}").write_bytes(b"")
    (lib / "fast.pyi").write_text("def speed(x: int) -> float: ...\n", encoding="utf-8")
    (lib / "api.py").write_text("from .fast import speed\n", encoding="utf-8")
    out = pysym.lookup("lib.api.speed")
    assert "def speed(x: int) -> float" in out and "fast.pyi" in out


def test_builtin_module_is_present():
    out = pysym.lookup("sys.exit")
    assert not out.startswith("Error:") and "built-in" in out


def test_stub_package_wins_and_shows_overloads(lib: Path):
    root = lib.parent
    (root / "typed").mkdir()
    (root / "typed" / "__init__.py").write_text(
        "def load(s, raw=False):\n    if not s:\n        raise KeyError(s)\n    return s\n",
        encoding="utf-8",
    )
    (root / "typed-stubs").mkdir()
    (root / "typed-stubs" / "__init__.pyi").write_text(
        "from typing import Literal, overload\n\n"
        "@overload\ndef load(s: str, raw: Literal[False] = ...) -> dict: ...\n"
        "@overload\ndef load(s: str, raw: Literal[True]) -> bytes: ...\n",
        encoding="utf-8",
    )
    out = pysym.lookup("typed.load")
    assert "typed-stubs" in out
    assert "def load(s: str, raw: Literal[False]=...) -> dict" in out
    assert "def load(s: str, raw: Literal[True]) -> bytes" in out
    assert "raises: KeyError" in out and "def load(s, raw=False):" in out


def test_overloads_in_source(lib: Path):
    (lib / "ov.py").write_text(
        "from typing import overload\n\n"
        "@overload\ndef f(x: int) -> int: ...\n"
        "@overload\ndef f(x: str) -> str: ...\n"
        "def f(x):\n    return x\n",
        encoding="utf-8",
    )
    out = pysym.lookup("lib.ov.f")
    assert (
        "@overload\ndef f(x: int) -> int" in out
        and "@overload\ndef f(x: str) -> str" in out
    )
    assert "raises: nothing directly" in out


def test_params_follow_bases_and_overloads(lib: Path):
    assert pysym.params("lib.Hooks.run") == ["self", "x"]
    assert pysym.params("lib.Hooks.on_tool") == ["self", "name"]
    (lib / "ov.py").write_text(
        "from typing import overload\n\n"
        "@overload\ndef f(x: int) -> int: ...\n"
        "@overload\ndef f(x: str, *, y: int = 0) -> str: ...\n"
        "def f(x, *args, **kw):\n    return x\n",
        encoding="utf-8",
    )
    assert pysym.params("lib.ov.f") == ["x", "y", "args", "kw"]


def test_params_none_when_not_a_function(lib: Path):
    assert pysym.params("lib.Hooks") is None
    assert pysym.params("lib.Hooks.missing") is None
    assert pysym.params("nosuchpkg.f") is None


def test_params_cli_reads_path_and_symbols_from_stdin(tmp_path: Path):
    (tmp_path / "mod.py").write_text(
        "class A:\n    def m(self, a, b): ...\n", encoding="utf-8"
    )
    request = {
        "path": [str(tmp_path)],
        "symbols": ["mod.A.m", "mod.A.nope", "logging.Handler.emit"],
    }
    out = subprocess.run(
        [sys.executable, "-I", pysym.__file__, "--params"],
        input=json.dumps(request),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert json.loads(out) == {
        "mod.A.m": ["self", "a", "b"],
        "mod.A.nope": None,
        "logging.Handler.emit": ["self", "record"],
    }


def test_close_names_include_submodules_and_top_level_modules(lib: Path):
    (lib / "helpers.py").write_text("", encoding="utf-8")
    assert "close: helpers" in pysym.lookup("lib.helper")
    assert "close: logging" in pysym.lookup("loging.x")


def test_lookup_cli_batch(tmp_path: Path):
    (tmp_path / "mod.py").write_text("def f(a): ...\n", encoding="utf-8")
    request = {"path": [str(tmp_path)], "symbols": ["mod.f", "mod.g"]}
    out = json.loads(
        subprocess.run(
            [sys.executable, "-I", pysym.__file__, "--lookup"],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    assert "def f(a)" in out["mod.f"]
    assert out["mod.g"].startswith("Error: no 'g' in mod")
