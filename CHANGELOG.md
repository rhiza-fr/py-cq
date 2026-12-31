# Changelog

## [Unreleased]

## [0.6.1] - 2026-12-31

### Added

- `[tool.cq.excludes]` in `pyproject.toml` excludes paths from one tool, for example `radon-mi = ["tests/test_scenarios.py"]`. The paths are added to `exclude`, which still applies to every tool.

### Fixed

- `compile` no longer scores 0.0 when `compileall` could not write a `.pyc` file, for example because another process had it open on Windows (`PermissionError: [WinError 5]`). The source had compiled, and the false failure stayed in the cache.
- `pytest` no longer reports a passing test as failed when its parameter id contains a status word, for example `test_x[result: FAILED. 1 passed]`.

## [0.6.0] - 2026-12-29

**Breaking:** `-o llm-json` and `CQ.check_llm_json` have a new output shape, see Changed.

### Fixed

- `radon-mi` issues now have one fingerprint per file (`radon-mi::<project>::<file>`). Every file shared the bare id `radon-mi`, so `--silence` hid all of them and `cq is-fixed` could not check one file. The bare id is still accepted and still covers every file.
- `compile` errors are one issue per file, with the file in the fingerprint (`compile::<project>::src/foo.py`). All broken files shared one id ending in `failed_files`, and only the first was shown whatever the `--limit`. The old id is still accepted and still covers every file.
- Identical flagged lines in one file, such as two `except Exception:`, no longer share a fingerprint. Repeated lines get the enclosing function in the line field (`h64669cdd@Parser.run`), and a number for repeats within one function (`h64669cdd@Parser.run#2`). `cq is-fixed` treats repeats within one function as fixed only once none of them is reported. Lines flagged once keep their fingerprint, and a 0.5.1 fingerprint still covers every repeat.
- `cq check -o llm` and `-o llm-json` go on to later tools when `--silence` hides every issue of the first failing one, as `CQ.check_llm_json` already did. They stopped there and reported no issues.
- `--silence` (and `silence` on `CQ.check_llm_json`) accepts a file (`src/foo.py`) or a location (`src/foo.py:42:E501`), as the README and `--help` said. Only full fingerprints matched.
- `cq check -o llm --silence` accepts fingerprints from `-o llm-json`. It compared them without the project path, so they never matched.

### Changed

- **`-o llm-json` now prints JSON Lines**: one object per issue with `id`, `tool`, `file`, `line`, `code`, `title` and `message`, and nothing when there are no issues. `file`, `line` and `code` are `null` when the tool doesn't report them. It printed a single object whose `message` joined the text of every issue, so with `--limit` above 1 the issues could not be told apart. `ids` and `project` are gone from the CLI output (the project path is part of `id`). `message` covers only its own issue, so it no longer lists the failing tests that `--limit` left out; `-o llm` still does.
- **`CQ.check_llm_json` now returns a list of dicts**, one per issue, with the same keys as `-o llm-json`, and `[]` when there are no issues. It returned one dict, with `id` set to `None` when clean. Replace `issue["id"] is None` with `not issues`, and `issue` with `issues[0]`.

## [0.5.1] - 2026-12-18

### Fixed

- `cq is-fixed` no longer reports FIXED for a coverage fingerprint of a function (`coverage::<project>::<file>::h…::<function>`) that is still uncovered. It re-ran coverage on that one file, which runs no tests, so the function looked covered. Tools that only run on a whole project (pytest, coverage) are now re-checked on the project.
- `ty` import errors for a module that the project declares as an extra or dependency group, but that is not installed, now tell the LLM to run `uv sync --extra <name>` (or `--group <name>`). The hint told it to add the module to the project's dependencies, which would move an optional extra into the main dependencies. The `cq check` table also prints a note under the table when this happens, so a low `ty` score caused by uninstalled extras is explained.
- Cached results are now invalidated when packages are installed into or removed from the target's `.venv`. `uv sync --all-extras` changes neither `pyproject.toml` nor `uv.lock`, so cq kept replaying tool output from before the sync until `--clear-cache`.
- `-o llm` and `-o llm-json` report each failing pytest test as its own issue. A test file counted as one issue that detailed only its first failure, so `--limit 5` still showed one failure and the rest went unseen. When `--limit` cuts failing tests, the message now lists the ones not shown. Tests that error in a fixture are reported as `ERROR` with their output instead of a 30-line tail.
- `cq is-fixed` no longer reports FIXED when lines are inserted or removed above an issue. Fingerprints held the line number, so any shift made the issue look gone. The `line` field is now `h` plus a hash of the flagged line's text (`ruff::<project>::src/core.py::h3f2a91c0::F401`). Editing the flagged line itself gives any remaining issue on it a new fingerprint. Line-number fingerprints from earlier versions are still accepted by `cq is-fixed` and `--silence`.
- A failing pytest test now has its own fingerprint, `pytest::<project>::<file>::::<test>`, so `cq is-fixed` tracks one test. It reports FIXED once that test passes; a file-level fingerprint (`pytest::<project>::<file>`) still waits for every test in the file.

