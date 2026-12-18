"""CQ.is_fixed must agree with check_llm_json on the same scope and config."""

from pathlib import Path

import pytest

from py_cq import CQ
from py_cq.localtypes import RawResult, ToolResult


def _tr(tool: str, root: Path, metrics: dict, details: dict) -> ToolResult:
    return ToolResult(
        metrics=metrics,
        details=details,
        raw=RawResult(tool_name=tool, project_path=root.as_posix()),
        project_path=root.as_posix(),
    )


@pytest.fixture
def fake_run(monkeypatch):
    """Replace run_tools in py_cq.api; returns (set_results, calls)."""
    results: dict[str, ToolResult] = {}
    calls: list[dict] = []

    def run_tools(tool_configs, path, max_workers=0, **kwargs):
        configs = list(tool_configs)
        calls.append({"path": path, "configs": configs, **kwargs})
        return [results[tc.name] for tc in configs if tc.name in results]

    monkeypatch.setattr("py_cq.api.run_tools", run_tools)
    return results, calls


def _project(tmp_path: Path, cq_toml: str = "") -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0"\n' + cq_toml, encoding="utf-8"
    )
    return tmp_path


def _radon(root: Path, mean: float = 0.958) -> ToolResult:
    # Mean simplicity 0.958: passes the built-in 0.6 warning, fails 0.97.
    return _tr(
        "radon-cc",
        root,
        {"simplicity": mean},
        {
            f"{root.as_posix()}/src/a.py": {"ok": {"simplicity": 0.999, "rank": "A"}},
            f"{root.as_posix()}/src/pricing.py": {
                "price": {"simplicity": 0.63, "rank": "D"}
            },
        },
    )


def test_file_fingerprint_uses_project_thresholds(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path, "[tool.cq.thresholds.radon-cc]\nwarning = 0.97\n")
    results["radon-cc"] = _radon(root)
    cq = CQ(root, only=["radon-cc"])
    issue = cq.check_llm_json()
    assert issue["id"] == f"radon-cc::{root.resolve().as_posix()}::src/pricing.py"
    assert cq.is_fixed(issue["id"]) is False


def test_file_fingerprint_fixed_once_tool_passes(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path, "[tool.cq.thresholds.radon-cc]\nwarning = 0.97\n")
    results["radon-cc"] = _radon(root)
    cq = CQ(root, only=["radon-cc"])
    fp = cq.check_llm_json()["id"]
    results["radon-cc"] = _tr("radon-cc", root, {"simplicity": 0.99}, {})
    assert cq.check_llm_json()["id"] is None
    assert cq.is_fixed(fp) is True


def test_file_fingerprint_reported_under_min_severity_all(tmp_path, fake_run):
    """A file issue found only with min_severity="all" stays unfixed at that severity."""
    results, _ = fake_run
    root = _project(tmp_path)  # built-in radon-cc warning 0.6: 0.958 passes
    results["radon-cc"] = _radon(root)
    cq = CQ(root, only=["radon-cc"])
    assert cq.check_llm_json()["id"] is None
    fp = cq.check_llm_json(min_severity="all")["id"]
    assert fp == f"radon-cc::{root.resolve().as_posix()}::src/pricing.py"
    assert cq.is_fixed(fp) is True  # not reportable at the default severity
    assert cq.is_fixed(fp, min_severity="all") is False
    results["radon-cc"] = _tr("radon-cc", root, {"simplicity": 1.0}, {})
    assert cq.is_fixed(fp, min_severity="all") is True


def test_line_fingerprint_of_project_only_tool_rechecks_project(tmp_path, fake_run):
    """A skip_for_file tool (coverage) can't re-check one file: it would read as fixed."""
    results, calls = fake_run
    root = _project(tmp_path)
    results["coverage"] = _tr("coverage", root, {"coverage": 0.8}, {})
    cq = CQ(root, only=["coverage"])
    fp = f"coverage::{root.resolve().as_posix()}::src/m.py::h5a4899e7::helper"
    cq.is_fixed(fp, min_severity="all")
    assert calls[-1]["path"] == str(root)


