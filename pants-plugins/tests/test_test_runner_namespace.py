"""Tests of how `pants test` finds the namespace whose tests a file holds.

The runner requires that namespace and runs its tests, so a wrong answer is not a small thing:
it is a test file that cannot be run, or the tests of some other namespace run and reported in
this file's name.
"""

from __future__ import annotations

import pytest
from pants.core.goals.test import Test, TestDebugRequest, TestResult
from pants.engine.addresses import Address
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner, mock_console
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from pants_backend_clojure.goals.test import rules as clojure_test_rules
from tests.clojure_test_fixtures import clojure_rule_runner, set_options, write_clojure_project

_CLOJURE = "3rdparty/jvm:org.clojure_clojure"
_TESTS = f"clojure_tests(name='tests', dependencies=['{_CLOJURE}'])\n"
_REQUIRES_CLOJURE_TEST = "(:require [clojure.test :refer [deftest is]])"
_PASSES = "\n\n(deftest passes\n  (is (= 4 (+ 2 2))))\n"
_FAILS = "\n\n(deftest fails\n  (is (= 5 (+ 2 2))))\n"


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(
        *clojure_test_rules(),
        QueryRule(TestResult, [ClojureTestRequest.Batch]),
        QueryRule(TestDebugRequest, [ClojureTestRequest.Batch]),
    )


def _run(rule_runner: RuleRunner, path: str) -> TestResult:
    """Run the tests of the file at `path`, which belongs to the `tests` target of its directory."""
    directory, _, name = path.rpartition("/")
    target = rule_runner.get_target(Address(directory, target_name="tests", relative_file_path=name))
    return rule_runner.request(TestResult, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(target),), None)])


@pytest.mark.parametrize(
    "path, source_up_to_the_requires, namespace",
    [
        pytest.param("my/fooBar_test.clj", "(ns my.fooBar-test", "my.fooBar-test", id="a capital letter in the name"),
        pytest.param("MyApp/core_test.clj", "(ns MyApp.core-test", "MyApp.core-test", id="a capital letter first"),
        pytest.param("my/done!_test.clj", "(ns my.done!-test", "my.done!-test", id="an exclamation mark in the name"),
        pytest.param(
            "my/documented_test.clj",
            '(ns ^{:doc "has {braces} inside"} my.documented-test',
            "my.documented-test",
            id="braces in the docstring of the metadata",
        ),
        pytest.param(
            "my/renamed_test.clj",
            ";; Was (ns old.thing) until the rename.\n(ns my.renamed-test",
            "my.renamed-test",
            id="an ns form in a comment above",
        ),
        pytest.param(
            "my/kept_test.clj",
            "#_(ns ignored.entirely)\n(ns my.kept-test",
            "my.kept-test",
            id="a discarded ns form above",
        ),
    ],
)
def test_the_namespace_of_a_test_file_is_the_one_clojure_reads(
    rule_runner: RuleRunner, path: str, source_up_to_the_requires: str, namespace: str
) -> None:
    directory = path.rpartition("/")[0]
    write_clojure_project(
        rule_runner,
        {f"{directory}/BUILD": _TESTS, path: f"{source_up_to_the_requires}\n  {_REQUIRES_CLOJURE_TEST}){_PASSES}"},
    )

    result = _run(rule_runner, path)

    stdout = result.stdout_bytes.decode()
    assert f"Testing {namespace}\n" in stdout
    assert "Ran 1 tests containing 1 assertions" in stdout
    assert result.exit_code == 0


def test_the_tests_of_another_namespace_are_not_run_in_this_files_name(rule_runner: RuleRunner) -> None:
    """A name cut short can be the name of a namespace that exists.

    `my.fooBar-test` cut at its capital letter is `my.foo`. That is a real namespace here, which
    the test file depends on, and it has a test of its own, which passes. The test file's own
    test fails. Running `my.foo` in its place would report a failing test file as passing.
    """
    write_clojure_project(
        rule_runner,
        {
            "my/BUILD": (
                f"clojure_sources(name='src', sources=['foo.clj'], dependencies=['{_CLOJURE}'])\n"
                f"clojure_tests(name='tests', dependencies=[':src', '{_CLOJURE}'])\n"
            ),
            "my/foo.clj": f"(ns my.foo\n  {_REQUIRES_CLOJURE_TEST}){_PASSES}",
            "my/fooBar_test.clj": f"(ns my.fooBar-test\n  (:require [clojure.test :refer [deftest is]]\n            [my.foo])){_FAILS}",
        },
    )

    result = _run(rule_runner, "my/fooBar_test.clj")

    stdout = result.stdout_bytes.decode()
    assert "Testing my.fooBar-test\n" in stdout
    assert "Testing my.foo\n" not in stdout
    assert "FAIL in (fails)" in stdout
    assert result.exit_code == 1