### Added

- `--min-severity error|warning|all` for `-o llm` and `-o llm-json` (and `min_severity` on `CQ.check_llm_json`) sets the lowest severity reported. The default `warning` keeps the current behaviour; `error` reports only tools below their `error_threshold`; `all` also reports tools that pass their `warning_threshold` but score below 1.0. With `--order phase`, early exit stops at the first phase with an issue at or above that severity. The exit code still depends only on `error_threshold`. `cq is-fixed --min-severity` (and `min_severity` on `CQ.is_fixed`) checks a fingerprint at the severity it was reported at; without it, a file-level issue found with `all` read as fixed straight away.
- `-o llm-json` and `CQ.check_llm_json` return `ids`, one fingerprint per issue shown. With `--limit` above 1, `id` covered only the first.

### Security

- cq now requires `diskcache>=5.6.4` (was `>=5.6.3`), which contains a security fix.

## [0.5.0] - 2026-12-10

### Fixed

- `-o llm` and `-o llm-json` now report the worst function for `radon-cc`, the worst file for `radon-mi` and the worst file or function for `radon-hal`. They took the first file in radon's output, so `radon-cc` could report a rank A helper as "too complex" while a rank D function went unreported. `radon-cc` no longer reports rank A functions at all.
- `CQ.is_fixed` (and `cq is-fixed`) now agrees with `check_llm_json`. It re-ran the tool with cq's built-in thresholds and no excludes, ignoring the project's `[tool.cq]` thresholds, excludes and user-defined tools, so a `radon-cc` issue under `warning = 0.97` read as fixed while still reported. It now uses the fingerprint project's config, re-checks the scope `check_llm_json` used for file- and project-level fingerprints, and reports a pytest-style file fingerprint as fixed once that file no longer fails, even when another file does.
- `vulture` no longer reports an unused method parameter that the base method also has, such as `record` in a `logging.Handler.emit` override or `call` in an override of a library hook. An override must accept it. Parameters of stub methods (body only `...`, `pass`, a docstring or `raise NotImplementedError`, as in abstract and Protocol methods) and of `@overload` variants are no longer reported either. Base classes from the project and from its installed libraries are resolved without importing them, with `pysym` (now part of cq) run under the target's `.venv` interpreter.
- `ty` import errors in `-o llm` now say why the import fails. cq looks the module up in the target's environment and reports whether it is missing (with similar module names) or present without that name or submodule (with similar names), or whether ty is searching a different environment. The hint also covers ty 1.x's `import-not-found` and `missing-module-member` rules. It had only matched `unresolved-import`, so ty 1.x import errors got no hint at all.
- `ty` call errors in `-o llm` (`invalid-argument-type`, `missing-argument`, `unknown-argument`, `too-many-positional-arguments`, `no-matching-overload`, `parameter-already-assigned`) now include ty's own notes on the callee: where it is defined, the parameter, and every overload, for library functions as well as the project's own. cq runs ty a second time with full output to get them, and only for the issue it reports.
- `compile` runs under the target project's Python and recompiles every file. It ran under cq's own interpreter, so syntax that is valid on the target's version (PEP 758 `except A, B:` on 3.14) was reported as a syntax error. It also counted only the files it recompiled, so the score depended on which `.pyc` files were fresh: the same commit could score 0.754, 0.778 or 0.059.
- A missing `kingfisher` is reported once per process instead of on every check, so callers that check repeatedly no longer log it about ten times a run.
- `-o llm` no longer crashes with `IndexError` when the source excerpt ends before the error line (a file shorter than the reported line, or a context count too small to reach it). The message is shown without source context.
- `uv-audit` explains vulnerable versions that `uv.lock` pins only for some environments, such as an old release kept for older Pythons because the fixed release dropped them. `uv lock --upgrade-package` cannot remove such a pin, so the message now points at `requires-python` instead.
- `vulture` now honours the project's `[tool.vulture] min_confidence`. cq passed `--min-confidence 60` on the command line, which overrides the project's setting, so changing it had no effect.

