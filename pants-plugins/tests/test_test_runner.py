from __future__ import annotations

from textwrap import dedent

import pytest
from pants.backend.java.target_types import JavaSourcesGeneratorTarget
from pants.core.goals.package import rules as package_rules
from pants.core.goals.test import TestResult
from pants.core.goals.test import rules as core_test_rules
from pants.core.target_types import FilesGeneratorTarget, FileTarget
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.rules import QueryRule
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from pants_backend_clojure.goals.test import rules as clojure_test_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)
from tests.clojure_test_fixtures import JVM_BASE_RULES, JVM_RESOLVES, write_clojure_project


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        preserve_tmpdirs=True,
        rules=[
            *JVM_BASE_RULES,
            *artifact_mapper.rules(),
            *clojure_test_rules(),
            *external_tool.rules(),
            *namespace_analysis_rules(),
            *core_test_rules(),
            *package_rules(),
            QueryRule(TestResult, [ClojureTestRequest.Batch]),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            ClojureTestTarget,
            ClojureTestsGeneratorTarget,
            JvmArtifactTarget,
            JavaSourcesGeneratorTarget,
            FileTarget,
            FilesGeneratorTarget,
        ],
    )
    return rule_runner


def run_clojure_test(
    rule_runner: RuleRunner,
    target_name: str,
    relative_file_path: str,
    *,
    spec_path: str = "",
    extra_args: list[str] | None = None,
) -> TestResult:
    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
        *(extra_args or []),
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)
    tgt = rule_runner.get_target(Address(spec_path=spec_path, target_name=target_name, relative_file_path=relative_file_path))
    return rule_runner.request(
        TestResult,
        [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(tgt),), None)],
    )


def test_simple_passing_test(rule_runner: RuleRunner) -> None:
    """Test that a simple passing test succeeds."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example_test.clj": dedent(
                """\
                (ns example-test
                  (:require [clojure.test :refer [deftest is testing]]))

                (deftest test-addition
                  (testing "Basic addition"
                    (is (= 4 (+ 2 2)))
                    (is (= 0 (+ -1 1)))))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "example_test.clj")

    assert result.exit_code == 0
    stdout_text = result.stdout_bytes.decode()
    assert "test-addition" in stdout_text or "example-test" in stdout_text


def test_simple_failing_test(rule_runner: RuleRunner) -> None:
    """Test that a failing test returns non-zero exit code."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "failure_test.clj": dedent(
                """\
                (ns failure-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-failure
                  (is (= 5 (+ 2 2)) "2 + 2 should equal 4, not 5"))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "failure_test.clj")

    assert result.exit_code != 0
    output = (result.stdout_bytes + result.stderr_bytes).decode()
    assert "FAIL" in output or "failed" in output.lower()


