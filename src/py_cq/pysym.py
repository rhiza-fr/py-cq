"""Look up a Python symbol by its dotted import path in the current environment, without importing it.

Run with the target project's interpreter so its installed packages, including editable
and path dependencies outside the project, are what gets searched:

    .venv/Scripts/python -I pysym.py coreloop.AgentHooks.on_before_tool

Prints where the symbol is defined, its signature, docstring, the exceptions its body
raises, and its source when short. For a class: its bases and member signatures.
Follows re-exports (`from .hooks import AgentHooks` in a package `__init__`) and base
classes. Signatures come from a stub (`.pyi` beside the module, or a `<pkg>-stubs`
package) when there is one, since type checkers read those; @overload variants are all
shown. Compiled and built-in modules count as present: their stub when they have one,
else "compiled, no source". Standard library only: this file runs inside other projects'
environments.

With --params or --lookup it reads {"path": [...], "symbols": [...]} as JSON on stdin
and prints, per symbol, its parameter names (null when not a function found here) or
its lookup text. cq's vulture parser uses --params to recognise parameters an override
must accept; its ty messages use --lookup to say why an import fails.
"""

import ast
import difflib
import io
import json
import pkgutil
import sys
from collections.abc import Callable
from importlib.machinery import PathFinder
from pathlib import Path

MAX_SOURCE_LINES = 40
# `type X = ...` statements; ast.TypeAlias is new in 3.12 and the target may be older.
_TYPE_ALIAS = getattr(ast, "TypeAlias", ())


class Module:
    """Where module *name* lives: its source, its stub, a compiled file, or a namespace dir."""

    def __init__(
        self,
        source: Path | None = None,
        stub: Path | None = None,
        compiled: str = "",
        namespace: Path | None = None,
    ):
        """Record what was found; an absent kind stays None or empty."""
        self.source, self.stub, self.compiled, self.namespace = (
            source,
            stub,
            compiled,
            namespace,
        )

    @property
    def file(self) -> Path | None:
        """What to read for signatures: the stub when there is one, else the source."""
        return self.stub or self.source


def _stub_package(parts: list[str]) -> Path | None:
    """Stub of module *parts* in a `<top>-stubs` package on sys.path (PEP 561)."""
    for entry in sys.path:
        root = Path(entry or ".", f"{parts[0]}-stubs")
        if not root.is_dir():
            continue
        target = root.joinpath(*parts[1:])
        for candidate in (
            target / "__init__.pyi",
            target.with_suffix(".pyi") if parts[1:] else None,
        ):
            if candidate and candidate.is_file():
                return candidate
    return None


def _stub_beside(origin: str, last: str) -> Path | None:
    """A `.pyi` next to the module file *origin* (also for compiled `.pyd`/`.so` modules)."""
    path = Path(origin)
    stub = path.parent / (
        "__init__.pyi" if path.name.startswith("__init__.") else f"{last}.pyi"
    )
    return stub if stub.is_file() else None


def find_module(name: str) -> Module | None:
    """Where module *name* is, found on sys.path without importing anything."""
    parts = name.split(".")
    if name in sys.builtin_module_names:
        return Module(stub=_stub_package(parts), compiled="built-in")
    path: list[str] | None = None
    spec = None
    for i in range(len(parts)):
        spec = PathFinder.find_spec(".".join(parts[: i + 1]), path)
        if spec is None:
            stub = _stub_package(parts)  # stub-only: type checkers still resolve it
            return Module(stub=stub) if stub else None
        path = list(spec.submodule_search_locations or [])
    assert spec is not None
    origin = spec.origin or ""
    if not Path(origin).is_file():
        if spec.submodule_search_locations:  # namespace package
            return Module(
                stub=_stub_package(parts),
                namespace=Path(next(iter(spec.submodule_search_locations))),
            )
        return Module(stub=_stub_package(parts), compiled=origin or "no file")
    stub = _stub_package(parts) or _stub_beside(origin, parts[-1])
    if origin.endswith(".py"):
        return Module(source=Path(origin), stub=stub)
    return Module(stub=stub, compiled=origin)


def parse(path: Path) -> ast.Module:
    """Parse the file at *path*, replacing undecodable bytes."""
    return ast.parse(
        path.read_text(encoding="utf-8", errors="replace"), filename=str(path)
    )


