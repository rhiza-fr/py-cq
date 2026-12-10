"""pysym branches the main tests skip: namespace packages, cycles, stubs, describe shapes."""

import runpy
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

import pytest

from py_cq import pysym


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(sys, "path", [str(tmp_path), *sys.path])
    return tmp_path


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_namespace_package(root: Path):
    _write(root / "ns" / "sub.py", "def f(a): ...\n")
    assert "is a namespace package at" in pysym.lookup("ns")
    hit = pysym.lookup_in_module("ns", ["sub", "f"])
    assert isinstance(hit, pysym.Found) and hit.module == "ns.sub"


def test_import_cycle_is_reported(root: Path):
    _write(root / "cyc" / "__init__.py", "")
    _write(root / "cyc" / "a.py", "from .b import X\n")
    _write(root / "cyc" / "b.py", "from .a import X\n")
    assert pysym.lookup("cyc.a.X").startswith("Error: import cycle at cyc.a:X")


def test_missing_module_in_lookup_in_module(root: Path):
    assert pysym.lookup_in_module("nosuch_mod_xyz", []) == (
        "module 'nosuch_mod_xyz' not found in this environment"
    )


def test_stub_only_package_shows_stub_docstring(root: Path):
    _write(
        root / "only-stubs" / "__init__.pyi",
        'def g(x: int) -> int:\n    """Doc of g."""\n    ...\n',
    )
    out = pysym.lookup("only.g")
    assert "def g(x: int) -> int" in out and '"""Doc of g."""' in out
    assert "raises:" not in out


def test_stub_method_reads_implementation_from_source(root: Path):
    _write(
        root / "typed" / "__init__.py",
        "class C:\n    def m(self):\n        raise KeyError('m')\n\n\ndef gone(): ...\n",
    )
    _write(
        root / "typed-stubs" / "__init__.pyi",
        "class C:\n    def m(self) -> int: ...\n\n\n"
        "class D:\n    def m(self) -> int: ...\n\n\n"
        "def only_in_stub() -> None: ...\n",
    )
    out = pysym.lookup("typed.C.m")
    assert "def m(self) -> int" in out and "raises: KeyError" in out
    assert "source (" in out and "__init__.py:2):" in out
    # Class or function missing from the runtime source: stub only.
    assert "raises:" not in pysym.lookup("typed.D.m")
    assert "raises:" not in pysym.lookup("typed.only_in_stub")


def test_compiled_module_with_nothing_to_read_describes_dotted(root: Path):
    _write(root / "cpkg" / "__init__.py", "")
    (root / "cpkg" / f"fast{EXTENSION_SUFFIXES[0]}").write_bytes(b"")
    assert pysym.lookup("cpkg.fast").endswith("compiled, no source or stub")


def test_module_describe_lists_public_names(root: Path):
    _write(
        root / "m1.py", '"""First para.\n\nSecond."""\nA = 1\n_b = 2\ndef f(): ...\n'
    )
    out = pysym.lookup("m1")
    assert out.startswith("module m1") and "First para." in out
    assert "Second." not in out and "names: A, f" in out


def test_attribute_on_non_class(root: Path):
    _write(root / "m2.py", "def f(): ...\n")
    assert pysym.lookup("m2.f.x") == "Error: f in m2 is not a class; cannot look up 'x'"


def test_submodule_reached_through_package_init(root: Path):
    _write(root / "pk" / "__init__.py", "from . import base as b\nimport json\n")
    _write(root / "pk" / "base.py", "def run(): ...\n")
    _write(root / "pk" / "extra.py", "def more(): ...\n")
    assert "pk.base.run" in pysym.lookup("pk.b.run")
    assert "json.dumps" in pysym.lookup("pk.json.dumps")
    hit = pysym.lookup_in_module("pk", ["extra", "more"])
    assert isinstance(hit, pysym.Found) and hit.module == "pk.extra"


def test_defined_names_cover_assignments_and_guarded_blocks(root: Path):
    _write(
        root / "m3.py",
        "from typing import TYPE_CHECKING, overload\n"
        "a, b = 1, 2\n"
        "c: int = 3\n"
        "if TYPE_CHECKING:\n"
        "    @overload\n    def f(x: int) -> int: ...\n"
        "    @overload\n    def f(x: str) -> str: ...\n"
        "try:\n    import tomllib as toml\nexcept ImportError:\n    toml = None\n"
        "def f(x):\n    return x\n",
    )
    assert "c: int = 3" in pysym.lookup("m3.c")
    assert pysym.lookup("m3.a").startswith("Error: no 'a'")  # tuple target is skipped
    assert pysym.params("m3.f") == ["x"]
    out = pysym.lookup("m3.f")
    assert "def f(x: int) -> int" in out and "def f(x: str) -> str" in out
    assert pysym.lookup("m3.toml").startswith("module tomllib")


def test_raises_skips_nested_defs_and_notes_reraise(root: Path):
    _write(
        root / "m4.py",
        "import errors\n"
        "def f():\n"
        "    def inner():\n        raise KeyError\n"
        "    try:\n        pass\n    except Exception:\n        raise\n"
        "    raise errors.Bad('x')\n",
    )
    out = pysym.lookup("m4.f")
    assert "raises: (re-raise), errors.Bad" in out.splitlines()


def test_long_function_shows_docstring_not_source(root: Path):
    body = "".join(f"    x{i} = {i}\n" for i in range(pysym.MAX_SOURCE_LINES + 5))
    _write(root / "m5.py", f'def long():\n    """Long one."""\n{body}')
    out = pysym.lookup("m5.long")
    assert '"""Long one."""' in out and "source:" not in out


def test_class_describe_shows_doc_fields_and_methods(root: Path):
    _write(
        root / "m6.py",
        "from typing import Generic, TypeVar\n"
        "T = TypeVar('T')\n"
        "def make(): ...\n"
        "class Base(Generic[T]):\n    def hello(self) -> None: ...\n"
        "class C(make(), Base[int], metaclass=type):\n"
        '    """A class."""\n'
        "    x: int = 1\n    y = 2\n"
        "    @property\n    def p(self) -> int: ...\n",
    )
    out = pysym.lookup("m6.C")
    assert "class C(make(), Base[int], metaclass=type)" in out
    assert '"""A class."""' in out and "  x: int = 1" in out and "  y = 2" in out
    assert "  @property\n  def p(self) -> int" in out
    # make() is skipped as a base; Base[int] is followed.
    assert "m6.Base.hello" in pysym.lookup("m6.C.hello")
    assert pysym.lookup("m6.C.nope").startswith("Error: no 'nope' on C or its bases")


def test_batch_maps_failures_to_none(root: Path):
    _write(root / "bad.py", "def (:\n")
    assert pysym._batch({"symbols": ["bad.f"]}, pysym.lookup) == {"bad.f": None}


def test_main_single_symbol_and_usage(root: Path, monkeypatch, capsys):
    _write(root / "m7.py", "def f(a): ...\n")
    monkeypatch.setattr(sys, "argv", ["pysym.py", "m7.f"])
    runpy.run_path(pysym.__file__, run_name="__main__")
    assert "def f(a)" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["pysym.py"])
    with pytest.raises(SystemExit, match="usage:"):
        runpy.run_path(pysym.__file__, run_name="__main__")
