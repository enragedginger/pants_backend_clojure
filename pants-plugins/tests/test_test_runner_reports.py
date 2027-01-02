"""Tests of the JUnit XML report that `pants test` writes for a Clojure test file.

And of what must not change for it: what a test run prints, and how it exits.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from pants.core.goals.test import Test, TestDebugRequest, TestResult
from pants.engine.addresses import Address
from pants.engine.fs import Digest, DigestContents
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner, mock_console
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from pants_backend_clojure.goals.test import rules as clojure_test_rules
from tests.clojure_test_fixtures import CLOJURE_LOCKFILE, CLOJURE_VERSION, clojure_rule_runner, set_options, write_clojure_project

_CLOJURE = "3rdparty/jvm:org.clojure_clojure"
_TESTS = f"clojure_tests(name='tests', dependencies=['{_CLOJURE}'])\n"
_REQUIRES = "(:require [clojure.test :refer [deftest is testing use-fixtures]])"

_PASSES = f"""\
(ns app.passes-test
  {_REQUIRES})

(deftest adds
  (is (= 4 (+ 2 2))))

(deftest multiplies
  (testing "by two"
    (is (= 4 (* 2 2)))
    (is (= 6 (* 3 2)))))
"""

_FAILS = f"""\
(ns app.fails-test
  {_REQUIRES})

(deftest wrong
  (testing "sums"
    (is (= 5 (+ 2 2)) "two & two <make> \\"five\\"")
    (is (= 6 (+ 3 3)))
    (is (= 7 (+ 3 3)))))

(deftest throws
  (throw (ex-info "boom" {{:why :because}})))

(deftest fine
  (is true))
"""

_ONCE_FIXTURE_THROWS = f"""\
(ns app.once-fixture-test
  {_REQUIRES})

(use-fixtures :once (fn [run] (throw (ex-info "no database" {{:host "db.internal"}})) (run)))

(deftest never-runs
  (is true))
"""

_EACH_FIXTURE_THROWS = f"""\
(ns app.each-fixture-test
  {_REQUIRES})

(use-fixtures :each (fn [run] (throw (ex-info "no connection" {{}})) (run)))

(deftest first-one
  (is true))

(deftest second-one
  (is true))
"""

_DOES_NOT_LOAD = f"""\
(ns app.broken-test
  {_REQUIRES})

(deftest calls-nothing
  (is (= 1 (no-such-function))))
"""

_CANNOT_BE_READ = f"""\
(ns app.broken-off-test
  {_REQUIRES})

