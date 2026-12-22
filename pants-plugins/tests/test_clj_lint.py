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


@pytest.fixture
def rule_runner_that_sees_clj_kondo_config() -> RuleRunner:
    """Pants ignores directories whose names start with a dot. A repository that wants its
    `.clj-kondo/` used un-ignores it, as this does."""
    return _rule_runner(bootstrap_args=("--pants-ignore=+['!/.clj-kondo/']",))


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
    assert "unused binding y" in lint_result.stdout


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
    assert "Unresolved symbol: bar" in lint_result.stdout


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
    assert "file2.clj:4:9: warning: unused binding z" in lint_result.stdout
    assert "file1.clj:1:5: error: Namespace name does not match file name" in lint_result.stdout


_HAS_AN_UNUSED_BINDING = dedent(
    """\
    (ns example)

    (defn foo [x]
      (let [y 10]
        x))
    """
)
_UNUSED_BINDING_OFF = "{:linters {:unused-binding {:level :off}}}\n"


def test_clj_kondo_with_config_file(rule_runner_that_sees_clj_kondo_config: RuleRunner) -> None:
    """The repository's `.clj-kondo/config.edn` is in force: here it switches a linter off."""
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": _UNUSED_BINDING_OFF,
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": _HAS_AN_UNUSED_BINDING,
        }
    )

    lint_result = run_clj_kondo(rule_runner, [Address("", target_name="example")])

    assert lint_result.exit_code == 0
    assert "unused binding" not in lint_result.stdout


def test_clj_kondo_config_file_is_not_seen_while_pants_ignores_the_directory(rule_runner: RuleRunner) -> None:
    """With Pants' default `pants_ignore` the same config file does nothing, and the warning it would silence is there."""
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": _UNUSED_BINDING_OFF,
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": _HAS_AN_UNUSED_BINDING,
        }
    )

    lint_result = run_clj_kondo(rule_runner, [Address("", target_name="example")])

    assert lint_result.exit_code == 2
    assert "example.clj:4:9: warning: unused binding y" in lint_result.stdout


# A macro that binds a name, which clj-kondo reports as unresolved unless it is told how to read it.
_USES_A_MACRO = """\
(ns example
  (:require [lib.macros :refer [with-thing]]))

(defn run []
  (with-thing [x 1] x))
"""
_UNRESOLVED = "Unresolved symbol: x"


@pytest.mark.parametrize(
    "configs",
    [
        pytest.param(
            {
                ".clj-kondo/config.edn": '{:config-paths ["../lib/exports/org/lib"]}\n',
                "lib/exports/org/lib/config.edn": "{:lint-as {lib.macros/with-thing clojure.core/let}}\n",
            },
            id="outside-the-config-directory",
        ),
        pytest.param(
            {
                ".clj-kondo/config.edn": '{:config-paths ["extra"]}\n',
                ".clj-kondo/extra/config.edn": "{:lint-as {lib.macros/with-thing clojure.core/let}}\n",
            },
            id="inside-the-config-directory",
        ),
        pytest.param(
            {
                ".clj-kondo/config.edn": '{:config-paths ["../a"]}\n',
                "a/config.edn": '{:config-paths ["../b"]}\n',
                "b/config.edn": '{:config-paths ["../a"] :lint-as {lib.macros/with-thing clojure.core/let}}\n',
            },
            id="named-by-another-one",
        ),
        pytest.param(
            {
                ".clj-kondo/config.edn": '{:config-paths ["../lib/exports/org/lib"]}\n',
                "lib/exports/org/lib/config.edn": "{:hooks {:analyze-call {lib.macros/with-thing hooks.lib/with-thing}}}\n",
                "lib/exports/org/lib/hooks/lib.clj_kondo": (
                    "(ns hooks.lib (:require [clj-kondo.hooks-api :as api]))\n"
                    "(defn with-thing [{:keys [node]}]\n"
                    "  {:node (api/list-node (list* (api/token-node 'let) (rest (:children node))))})\n"
                ),
            },
            id="with-hooks",
        ),
    ],
)
def test_directories_that_config_paths_names_are_used(
    rule_runner_that_sees_clj_kondo_config: RuleRunner, caplog: pytest.LogCaptureFixture, configs: dict[str, str]
) -> None:
    rule_runner = rule_runner_that_sees_clj_kondo_config
    sources = {"BUILD": "clojure_source(name='example', source='example.clj')", "example.clj": _USES_A_MACRO}

    rule_runner.write_files({**sources, **configs, ".clj-kondo/config.edn": "{}\n"})
    assert _UNRESOLVED in run_clj_kondo(rule_runner, [Address("", target_name="example")]).stdout

    rule_runner.write_files(configs)
    lint_result = run_clj_kondo(rule_runner, [Address("", target_name="example")])

    assert _UNRESOLVED not in lint_result.stdout
    assert lint_result.exit_code == 0
    assert ":config-paths" not in caplog.text


@pytest.mark.parametrize("path", ["../missing", "missing", "../../elsewhere", "/etc", ".."])
def test_config_path_that_pants_cannot_use_gives_a_warning(
    rule_runner_that_sees_clj_kondo_config: RuleRunner, caplog: pytest.LogCaptureFixture, path: str
) -> None:
    """clj-kondo passes over such a path in silence."""
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": f'{{:config-paths ["{path}"]}}\n',
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": "(ns example)\n",
        }
    )

    lint_result = run_clj_kondo(rule_runner, [Address("", target_name="example")])

    assert lint_result.exit_code == 0
    assert caplog.text.count(f"without the configuration in '{path}'") == 1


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