### Changed

- **cq now runs ruff 0.17** (`ruff>=0.17.4,<0.18`, was `<0.17`). ruff's rules and their defaults change between minor versions, so `ruff` and `ruff-format` scores can change without any change to your code.
- The `pytest` and `coverage` tools now share one test run instead of running the suite twice. Both run pytest under coverage with the same command, and `run_tool` runs identical commands once: the second tool waits for the first and reads its result from the cache. `--only pytest` therefore also pays coverage's overhead.
- `coverage` now measures pytest-xdist workers instead of forcing the tests into one process. With coverage 7.10 or later, the runner passes the current coverage settings to the workers (`COVERAGE_PROCESS_CONFIG`), and `coverage report` combines their data files. Older coverage versions still get `-n 0`. Together with the shared run, `cq check` on this repo drops from 38 s to about 26 s at the same 93% coverage.
- Cached runs of `cq check` take 0.12 s instead of 0.42 s on this repo. Bandit's scan targets are now computed only for commands that use them, and the parsed-result cache's digest of cq's source is computed once rather than in every worker thread. `uv` is looked up on PATH once per process, and each version of the target's `pyproject.toml` is parsed once instead of three or four times per tool.
- `pytest` now reads per-test results from pytest-xdist's verbose output (`[gw0] [ 5%] PASSED tests/...`). It used to fall back to the summary line, which lost the failing test's name and failure output.
- **`vulture` now runs at `--min-confidence 61` by default.** At 60 it reported every function, class, method and variable it could not see referenced by name, so hook overrides, plugin entry points and fixtures were false positives. The default now reports unused imports, unused arguments and unreachable code. Set `min_confidence = 60` under `[tool.vulture]` to get the old behaviour.
- Static analysers now skip paths the project excludes from its own `ruff` and `black` runs (plain existing paths only; mypy excludes are ignored). Opt-in per tool via `use_declared_excludes`; pytest, coverage, kingfisher and uv-audit do not use them. On black this removes 2,088 dead-code findings in `tests/data` and the radon-mi/bandit timeout on `profiling/`.
- `bandit` excludes: `--exclude` is single-valued, so only the last path applied, and quoted Windows paths never matched. bandit now gets one comma-separated list including its defaults. Nested excludes no longer drop a top-level directory with the same name, relative excludes resolve against the project root, and radon accepts excludes.
- `vulture` no longer reports names that frameworks call by convention: asv benchmark methods (`time_*`, `peakmem_*`, `track_*`, `param_names`), pytest test methods without an underscore, `pytestmark` and conftest hooks, unittest `setUp`/`tearDown`, alembic migration hooks and metadata, and Sphinx `conf.py` settings. The project's own `[tool.vulture] ignore_names` are appended, since the CLI flag replaces them.
- cq no longer leaves a `uv.lock` behind in a target project that had none. Tools that run through `uv run --directory` create one; cq now deletes it after the run, and keeps a lockfile the project already had.

## [0.4.2] - 2026-11-16

### Added

- GitHub Action (`action.yml`): `uses: rhiza-fr/py-cq@v0.4.2` runs cq as a CI gate. The job summary shows the score table and, on failure, up to `limit` issues (default 3) from the first failing tool. It installs `uv` when missing, installs Kingfisher by default, and works on Gitea Actions.
- pre-commit hook (`.pre-commit-hooks.yaml`), id `cq`: runs `cq check . -o llm` and blocks the commit when the gate fails.
- `llms.txt` describing the agent fix loop.

### Fixed

- The relative-path test in `test_llm_formatter.py` built the native path with a hardcoded backslash, which is only a separator on Windows, so CI failed on Linux. It now uses `os.sep`.
- `cq --help` and `cq check --help` say 14 tools, not 13.
- `ruff` F821 (undefined name) messages no longer repeat the enclosing function when the source context already shows all of it. The check compared the two code blocks as whole strings, and the context window almost always covers extra lines, so the function was shown twice.
- README: the Claude Code stop hook example now exits `2` and writes the fix prompt to stderr, which is what makes Claude receive it and keep working. The old example always exited `0`, so Claude never saw the prompt. The slash command example uses the `` !`cq check . -o llm` `` syntax, since `$(...)` is not expanded.