(deftest not-closed
  (is (= 1 1))
"""


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(
        *clojure_test_rules(),
        QueryRule(TestResult, [ClojureTestRequest.Batch]),
        QueryRule(TestDebugRequest, [ClojureTestRequest.Batch]),
        QueryRule(DigestContents, [Digest]),
    )


def _batch(rule_runner: RuleRunner, path: str) -> ClojureTestRequest.Batch:
    directory, _, name = path.rpartition("/")
    target = rule_runner.get_target(Address(directory, target_name="tests", relative_file_path=name))
    return ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(target),), None)


def _run(rule_runner: RuleRunner, path: str, source: str, target: str = _TESTS) -> TestResult:
    """Run the tests of `source`, written to `path` as a file of the `tests` target of its directory, which is `target`."""
    directory = path.rpartition("/")[0]
    write_clojure_project(rule_runner, {f"{directory}/BUILD": target, path: source})
    return rule_runner.request(TestResult, [_batch(rule_runner, path)])


def _reports(rule_runner: RuleRunner, result: TestResult) -> dict[str, str]:
    """The report files of a result, by path."""
    if result.xml_results is None:
        return {}
    return {file.path: file.content.decode() for file in rule_runner.request(DigestContents, [result.xml_results.digest])}


def _report(rule_runner: RuleRunner, result: TestResult) -> ET.Element:
    """The one report of a result, parsed."""
    [text] = _reports(rule_runner, result).values()
    return ET.fromstring(text)


def _cases(suite: ET.Element) -> dict[str, ET.Element]:
    return {case.get("name", ""): case for case in suite.findall("testcase")}


# ---------------------------------------------------------------------------------------------
# What a run prints and how it exits. These held before there were reports, and hold still.
# ---------------------------------------------------------------------------------------------

_FRAME = re.compile(r"\s+(at )?[^\s()]+ \([^()]*\)")


def _steady(text: str) -> str:
    """`text` without what differs from one run to the next, or with the runner's own code.

    That is, of a stack trace, the frames from the runner's own downwards: the test's frames
    and clojure.test's above them stay. And the numbers Clojure gives the functions it
    compiles, and the name of the file that `clojure.main` writes its report of an exception to.
    """
    lines, in_the_runner = [], False
    for line in text.splitlines(keepends=True):
        if not _FRAME.fullmatch(line.rstrip("\n")):
            in_the_runner = False
        elif "__clojure_test_runner.clj" in line:
            in_the_runner = True
        if not in_the_runner:
            lines.append(line)
    text = re.sub(r"(eval|fn__)\d+", r"\1N", "".join(lines))
    return re.sub(r"(Full report at:\n)\S+\n", r"\1<a temporary file>\n", text)


# The trace of an exception thrown by a test of `_FAILS`, as far down as the runner (Clojure 1.12.3).
_TRACE_DOWN_TO_THE_RUNNER = """\
 at app.fails_test$fn__N.invokeStatic (fails_test.clj:11)
    app.fails_test/fn (fails_test.clj:10)
    clojure.test$test_var$fn__N.invoke (test.clj:717)
    clojure.test$test_var.invokeStatic (test.clj:717)
    clojure.test$test_var.invoke (test.clj:708)
    clojure.test$test_vars$fn__N$fn__N.invoke (test.clj:735)
    clojure.test$default_fixture.invokeStatic (test.clj:687)
    clojure.test$default_fixture.invoke (test.clj:683)
    clojure.test$test_vars$fn__N.invoke (test.clj:735)
    clojure.test$default_fixture.invokeStatic (test.clj:687)
    clojure.test$default_fixture.invoke (test.clj:683)
    clojure.test$test_vars.invokeStatic (test.clj:731)
    clojure.test$test_all_vars.invokeStatic (test.clj:737)
    clojure.test$test_ns.invokeStatic (test.clj:758)
    clojure.test$test_ns.invoke (test.clj:743)
    clojure.core$map$fn__N.invoke (core.clj:2772)
    clojure.lang.LazySeq.force (LazySeq.java:50)
    clojure.lang.LazySeq.realize (LazySeq.java:89)
    clojure.lang.LazySeq.seq (LazySeq.java:106)
    clojure.lang.Cons.next (Cons.java:41)
    clojure.lang.RT.boundedLength (RT.java:1810)
    clojure.lang.RestFn.applyTo (RestFn.java:133)
    clojure.core$apply.invokeStatic (core.clj:669)
    clojure.test$run_tests.invokeStatic (test.clj:768)
    clojure.test$run_tests.doInvoke (test.clj:768)
    clojure.lang.RestFn.invoke (RestFn.java:411)
"""


def test_passing_run_prints_what_clojure_test_prints(rule_runner: RuleRunner) -> None:
    """A `timeout` that is not reached changes nothing about it."""
    result = _run(rule_runner, "app/passes_test.clj", _PASSES, f"clojure_tests(name='tests', timeout=120, dependencies=['{_CLOJURE}'])\n")

    assert result.stdout_bytes.decode() == "\nTesting app.passes-test\n\nRan 2 tests containing 3 assertions.\n0 failures, 0 errors.\n"
    assert result.stderr_bytes == b""
    assert result.exit_code == 0


def test_failing_run_prints_what_clojure_test_prints(rule_runner: RuleRunner) -> None:
    result = _run(rule_runner, "app/fails_test.clj", _FAILS)

    assert _steady(result.stdout_bytes.decode()) == (
        "\nTesting app.fails-test\n"
        "\nERROR in (throws) (fails_test.clj:11)\nUncaught exception, not in assertion.\nexpected: nil\n"
        "  actual: clojure.lang.ExceptionInfo: boom\n{:why :because}\n"
        + _TRACE_DOWN_TO_THE_RUNNER
        + (
            '\nFAIL in (wrong) (fails_test.clj:6)\nsums\ntwo & two <make> "five"\nexpected: (= 5 (+ 2 2))\n  actual: (not (= 5 4))\n'
            "\nFAIL in (wrong) (fails_test.clj:8)\nsums\nexpected: (= 7 (+ 3 3))\n  actual: (not (= 7 6))\n"
            "\nRan 3 tests containing 5 assertions.\n2 failures, 1 errors.\n"
        )
    )
    assert result.stderr_bytes == b""
    assert result.exit_code == 1


@pytest.mark.parametrize(
    "path, source, in_short, in_full",
    [
        pytest.param(
            "app/once_fixture_test.clj",
            _ONCE_FIXTURE_THROWS,
            "Execution error (ExceptionInfo) at app.once-fixture-test/evalN$fn (once_fixture_test.clj:4).\nno database\n",
            ':data {:host "db.internal"}',
            id="a :once fixture that throws",
        ),
        pytest.param(
            "app/each_fixture_test.clj",
            _EACH_FIXTURE_THROWS,
            "Execution error (ExceptionInfo) at app.each-fixture-test/evalN$fn (each_fixture_test.clj:4).\nno connection\n",
            '[clojure.test$test_vars invokeStatic "test.clj" 731]',
            id="an :each fixture that throws",
        ),
        pytest.param(
            "app/broken_test.clj",
            _DOES_NOT_LOAD,
            "Syntax error compiling at (app/broken_test.clj:5:12).\nUnable to resolve symbol: no-such-function in this context\n",
            ':clojure.error/source "app/broken_test.clj"',
            id="a namespace that does not load",
        ),
        pytest.param(
            "app/broken_off_test.clj",
            _CANNOT_BE_READ,
            "Syntax error reading source at (app/broken_off_test.clj:6:1).\nEOF while reading, starting at line 4\n",
            ':clojure.error/source "app/broken_off_test.clj"',
            id="a file with a parenthesis that is not closed",
        ),
    ],
)
def test_run_that_clojure_test_does_not_finish_prints_why_in_full_and_exits_as_before(
    rule_runner: RuleRunner, path: str, source: str, in_short: str, in_full: str
) -> None:
    """`clojure.main` ends on the exception. What it knows of it is printed, and not put in a file.

    Left to itself it writes that to a file in the temporary directory of the machine and prints
    one line with the file's name: nothing that the output of a test shows, and nothing that
    outlives a container. Printed, it is the whole of it as data, and then in short at the end.
    """
    result = _run(rule_runner, path, source)

    stderr = result.stderr_bytes.decode()
    assert "Full report at:" not in stderr
    full, separator, short = stderr.rpartition("}}\n\n")
    assert separator
    assert full.startswith("{:clojure.main/message\n")
    assert ":clojure.main/trace" in full
    assert in_full in full
    assert _steady(short) == in_short + "\n"
    assert _steady(result.stdout_bytes.decode()) == (
        "" if "broken" in path else f"\nTesting {path[:-4].replace('/', '.').replace('_', '-')}\n"
    )
    assert result.exit_code == 1


# ---------------------------------------------------------------------------------------------
# The report.
# ---------------------------------------------------------------------------------------------


def test_passing_namespace_has_a_report_of_its_tests(rule_runner: RuleRunner) -> None:
    result = _run(rule_runner, "app/passes_test.clj", _PASSES)

    address = Address("app", target_name="tests", relative_file_path="passes_test.clj")
    assert list(_reports(rule_runner, result)) == [f"{address.path_safe_spec}/TEST-app.passes-test.xml"]
    suite = _report(rule_runner, result)
    assert suite.tag == "testsuite"
    assert {name: suite.get(name) for name in ("name", "tests", "failures", "errors")} == {
        "name": "app.passes-test",
        "tests": "2",
        "failures": "0",
        "errors": "0",
    }
    assert re.fullmatch(r"\d+\.\d{3}", suite.get("time", ""))
    cases = _cases(suite)
    assert sorted(cases) == ["adds", "multiplies"]
    for case in cases.values():
        assert case.get("classname") == "app.passes-test"
        assert re.fullmatch(r"\d+\.\d{3}", case.get("time", ""))
        assert list(case) == []


def test_failed_assertion_is_a_failure_and_an_exception_an_error(rule_runner: RuleRunner) -> None:
    result = _run(rule_runner, "app/fails_test.clj", _FAILS)

    suite = _report(rule_runner, result)
    assert {name: suite.get(name) for name in ("name", "tests", "failures", "errors")} == {
        "name": "app.fails-test",
        "tests": "3",
        "failures": "1",
        "errors": "1",
    }
    cases = _cases(suite)
    assert sorted(cases) == ["fine", "throws", "wrong"]
    assert list(cases["fine"]) == []

    # Every assertion that failed, each as the console has it.
    failures = cases["wrong"].findall("failure")
    assert [failure.get("message") for failure in failures] == ['two & two <make> "five"', "(not (= 7 6))"]
    assert failures[0].text is not None
    assert "FAIL in (wrong) (fails_test.clj:6)" in failures[0].text
    assert "sums" in failures[0].text
    assert "expected: (= 5 (+ 2 2))" in failures[0].text
    assert "  actual: (not (= 5 4))" in failures[0].text
    assert cases["wrong"].findall("error") == []

    [error] = cases["throws"].findall("error")
    assert error.get("type") == "clojure.lang.ExceptionInfo"
    assert error.get("message") == "boom"
    assert error.text is not None
    assert "ERROR in (throws) (fails_test.clj:11)" in error.text
    assert "{:why :because}" in error.text
    assert cases["throws"].findall("failure") == []


_EACH_FIXTURE_THROWS_THE_SECOND_TIME = f"""\
(ns app.second-time-test
  {_REQUIRES})

(def times (atom 0))

(use-fixtures :each (fn [run] (when (< 1 (swap! times inc)) (throw (ex-info "no more connections" {{}}))) (run)))

(deftest one
  (is true))

(deftest other
  (is true))
"""


@pytest.mark.parametrize(
    "path, source, namespace, message, case_name, tests_that_ran",
    [
        pytest.param(
            "app/once_fixture_test.clj",
            _ONCE_FIXTURE_THROWS,
            "app.once-fixture-test",
            "no database",
            "(running the tests)",
            0,
            id="a :once fixture that throws",
        ),
        pytest.param(
            "app/each_fixture_test.clj",
            _EACH_FIXTURE_THROWS,
            "app.each-fixture-test",
            "no connection",
            "(running the tests)",
            0,
            id="an :each fixture that throws",
        ),
        pytest.param(
            "app/second_time_test.clj",
            _EACH_FIXTURE_THROWS_THE_SECOND_TIME,
            "app.second-time-test",
            "no more connections",
            "(running the tests)",
            1,
            id="an :each fixture that throws after a test has run",
        ),
        pytest.param(
            "app/broken_test.clj",
            _DOES_NOT_LOAD,
            "app.broken-test",
            "no-such-function",
            "(loading the namespace)",
            0,
            id="a namespace that does not load",
        ),
    ],
)
def test_run_that_clojure_test_does_not_finish_still_has_a_report_and_it_says_why(
    rule_runner: RuleRunner, path: str, source: str, namespace: str, message: str, case_name: str, tests_that_ran: int
) -> None:
    """A report that cannot be read, or that says no test failed, at the moment something did."""
    result = _run(rule_runner, path, source)

    assert result.exit_code == 1
    suite = _report(rule_runner, result)
    assert suite.get("name") == namespace
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == (str(tests_that_ran + 1), "0", "1")
    cases = _cases(suite)
    # The tests that ran before it are there, and passed.
    assert len(cases) == tests_that_ran + 1
    assert all(list(case) == [] for name, case in cases.items() if name != case_name)
    [error] = cases[case_name].findall("error")
    assert message in (error.get("message") or "")
    assert error.text is not None
    assert message in error.text


def test_character_that_xml_cannot_hold_does_not_spoil_the_report(rule_runner: RuleRunner) -> None:
    source = f'(ns app.escape-test\n  {_REQUIRES})\n\n(deftest escape\n  (is (= "a\\u001bb" "plain")))\n'

    result = _run(rule_runner, "app/escape_test.clj", source)

    [failure] = _cases(_report(rule_runner, result))["escape"].findall("failure")
    assert failure.text is not None
    assert "\x1b" not in failure.text
    assert 'expected: (= "a�b" "plain")' in failure.text
    # The console has it as it was.
    assert 'expected: (= "a\x1bb" "plain")' in result.stdout_bytes.decode()


def test_events_of_other_kinds_reach_whoever_reports_them_and_are_left_out_of_the_report(rule_runner: RuleRunner) -> None:
    """Libraries report events of their own, with a method of `clojure.test/report` to print them."""
    source = (
        f"(ns app.custom-test\n  {_REQUIRES})\n\n"
        '(defmethod clojure.test/report :app/progress [event]\n  (clojure.test/with-test-out (println "progress:" (:step event))))\n\n'
        "(deftest reports-progress\n  (clojure.test/report {:type :app/progress :step 1})\n  (is true))\n"
    )

    result = _run(rule_runner, "app/custom_test.clj", source)

    assert result.exit_code == 0
    assert result.stdout_bytes.decode() == (
        "\nTesting app.custom-test\nprogress: 1\n\nRan 1 tests containing 1 assertions.\n0 failures, 0 errors.\n"
    )
    suite = _report(rule_runner, result)
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("1", "0", "0")


def test_library_that_prints_failures_its_own_way_prints_them_so_and_the_report_has_them(rule_runner: RuleRunner) -> None:
    """A library may define how a failure is reported, when it is loaded. Its way is the way."""
    source = (
        f"(ns app.own-way-test\n  {_REQUIRES})\n\n"
        "(defmethod clojure.test/report :fail [event]\n"
        "  (clojure.test/with-test-out\n"
        "    (clojure.test/inc-report-counter :fail)\n"
        '    (println "NOT SO:" (pr-str (:expected event)))))\n\n'
        "(deftest wrong\n  (is (= 5 (+ 2 2))))\n"
    )

    result = _run(rule_runner, "app/own_way_test.clj", source)

    assert result.exit_code == 1
    assert result.stdout_bytes.decode() == (
        "\nTesting app.own-way-test\nNOT SO: (= 5 (+ 2 2))\n\nRan 1 tests containing 1 assertions.\n1 failures, 0 errors.\n"
    )
    suite = _report(rule_runner, result)
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("1", "1", "0")
    [failure] = _cases(suite)["wrong"].findall("failure")
    assert failure.text == "NOT SO: (= 5 (+ 2 2))\n"


def test_failures_reported_where_the_report_cannot_see_them_are_not_passed_over(rule_runner: RuleRunner) -> None:
    """Test code that changes how failures are reported while the tests run takes them out of sight.

    Here a fixture does. The failure is printed, and counted by clojure.test, as it should be.
    The report cannot say what it was, and must not say that nothing failed.
    """
    source = (
        f"(ns app.out-of-sight-test\n  {_REQUIRES})\n\n"
        "(use-fixtures :once\n"
        "  (fn [run]\n"
        "    (defmethod clojure.test/report :fail [event]\n"
        "      (clojure.test/with-test-out\n"
        "        (clojure.test/inc-report-counter :fail)\n"
        '        (println "NOT SO:" (pr-str (:expected event)))))\n'
        "    (run)))\n\n"
        "(deftest wrong\n  (is (= 5 (+ 2 2))))\n"
    )

    result = _run(rule_runner, "app/out_of_sight_test.clj", source)

    assert result.exit_code == 1
    assert "NOT SO: (= 5 (+ 2 2))\n" in result.stdout_bytes.decode()
    suite = _report(rule_runner, result)
    assert (suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("2", "0", "1")
    cases = _cases(suite)
    assert list(cases["wrong"]) == []
    [error] = cases["(not recorded in this report)"].findall("error")
    assert (error.get("message") or "").startswith("1 failed assertion(s) or error(s) were reported by clojure.test")


def test_run_that_ends_before_the_report_is_written_is_a_failed_test_without_one(rule_runner: RuleRunner) -> None:
    """The JVM is gone before the runner can write anything: a crash, or a timeout, looks so."""
    source = f"(ns app.exits-test\n  {_REQUIRES})\n\n(deftest exits\n  (System/exit 3))\n"

    result = _run(rule_runner, "app/exits_test.clj", source)

    assert result.exit_code == 3
    assert _reports(rule_runner, result) == {}


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("(deftest exits\n  (is false)\n  (System/exit 0))\n", id="in a test"),
        pytest.param("(use-fixtures :once (fn [run] (run) (System/exit 0)))\n\n(deftest fine\n  (is true))\n", id="in a fixture"),
        pytest.param("(deftest fine\n  (is true))\n\n(System/exit 0)\n", id="as it is loaded"),
        pytest.param("(deftest exits\n  (.halt (Runtime/getRuntime) 0))\n", id="without shutdown hooks"),
    ],
)
def test_run_that_ends_early_with_exit_code_0_is_a_failure(rule_runner: RuleRunner, source: str) -> None:
    result = _run(rule_runner, "app/exits_test.clj", f"(ns app.exits-test\n  {_REQUIRES})\n\n{source}")

    assert result.exit_code == 1
    assert "before the tests of app/exits_test.clj:tests were over" in result.stderr_bytes.decode()
    assert _reports(rule_runner, result) == {}


def test_failure_stays_one_if_a_shutdown_hook_ends_the_jvm_with_exit_code_0(rule_runner: RuleRunner) -> None:
    source = (
        f"(ns app.exits-test\n  {_REQUIRES})\n\n"
        "(deftest wrong\n  (.addShutdownHook (Runtime/getRuntime) (Thread. #(.halt (Runtime/getRuntime) 0)))\n  (is false))\n"
    )

    assert _run(rule_runner, "app/exits_test.clj", source).exit_code == 1


def test_tests_that_replace_what_writes_files_can_pass(rule_runner: RuleRunner) -> None:
    source = f"(ns app.spits-test\n  {_REQUIRES})\n\n(deftest fine\n  (alter-var-root #'spit (constantly (fn [& _])))\n  (is true))\n"

    result = _run(rule_runner, "app/spits_test.clj", source)

    assert result.exit_code == 0, result.stderr_bytes.decode()


def test_file_with_no_namespace_has_a_report_that_says_so(rule_runner: RuleRunner) -> None:
    """The comment spells out an `ns` form, which is no declaration of one. Nothing of the file is run."""
    result = _run(rule_runner, "app/nothing_test.clj", "; This file has no (ns app.nothing-test) form.\n(println 1)\n")

    assert result.exit_code == 1
    assert result.stdout_bytes == b""
    address = Address("app", target_name="tests", relative_file_path="nothing_test.clj")
    assert list(_reports(rule_runner, result)) == [f"{address.path_safe_spec}/TEST-app.nothing_test.xml"]
    suite = _report(rule_runner, result)
    assert (suite.get("name"), suite.get("tests"), suite.get("failures"), suite.get("errors")) == ("app.nothing_test", "1", "0", "1")
    [case] = suite.findall("testcase")
    assert (case.get("name"), case.get("classname")) == ("(finding the namespace)", "app.nothing_test")
    [error] = case.findall("error")
    assert error.text is not None
    assert error.text.startswith("app/nothing_test.clj declares no Clojure namespace")
    # That is said of a `.cljc` file alone, whose `ns` form can be for ClojureScript only.
    assert "ClojureScript" not in error.text
    assert result.stderr_bytes.decode() == error.text


def test_debug_run_is_not_troubled_by_the_report(rule_runner: RuleRunner) -> None:
    write_clojure_project(rule_runner, {"app/BUILD": _TESTS, "app/passes_test.clj": _PASSES})

    debug = rule_runner.request(TestDebugRequest, [_batch(rule_runner, "app/passes_test.clj")])

    assert debug.process is not None
    with mock_console(rule_runner.options_bootstrapper) as (_, stdio):
        assert rule_runner.run_interactive_process(debug.process).exit_code == 0
        assert "Ran 2 tests containing 3 assertions." in stdio.get_stdout()


def test_reports_of_one_run_are_written_side_by_side(rule_runner: RuleRunner) -> None:
    """Two files, each under two resolves, through the `test` goal with `[test].report` on.

    Pants puts the reports of every target of a run into one directory, so no two targets may
    name a file alike: not two files of one namespace's neighbours, nor one file run twice.
    """
    resolves = {"jvm-default": "3rdparty/jvm/default.lock", "other": "3rdparty/jvm/other.lock"}
    both = "parametrize('jvm-default', 'other')"
    write_clojure_project(
        rule_runner,
        {
            "3rdparty/jvm/BUILD": (
                "jvm_artifact(name='org.clojure_clojure', group='org.clojure', artifact='clojure', "
                f"version='{CLOJURE_VERSION}', resolve={both})\n"
            ),
            "3rdparty/jvm/other.lock": CLOJURE_LOCKFILE,
            "app/BUILD": f"clojure_tests(name='tests', resolve={both}, dependencies=['{_CLOJURE}'])\n",
            "app/passes_test.clj": _PASSES,
            "app/fails_test.clj": _FAILS,
        },
    )

    result = rule_runner.run_goal_rule(
        Test,
        global_args=[f"--jvm-resolves={resolves!r}", "--test-report", "--test-report-dir=reports"],
        args=["::"],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )

    assert result.exit_code == 1
    written = sorted(path.relative_to(rule_runner.build_root).as_posix() for path in Path(rule_runner.build_root, "reports").rglob("*.xml"))
    assert len(written) == 4
    assert sorted(Path(path).name for path in written) == [
        "TEST-app.fails-test.xml",
        "TEST-app.fails-test.xml",
        "TEST-app.passes-test.xml",
        "TEST-app.passes-test.xml",
    ]
    assert sorted({path.split("/")[1].rpartition("@resolve=")[2] for path in written}) == ["jvm-default", "other"]
    failures = {path: ET.parse(Path(rule_runner.build_root, path)).getroot().get("failures", "") for path in written}
    assert sorted(failures.values()) == ["0", "0", "1", "1"]


def test_test_that_outlasts_its_timeout_is_stopped_and_fails_without_a_report(rule_runner: RuleRunner) -> None:
    """Pants stops the JVM when the `timeout` of the target is up. The test has failed, and says why.

    The runner was stopped before it could write a report, so there is none, and that is not an
    error of its own.
    """
    source = f"(ns app.slow-test\n  {_REQUIRES})\n\n(deftest sleeps\n  (Thread/sleep 120000)\n  (is true))\n"
    write_clojure_project(
        rule_runner,
        {"app/BUILD": f"clojure_tests(name='tests', timeout=3, dependencies=['{_CLOJURE}'])\n", "app/slow_test.clj": source},
    )

    result = rule_runner.request(TestResult, [_batch(rule_runner, "app/slow_test.clj")])

    assert result.exit_code not in (0, None)
    output = result.stdout_bytes.decode() + result.stderr_bytes.decode()
    assert "Exceeded timeout of 3.0 seconds" in output
    assert _reports(rule_runner, result) == {}


def test_debug_request_has_the_debug_args_of_the_jvm_and_no_execution_slot(rule_runner: RuleRunner) -> None:
    """`pants test --debug` runs the one file in the foreground, with `[jvm].debug_args` before the main class.

    `[clojure-test-runner].execution_slot_var` is set as well, as a repository that uses it has
    it set for every run: the debug request is made all the same. (Pants gives a process that
    it runs in the foreground no slot, so there is nothing of it to look for in the request.)
    """
    write_clojure_project(rule_runner, {"app/BUILD": _TESTS, "app/passes_test.clj": _PASSES})
    set_options(rule_runner, ["--jvm-debug-args=['-Dfrom.debug.args=1']", "--clojure-test-runner-execution-slot-var=PANTS_EXECUTION_SLOT"])
    target = rule_runner.get_target(Address("app", target_name="tests", relative_file_path="passes_test.clj"))

    debug = rule_runner.request(TestDebugRequest, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(target),), None)])

    assert debug.process is not None
    process = debug.process.process
    assert "-Dfrom.debug.args=1" in process.argv
    assert process.argv.index("-Dfrom.debug.args=1") < process.argv.index("clojure.main")
    runner = process.argv.index("__clojure_test_runner.clj")
    assert process.argv[runner - 1] == "clojure.main"
    assert process.argv[runner + 1 : runner + 3] == ("run", "app.passes-test")