def test_project_thresholds_apply_when_cq_built_elsewhere(tmp_path, fake_run):
    """The CLI builds CQ('.'): the fingerprint's project config must still apply."""
    results, _ = fake_run
    (tmp_path / "proj").mkdir()
    root = _project(
        tmp_path / "proj", "[tool.cq.thresholds.radon-cc]\nwarning = 0.97\n"
    )
    results["radon-cc"] = _radon(root)
    fp = CQ(root, only=["radon-cc"]).check_llm_json()["id"]
    other = tmp_path / "other"
    other.mkdir()
    assert CQ(other).is_fixed(fp) is False


def test_is_fixed_uses_configured_excludes(tmp_path, fake_run):
    results, calls = fake_run
    root = _project(
        tmp_path,
        '[tool.cq]\nexclude = ["vendor"]\n[tool.cq.thresholds.radon-cc]\nwarning = 0.97\n',
    )
    results["radon-cc"] = _radon(root)
    cq = CQ(root, only=["radon-cc"])
    fp = cq.check_llm_json()["id"]
    calls.clear()
    cq.is_fixed(fp)
    assert calls[-1]["excludes"] == ["vendor"]


def test_pytest_fingerprint_fixed_when_only_other_file_fails(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path)
    r = root.as_posix()
    results["pytest"] = _tr(
        "pytest",
        root,
        {"pass_rate": 0.5},
        {
            f"{r}/tests/test_a.py": {"t1": "FAILED"},
            f"{r}/tests/test_b.py": {"t2": "PASSED"},
        },
    )
    cq = CQ(root, only=["pytest"])
    fp = cq.check_llm_json()["id"]
    assert fp == f"pytest::{root.resolve().as_posix()}::tests/test_a.py::::t1"
    assert cq.is_fixed(fp) is False
    results["pytest"] = _tr(
        "pytest",
        root,
        {"pass_rate": 0.5},
        {
            f"{r}/tests/test_a.py": {"t1": "PASSED"},
            f"{r}/tests/test_b.py": {"t2": "FAILED"},
        },
    )
    assert cq.check_llm_json()["id"] != fp
    assert cq.is_fixed(fp) is True


def test_line_fingerprint_still_present_and_fixed(tmp_path, fake_run):
    results, calls = fake_run
    root = _project(tmp_path)
    src = root / "m.py"
    src.write_text("import os\n", encoding="utf-8")
    issue = {"line": 1, "code": "F401", "message": "unused"}
    results["ruff"] = _tr("ruff", root, {"lint": 0.1}, {"m.py": [issue]})
    cq = CQ(root, only=["ruff"])
    fp = cq.check_llm_json()["id"]
    assert fp.startswith(f"ruff::{root.resolve().as_posix()}::m.py::h")
    assert fp.endswith("::F401")
    assert cq.is_fixed(fp) is False
    assert Path(calls[-1]["path"]).resolve() == src.resolve()  # fast single-file path
    results["ruff"] = _tr("ruff", root, {"lint": 1.0}, {})
    assert cq.is_fixed(fp) is True


