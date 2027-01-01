"""Tests of what the JVM of a test file is given: environment variables, files and options."""

from __future__ import annotations

from collections.abc import Iterable

import pytest
from pants.core.goals.test import TestResult
from pants.engine.addresses import Address
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from pants_backend_clojure.goals.test import rules as clojure_test_rules
from tests.clojure_test_fixtures import clojure_rule_runner, set_options, write_clojure_project

# Pants takes a test with an execution slot and the same one without for one process, and would give
# back the result that it has kept of either. Told so, it runs the test.
_RUN_IT_IN_ANY_CASE = "--test-force"


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(*clojure_test_rules(), QueryRule(TestResult, [ClojureTestRequest.Batch]))


def run_tests(
    rule_runner: RuleRunner,
    body: str,
    *,
    fields: str = "",
    dependencies: Iterable[str] = (),
    files: dict[str, str] | None = None,
    options: Iterable[str] = (),
) -> TestResult:
    """Run a test file whose one test is `body`. Its target has `fields`, and depends on `dependencies`."""
    write_clojure_project(
        rule_runner,
        {
            "app/BUILD": f"clojure_tests(name='tests', dependencies={['3rdparty/jvm:org.clojure_clojure', *dependencies]!r}, {fields})\n",
            "app/some_test.clj": f"(ns app.some-test\n  (:require [clojure.test :refer [deftest is]]))\n\n(deftest one\n{body})\n",
            **(files or {}),
        },
    )
    set_options(rule_runner, options)
    target = rule_runner.get_target(Address("app", target_name="tests", relative_file_path="some_test.clj"))
    return rule_runner.request(TestResult, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(target),), None)])


def test_environment_variables_of_the_target_and_of_all_tests(rule_runner: RuleRunner) -> None:
    """`extra_env_vars`, of the target and of `[test]`. Of execution slots there is nothing, unless a variable is named for them."""
    body = """\
  (is (= "test_value" (System/getenv "TEST_VAR")))
  (is (= "42" (System/getenv "ANOTHER_VAR")))
  (is (= "global_value" (System/getenv "GLOBAL_TEST_VAR")))
  (is (nil? (System/getenv "PANTS_EXECUTION_SLOT")))"""

    result = run_tests(
        rule_runner,
        body,
        fields="extra_env_vars=['TEST_VAR=test_value', 'ANOTHER_VAR=42']",
        options=["--test-extra-env-vars=['GLOBAL_TEST_VAR=global_value']", _RUN_IT_IN_ANY_CASE],
    )

    assert result.exit_code == 0, result.stdout_bytes.decode()


def test_files_that_a_test_depends_on_are_at_their_paths_in_the_repository(rule_runner: RuleRunner) -> None:
    """Of a `file` target and of a `files` target."""
    body = """\
  (is (= "of a file" (slurp "data/alone.txt")))
  (is (= "of files" (slurp "data/several/one.txt")))
  (is (= "of files too" (slurp "data/several/two.txt")))"""

    result = run_tests(
        rule_runner,
        body,
        dependencies=["data:alone", "data:several"],
        files={
            "data/BUILD": "file(name='alone', source='alone.txt')\nfiles(name='several', sources=['several/*.txt'])\n",
            "data/alone.txt": "of a file",
            "data/several/one.txt": "of files",
            "data/several/two.txt": "of files too",
        },
    )

    assert result.exit_code == 0, result.stdout_bytes.decode()


def test_jvm_options_and_an_execution_slot_reach_the_jvm_that_runs_the_tests(rule_runner: RuleRunner) -> None:
    """Each of `[clojure-test-runner].jvm_options` is passed on as it is written, spaces and all: it is not split into words.

    The slot is a number, in the variable that `[clojure-test-runner].execution_slot_var` names. That no two
    tests that run at once have the same one is for Pants to see to.
    """
    body = """\
  (is (= "hello world" (System/getProperty "test.property")))
  (is (re-matches #"\\d+" (str (System/getenv "PANTS_EXECUTION_SLOT"))))"""

    result = run_tests(
        rule_runner,
        body,
        options=[
            "--clojure-test-runner-jvm-options=['-Dtest.property=hello world']",
            "--clojure-test-runner-execution-slot-var=PANTS_EXECUTION_SLOT",
            _RUN_IT_IN_ANY_CASE,
        ],
    )

    assert result.exit_code == 0, result.stdout_bytes.decode()


def test_jvm_options_of_the_user_come_after_the_runners_own(rule_runner: RuleRunner) -> None:
    """The runner has `clojure.main` print what it knows of an exception that it ends on.

    A JVM takes the last of two settings of one property, so an option of the user's that says
    otherwise is the one that holds: here, the file that `clojure.main` writes by default.
    """
    result = run_tests(
        rule_runner, "  (is (no-such-function))", options=["--clojure-test-runner-jvm-options=['-Dclojure.main.report=file']"]
    )

    assert result.exit_code == 1
    stderr = result.stderr_bytes.decode()
    assert "Full report at:" in stderr
    assert ":clojure.main/trace" not in stderr