_NO_NAMESPACE = "; This file declares no namespace.\n(require '[clojure.test :refer [deftest is]])" + _PASSES


def test_file_with_no_namespace_fails_its_own_target_and_lets_the_others_run(rule_runner: RuleRunner) -> None:
    """The same through the `test` goal: one run over both files, which reports each."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": _TESTS,
            "no_namespace_test.clj": _NO_NAMESPACE,
            "fine_test.clj": f"(ns fine-test\n  {_REQUIRES_CLOJURE_TEST}){_PASSES}",
        },
    )

    result = rule_runner.run_goal_rule(Test, args=["::"], env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert result.exit_code == 1
    assert "fine_test.clj:tests succeeded" in result.stderr
    assert "no_namespace_test.clj:tests failed" in result.stderr


def test_cljc_file_that_only_clojurescript_reads_a_namespace_from_fails(rule_runner: RuleRunner) -> None:
    """Clojure reads no namespace from this file, so there is nothing here for it to run.

    A test target that runs nothing must not pass for it.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": _TESTS,
            "browser_test.cljc": (
                "#?(:cljs (ns browser-test\n          (:require [cljs.test :refer [deftest is]])))\n\n"
                "#?(:cljs (deftest passes\n          (is (= 4 (+ 2 2)))))\n"
            ),
        },
    )

    result = _run(rule_runner, "browser_test.cljc")

    assert result.exit_code == 1
    message = result.stderr_bytes.decode()
    assert "browser_test.cljc" in message
    assert "declares no Clojure namespace" in message
    assert "ClojureScript" in message


def test_debugging_a_file_with_no_namespace_says_so_and_fails(rule_runner: RuleRunner) -> None:
    """`pants test --debug` runs what it is handed in the foreground: here, the same report."""
    write_clojure_project(rule_runner, {"BUILD": _TESTS, "no_namespace_test.clj": _NO_NAMESPACE})
    target = rule_runner.get_target(Address("", target_name="tests", relative_file_path="no_namespace_test.clj"))

    debug = rule_runner.request(TestDebugRequest, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(target),), None)])

    assert debug.process is not None
    with mock_console(rule_runner.options_bootstrapper) as (_, stdio):
        assert rule_runner.run_interactive_process(debug.process).exit_code == 1
        assert stdio.get_stderr().startswith("no_namespace_test.clj declares no Clojure namespace")


def test_sources_are_at_their_paths_in_the_repository_too(rule_runner: RuleRunner) -> None:
    """Some tests search a source directory for what no file may have. If it were empty, they would pass."""
    write_clojure_project(
        rule_runner,
        {
            "app/src/my/BUILD": "clojure_sources()\n",
            "app/src/my/core.clj": "(ns my.core)\n\n(defn answer [] 42)\n",
            "app/test/my/BUILD": f"clojure_tests(name='tests', dependencies=['{_CLOJURE}', 'app/src/my'])\n",
            "app/test/my/core_test.clj": (
                "(ns my.core-test\n"
                "  (:require [clojure.java.io :as io] [clojure.test :refer [deftest is]] [my.core :as core]))\n\n"
                "(deftest by-source-root-and-by-path\n"
                "  (is (= 42 (core/answer)))\n"
                '  (is (some? (io/resource "my/core.clj")))\n'
                '  (is (= ["app/src/my/core.clj"] (mapv str (filter #(.isFile %) (file-seq (io/file "app/src")))))))\n'
            ),
        },
    )
    set_options(rule_runner, ["--source-root-patterns=['src', 'test']"])

    result = _run(rule_runner, "app/test/my/core_test.clj")

    assert "Ran 1 tests containing 3 assertions.\n0 failures, 0 errors." in result.stdout_bytes.decode()
    assert result.exit_code == 0
