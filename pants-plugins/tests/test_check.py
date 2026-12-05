from __future__ import annotations

import uuid
from collections.abc import Iterable
from textwrap import dedent

import pytest
from pants.core.goals.check import CheckResults
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, QueryRule, RuleRunner
from pants_backend_clojure.goals import check as check_goal
from pants_backend_clojure.goals.check import ClojureCheckFieldSet, ClojureCheckRequest
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
)
from tests.clojure_test_fixtures import JVM_BASE_RULES, JVM_RESOLVES, write_clojure_project


def _make_rule_runner(bootstrap_args: Iterable[str] = ()) -> RuleRunner:
    return RuleRunner(
        preserve_tmpdirs=True,
        bootstrap_args=bootstrap_args,
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *namespace_analysis_rules(),
            *check_goal.rules(),
            QueryRule(CheckResults, [ClojureCheckRequest]),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            JvmArtifactTarget,
        ],
    )


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _make_rule_runner()


def run_clojure_check(
    rule_runner: RuleRunner,
    target_name: str,
    relative_file_path: str,
    *,
    extra_args: list[str] | None = None,
) -> CheckResults:
    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
        *(extra_args or []),
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)
    tgt = rule_runner.get_target(Address(spec_path="", target_name=target_name, relative_file_path=relative_file_path))
    field_set = ClojureCheckFieldSet.create(tgt)
    return rule_runner.request(
        CheckResults,
        [ClojureCheckRequest([field_set])],
    )


def test_check_valid_clojure_code(rule_runner: RuleRunner) -> None:
    """Test that valid Clojure code passes check."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "example.clj": dedent(
                """\
                (ns example)
                (defn greet [name]
                  (str "Hello, " name))
                """
            ),
        },
    )

    results = run_clojure_check(rule_runner, "", "example.clj")
    assert len(results.results) == 1
    assert results.results[0].exit_code == 0


def test_check_syntax_error(rule_runner: RuleRunner) -> None:
    """Test that syntax errors cause check to fail."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "bad.clj": dedent(
                """\
                (ns bad)
                (defn broken [x y
                """
            ),
        },
    )

    results = run_clojure_check(rule_runner, "", "bad.clj")
    assert len(results.results) == 1
    assert results.results[0].exit_code != 0
    output = results.results[0].stdout + results.results[0].stderr
    assert "Failed to load" in output or "EOF" in output


def test_check_undefined_symbol(rule_runner: RuleRunner) -> None:
    """Test that undefined symbols cause check to fail."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "undef.clj": dedent(
                """\
                (ns undef)
                (defn foo [] (unknown-function 42))
                """
            ),
        },
    )

    results = run_clojure_check(rule_runner, "", "undef.clj")
    assert len(results.results) == 1
    assert results.results[0].exit_code != 0


def test_check_java_interop(rule_runner: RuleRunner) -> None:
    """Test that Java interop works in check."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "java_interop.clj": dedent(
                """\
                (ns java-interop
                  (:import [java.util ArrayList HashMap]))

                (defn make-list [] (ArrayList.))
                (defn make-map [] (HashMap.))
                """
            ),
        },
    )

    results = run_clojure_check(rule_runner, "", "java_interop.clj")
    assert len(results.results) == 1
    assert results.results[0].exit_code == 0


def test_check_skip_option(rule_runner: RuleRunner) -> None:
    """Test that --clojure-check-skip skips checking."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "bad.clj": "(ns bad) (defn broken",
        },
    )

    # With skip, even broken code should pass (no results)
    results = run_clojure_check(
        rule_runner,
        "",
        "bad.clj",
        extra_args=["--clojure-check-skip"],
    )
    # When skipped, there should be no results
    assert len(results.results) == 0


def test_check_detects_arity_mismatch(rule_runner: RuleRunner) -> None:
    """Test that check detects function calls with wrong arity."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "arity_error.clj": dedent(
                """\
                (ns arity-error)

                (defn takes-two-args [x y]
                  (+ x y))

                ; Call with wrong number of arguments
                (takes-two-args 1 2 3)
                """
            ),
        },
    )

    results = run_clojure_check(rule_runner, "", "arity_error.clj")

    # Should fail due to arity mismatch
    assert results.results[0].exit_code != 0


def test_check_with_macro_usage(rule_runner: RuleRunner) -> None:
    """Test checking code that uses macros."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "macros.clj": dedent(
                """\
                (ns macros)

                ; Use core macros
                (defn process-items [items]
                  (when (seq items)
                    (map inc items)))
                """
            ),
        },
    )

    results = run_clojure_check(rule_runner, "", "macros.clj")

    # Should pass - valid macro usage
    assert results.results[0].exit_code == 0


def test_check_rechecks_an_edited_file_under_nailgun() -> None:
    """A file that passed check and was then broken must fail the next check.

    Regression test. With nailgun enabled (the Pants default) the check used to run in a JVM
    that Pants keeps alive and reuses for later runs with the same classpath. In a JVM that has
    already loaded a namespace, `(require 'example)` does nothing, so the edited file was never
    read and the check passed.

    The test can only catch that while the reused JVM survives the check script's `System/exit`,
    which nailgun arranges with a security manager. That holds on the JDK the tests use (11); on
    a JDK without security managers the first check would end the JVM and this test would pass
    with or without the fix.
    """
    # Nailgun is an execution option, read once when the scheduler is created, so it can only be
    # set through bootstrap args (`set_options` is too late). It is on by default; naming it
    # keeps this test meaningful if that default ever changes.
    rule_runner = _make_rule_runner(bootstrap_args=["--process-execution-local-enable-nailgun"])
    assert rule_runner.options_bootstrapper.bootstrap_options.for_global_scope().process_execution_local_enable_nailgun

    # Unique per run, so neither check can be answered from the process cache: a cache hit on
    # the first check would leave no JVM holding the namespace, and the bug would not show.
    run_id = uuid.uuid4().hex

    def write_example(greet_body: str) -> None:
        write_clojure_project(
            rule_runner,
            {
                "BUILD": 'clojure_sources(dependencies=["3rdparty/jvm:org.clojure_clojure"])',
                "example.clj": f'(ns example)\n(def run-id "{run_id}")\n(defn greet [name] {greet_body})\n',
            },
        )

    write_example('(str "Hello, " name)')
    first = run_clojure_check(rule_runner, "", "example.clj")
    assert first.results[0].exit_code == 0

    write_example("(missing-fn name)")
    second = run_clojure_check(rule_runner, "", "example.clj")
    assert second.results[0].exit_code != 0
    assert "missing-fn" in second.results[0].stdout + second.results[0].stderr
