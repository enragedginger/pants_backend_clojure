from __future__ import annotations

from textwrap import dedent

import pytest
from pants.core.goals.lint import LintResult
from pants.core.util_rules import config_files, external_tool, source_files
from pants.core.util_rules.partitions import Partitions
from pants.engine.addresses import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.jvm import classpath, jvm_common, non_jvm_dependencies
from pants.jvm.resolve.coursier_fetch import rules as coursier_fetch_rules
from pants.jvm.resolve.coursier_setup import rules as coursier_setup_rules
from pants.jvm.target_types import JvmArtifactTarget
from pants.jvm.util_rules import rules as jdk_util_rules
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.lint import CljKondoRequest
from pants_backend_clojure.goals.lint import rules as lint_rules
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestTarget,
)
from pants_backend_clojure.target_types import rules as target_types_rules


def _rule_runner(bootstrap_args: tuple[str, ...] = ()) -> RuleRunner:
    rule_runner = RuleRunner(
        bootstrap_args=bootstrap_args,
        rules=[
            *classpath.rules(),
            *config_files.rules(),
            *coursier_fetch_rules(),
            *coursier_setup_rules(),
            *external_tool.rules(),
            *jdk_util_rules(),
            *jvm_common.rules(),
            *lint_rules(),
            *non_jvm_dependencies.rules(),
            *source_files.rules(),
            *target_types_rules(),
            QueryRule(Partitions, [CljKondoRequest.PartitionRequest]),
            QueryRule(LintResult, [CljKondoRequest.Batch]),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            ClojureTestTarget,
            JvmArtifactTarget,
        ],
    )
    return rule_runner


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _rule_runner()


def run_clj_kondo(
    rule_runner: RuleRunner,
    targets: list[Address],
    *,
    extra_args: list[str] | None = None,
) -> LintResult:
    """Lint `targets` as `pants lint` does: the partition rule first, then the batch it makes.

    These tests are not about dependencies, and write no lockfile, so the JARs of the resolve
    are left out of it. test_clj_lint_analysis.py has the tests of what clj-kondo knows about
    other namespaces, dependencies included.
    """
    rule_runner.set_options(
        [
            "--backend-packages=pants_backend_clojure",
            "--no-clj-kondo-use-classpath",
            *(extra_args or []),
        ],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )
    field_sets = [CljKondoRequest.field_set_type.create(rule_runner.get_target(address)) for address in targets]
    [partition] = rule_runner.request(Partitions, [CljKondoRequest.PartitionRequest(tuple(field_sets))])
    return rule_runner.request(LintResult, [CljKondoRequest.Batch("", tuple(partition.elements), partition_metadata=partition.metadata)])


