from __future__ import annotations

from textwrap import dedent

import pytest
from pants.core.goals.lint import LintResult
from pants.core.util_rules.partitions import Partitions
from pants.engine.addresses import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.goals.lint import CljKondoRequest
from pants_backend_clojure.goals.lint import rules as lint_rules
from tests.clojure_test_fixtures import clojure_rule_runner, set_options


def _rule_runner(bootstrap_args: tuple[str, ...] = ()) -> RuleRunner:
    return clojure_rule_runner(
        *lint_rules(),
        QueryRule(Partitions, [CljKondoRequest.PartitionRequest]),
        QueryRule(LintResult, [CljKondoRequest.Batch]),
        bootstrap_args=bootstrap_args,
    )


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
    set_options(
        rule_runner,
        [
            "--no-clj-kondo-use-classpath",
            *(extra_args or []),
        ],
    )
    field_sets = [CljKondoRequest.field_set_type.create(rule_runner.get_target(address)) for address in targets]
    [partition] = rule_runner.request(Partitions, [CljKondoRequest.PartitionRequest(tuple(field_sets))])
    return rule_runner.request(LintResult, [CljKondoRequest.Batch("", tuple(partition.elements), partition_metadata=partition.metadata)])


def test_files_of_every_kind_are_linted(rule_runner: RuleRunner) -> None:
    """Sources, portable ones and tests, in one batch. Where there is nothing to find, the lint passes, and an empty file is no trouble."""
    clean = {
        "app/core.clj": "(ns app.core)\n\n(defn add [x y]\n  (+ x y))\n",
        "app/empty.clj": "",
        "app/portable.cljc": "(ns app.portable)\n\n#?(:clj (defn f [] :jvm)\n   :cljs (defn f [] :js))\n",
        "app/core_test.clj": "(ns app.core-test\n  (:require [clojure.test :refer [deftest is]]))\n\n(deftest adds\n  (is (= 2 2)))\n",
    }
    rule_runner.write_files({"app/BUILD": "clojure_sources(name='src')\nclojure_tests(name='tests')\n", **clean})
    targets = [
        *(Address("app", target_name="src", relative_file_path=name) for name in ("core.clj", "empty.clj", "portable.cljc")),
        Address("app", target_name="tests", relative_file_path="core_test.clj"),
    ]

    assert run_clj_kondo(rule_runner, targets).exit_code == 0

    rule_runner.write_files({path: f"{content}\n(let [found 1] 2)\n" for path, content in clean.items() if content})
    result = run_clj_kondo(rule_runner, targets)

    assert sorted(line for line in result.stdout.splitlines() if line.startswith("app/")) == [
        "app/core.clj:6:7: warning: unused binding found",
        "app/core_test.clj:7:7: warning: unused binding found",
        "app/portable.cljc:6:7: warning: unused binding found",
    ]
    assert result.exit_code == 2


_HAS_AN_UNUSED_BINDING = dedent(
    """\
    (ns example)

    (defn foo [x]
      (let [y 10]
        x))
    """
)


def test_clj_kondo_config_file_is_not_seen_while_pants_ignores_the_directory(rule_runner: RuleRunner) -> None:
    """With Pants' default `pants_ignore` a config file there does nothing: the warning that this one switches off is given."""
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": "{:linters {:unused-binding {:level :off}}}\n",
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


@pytest.mark.parametrize(("option", "partitions"), [("--clj-kondo-skip", 0), ("--no-clj-kondo-skip", 1)])
def test_clj_kondo_skip_option_leaves_nothing_to_lint(rule_runner: RuleRunner, option: str, partitions: int) -> None:
    """`[clj-kondo].skip` is for this backend to honour: it makes its own partitions, and with the
    option set there are to be none, so nothing is analysed and nothing linted."""
    rule_runner.write_files({"BUILD": "clojure_source(name='example', source='example.clj')", "example.clj": "(ns example)\n"})
    set_options(rule_runner, ["--no-clj-kondo-use-classpath", option])
    field_set = CljKondoRequest.field_set_type.create(rule_runner.get_target(Address("", target_name="example")))

    made = rule_runner.request(Partitions, [CljKondoRequest.PartitionRequest((field_set,))])

    assert len(list(made)) == partitions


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


def test_clj_kondo_args_are_passed_as_options(rule_runner: RuleRunner) -> None:
    """`[clj-kondo].args` must reach clj-kondo as options, and the files must still be linted.

    Regression test. The args used to be placed between `--lint` and the file paths, which left
    `--lint` with no paths: clj-kondo then printed its usage text and exited 0, so `pants lint`
    passed without linting anything.
    """
    rule_runner.write_files({"BUILD": "clojure_source(name='example', source='example.clj')", "example.clj": _HAS_AN_UNUSED_BINDING})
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
    set_options(rule_runner, ["--no-clj-kondo-use-classpath", "--clj-kondo-skip"])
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