### Changed

- README restructured for first-time users: requirements (Python 3.12+, `uv`), a quick start with sample `-o llm` output, the `--limit`, `--silence` and `--order` flags, and `cq config` in place of a stale copy of the default `config.toml`.

## [0.4.1] - 2026-11-16

### Removed

- `radon-hal` metrics `file_smallness` and `functions_smallness`. Radon estimates bugs as volume / 3000, and the bug and volume limits had the same ratio (1 bug or 3000 volume per file, 0.2 bugs or 600 volume per function), so each was always equal to its `*_bug_free` partner. `file_bug_free` and `functions_bug_free` remain. The overall score does not change, since it averages each tool's metrics before averaging tools.

### Fixed

- Tools now run with the target project's root as their working directory. Before, they ran from wherever `cq` was started, so a tool that reads its configuration from the current directory used the wrong one. Running `cq check ../other` from another project made ruff take its Python target version from that other project's `requires-python`, which hid syntax errors that only exist on the target's older Python versions, and vulture ignored the target's `[tool.vulture]` settings. Cached results now include the working directory, so results from older runs are not reused.
- `vulture` no longer reports typed fields in a class body (`name: type` or `name: type = value`) as unused variables. Pydantic models, dataclasses, TypedDicts, NamedTuples and attrs classes read these fields through the class, never by name, so at `--min-confidence 60` every field of every model was reported. Untyped class attributes and typed variables outside a class body are still reported.
- `ruff` syntax errors (`invalid-syntax`) are reported. The parser only recognised rule codes such as `F401`, so syntax errors were dropped from both the score and the LLM output. They are now counted and come first in the LLM output, since other findings in a file that does not parse are unreliable.
- `compile` runs again. The `compileall` exclude pattern `.*venv|\.claude` was not quoted, so the shell read `|` as a pipe and `compileall` never ran: since 0.2.1 every project scored 1.0 on `compile` whatever its syntax errors. The pattern is now quoted. A `compileall` run that exits non-zero without reporting a file error now scores 0.0 and shows the tool's output, instead of passing.
- `pytest` counts tests inside classes. Result lines such as `tests/test_x.py::TestClass::test_y FAILED` did not match the parser, so every class-based test was dropped and a run with failing class tests could score 1.0. The LLM message finds the failure section (which pytest titles `TestClass.test_y`) and shows the method body.
- `pytest` no longer counts skipped tests (`SKIPPED`) or expected failures (`XFAIL`) as failures, so a green run with skipped tests scores 1.0 instead of failing the gate. An unexpected pass (`XPASS`) counts as a pass.
- `pytest` and `coverage` honour the project's `testpaths`. cq passed the target path to pytest explicitly, and pytest ignores `testpaths` when given a path, so it collected every test directory (for example benchmark suites that need other packages). The path is now omitted when the target is the project directory.
- `coverage` reports only files inside the target project. Editable path dependencies outside it were measured and reported too, which lowered the score and pointed the LLM at another repository. Files that are never imported are still not added at 0%.
- LLM messages show file paths relative to the project root. Most tools printed absolute paths (`D:/ai/proj/src/...`) when cq ran from outside the project.
- Long pytest assertion lines are shortened. pytest prints whole values in assertion lines and repeats them in `+  where` lines, so one failing string comparison could put several KB of the same text in the LLM message. Lines over about 400 characters keep their first 240 and last 120 characters.
- An issue reported on a decorator line now shows the decorated function in the code excerpt, instead of stopping before its `def`.
- `vulture` keeps the project's own `[tool.vulture]` settings. cq passed `--ignore-decorators` and `--exclude` on the command line, and vulture lets the command line replace the `ignore_decorators` and `exclude` lists in the project's config instead of adding to them. cq's framework decorators are now matched in the parser, and the project's `exclude` patterns are appended to cq's defaults.
- `vulture` reports fewer false positives. It no longer reports functions registered with `@*.template_filter`, `@*.context_processor`, `@tool` or `@*.tool`; mock setup attributes (`return_value`, `side_effect`, `__enter__`, `__exit__`); `mock_*` parameters added by `@patch`; pydantic's `model_config`; enum members, which are looked up by value; or the parameters of `__exit__` and `__aexit__`.
- `interrogate` skips a `test/` directory as well as `tests/`, and `skip_empty_init` treats an `__init__.py` that holds only comments as empty.
- `radon-hal` no longer scores files radon cannot parse. A syntax error set both Halstead metrics to 0.0 and the LLM message called it high estimated bug density. The file is now recorded with its error and left out of the scores, as `radon-mi` already did; `compile` and `ruff` report the syntax error.
- cq no longer prints `SyntaxWarning`s (such as invalid escape sequences) from the target project's source files.