def _package(module: str, path: Path) -> str:
    """The package *module* (at *path*) belongs to: itself when it is an __init__."""
    return module if path.name == "__init__.py" else module.rpartition(".")[0]


def _absolute(module: str, path: Path, node: ast.ImportFrom) -> str:
    """The absolute module a (possibly relative) from-import in *module* reads from."""
    if not node.level:
        return node.module or ""
    base = _package(module, path).split(".")
    base = base[: len(base) - (node.level - 1)] if node.level > 1 else base
    return ".".join([*base, node.module] if node.module else base)


def _defined(body: list[ast.stmt]) -> dict[str, ast.stmt]:
    """Names bound at this level of *body*: defs, classes, assignments, imports (later wins)."""
    names: dict[str, ast.stmt] = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] = node
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    names[t.id] = node
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names[node.target.id] = node
        elif isinstance(node, _TYPE_ALIAS) and isinstance(
            node.name, ast.Name
        ):  # type X = ...
            names[node.name.id] = node
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name != "*":
                    names[alias.asname or alias.name.split(".")[0]] = node
        elif isinstance(
            node, (ast.If, ast.Try)
        ):  # TYPE_CHECKING blocks, optional imports
            for block in (
                node.body,
                getattr(node, "orelse", []),
                getattr(node, "finalbody", []),
            ):
                names.update(
                    {k: v for k, v in _defined(block).items() if k not in names}
                )
    return names


def _level(body: list[ast.stmt]) -> list[ast.stmt]:
    """Statements bound at this level of *body*, including inside if/try blocks."""
    out: list[ast.stmt] = []
    for node in body:
        out.append(node)
        if isinstance(node, (ast.If, ast.Try)):
            for block in (node.body, node.orelse, getattr(node, "finalbody", [])):
                out += _level(block)
    return out


def _variants(body: list[ast.stmt], node: ast.stmt) -> list[ast.stmt]:
    """All defs of *node*'s function name in *body*: its @overload variants, then the implementation."""
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return [node]
    return [
        n
        for n in _level(body)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == node.name
    ]


class Found:
    """A symbol found: its module, file, AST node, name, owning class and @overload variants."""

    def __init__(
        self,
        module: str,
        path: Path | None,
        node: ast.stmt | ast.Module | None,
        name: str = "",
        owner: str = "",
        variants: list[ast.stmt] | None = None,
        compiled: str = "",
    ):
        """Record where the symbol was found."""
        self.module, self.path, self.node, self.name, self.owner = (
            module,
            path,
            node,
            name,
            owner,
        )
        self.variants = variants or ([node] if isinstance(node, ast.stmt) else [])
        self.compiled = compiled


def lookup_in_module(
    module: str, chain: list[str], seen: set[str] | None = None
) -> Found | str:
    """Find *chain* (attribute names) inside *module*, following imports and base classes."""
    seen = seen if seen is not None else set()
    key = module + ":" + ".".join(chain)
    if key in seen:
        return f"import cycle at {key}"
    seen.add(key)
    mod = find_module(module)
    if mod is None:
        return f"module {module!r} not found in this environment"
    path = mod.file
    if path is None and mod.namespace:
        if not chain:
            return f"{module} is a namespace package at {mod.namespace}"
        return lookup_in_module(f"{module}.{chain[0]}", chain[1:], seen)
    if path is None:  # compiled, no stub: present, but nothing to read
        return Found(module, None, None, ".".join(chain), compiled=mod.compiled)
    tree = parse(path)
    if not chain:
        return Found(module, path, tree)
    names = _defined(tree.body)
    node = names.get(chain[0])
    if node is None:
        for star in (
            n
            for n in tree.body
            if isinstance(n, ast.ImportFrom) and n.names[0].name == "*"
        ):
            hit = lookup_in_module(_absolute(module, path, star), chain, seen)
            if isinstance(hit, Found):
                return hit
        if find_module(f"{module}.{chain[0]}"):
            return lookup_in_module(f"{module}.{chain[0]}", chain[1:], seen)
        submodules = (
            [m.name for m in pkgutil.iter_modules([str(path.parent)])]
            if path.stem == "__init__"
            else []
        )
        close = difflib.get_close_matches(
            chain[0],
            [n for n in [*names, *submodules] if not n.startswith("_")],
            n=5,
        )
        return f"no {chain[0]!r} in {module} ({path})" + (
            f"; close: {', '.join(close)}" if close else ""
        )
    if isinstance(node, ast.ImportFrom):
        src = _absolute(module, path, node)
        alias = next(a for a in node.names if (a.asname or a.name) == chain[0])
        if find_module(f"{src}.{alias.name}"):
            return lookup_in_module(f"{src}.{alias.name}", chain[1:], seen)
        return lookup_in_module(src, [alias.name, *chain[1:]], seen)
    if isinstance(node, ast.Import):
        alias = next(
            a for a in node.names if (a.asname or a.name.split(".")[0]) == chain[0]
        )
        return lookup_in_module(
            alias.name if alias.asname else chain[0], chain[1:], seen
        )
    found = Found(module, path, node, chain[0], variants=_variants(tree.body, node))
    for i, attr in enumerate(chain[1:], 1):
        if not isinstance(found.node, ast.ClassDef):
            return f"{'.'.join(chain[:i])} in {module} is not a class; cannot look up {attr!r}"
        hit = _member(found, attr, seen)
        if isinstance(hit, str):
            return hit
        found = hit
    return found


