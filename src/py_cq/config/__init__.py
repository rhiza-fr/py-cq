"""User config loader."""

import re
import tomllib
from pathlib import Path

# Characters allowed in a declared exclude that cq treats as a plain path.
_PLAIN_PATH = re.compile(r"[\w.\-/]+")
# Regex syntax around the path alternatives in black's exclude settings.
_REGEX_NOISE = re.compile(r"\(\?[a-z]+\)|[()^$]|\\(?=\.)")

# Parsed pyproject.toml per path, with the (size, mtime) it was parsed at.
_pyproject_cache: dict[Path, tuple[tuple[int, int], dict]] = {}


def load_pyproject(project_root: Path) -> dict:
    """Return the parsed pyproject.toml in *project_root*, or {} if missing or invalid.

    Every tool reads it several times per run, so each version of the file is
    parsed once: the cache is keyed on size and mtime. Callers must not mutate
    the result.
    """
    path = project_root / "pyproject.toml"
    try:
        st = path.stat()
    except OSError:
        return {}
    sig = (st.st_size, st.st_mtime_ns)
    hit = _pyproject_cache.get(path)
    if hit is not None and hit[0] == sig:
        return hit[1]
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    _pyproject_cache[path] = (sig, data)
    return data


def load_user_config(project_path: Path) -> dict:
    """Read [tool.cq] from pyproject.toml at project_path, if present.

    Args:
        project_path: Path to the project directory or a .py file.

    Returns:
        The contents of [tool.cq] as a plain dict, or {} if absent.
    """
    toml_path = (
        project_path.parent / "pyproject.toml"
        if project_path.is_file()
        else project_path / "pyproject.toml"
    )
    if not toml_path.exists():
        return {}
    with toml_path.open("rb") as f:
        data = tomllib.load(f)
    return data.get("tool", {}).get("cq", {})


def load_declared_excludes(project_root: Path) -> list[str]:
    """Return paths the project excludes from its own linting and formatting.

    Reads ``exclude``/``extend-exclude`` from ``[tool.ruff]`` and
    ``[tool.ruff.lint]``, and the ``exclude``/``extend-exclude``/``force-exclude``
    regexes from ``[tool.black]``. Only entries that are plain paths existing
    under *project_root* are kept, so globs and regex tricks are ignored rather
    than guessed at. mypy excludes are not used: projects list real modules
    there for type-checking reasons only.

    Returns:
        Sorted project-relative POSIX paths, without trailing slashes.
    """
    tool = load_pyproject(project_root).get("tool", {})
    ruff = tool.get("ruff", {})
    black = tool.get("black", {})
    candidates: list[str] = []
    for table in (ruff, ruff.get("lint", {})):
        for key in ("exclude", "extend-exclude"):
            value = table.get(key, [])
            if isinstance(value, list):
                candidates += [v for v in value if isinstance(v, str)]
    for key in ("exclude", "extend-exclude", "force-exclude"):
        value = black.get(key, "")
        if isinstance(value, str):
            lines = (line.split("#", 1)[0] for line in value.splitlines())
            candidates += (
                _REGEX_NOISE.sub("", "\n".join(lines)).replace("|", "\n").split()
            )
    found = set()
    for candidate in candidates:
        rel = candidate.strip().strip("/")
        if rel in ("", ".") or not _PLAIN_PATH.fullmatch(rel) or ".." in rel:
            continue
        if (project_root / rel).exists():
            found.add(rel)
    return sorted(found)