def test_test_that_ends_within_its_timeout_passes(rule_runner: RuleRunner) -> None:
    """A `timeout` that is not reached changes nothing. (One that is: test_test_runner_reports.py.)"""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    timeout=120,
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "timeout_test.clj": dedent(
                """\
                (ns timeout-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-quick
                  (is (= 4 (+ 2 2))))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "timeout_test.clj")

    # Should succeed (not timeout)
    assert result.exit_code == 0


def test_test_with_clojure_source_dependencies(rule_runner: RuleRunner) -> None:
    """Test that tests can depend on clojure_source targets."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_source(
                    name='lib',
                    source='calculator.clj',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )

                clojure_tests(
                    name='tests',
                    dependencies=[
                        ':lib',
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "calculator.clj": dedent(
                """\
                (ns calculator)

                (defn add [a b]
                  (+ a b))

                (defn multiply [a b]
                  (* a b))
                """
            ),
            "calculator_test.clj": dedent(
                """\
                (ns calculator-test
                  (:require [clojure.test :refer [deftest is testing]]
                            [calculator :as calc]))

                (deftest test-calculator
                  (testing "Addition"
                    (is (= 5 (calc/add 2 3)))
                    (is (= 0 (calc/add -1 1))))
                  (testing "Multiplication"
                    (is (= 6 (calc/multiply 2 3)))
                    (is (= 0 (calc/multiply 5 0)))))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "calculator_test.clj")

    # Test should pass - verifies clojure_source dependencies work
    assert result.exit_code == 0


def test_test_failure_with_assertion_message(rule_runner: RuleRunner) -> None:
    """Test that assertion failure messages appear in output."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "assertion_test.clj": dedent(
                """\
                (ns assertion-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-with-custom-message
                  (is (= 100 (* 10 11)) "Expected 10 * 11 to equal 100"))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "assertion_test.clj")

    assert result.exit_code != 0
    output = (result.stdout_bytes + result.stderr_bytes).decode()
    # Verify failure message contains the custom assertion message
    assert "Expected 10 * 11 to equal 100" in output or "expected" in output.lower()


def test_test_with_extra_env_vars(rule_runner: RuleRunner) -> None:
    """Test that extra_env_vars field passes environment variables to tests."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_test(
                    name='tests',
                    source='env_test.clj',
                    extra_env_vars=['TEST_VAR=test_value', 'ANOTHER_VAR=42'],
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "env_test.clj": dedent(
                """\
                (ns env-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-environment-variables
                  (is (= "test_value" (System/getenv "TEST_VAR"))
                      "TEST_VAR should be set to test_value")
                  (is (= "42" (System/getenv "ANOTHER_VAR"))
                      "ANOTHER_VAR should be set to 42"))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "env_test.clj")

    assert result.exit_code == 0


def test_test_with_global_extra_env_vars(rule_runner: RuleRunner) -> None:
    """Test that [test].extra_env_vars passes environment variables to tests."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_test(
                    name='tests',
                    source='env_test.clj',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "env_test.clj": dedent(
                """\
                (ns env-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-global-env-var
                  (is (= "global_value" (System/getenv "GLOBAL_TEST_VAR"))
                      "GLOBAL_TEST_VAR should be set via [test].extra_env_vars"))
                """
            ),
        },
    )

    result = run_clojure_test(
        rule_runner,
        "tests",
        "env_test.clj",
        extra_args=["--test-extra-env-vars=['GLOBAL_TEST_VAR=global_value']"],
    )

    assert result.exit_code == 0


def test_missing_namespace_declaration_fails(rule_runner: RuleRunner) -> None:
    """A test file with no namespace is a failed test, with a message that says so.

    It is not an error: an error would stop the whole run for the sake of one file (see
    test_test_runner_namespace.py for a run over two files). The comment in the file spells out
    an `ns` form, which is no declaration of one.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "no_namespace_test.clj": dedent(
                """\
                ; This file has no (ns no-namespace-test) form.
                (require '[clojure.test :refer [deftest is]])

                (deftest test-something
                  (is (= 4 (+ 2 2))))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "no_namespace_test.clj")

    assert result.exit_code == 1
    assert result.stdout_bytes == b""
    message = result.stderr_bytes.decode()
    assert message.startswith("no_namespace_test.clj declares no Clojure namespace")
    assert "ClojureScript" not in message


def test_syntax_error_in_test_fails_with_message(rule_runner: RuleRunner) -> None:
    """Test that syntax errors in test files produce clear error messages."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "syntax_error_test.clj": dedent(
                """\
                (ns syntax-error-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-with-syntax-error
                  ; Missing closing parenthesis
                  (is (= 4 (+ 2 2))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "syntax_error_test.clj")

    # Syntax errors should cause non-zero exit
    assert result.exit_code != 0
    output = (result.stdout_bytes + result.stderr_bytes).decode()
    # Verify error message mentions syntax/EOF/parsing issue
    assert any(keyword in output.lower() for keyword in ["eof", "syntax", "unexpected", "parse", "read"])


def test_namespace_with_metadata_passes(rule_runner: RuleRunner) -> None:
    """Test that the test runner handles metadata on the ns form."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example_metadata_test.clj": dedent(
                """\
                (ns ^{:doc "Tests with metadata on ns form."}
                  example-metadata-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-with-metadata-ns
                  (is (= 1 1)))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "example_metadata_test.clj")

    assert result.exit_code == 0


def test_file_target_available_in_sandbox(rule_runner: RuleRunner) -> None:
    """Test that a file() target dependency is available in the test sandbox."""
    write_clojure_project(
        rule_runner,
        {
            "data/BUILD": dedent(
                """\
                file(name="test-data", source="test-data.txt")
                """
            ),
            "data/test-data.txt": "hello world",
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                        'data:test-data',
                    ],
                )
                """
            ),
            "file_test.clj": dedent(
                """\
                (ns file-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest read-file-test
                  (is (= "hello world" (slurp "data/test-data.txt"))))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "file_test.clj")

    assert result.exit_code == 0


def test_files_generator_available_in_sandbox(rule_runner: RuleRunner) -> None:
    """Test that a files() generator target dependency is available in the test sandbox."""
    write_clojure_project(
        rule_runner,
        {
            "data/BUILD": dedent(
                """\
                files(name="test-data", sources=["*.txt"])
                """
            ),
            "data/file1.txt": "content one",
            "data/file2.txt": "content two",
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                        'data:test-data',
                    ],
                )
                """
            ),
            "files_test.clj": dedent(
                """\
                (ns files-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest read-files-test
                  (is (= "content one" (slurp "data/file1.txt")))
                  (is (= "content two" (slurp "data/file2.txt"))))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "files_test.clj")

    assert result.exit_code == 0