def _member(cls: Found, attr: str, seen: set[str]) -> Found | str:
    """*attr* on class *cls*, or on its bases in order."""
    assert isinstance(cls.node, ast.ClassDef)
    node = _defined(cls.node.body).get(attr)
    if node is not None:
        return Found(
            cls.module,
            cls.path,
            node,
            attr,
            owner=cls.node.name,
            variants=_variants(cls.node.body, node),
        )
    for base in cls.node.bases:
        dotted = _dotted(base)
        if not dotted or dotted in ("object", "Protocol", "Generic"):
            continue
        head, *rest = dotted.split(".")
        hit = lookup_in_module(cls.module, [head, *rest, attr], seen)
        if isinstance(hit, Found):
            return hit
    return f"no {attr!r} on {cls.node.name} or its bases ({cls.path})"


def _dotted(node: ast.expr) -> str:
    """The dotted name of a base-class or raise expression, or "" when it is not a plain name."""
    if isinstance(node, ast.Subscript):  # Generic[T], Base[int]
        node = node.value
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _dotted(node.value)
        return f"{inner}.{node.attr}" if inner else ""
    return ""


def signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """The def line of *node*, with its decorators."""
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    decorators = "".join(f"@{ast.unparse(d)}\n" for d in node.decorator_list)
    return f"{decorators}{prefix} {node.name}({ast.unparse(node.args)}){ret}"


def raises(node: ast.AST) -> list[str]:
    """Exception names raised in *node*'s own body (not in nested defs), in order."""
    found: list[str] = []

    def visit(n: ast.AST) -> None:
        """Collect raises below *n*, skipping nested scopes."""
        for child in ast.iter_child_nodes(n):
            if isinstance(
                child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
            ):
                continue
            if isinstance(child, ast.Raise) and child.exc is not None:
                exc = child.exc.func if isinstance(child.exc, ast.Call) else child.exc
                name = _dotted(exc) or ast.unparse(exc)
                if name not in found:
                    found.append(name)
            elif isinstance(child, ast.Raise):
                found.append("(re-raise)") if "(re-raise)" not in found else None
            visit(child)

    visit(node)
    return found


def _source(path: Path, node: ast.stmt) -> list[str]:
    """Source lines of *node* in *path*, from its first decorator."""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    start = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))])
    return lines[start - 1 : node.end_lineno]


def _implementation(
    found: Found,
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, Path] | None:
    """The function's runtime def and its file: the last variant, or for a stub the def in the module's source."""
    assert found.path is not None
    if found.path.suffix != ".pyi":
        impl = found.variants[-1]
        assert isinstance(impl, (ast.FunctionDef, ast.AsyncFunctionDef))
        return impl, found.path
    mod = find_module(found.module)
    if mod is None or mod.source is None:
        return None
    body = parse(mod.source).body
    if found.owner:
        cls = _defined(body).get(found.owner)
        if not isinstance(cls, ast.ClassDef):
            return None
        body = cls.body
    node = _defined(body).get(found.name)
    return (
        (node, mod.source)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        else None
    )


