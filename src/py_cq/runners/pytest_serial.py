"""Run pytest under coverage for the pytest and coverage tools, measuring xdist workers too.

cq runs this script under ``coverage run``. Coverage only measures the process
it starts, so if the target project enables pytest-xdist through its own
``addopts``, the tests run in worker processes that coverage never sees and the
coverage score collapses.

With coverage 7.10 or later, the script passes the running coverage
configuration to the workers through ``COVERAGE_PROCESS_CONFIG``, with
``parallel`` set. Coverage's ``.pth`` hook starts measurement in each worker,
each worker writes its own data file, and ``coverage report`` combines them.
The project's own coverage settings and cq's command-line options carry over
because they are already part of that configuration.

With an older coverage, the script passes ``-n 0`` to keep the tests in this
process. It is only passed when xdist is installed, because pytest rejects
``-n`` otherwise. The file keeps its name because user-defined tools refer to
it through the ``{pytest_serial}`` placeholder.

The script runs in the target project's environment, so it imports only the
standard library, pytest and coverage. It lives in its own directory because
running a script puts that directory first on ``sys.path``; that entry is
replaced with the working directory so imports behave as they do under
``python -m pytest``.
"""

import copy
import os
import sys
from importlib.util import find_spec


def _measure_subprocesses() -> bool:
    """Make subprocesses record coverage with this run's settings; False when coverage can't."""
    try:
        import coverage
    except ImportError:
        return False
    cov = coverage.Coverage.current()
    if cov is None or not hasattr(cov.config, "serialize"):
        return False
    config = copy.copy(cov.config)
    config.parallel = True
    os.environ["COVERAGE_PROCESS_CONFIG"] = config.serialize()
    return True


if __name__ == "__main__":
    sys.path[0] = os.getcwd()

    import pytest

    args = sys.argv[1:]
    if find_spec("xdist") is not None and not _measure_subprocesses():
        args += ["-n", "0"]
    sys.exit(pytest.main(args))
