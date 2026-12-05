"""Tests that a test file which runs no tests fails, unless its target says that it may.

Such a file used to pass: "Ran 0 tests containing 0 assertions", exit 0. So did a test file whose
tests were all commented out, and a file of helpers that a `clojure_tests` target took for tests.
"""

from __future__ import annotations

import pytest
from pants.core.goals.test import TestResult
from pants.engine.addresses import Address
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from tests.clojure_test_fixtures import write_clojure_project
from tests.test_test_runner_reports import _CLOJURE, _OPTIONS, _REQUIRES, _cases, _report
from tests.test_test_runner_reports import rule_runner as rule_runner  # noqa: F401

_RAN_NOTHING = "\nRan 0 tests containing 0 assertions.\n0 failures, 0 errors.\n"


def _run(rule_runner: RuleRunner, source: str, target: str = f"clojure_tests(name='tests', dependencies=['{_CLOJURE}'])") -> TestResult:  # noqa: F811
    """Run the tests of `source`, as `app/some_test.clj` of the `tests` target declared by `target`."""
    write_clojure_project(rule_runner, {"app/BUILD": target + "\n", "app/some_test.clj": source})
    rule_runner.set_options(_OPTIONS, env_inherit=PYTHON_BOOTSTRAP_ENV)
    tgt = rule_runner.get_target(Address("app", target_name="tests", relative_file_path="some_test.clj"))
    return rule_runner.request(TestResult, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(tgt),), None)])


_HELPERS_ONLY = "(ns app.some-test)\n\n(defn helper [] 1)\n"

_NOTHING_RUNS = [
    pytest.param(_HELPERS_ONLY, id="a file of helpers"),
    pytest.param(f"(ns app.some-test\n  {_REQUIRES})\n\n#_(deftest one\n  (is true))\n", id="every test discarded"),
    pytest.param(
        f"(ns app.some-test\n  {_REQUIRES})\n\n(deftest one\n  (is true))\n\n(defn test-ns-hook [])\n",
        id="a test-ns-hook that runs none of them",
    ),
    pytest.param(
        f"(ns app.some-test\n  {_REQUIRES})\n\n(use-fixtures :each (fn [run] nil))\n\n(deftest one\n  (is true))\n",
        id="a fixture that never runs the test",
    ),
    pytest.param(
        f"(ns app.some-test\n  {_REQUIRES})\n\n(use-fixtures :once (fn [run] nil))\n\n(deftest one\n  (is true))\n",
        id="a fixture that never runs any of the tests",
    ),
]


@pytest.mark.parametrize("source", _NOTHING_RUNS)
def test_file_that_runs_no_tests_fails_and_says_what_to_do(rule_runner: RuleRunner, source: str) -> None:  # noqa: F811
    result = _run(rule_runner, source)

    assert result.exit_code == 1
    # clojure.test has its say as before, and then the runner its own.
    assert result.stdout_bytes.decode() == "\nTesting app.some-test\n" + _RAN_NOTHING
    message = result.stderr_bytes.decode()
    assert message.startswith("app.some-test ran no tests")
    assert "app/some_test.clj" in message
    assert "allow_no_tests=True" in message
    assert '"some_test.clj": {"allow_no_tests": True}' in message

    suite = _report(rule_runner, result)
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("1", "0", "1")
    [error] = _cases(suite)["(no tests)"].findall("error")
    assert error.text == message


@pytest.mark.parametrize(
    "target",
    [
        pytest.param(f"clojure_tests(name='tests', dependencies=['{_CLOJURE}'], allow_no_tests=True)", id="for every file of the target"),
        pytest.param(
            f"clojure_tests(name='tests', dependencies=['{_CLOJURE}'], overrides={{'some_test.clj': {{'allow_no_tests': True}}}})",
            id="for one file, through overrides",
        ),
    ],
)
def test_file_that_runs_no_tests_passes_where_its_target_allows_it(rule_runner: RuleRunner, target: str) -> None:  # noqa: F811
    result = _run(rule_runner, _HELPERS_ONLY, target)

    assert result.exit_code == 0
    assert result.stdout_bytes.decode() == "\nTesting app.some-test\n" + _RAN_NOTHING
    assert result.stderr_bytes == b""
    suite = _report(rule_runner, result)
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("0", "0", "0")


@pytest.mark.parametrize(
    "source, ran",
    [
        pytest.param(
            f"(ns app.some-test\n  {_REQUIRES})\n\n(deftest nothing-yet)\n",
            "Ran 1 tests containing 0 assertions.",
            id="a test that asserts nothing",
        ),
        pytest.param(
            f"(ns app.some-test\n  {_REQUIRES})\n\n(defn check []\n  (is (= 1 1)))\n\n(defn test-ns-hook []\n  (check))\n",
            "Ran 0 tests containing 1 assertions.",
            id="assertions made outside any deftest",
        ),
        pytest.param(
            f"(ns app.some-test\n  {_REQUIRES})\n\n(deftest one\n  (is true))\n\n(deftest other\n  (is true))\n\n"
            "(defn test-ns-hook []\n  (one))\n",
            "Ran 1 tests containing 1 assertions.",
            id="a test-ns-hook that runs one test of two",
        ),
    ],
)
def test_file_that_runs_something_is_not_one_that_runs_no_tests(rule_runner: RuleRunner, source: str, ran: str) -> None:  # noqa: F811
    result = _run(rule_runner, source)

    assert result.exit_code == 0
    assert ran in result.stdout_bytes.decode()
    assert result.stderr_bytes == b""


def test_message_names_the_file_as_overrides_would_have_it(rule_runner: RuleRunner) -> None:  # noqa: F811
    """A file is named in `overrides` by its path from the BUILD file, which need not be its name."""
    write_clojure_project(
        rule_runner,
        {
            "app/BUILD": f"clojure_tests(name='tests', sources=['**/*_test.clj'], dependencies=['{_CLOJURE}'])\n",
            "app/deeper/down_test.clj": "(ns app.deeper.down-test)\n",
        },
    )
    rule_runner.set_options(_OPTIONS, env_inherit=PYTHON_BOOTSTRAP_ENV)
    tgt = rule_runner.get_target(Address("app", target_name="tests", relative_file_path="deeper/down_test.clj"))

    result = rule_runner.request(TestResult, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(tgt),), None)])

    assert result.exit_code == 1
    assert '`overrides={"deeper/down_test.clj": {"allow_no_tests": True}}`' in result.stderr_bytes.decode()