def describe(found: Found) -> str:
    """Human-readable account of *found*: location, signatures, raises, source or members."""
    node, out = found.node, []
    if node is None or found.path is None:
        dotted = ".".join(filter(None, [found.module, found.name]))
        return f"{dotted}  ({found.compiled}): compiled, no source or stub"
    where = f"{found.path}:{getattr(node, 'lineno', 1)}"
    if isinstance(node, ast.Module):
        out.append(f"module {found.module}  ({found.path})")
        doc = ast.get_docstring(node)
        if doc:
            out.append(doc.split("\n\n")[0])
        public = [k for k in _defined(node.body) if not k.startswith("_")]
        out.append("names: " + ", ".join(public))
        return "\n".join(out)
    owner = f"{found.owner}." if found.owner else ""
    out.append(f"{found.module}.{owner}{found.name}  ({where})")
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        out += [
            signature(v)
            for v in found.variants
            if isinstance(v, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        impl = _implementation(found)
        if impl is None:  # stub only
            if doc := ast.get_docstring(node):
                out.append('"""' + doc + '"""')
            return "\n".join(out)
        fn, path = impl
        exc = raises(fn)
        out.append("raises: " + (", ".join(exc) if exc else "nothing directly"))
        body = _source(path, fn)
        label = "source:" if path == found.path else f"source ({path}:{fn.lineno}):"
        if len(body) <= MAX_SOURCE_LINES:
            out += [label, *body]
        elif doc := ast.get_docstring(fn) or ast.get_docstring(node):
            out.append('"""' + doc + '"""')
    elif isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in [*node.bases, *node.keywords])
        out.append(f"class {node.name}({bases})" if bases else f"class {node.name}")
        doc = ast.get_docstring(node)
        if doc:
            out.append('"""' + doc + '"""')
        for member in node.body:
            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)):
                out.append("  " + signature(member).replace("\n", "\n  "))
            elif isinstance(member, (ast.AnnAssign, ast.Assign)):
                out.append("  " + ast.unparse(member))
    else:
        out += _source(found.path, node)
    return "\n".join(out)


def _resolve(dotted: str) -> Found | str:
    """Find *dotted*: the longest prefix that is a module, then attributes inside it."""
    parts = dotted.strip().split(".")
    for cut in range(len(parts), 0, -1):
        module = ".".join(parts[:cut])
        if find_module(module):
            return lookup_in_module(module, parts[cut:])
    tops = {m.name for m in pkgutil.iter_modules()} | set(sys.builtin_module_names)
    close = difflib.get_close_matches(
        parts[0], [t for t in tops if not t.startswith("_")], n=5
    )
    return f"no module {parts[0]!r} in this environment ({sys.executable})" + (
        f"; close: {', '.join(close)}" if close else ""
    )


def lookup(dotted: str) -> str:
    """Describe *dotted*: where it is defined, its signature, docstring and source."""
    hit = _resolve(dotted)
    return describe(hit) if isinstance(hit, Found) else f"Error: {hit}"


def params(dotted: str) -> list[str] | None:
    """Parameter names of the function *dotted*, across its @overload variants; None if it is not one."""
    hit = _resolve(dotted)
    if not isinstance(hit, Found):
        return None
    names: list[str] = []
    for fn in hit.variants:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = fn.args
            names += [
                x.arg
                for x in [
                    *a.posonlyargs,
                    *a.args,
                    *a.kwonlyargs,
                    *filter(None, [a.vararg, a.kwarg]),
                ]
            ]
    return list(dict.fromkeys(names)) or None


def _batch(request: dict, fn: Callable[[str], object]) -> dict[str, object]:
    """*fn* for each of request["symbols"], with request["path"] appended to sys.path; None on failure."""
    sys.path += request.get("path", [])
    out: dict[str, object] = {}
    for symbol in request.get("symbols", []):
        try:
            out[symbol] = fn(symbol)
        except (OSError, SyntaxError, ValueError, RecursionError):
            out[symbol] = None
    return out


_MODES: dict[str, Callable[[str], object]] = {"--params": params, "--lookup": lookup}


if __name__ == "__main__":
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) == 2 and sys.argv[1] in _MODES:
        # JSON {"path": [...], "symbols": [...]} on stdin
        print(json.dumps(_batch(json.load(sys.stdin), _MODES[sys.argv[1]])))
    elif len(sys.argv) == 2:
        print(lookup(sys.argv[1]))
    else:
        sys.exit(
            "usage: python -I pysym.py package.module.Name.attr | --params|--lookup < request.json"
        )
