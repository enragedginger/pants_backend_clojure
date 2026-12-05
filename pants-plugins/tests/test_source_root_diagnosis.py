"""Tests of the warning for source roots that do not fit the namespaces.

`require` finds the file of a namespace by its path from a source root. Dependency inference is
more forgiving: it takes a file for the provider of a namespace when its path ends as the
namespace's does. So with a source root that Pants has not been told of, dependencies are
inferred and nothing loads: not in `test`, `check` or `package`, and not in a REPL.

A Clojure developer has no reason to guess it. Pants takes a directory named `src` for a source
root unless told otherwise, and not one named `test`.
"""

from __future__ import annotations

import logging

import pytest
from pants.core.util_rules import external_tool
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.first_party_namespaces import FirstPartyClojureNamespaces, FirstPartyClojureNamespacesRequest
from pants_backend_clojure.first_party_namespaces import rules as first_party_namespaces_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)
from tests.clojure_test_fixtures import JVM_BASE_RULES, JVM_RESOLVES


@pytest.fixture
def rule_runner() -> RuleRunner:
    return RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *first_party_namespaces_rules(),
            *namespace_analysis_rules(),
            QueryRule(FirstPartyClojureNamespaces, [FirstPartyClojureNamespacesRequest]),
        ],
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget, ClojureTestTarget, ClojureTestsGeneratorTarget],
    )


_SOURCES = "clojure_sources(sources=['**/*.clj'])\n"
_TESTS = "clojure_tests(sources=['**/*_test.clj'])\n"


def _project(name: str) -> dict[str, str]:
    """A project laid out as Clojure projects are: `src` and `test`, namespaces below each."""
    return {
        f"{name}/src/BUILD": _SOURCES,
        f"{name}/src/{name}/core.clj": f"(ns {name}.core)\n",
        f"{name}/src/{name}/util.clj": f"(ns {name}.util)\n",
        f"{name}/test/BUILD": _TESTS,
        f"{name}/test/{name}/core_test.clj": f"(ns {name}.core-test\n  (:require [{name}.core]))\n",
        f"{name}/test/{name}/util_test.clj": f"(ns {name}.util-test\n  (:require [{name}.util]))\n",
    }


def _warnings(rule_runner: RuleRunner, caplog, files: dict[str, str], options: tuple[str, ...] = ()) -> list[str]:
    """What is warned of source roots when the namespaces of `files` are mapped."""
    rule_runner.write_files(files)
    rule_runner.set_options(
        [f"--jvm-resolves={JVM_RESOLVES!r}", "--jvm-default-resolve=jvm-default", *options],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    caplog.clear()
    rule_runner.request(FirstPartyClojureNamespaces, [FirstPartyClojureNamespacesRequest("jvm-default")])
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING and "source root" in record.getMessage()]


def test_tests_under_a_test_directory_that_pants_was_not_told_of(rule_runner: RuleRunner, caplog) -> None:
    """Two projects, each with `src` and `test`, and a pants.toml that says nothing of source roots."""
    [warning] = _warnings(rule_runner, caplog, {**_project("app"), **_project("lib")})

    # One warning for all of them, which says how many and shows a couple.
    assert "4 Clojure files" in warning
    assert "app/test/app/core_test.clj declares `app.core-test`" in warning
    assert "Pants has `.` for its source root, and it loads only from `app/test`" in warning
    assert warning.count(" declares `") == 2
    # What is needed, and how to say so.
    assert "app/test, lib/test" in warning
    # The defaults that such a repository relies on are kept: what is set replaces them all.
    assert 'root_patterns = ["/", "src", "test"]' in warning
    assert "replaces" in warning
    assert "`pants roots`" in warning
    # Nothing is said of the files under `src`, which Pants does take for a root.
    assert "core.clj declares" not in warning
    assert "util.clj declares" not in warning


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(("--source-root-patterns=['src', 'test']",), id="root patterns"),
        pytest.param(("--source-marker-filenames=['BUILD']",), id="a marker file at the top of each source tree"),
    ],
)
def test_nothing_is_said_where_the_source_roots_fit(rule_runner: RuleRunner, caplog, options: tuple[str, ...]) -> None:
    assert _warnings(rule_runner, caplog, {**_project("app"), **_project("lib")}, options) == []


def test_nothing_is_said_of_a_file_whose_namespace_is_not_its_path_at_all(rule_runner: RuleRunner, caplog) -> None:
    """That is another mistake, which no source root would mend; clj-kondo's lint has a finding for it."""
    files = {
        "src/BUILD": _SOURCES,
        "src/app/core.clj": "(ns app.core)\n",
        "src/app/misnamed.clj": "(ns something.else.entirely)\n",
        "src/app/script.clj": "(println :no-namespace)\n",
    }

    assert _warnings(rule_runner, caplog, files) == []


def test_source_root_below_the_one_the_namespaces_need(rule_runner: RuleRunner, caplog) -> None:
    """A marker file in a package directory makes that directory the root, and nothing above it one."""
    files = {"lib/app/BUILD": _SOURCES, "lib/app/core.clj": "(ns app.core)\n"}

    [warning] = _warnings(rule_runner, caplog, files, ("--source-marker-filenames=['BUILD']",))

    assert "1 Clojure file " in warning
    assert "lib/app/core.clj declares `app.core`" in warning
    assert "Pants has `lib/app` for its source root, and it loads only from `lib`" in warning
    # No pattern would mend this one: the root Pants has is nearer the file than the one needed.
    assert "root_patterns = [" not in warning
    assert "nearest directory above" in warning


def test_file_that_pants_has_no_source_root_for_is_left_to_the_goals_that_need_one(rule_runner: RuleRunner, caplog) -> None:
    """With patterns that leave a file with no root, the goals that strip roots stop and say so.

    Mapping namespaces is not one of them, and does not become one for the sake of a warning.
    """
    files = {"other/BUILD": _SOURCES, "other/app/core.clj": "(ns app.core)\n"}

    assert _warnings(rule_runner, caplog, files, ("--source-root-patterns=['src']",)) == []


def test_patterns_that_are_set_already_are_kept_in_what_is_suggested(rule_runner: RuleRunner, caplog) -> None:
    """What is suggested is to be set in place of what is there, and must not take away a root that works."""
    files = {**_project("app"), "lib/BUILD": _SOURCES, "lib/shared/core.clj": "(ns shared.core)\n"}

    [warning] = _warnings(rule_runner, caplog, files, ("--source-root-patterns=['/', 'lib']",))

    assert "4 Clojure files" in warning
    assert "lib/shared/core.clj" not in warning
    assert 'root_patterns = ["/", "lib", "src", "test"]' in warning
    assert "Unless told otherwise" not in warning


def test_cljc_file_and_a_file_with_two_namespaces(rule_runner: RuleRunner, caplog) -> None:
    """A `.cljc` file is found by its namespace as a `.clj` file is. And a file is in its place if
    one of the namespaces it declares is the one its path stands for from the root Pants has."""
    files = {
        "src/BUILD": "clojure_sources(sources=['**/*.clj', '**/*.cljc'])\n",
        "src/app/shared.cljc": "(ns app.shared)\n",
        "src/app/two.clj": "(ns app.two)\n\n(ns two)\n",
        "test/BUILD": "clojure_tests(sources=['**/*_test.cljc'])\n",
        "test/app/shared_test.cljc": "(ns app.shared-test)\n",
    }

    [warning] = _warnings(rule_runner, caplog, files)

    assert "1 Clojure file " in warning
    assert "test/app/shared_test.cljc declares `app.shared-test`" in warning
    assert "two.clj" not in warning
    assert "shared.cljc declares" not in warning