def test_test_with_extra_jvm_options(rule_runner: RuleRunner) -> None:
    """`[clojure-test-runner].jvm_options` reach the JVM that runs the tests, each as it is written.

    An option is one element of the list, spaces and all: it is not split into words.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=['3rdparty/jvm:org.clojure_clojure'],
                )
                """
            ),
            "jvm_opts_test.clj": dedent(
                """\
                (ns jvm-opts-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest jvm-option-test
                  (is (= "hello world" (System/getProperty "test.property"))))
                """
            ),
        },
    )

    result = run_clojure_test(
        rule_runner,
        "tests",
        "jvm_opts_test.clj",
        extra_args=["--clojure-test-runner-jvm-options=['-Dtest.property=hello world']"],
    )

    assert result.exit_code == 0


def test_test_execution_slot_var(rule_runner: RuleRunner) -> None:
    """Test that --clojure-test-runner-execution-slot-var exposes a slot id env var.

    Only checks that the option forwards a slot id to the child JVM. Uniqueness
    across concurrent processes is guaranteed by Pants core and not exercised here.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=['3rdparty/jvm:org.clojure_clojure'],
                )
                """
            ),
            "slot_test.clj": dedent(
                """\
                (ns slot-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest slot-env-var-is-set
                  (let [slot (System/getenv "PANTS_EXECUTION_SLOT")]
                    (is (some? slot)
                        "PANTS_EXECUTION_SLOT should be set when execution_slot_var is configured")
                    (is (re-matches #"\\d+" (or slot ""))
                        "PANTS_EXECUTION_SLOT should be a non-negative integer")))
                """
            ),
        },
    )

    result = run_clojure_test(
        rule_runner,
        "tests",
        "slot_test.clj",
        extra_args=["--clojure-test-runner-execution-slot-var=PANTS_EXECUTION_SLOT"],
    )

    assert result.exit_code == 0


def test_test_execution_slot_var_unset_by_default(rule_runner: RuleRunner) -> None:
    """When execution_slot_var is not set, the env var must not be present."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=['3rdparty/jvm:org.clojure_clojure'],
                )
                """
            ),
            "no_slot_test.clj": dedent(
                """\
                (ns no-slot-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest slot-env-var-is-not-set
                  (is (nil? (System/getenv "PANTS_EXECUTION_SLOT"))
                      "PANTS_EXECUTION_SLOT should not leak in when not configured"))
                """
            ),
        },
    )

    result = run_clojure_test(rule_runner, "tests", "no_slot_test.clj")

    assert result.exit_code == 0


def test_jvm_options_of_the_user_come_after_the_runners_own(rule_runner: RuleRunner) -> None:
    """The runner has `clojure.main` print what it knows of an exception that it ends on.

    A JVM takes the last of two settings of one property, so an option of the user's that says
    otherwise is the one that holds: here, the file that `clojure.main` writes by default.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": "clojure_tests(name='tests', dependencies=['3rdparty/jvm:org.clojure_clojure'])\n",
            "broken_test.clj": (
                "(ns broken-test\n  (:require [clojure.test :refer [deftest is]]))\n\n(deftest one\n  (is (no-such-function)))\n"
            ),
        },
    )

    result = run_clojure_test(
        rule_runner, "tests", "broken_test.clj", extra_args=["--clojure-test-runner-jvm-options=['-Dclojure.main.report=file']"]
    )

    assert result.exit_code == 1
    stderr = result.stderr_bytes.decode()
    assert "Full report at:" in stderr
    assert ":clojure.main/trace" not in stderr