@pytest.mark.parametrize(("option", "partitions"), [("--clj-kondo-skip", 0), ("--no-clj-kondo-skip", 1)])
def test_clj_kondo_skip_option_leaves_nothing_to_lint(rule_runner: RuleRunner, option: str, partitions: int) -> None:
    """`[clj-kondo].skip` is for this backend to honour: it makes its own partitions, and with the
    option set there are to be none, so nothing is analysed and nothing linted."""
    rule_runner.write_files({"BUILD": "clojure_source(name='example', source='example.clj')", "example.clj": "(ns example)\n"})
    rule_runner.set_options(
        ["--backend-packages=pants_backend_clojure", "--no-clj-kondo-use-classpath", option],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )
    field_set = CljKondoRequest.field_set_type.create(rule_runner.get_target(Address("", target_name="example")))

    made = rule_runner.request(Partitions, [CljKondoRequest.PartitionRequest((field_set,))])

    assert len(list(made)) == partitions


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
    assert "redefined var #'example/my-var" in lint_result.stdout


def test_lint_with_custom_severity_levels(rule_runner_that_sees_clj_kondo_config: RuleRunner) -> None:
    """An unresolved symbol is an error by default. The config makes it a warning, and the exit code follows."""
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": "{:linters {:unresolved-symbol {:level :warning}}}\n",
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": "(ns example)\n\n(defn foo [x]\n  (bar x))\n",
        }
    )

    lint_result = run_clj_kondo(rule_runner, [Address("", target_name="example")])

    assert "example.clj:4:4: warning: Unresolved symbol: bar" in lint_result.stdout
    assert lint_result.exit_code == 2


def test_config_file_that_clj_kondo_cannot_read_fails_the_lint_and_says_where_to_look(
    rule_runner_that_sees_clj_kondo_config: RuleRunner,
) -> None:
    """clj-kondo itself falls over on a `config.edn` that is not EDN. That is not a clean lint,
    and its stack trace alone does not say that the configuration is what to look at."""
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": "this is not valid edn {{{",
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": "(ns example)\n\n(defn foo [x]\n  (+ x 1))\n",
        }
    )

    with pytest.raises(ExecutionError) as raised:
        run_clj_kondo(rule_runner, [Address("", target_name="example")])

    message = str(raised.value.wrapped_exceptions[0])
    assert "clj-kondo failed (exit code 124)" in message
    assert "`.clj-kondo/` directory" in message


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
    assert "namespace example.util is required but never used" in lint_result.stdout


def test_lint_private_function_usage(rule_runner: RuleRunner) -> None:
    """A call to another namespace's private function is found: the other file is known, though it is not being linted."""
    rule_runner.write_files(
        {
            "example/BUILD": dedent(
                """\
                clojure_source(name='lib', source='lib.clj')
                clojure_source(name='main', source='main.clj', dependencies=[':lib'])
                """
            ),
            "example/lib.clj": '(ns example.lib)\n\n(defn- private-fn []\n  "This is private")\n',
            "example/main.clj": "(ns example.main\n  (:require [example.lib :as lib]))\n\n(defn use-private []\n  (lib/private-fn))\n",
        }
    )

    lint_result = run_clj_kondo(rule_runner, [Address("example", target_name="main")])

    assert lint_result.exit_code == 3
    assert "example/main.clj:5:3: error: #'example.lib/private-fn is private" in lint_result.stdout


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
    assert "example/takes-two is called with 3 args but expects 2" in lint_result.stdout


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


def test_skipped_clj_kondo_does_not_look_at_the_rest_of_the_repository(rule_runner: RuleRunner) -> None:
    """Building what clj-kondo lints against means reading every BUILD file. With `[clj-kondo].skip`
    none of that is done, so a BUILD file that cannot be read, somewhere else, is no obstacle."""
    rule_runner.write_files(
        {
            "BUILD": "clojure_source(name='example', source='example.clj')",
            "example.clj": "(ns example)\n",
            "elsewhere/BUILD": "no_such_target_type(name='broken')\n",
        }
    )
    rule_runner.set_options(
        ["--backend-packages=pants_backend_clojure", "--no-clj-kondo-use-classpath", "--clj-kondo-skip"],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )
    field_set = CljKondoRequest.field_set_type.create(rule_runner.get_target(Address("", target_name="example")))

    assert len(list(rule_runner.request(Partitions, [CljKondoRequest.PartitionRequest((field_set,))]))) == 0


@pytest.mark.parametrize("args", ["--dependencies", "--skip-lint", "--cache-dir=elsewhere", "--cache=false"])
def test_args_that_would_keep_clj_kondo_from_linting_are_refused(rule_runner: RuleRunner, args: str) -> None:
    """With `--dependencies` or `--skip-lint`, clj-kondo reports nothing and every lint passes.

    With its cache moved or switched off, it loses what it was told of the other files. The
    file here calls a function of another file with too many arguments, which a lint finds.
    """
    rule_runner.write_files(
        {
            "app/BUILD": "clojure_sources()",
            "app/a.clj": "(ns app.a)\n\n(defn f [x] x)\n",
            "app/b.clj": "(ns app.b\n  (:require [app.a :as a]))\n\n(defn g []\n  (a/f 1 2))\n",
        }
    )

    with pytest.raises(ExecutionError) as raised:
        run_clj_kondo(rule_runner, [Address("app", relative_file_path="b.clj")], extra_args=[f"--clj-kondo-args={args}"])

    message = str(raised.value.wrapped_exceptions[0])
    assert "[clj-kondo].args" in message
    assert args in message