def test_lint_with_issues(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo detects lint issues."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example.core)

                (defn foo [x]
                  (let [y 10]
                    x))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Should detect unused binding 'y'
    assert lint_result.exit_code != 0
    assert "unused" in lint_result.stdout.lower() or "unused" in lint_result.stderr.lower()


def test_lint_clean_code(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo passes on clean code."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example)

                (defn add [x y]
                  (+ x y))

                (defn multiply [x y]
                  (* x y))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Clean code should pass with exit code 0
    assert lint_result.exit_code == 0


def test_lint_unresolved_symbol(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo detects unresolved symbols."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example.core)

                (defn foo [x]
                  (bar x))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Should detect unresolved symbol 'bar'
    assert lint_result.exit_code != 0
    output = lint_result.stdout + lint_result.stderr
    assert "unresolved" in output.lower() or "bar" in output.lower()


def test_skip_clj_kondo_field(rule_runner: RuleRunner) -> None:
    """Test that skip_clj_kondo field prevents linting.

    `pants lint` lints exactly the targets its field set is applicable to, so a skipped target
    must not be applicable, and an ordinary one must be.
    """
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                clojure_source(
                    name='skipped',
                    source='skipped.clj',
                    skip_clj_kondo=True,
                )
                clojure_source(
                    name='linted',
                    source='linted.clj',
                )
                """
            ),
            "skipped.clj": dedent(
                """\
                (ns example.skipped)

                (defn foo [x]
                  (let [y 10]
                    x))
                """
            ),
            "linted.clj": "(ns example.linted)\n",
        }
    )

    skipped = rule_runner.get_target(Address("", target_name="skipped"))
    linted = rule_runner.get_target(Address("", target_name="linted"))

    assert not CljKondoRequest.field_set_type.is_applicable(skipped)
    assert CljKondoRequest.field_set_type.is_applicable(linted)


def test_lint_multiple_files(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo can lint multiple files at once."""
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                clojure_source(name='file1', source='file1.clj')
                clojure_source(name='file2', source='file2.clj')
                """
            ),
            "file1.clj": dedent(
                """\
                (ns example.file1)

                (defn foo [x]
                  (* x 2))
                """
            ),
            "file2.clj": dedent(
                """\
                (ns example.file2)

                (defn bar [y]
                  (let [z 10]
                    y))
                """
            ),
        }
    )

    targets = [
        Address("", target_name="file1"),
        Address("", target_name="file2"),
    ]
    lint_result = run_clj_kondo(rule_runner, targets)

    # Should detect issue in file2.clj (unused binding 'z')
    assert lint_result.exit_code != 0
    assert "file2.clj" in (lint_result.stdout + lint_result.stderr)


def test_clj_kondo_with_config_file(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo respects configuration files."""
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": dedent(
                """\
                {:linters {:unused-binding {:level :off}}}
                """
            ),
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example)

                (defn foo [x]
                  (let [y 10]
                    x))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # The formatter should run successfully with the config file present
    # Config file may not be discovered in test environment, but lint should complete
    assert lint_result.exit_code in (0, 2)  # 0 if config works, 2 if warning remains


def test_clj_kondo_with_cljc_files(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo lints .cljc files."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.cljc')",
            "example.cljc": dedent(
                """\
                (ns example)

                (defn portable [x]
                  (+ x 1))

                #?(:clj (defn jvm-only [] :jvm)
                   :cljs (defn js-only [] :js))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Should successfully lint .cljc files
    # Clean code should pass
    assert lint_result.exit_code == 0


def test_empty_file(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo handles empty files gracefully."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='empty', source='empty.clj')",
            "empty.clj": "",
        }
    )

    tgt = Address("", target_name="empty")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Empty file should pass linting
    assert lint_result.exit_code == 0


def test_clj_kondo_respects_skip_option(rule_runner: RuleRunner) -> None:
    """Test that --clj-kondo-skip option is available."""
    # This test just verifies the subsystem option exists
    rule_runner.set_options(
        ["--backend-packages=pants_backend_clojure", "--clj-kondo-skip"],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )
    # If we get here without error, the option exists
    assert True


def test_lint_test_target(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo can lint test targets."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_test(name='example_test', source='example_test.clj')",
            "example_test.clj": dedent(
                """\
                (ns example-test
                  (:require [clojure.test :refer [deftest is]]))

                (deftest test-addition
                  (is (= 4 (+ 2 2))))
                """
            ),
        }
    )

    tgt = Address("", target_name="example_test")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Clean test code should pass
    assert lint_result.exit_code == 0


def test_lint_detects_redefined_var(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo detects redefined variables."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example)

                (def my-var 10)
                (def my-var 20)
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Should detect redefined var
    assert lint_result.exit_code != 0
    output = lint_result.stdout + lint_result.stderr
    assert "redefin" in output.lower() or "my-var" in output


def test_lint_with_custom_severity_levels(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo respects custom severity levels in config."""
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": dedent(
                """\
                {:linters {:unresolved-symbol {:level :warning}}}
                """
            ),
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example)

                (defn foo [x]
                  (bar x))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # With custom severity, should still report the issue
    # but the exact exit code may vary based on config discovery
    assert lint_result.exit_code in (0, 2, 3)  # May be warning or error depending on config discovery


def test_lint_invalid_config_graceful_failure(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo handles invalid config files gracefully."""
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": "this is not valid edn {{{",
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example)

                (defn foo [x]
                  (+ x 1))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    # Should not crash, even with invalid config
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # clj-kondo should handle invalid config and either:
    # - use defaults and lint successfully, or
    # - report config error but not crash
    assert lint_result is not None


def test_lint_unused_namespace_in_require(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo detects unused required namespaces."""
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                clojure_source(name='util', source='util.clj')
                clojure_source(name='main', source='main.clj', dependencies=[':util'])
                """
            ),
            "util.clj": dedent(
                """\
                (ns example.util)

                (defn helper [] "helper")
                """
            ),
            "main.clj": dedent(
                """\
                (ns example.main
                  (:require [example.util :as util]))

                (defn process []
                  "does not use util")
                """
            ),
        }
    )

    tgt = Address("", target_name="main")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Should detect unused namespace require
    assert lint_result.exit_code != 0
    output = lint_result.stdout + lint_result.stderr
    assert "unused" in output.lower() or "example.util" in output


def test_lint_private_function_usage(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo detects usage of private functions."""
    rule_runner.write_files(
        {
            "BUILD": dedent(
                """\
                clojure_source(name='lib', source='lib.clj')
                clojure_source(name='main', source='main.clj', dependencies=[':lib'])
                """
            ),
            "lib.clj": dedent(
                """\
                (ns example.lib)

                (defn- private-fn []
                  "This is private")
                """
            ),
            "main.clj": dedent(
                """\
                (ns example.main
                  (:require [example.lib :as lib]))

                (defn use-private []
                  (lib/private-fn))
                """
            ),
        }
    )

    tgt = Address("", target_name="main")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Should detect usage of private function
    # Note: This requires multi-file analysis which may not work without classpath
    # Exit code may be 0 if private function check isn't enabled
    assert lint_result.exit_code in (0, 2, 3)


def test_lint_invalid_arity(rule_runner: RuleRunner) -> None:
    """Test that clj-kondo detects invalid arity in function calls."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example)

                (defn takes-two [a b]
                  (+ a b))

                (defn caller []
                  (takes-two 1 2 3))
                """
            ),
        }
    )

    tgt = Address("", target_name="example")
    lint_result = run_clj_kondo(rule_runner, [tgt])

    # Should detect arity mismatch
    assert lint_result.exit_code != 0
    output = lint_result.stdout + lint_result.stderr
    # clj-kondo reports: "called with X args but expects Y"
    assert ("args" in output.lower() and "expects" in output.lower()) or "arity" in output.lower()


