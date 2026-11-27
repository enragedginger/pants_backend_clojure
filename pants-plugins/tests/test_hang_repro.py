"""Regression tests for the check goal hang caused by nested await Get() calls.

The root cause was nested `await Get()` in check.py and aot_compile.py which
violated the Pants Engine's async patterns, causing scheduler deadlocks.
"""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.core.goals.check import CheckResults
from pants.core.util_rules import config_files, external_tool, source_files, stripped_source_files, system_binaries
from pants.engine.addresses import Address, Addresses
from pants.jvm import classpath, jvm_common, non_jvm_dependencies
from pants.jvm.classpath import Classpath
from pants.jvm.goals import lockfile
from pants.jvm.resolve.coursier_fetch import rules as coursier_fetch_rules
from pants.jvm.resolve.coursier_setup import rules as coursier_setup_rules
from pants.jvm.target_types import JvmArtifactTarget
from pants.jvm.util_rules import rules as jdk_util_rules
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, QueryRule, RuleRunner
from pants_backend_clojure import compile_clj
from pants_backend_clojure.goals import check as check_goal
from pants_backend_clojure.goals.check import ClojureCheckFieldSet, ClojureCheckRequest
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import (
    ClojureSourceTarget,
)
from pants_backend_clojure.target_types import rules as target_types_rules
from tests.clojure_test_fixtures import write_clojure_project


@pytest.fixture
def rule_runner() -> RuleRunner:
    """Create a minimal rule runner for hang reproduction."""
    rule_runner = RuleRunner(
        preserve_tmpdirs=True,
        rules=[
            *classpath.rules(),
            *compile_clj.rules(),
            *config_files.rules(),
            *coursier_fetch_rules(),
            *coursier_setup_rules(),
            *external_tool.rules(),
            *jdk_util_rules(),
            *jvm_common.rules(),
            *namespace_analysis_rules(),
            *non_jvm_dependencies.rules(),
            *source_files.rules(),
            *stripped_source_files.rules(),
            *system_binaries.rules(),
            *target_types_rules(),
            *check_goal.rules(),
            *lockfile.rules(),
            QueryRule(CheckResults, [ClojureCheckRequest]),
            QueryRule(Classpath, [Addresses]),
        ],
        target_types=[
            ClojureSourceTarget,
            JvmArtifactTarget,
        ],
    )
    return rule_runner


_JVM_RESOLVES = {
    "jvm-default": "3rdparty/jvm/default.lock",
}


def test_check_does_not_hang_with_clojure_dependency(rule_runner: RuleRunner) -> None:
    """Verify that check goal completes when source depends on jvm_artifact(clojure)."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_source(name="example", source="example.clj", dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "example.clj": dedent(
                """\
                (ns example)
                (defn greet [name]
                  (str "Hello, " name))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(_JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)
    tgt = rule_runner.get_target(Address(spec_path="", target_name="example"))
    field_set = ClojureCheckFieldSet.create(tgt)

    # This is where the hang occurs
    results = rule_runner.request(
        CheckResults,
        [ClojureCheckRequest([field_set])],
    )

    assert len(results.results) == 1
    assert results.results[0].exit_code == 0


def test_check_does_not_hang_with_target_creation_only(rule_runner: RuleRunner) -> None:
    """Verify that target creation alone does not hang."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_source(name="example", source="example.clj", dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "example.clj": dedent(
                """\
                (ns example)
                (defn greet [name]
                  (str "Hello, " name))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(_JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="example"))
    assert tgt is not None


def test_check_does_not_hang_with_classpath_resolution(rule_runner: RuleRunner) -> None:
    """Verify that classpath resolution alone does not hang."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": 'clojure_source(name="example", source="example.clj", dependencies=["3rdparty/jvm:org.clojure_clojure"])',
            "example.clj": dedent(
                """\
                (ns example)
                (defn greet [name]
                  (str "Hello, " name))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(_JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    classpath = rule_runner.request(Classpath, [Addresses([Address(spec_path="", target_name="example")])])
    assert classpath is not None


def test_check_does_not_hang_without_artifact_dependency(rule_runner: RuleRunner) -> None:
    """Verify that check goal completes when source has no jvm_artifact dependency."""
    write_clojure_project(
        rule_runner,
        {
            # NOTE: No dependencies field - no jvm_artifact dependency
            "BUILD": 'clojure_source(name="example", source="example.clj")',
            "example.clj": dedent(
                """\
                (ns example)
                (defn greet [name]
                  (str "Hello, " name))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(_JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)
    tgt = rule_runner.get_target(Address(spec_path="", target_name="example"))
    field_set = ClojureCheckFieldSet.create(tgt)

    results = rule_runner.request(
        CheckResults,
        [ClojureCheckRequest([field_set])],
    )

    assert len(results.results) == 1
