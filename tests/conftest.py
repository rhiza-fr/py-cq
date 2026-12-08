"""Shared test helpers."""

from unittest.mock import patch

import pytest
from diskcache import Cache, JSONDisk
from hypothesis import settings

from py_cq.execution_engine import _uv_path
from py_cq.localtypes import RawResult

# Tests run in parallel (pytest-xdist), so CPU contention can push a single
# example past Hypothesis's default 200 ms deadline. Timing is not what these
# property tests check.
settings.register_profile("default", deadline=None)
settings.load_profile("default")


def raw(stdout="", return_code=0):
    """Returns a RawResult instance."""
    return RawResult(
        tool_name="test", command="cmd", stdout=stdout, return_code=return_code
    )


@pytest.fixture(autouse=True, scope="session")
def _isolated_cache(tmp_path_factory):
    """Redirect the shared diskcache to a temp dir for the entire test session.

    Without this, runner.invoke tests write to the real ~/.cache/cq/, which
    races with the outer `cq check D:\\ai\\py-cq` process when the test suite
    is run as part of that project's own cq check.
    """
    cache_dir = tmp_path_factory.mktemp("cq_cache", numbered=False)
    isolated = Cache(str(cache_dir), disk=JSONDisk)
    with (
        patch("py_cq.execution_engine._cache", isolated),
        patch("py_cq.api._cache", isolated),
    ):
        yield isolated


@pytest.fixture(autouse=True)
def _clear_cache(_isolated_cache):
    """Start each test with an empty cache, so cached parse results don't leak between tests."""
    _isolated_cache.clear()
    # Tests patch shutil.which, so the cached uv lookup must not carry over.
    _uv_path.cache_clear()