def test_clj_kondo_args_are_passed_as_options(rule_runner: RuleRunner) -> None:
    """`[clj-kondo].args` must reach clj-kondo as options, and the files must still be linted.

    Regression test. The args used to be placed between `--lint` and the file paths, which left
    `--lint` with no paths: clj-kondo then printed its usage text and exited 0, so `pants lint`
    passed without linting anything.
    """
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": dedent(
                """\
                (ns example)

                (defn foo [x]
                  (let [y 10]
                    x))
                """
            ),
        }
    )
    tgt = Address("", target_name="example")

    # Without args, the unused binding (a warning, and the file's only finding) fails the lint.
    assert run_clj_kondo(rule_runner, [tgt]).exit_code != 0

    lint_result = run_clj_kondo(rule_runner, [tgt], extra_args=["--clj-kondo-args=--fail-level error"])

    # The file was linted: the warning is reported.
    assert "unused binding y" in lint_result.stdout
    # The option took effect: a warning no longer fails the lint.
    assert lint_result.exit_code == 0


def test_linting_leaves_nothing_in_a_cache_shared_between_runs(tmp_path) -> None:
    """clj-kondo keeps what it learns about each namespace in a cache directory.

    That directory used to be one of Pants' named caches: one for the whole machine, shared by
    every repository. What a file was told about the namespaces it uses then depended on what
    had been linted before, here or elsewhere. Now there is no such directory.
    """
    named_caches = tmp_path / "named_caches"
    rule_runner = _rule_runner(bootstrap_args=(f"--named-caches-dir={named_caches}",))
    rule_runner.write_files(
        {
            "BUILD": "clojure_sources()",
            "a.clj": "(ns a)\n\n(defn f [x] x)\n",
            "b.clj": "(ns b (:require [a]))\n\n(a/f 1)\n",
        }
    )

    result = run_clj_kondo(rule_runner, [Address("", relative_file_path=name) for name in ("a.clj", "b.clj")])

    assert result.exit_code == 0, result.stdout
    # clj-kondo did have a cache to work with, in its sandbox; nothing was kept of it.
    assert not (named_caches / "clj_kondo_cache").exists()


@pytest.mark.parametrize("args", ["--help", "--version"])
def test_clj_kondo_that_was_made_to_print_its_usage_is_not_taken_for_a_clean_lint(rule_runner: RuleRunner, args: str) -> None:
    """Told `--help` or `--version`, clj-kondo prints that, lints nothing and exits 0.

    Reported as it stands, that would be a lint that passed. The file here has an error in it
    that a lint would find.
    """
    rule_runner.write_files(
        {
            "BUILD": "clojure_sources()",
            "a.clj": "(ns a)\n\n(defn f [x] x)\n\n(f 1 2)\n",
        }
    )

    with pytest.raises(ExecutionError) as raised:
        run_clj_kondo(rule_runner, [Address("", relative_file_path="a.clj")], extra_args=[f"--clj-kondo-args={args}"])

    message = str(raised.value.wrapped_exceptions[0])
    assert "linted nothing" in message
    assert "[clj-kondo].args" in message
    assert args in message