def test_user_defined_tool_fingerprint(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(
        tmp_path,
        "[tool.cq.tools.todo]\n"
        'command = "echo"\nparser = "RegexCountParser"\norder = 20\n'
        "warning_threshold = 0.9\nerror_threshold = 0.5\n",
    )
    results["todo"] = _tr(
        "todo", root, {"score": 0.4}, {f"{root.as_posix()}/m.py": {"count": 3}}
    )
    cq = CQ(root, only=["todo"])
    fp = cq.check_llm_json()["id"]
    assert fp.startswith("todo::")
    assert cq.is_fixed(fp) is False


def test_file_scoped_cq_rechecks_the_same_file(tmp_path, fake_run):
    results, calls = fake_run
    root = _project(tmp_path)
    target = root / "src" / "pricing.py"
    target.parent.mkdir()
    target.write_text("def price():\n    pass\n", encoding="utf-8")
    results["radon-cc"] = _radon(root, mean=0.5)
    cq = CQ(target, only=["radon-cc"])
    fp = cq.check_llm_json()["id"]
    calls.clear()
    assert cq.is_fixed(fp) is False
    assert Path(calls[-1]["path"]).resolve() == target.resolve()


def test_pytest_test_fingerprint_tracks_one_test(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path)
    r = root.as_posix()
    results["pytest"] = _tr(
        "pytest",
        root,
        {"pass_rate": 0.0},
        {f"{r}/tests/test_a.py": {"t1": "FAILED", "t2": "FAILED"}},
    )
    cq = CQ(root, only=["pytest"])
    ids = cq.check_llm_json(limit=5)["ids"]
    base = f"pytest::{root.resolve().as_posix()}::tests/test_a.py"
    assert ids == [f"{base}::::t1", f"{base}::::t2"]
    results["pytest"] = _tr(
        "pytest",
        root,
        {"pass_rate": 0.5},
        {f"{r}/tests/test_a.py": {"t1": "PASSED", "t2": "FAILED"}},
    )
    assert cq.is_fixed(ids[0]) is True
    assert cq.is_fixed(ids[1]) is False
    assert cq.is_fixed(base) is False  # file-level: t2 still fails


def _ruff(root: Path, line: int) -> ToolResult:
    issue = {"line": line, "code": "F401", "message": "unused"}
    return _tr("ruff", root, {"lint": 0.1}, {"m.py": [issue]})


def test_line_fingerprint_survives_line_shift(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path)
    src = root / "m.py"
    src.write_text("import os\n", encoding="utf-8")
    results["ruff"] = _ruff(root, 1)
    cq = CQ(root, only=["ruff"])
    fp = cq.check_llm_json()["id"]
    src.write_text("import sys\nimport os\n", encoding="utf-8")
    results["ruff"] = _ruff(root, 2)
    assert cq.is_fixed(fp) is False
    assert cq.check_llm_json()["id"] == fp


def test_line_fingerprint_fixed_when_flagged_line_changes(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path)
    src = root / "m.py"
    src.write_text("import os\n", encoding="utf-8")
    results["ruff"] = _ruff(root, 1)
    cq = CQ(root, only=["ruff"])
    fp = cq.check_llm_json()["id"]
    src.write_text("import sys\n", encoding="utf-8")  # a different unused import
    assert cq.is_fixed(fp) is True


def test_line_fingerprint_ignores_form_feeds_when_counting_lines(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path)
    src = root / "m.py"
    src.write_text("x = 1\n\f\nimport os\n", encoding="utf-8")
    results["ruff"] = _ruff(root, 3)  # linters count the form feed as line 2 only
    cq = CQ(root, only=["ruff"])
    fp = cq.check_llm_json()["id"]
    src.write_text("import os\n", encoding="utf-8")
    results["ruff"] = _ruff(root, 1)
    assert cq.check_llm_json()["id"] == fp


def test_legacy_line_number_fingerprint_still_accepted(tmp_path, fake_run):
    results, _ = fake_run
    root = _project(tmp_path)
    (root / "m.py").write_text("import os\n", encoding="utf-8")
    results["ruff"] = _ruff(root, 1)
    cq = CQ(root, only=["ruff"])
    legacy = f"ruff::{root.resolve().as_posix()}::m.py::1::F401"
    assert cq.is_fixed(legacy) is False
    assert cq.check_llm_json(silence=[legacy])["id"] is None
    results["ruff"] = _tr("ruff", root, {"lint": 1.0}, {})
    assert cq.is_fixed(legacy) is True