## [0.4.0] - 2026-11-15

### Added

- Tool count is now 14: `kingfisher` and `uv-audit` take orders 5 and 6, and `pytest` through `ruff-format` move down two places (7 to 14).
- `kingfisher` tool (order 5, after `bandit`): scans the working tree for hardcoded secrets with [Kingfisher](https://github.com/mongodb/kingfisher) and reports them under the `secrets` metric. Any finding fails the gate (thresholds `0.9999`). Kingfisher is a 41 MB native binary, so it is not a cq dependency: install it once with `uv tool install kingfisher-bin`. When it is not on the `PATH` the tool is skipped with a warning. It runs with `--no-validate --no-update-check` (no network), `--redact` (the secret never reaches the cache or the output) and `--git-history none` (working tree only). The LLM message gives file, line and rule but no source excerpt, so the plaintext secret is not sent to the LLM. A `kingfisher:ignore` comment on the line silences a test fixture or false positive.
- `uv-audit` tool (order 6, after `kingfisher`): runs `uv audit` against `uv.lock` and reports known vulnerabilities in locked dependencies under the `dependencies` metric. Only advisories with a fix version count, and the same vulnerability listed by several advisory databases counts once. The LLM message names the package, the fixed versions and the `uv lock --upgrade-package` command. It is skipped with a warning when `uv`, `uv.lock` or the network is unavailable, and when checking a single file. `uv audit` is still experimental in uv, so its output format may change.
  - **`cq check` now makes a network request by default**: `uv audit` queries the OSV advisory database. Turn it off with `--skip uv-audit` or `disable = ["uv-audit"]` under `[tool.cq]`.
  - **It can fail the gate with no source change.** One or two fixable vulnerabilities are a warning; three or more fall below the `0.8` error threshold and `cq check` exits `1`.
  - Results are cached like every other tool (up to 5 days), so a newly published advisory can take that long to appear on an unchanged project.

### Changed

- **`vulture` now reports unused functions, classes, methods and variables.** It ran at `--min-confidence 80`, which only reports unused imports and unreachable code, so dead functions were never found. It now runs at `--min-confidence 60`. **Expect new `dead_code` findings on the first run after upgrading.** Vulture cannot see dynamic use at this level, so common framework decorators (typer/click commands, web routes, pytest fixtures, validators, hook implementations) are ignored, and the LLM message for a finding below 80% confidence says how to keep a symbol through `ignore_names` under `[tool.vulture]` instead of deleting it.

### Removed

- `gate_strict` tool config field. Nothing ever read it, so `gate_strict = false` on the radon tools and `ruff-format` had no effect. Those tools stay out of the way of CI through their low `error_threshold` values, as before. A `gate_strict` key in a user-defined tool is ignored.

### Fixed

- `coverage` no longer collapses when the target project runs its tests in parallel with pytest-xdist (`-n` in its pytest `addopts`). `coverage run -m pytest` only measured the controller process, not the xdist workers, so a project at 92% coverage scored 17% and failed the gate. The coverage tool now runs pytest through a small script, `py_cq/runners/pytest_serial.py`, that adds `-n 0` when xdist is installed, keeping the coverage run in one process. The `pytest` tool still runs in parallel when the project asks for it. User-defined tools can use the script through the new `{pytest_serial}` command placeholder.
- `interrogate` no longer counts tests in docstring coverage. cq's own `-e .claude` replaced any exclude set in the project's `pyproject.toml`, and relative excludes resolved against cq's working directory, so tests could not be left out. The exclude is now anchored to the target path, matching `bandit` and `coverage`.
- `ruff` and `ruff-format` no longer scan `.venv` when the target project is not a git repository. Both commands passed `--exclude`, which replaces ruff's default exclude list instead of adding to it, so virtualenv files were linted, dragged the score down and could be reported as the top defect. They now pass `--extend-exclude`, for the built-in `.claude` exclusion and for user excludes.
- README no longer claims the cache carries "no pickle risk". cq stores results as JSON and never writes pickles, but `diskcache` will still unpickle an entry that someone with write access to `~/.cache/cq` plants there (CVE-2025-69872, no fixed release yet).
- A tool run that fails with no output (tool not on `PATH`, or offline) is no longer cached. Before, installing `kingfisher` or reconnecting for `uv-audit` had no effect for up to 5 days, until the project's files changed or the cache was cleared.

## [0.3.1] - 2026-10-12

### Added

- `ruff-format` tool (order 12): reports the fraction of files already formatted by `ruff format`. Ordered last and non-strict, so formatting never outranks real defects or blocks CI by default. Markdown files are ignored. Output from `ruff < 0.16` is parsed as well.

### Fixed

- Docs and help text: tool count is 12 everywhere, `cq config` usage shows `--path`, `-o` help lists `raw` and `llm-json`, and the README table output includes `ruff-format`.

## [0.3.0] - 2026-08-28

### Changed

- **Dependency upgrades change what `cq check` reports.** `ruff` moves `0.15.16 -> 0.16.5` and `ty` moves `0.0.44 -> 0.0.75`; `pytest`, `hypothesis`, `radon` and `vulture` also move up. **Ruff 0.16 enables 413 rules by default, where 0.15 enabled roughly 60** (`E4`, `E7`, `E9`, `F`). Whole linters that were previously off - `B`, `S`, `SIM`, `PLW`, `RUF`, `UP`, `PYI`, `FURB`, `DTZ`, `TRY` and more - now fire. cq runs `ruff` from its own environment, so **upgrading cq is enough to make a project that scored clean on 0.2.3 drop below the `ruff` error threshold of `0.9` with no source change.** Expect a batch of new lint findings on the first run after upgrading, and budget a cleanup pass. Projects that pin their own `[tool.ruff] lint.select` are unaffected, since cq respects the target project's ruff config.
- `ruff` is now upper-capped at `<0.17`. Its default rule set is not stable across minor versions, and cq resolves ruff from its own environment, so an unbounded requirement lets a ruff release change every user's lint score without a cq release. The cap is to be raised deliberately, with a changelog note each time.
- The `uv_build` build backend is upper-capped at `<0.13.0` for the same reason, so a breaking backend release cannot break the source distribution build without a deliberate bump here.

### Added

- `cache_invariant = "ast"` tool config field. Tools declaring it key their cache on a docstring-invariant AST hash, so `pytest`, `coverage`, `compile` and `vulture` skip re-execution on comment- and docstring-only edits. `ty` and `bandit` deliberately opt out, since `# type: ignore` and `# nosec` comments change their results.
- `skip_if` tool config field. `coverage` now starts in parallel with `pytest` and is cancelled if `pytest` fails, scoring `0%` from a synthetic empty result instead of paying for a second test run.

### Performance

- Shared `SourceFile` cache (`source_file.py`): each file is read and parsed once per run rather than once per parser. Warm-run `coverage` parsing drops 87ms -> 37ms and `interrogate` 99ms -> 49ms.
- The context AST hash is computed once, eagerly, in the main thread instead of racing per-worker.
- Combined, a green cold run on this repo drops from 10.5s to 7.1s.

### Fixed

- Lint cleanup under the new ruff defaults: narrowed blind `except Exception` handlers in `cli.py` and `interrogateparser.py` to the exceptions actually raised, added explicit `check=False` to `subprocess.run` calls, flattened nested conditionals, and annotated the deliberate top-level exception guards in `execution_engine.py`.
- README and CLAUDE.md documented a `config/config.yaml` that has not existed since the move to `src/py_cq/config/config.toml`, listed the last five tools in the wrong execution order, and embedded a stale YAML copy of the default config.

## [0.2.3] - 2026-06-06

### Added

- `--order severity|phase` flag for `-o llm`/`-o llm-json`. The default `severity` selects the top issue by `(severity, tool-order)`; `phase` instead returns the first issue of the earliest non-clean phase in dependency order, triggering on the first phase below its `warning_threshold` independent of threshold tuning.

### Changed

- `coverage` now returns `0%` and skips re-execution when `pytest` fails. A new `skip_if` tool config field lets `coverage` wait on `pytest`'s result in parallel mode and parse a synthetic empty result instead of re-invoking `pytest`; all other tools stay fully parallel.

### Fixed

- Silence re-run: when early-exit stops at a phase whose only issues are silenced, all tools are re-run so later-phase issues can surface.
- `context_hash` now includes `pyproject.toml`, `uv.lock`, and `.python-version` in the file signature, so dependency changes invalidate the cache.
- `HalsteadParser`: files reported with an `error` key now zero all metric scores instead of leaving a perfect score, so unparseable files are penalised.
- `complexityparser`: guard against non-list function values before iterating.
- `ruffparser`: skip appending enclosing-function context when it is already present in the base message.

## [0.2.2]

### Fixed

- `coverage`: `.coverage` data file is now written to a temp path instead of the working directory, keeping the project tree clean. Each `run_tool` invocation gets an isolated path, so concurrent `cq` processes no longer collide on the same data file.

## [0.2.1] - 2026-06-01

### Added

- `cq is-fixed <id>` command — checks whether a specific fingerprinted issue is resolved without re-running all tools.
- `cq config set <key> <value>` subcommand for updating `pyproject.toml` tool config in-place.
- Python library API (`cq.check()`, `cq.is_fixed()`) mirroring the CLI for programmatic use.
- `-o llm-json` output mode returns a JSON object with `id`, `file`, `project`, and `message`. The `id` is a fingerprint (`tool::project::path::line::code`) that can be passed to `cq is-fixed <id>` (CLI) or `cq.is_fixed(id)` (library) to verify the issue is gone without re-running all tools.
- Tag-based cache eviction: cache entries are invalidated when tool configuration changes.
- `interrogate` now scans test files in addition to source files.

### Changed

- `-o llm` output no longer appends "After fixing, run cq again to verify" by default — this prevented agents from running cleanly in a pipe. Use `--hint` to restore the old behaviour.
- `interrogate` and `coverage` parsers now emit per-issue details with exact line numbers and codes, consistent with `ruff`/`ty` output. LLM output shows `file:line — code: message` with source context instead of a file-level summary. Multiple issues are reported separately, so each fix gets its own targeted prompt.
- Silence rules now use exact fingerprint matching instead of fuzzy path matching, eliminating false positives when paths partially overlap.
- `is_fixed` targets the specific affected file for faster re-checks when the fingerprint includes a path and code.
- Parallel execution now logs per-tool timing breakdown (e.g. `ruff=0.17s, ty=0.33s`).
- `bandit` now scans top-level directories explicitly, correctly applying named exclude paths.
- Single-file checks skip `pytest` and `coverage` (not applicable at file scope).
- Project-level tool flags from `[tool.cq]` in `pyproject.toml` are now respected at runtime.
- Replaced `config.yaml` with `config.toml`, dropping the `pyyaml` dependency.

### Fixed

- `bandit`: return a degraded score instead of crashing on invalid JSON output.
- `coverage`: skip pytest progress lines in reports to avoid parse errors.
- `ruff`: widened diagnostic code regex to match a broader range of rule codes.
- `HalsteadParser`: raised `MAX_FILE_VOLUME` to 3000 to handle larger files.

### Security

- Parser class loading now uses a safelist; built-in names cannot be overridden via config.
- Exclude paths and extra dependencies are shell-quoted before subprocess invocation; symlink traversal uses `follow_symlinks=False`.

## [0.1.16] - 2026-04-27

### Fixed

- Harden parsers against malformed input.
- Extend `ValueError` guard to `find_function_source` and handle compile edge cases.
- Fix output formatting.

### Changed

- Achieve 100% line and branch test coverage.
- Remove low-value hypothesis tests from scoring and aggregator.

## [0.1.15] - 2026-03-31

### Added

- `--version` flag to print the current CQ version.

### Changed

- LLM output now shows the callee context for cleaner defect reporting.
- Type fixes and demo script improvements.

## [0.1.14] - 2026-03-30

### Added

- `--exclude <path1,path2>` flag to exclude paths from all tools for a single run.
- `exclude = [...]` key in `[tool.cq]` pyproject.toml config for persistent exclusions (merged with CLI flag).

## [0.1.13] - 2026-03-30

### Added

- `--only <tool1,tool2>` flag to run only the specified tools without touching `pyproject.toml`.
- `--skip <tool1,tool2>` flag to exclude specific tools for a single run.

## [0.1.12] - 2026-03-27

### Fixed

- Skip `--with <dep>` flags for extra deps already installed in the project's `.venv`, avoiding redundant installs and version conflicts.

## [0.1.11] - prior release
