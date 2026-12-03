"""The plugin says which Pants it needs, when it is loaded by an older one."""

from __future__ import annotations

import pytest
from pants.version import PANTS_SEMVER
from pants_backend_clojure import MINIMUM_PANTS, unsupported_pants_message


@pytest.mark.parametrize("release", [(2, 33, 0), (2, 33, 2), (2, 34, 0), (3, 0, 0)])
def test_a_pants_that_is_new_enough_gets_no_message(release: tuple[int, ...]) -> None:
    assert unsupported_pants_message(release) is None


@pytest.mark.parametrize("release", [(2, 32, 1), (2, 30, 0), (1, 99, 0)])
def test_an_older_pants_is_told_what_is_needed(release: tuple[int, ...]) -> None:
    message = unsupported_pants_message(release)
    assert message is not None
    assert "needs Pants 2.33 or newer" in message
    assert ".".join(str(part) for part in release) in message


def test_the_pants_that_runs_these_tests_is_supported() -> None:
    # A pre-release of the minimum (2.33.0.dev0, 2.33.0rc1) counts as that release.
    assert PANTS_SEMVER.release[:2] >= MINIMUM_PANTS
