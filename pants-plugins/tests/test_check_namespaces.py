"""Tests for what `check` loads when a file's namespace is not obvious.

A file with one `ns` form at the path that matches it is covered by test_check.py. These are the
other files: no `ns` form at all, more than one, or one that only ClojureScript reads. All sit
under a source root, since that is where a path taken at face value goes wrong.
"""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.core.goals.check import CheckResult, CheckResults
from pants.core.target_types import FilesGeneratorTarget, FileTarget, RelocatedFiles
from pants.core.target_types import rules as target_types_rules
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, QueryRule, RuleRunner
from pants_backend_clojure.goals import check as check_goal
from pants_backend_clojure.goals.check import ClojureCheckFieldSet, ClojureCheckRequest
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourceTarget
from tests.clojure_test_fixtures import JVM_BASE_RULES, JVM_RESOLVES, write_clojure_project


@pytest.fixture
def rule_runner() -> RuleRunner:
    return RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *target_types_rules(),
            *external_tool.rules(),
            *namespace_analysis_rules(),
            *check_goal.rules(),
            QueryRule(CheckResults, [ClojureCheckRequest]),
        ],
        target_types=[ClojureSourceTarget, FilesGeneratorTarget, FileTarget, JvmArtifactTarget, RelocatedFiles],
    )


def check(
    rule_runner: RuleRunner,
    path: str,
    content: str,
    *,
    more_files: dict[str, str] | None = None,
    options: tuple[str, ...] = (),
) -> CheckResult:
    """Run `check` on the file at `src/<path>`, where `src` is a source root."""
    write_clojure_project(
        rule_runner,
        {
            "src/BUILD": f"clojure_source(name='it', source={path!r}, dependencies=['3rdparty/jvm:org.clojure_clojure'])\n",
            f"src/{path}": content,
            **(more_files or {}),
        },
    )
    rule_runner.set_options(
        [f"--jvm-resolves={JVM_RESOLVES!r}", "--jvm-default-resolve=jvm-default", "--source-root-patterns=['src']", *options],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    field_set = ClojureCheckFieldSet.create(rule_runner.get_target(Address("src", target_name="it")))
    (result,) = rule_runner.request(CheckResults, [ClojureCheckRequest([field_set])]).results
    return result


def test_file_with_an_ns_form_under_a_source_root(rule_runner: RuleRunner) -> None:
    """A control: the ordinary case, under the same source root as the tests below."""
    result = check(rule_runner, "my/app.clj", "(ns my.app)\n\n(def answer 42)\n")

    assert result.exit_code == 0, result.stdout
    assert "Loaded: my.app" in result.stdout


def test_files_that_the_code_depends_on_are_there_as_it_is_loaded(rule_runner: RuleRunner) -> None:
    """As they are in `test`: at their path in the repository, and where `relocated_files` puts them on the classpath."""
    code = """\
        (ns my.app (:require [clojure.java.io :as io] [my.lib]))
        (assert (= "by path" (slurp "data/my/by_path.txt")))
        (assert (= "relocated" (slurp (io/resource "my/relocated.txt"))))
        """
    dependencies = ["3rdparty/jvm:org.clojure_clojure"]
    result = check(
        rule_runner,
        "my/app.clj",
        dedent(code),
        more_files={
            "src/my/lib.clj": "(ns my.lib)\n",
            "src/BUILD": dedent(
                f"""\
                clojure_source(name="it", source="my/app.clj", dependencies={[*dependencies, ":lib"]!r})
                # What a dependency depends on is there as well.
                clojure_source(name="lib", source="my/lib.clj", dependencies={[*dependencies, "data:files", "data:relocated"]!r})
                """
            ),
            "data/BUILD": dedent(
                """\
                files(name="files", sources=["my/by_path.txt"])
                files(name="to-relocate", sources=["my/relocated.txt"])
                relocated_files(name="relocated", files_targets=[":to-relocate"], src="data", dest="")
                """
            ),
            "data/my/by_path.txt": "by path",
            "data/my/relocated.txt": "relocated",
        },
    )

    assert result.exit_code == 0, result.stdout
    assert "Loaded: my.app" in result.stdout


# ===== No `ns` form =====


def test_file_without_an_ns_form_is_loaded_by_its_path(rule_runner: RuleRunner) -> None:
    """A script: forms and no `ns`. It is loaded, and nothing is asked of it but that it loads.

    It used to be required as the namespace its whole path spells, `src.my.script`, which is
    nowhere on the classpath, so it always failed with "Could not locate".

    The script defines `failed`, a name the loader uses too: its vars land in `user`, not in
    the loader's namespace.
    """
    result = check(rule_runner, "my/script.clj", '(def answer 42)\n(def failed "mine")\n\n(println "the script ran:" answer)\n')

    assert result.exit_code == 0, result.stdout
    assert "Loaded: my/script.clj" in result.stdout
    assert "the script ran: 42" in result.stdout
    assert "Could not locate" not in result.stdout


def test_file_without_an_ns_form_reports_its_own_compile_error(rule_runner: RuleRunner) -> None:
    result = check(rule_runner, "my/script.clj", "(def answer (no-such-function 42))\n")

    assert result.exit_code == 1
    assert "Failed to load my/script.clj" in result.stdout
    assert "Unable to resolve symbol: no-such-function" in result.stdout
    assert "Could not locate" not in result.stdout


def test_file_that_continues_another_namespace_is_not_loaded_on_its_own(rule_runner: RuleRunner) -> None:
    """A file that starts with `in-ns` is part of the namespace that `load`s it.

    On its own it has nothing to stand on (not even `clojure.core`, in a fresh namespace), so it
    is checked when that namespace is. Here that namespace is another target's.
    """
    result = check(
        rule_runner,
        "my/core_impl.clj",
        "(in-ns 'my.core)\n\n(defn helper [] (inc base))\n",
        more_files={"src/my/core.clj": '(ns my.core)\n\n(def base 1)\n\n(load "core_impl")\n'},
    )

    assert result.exit_code == 0, result.stdout
    assert "Skipped: my/core_impl.clj" in result.stdout
    assert "in-ns" in result.stdout


def test_file_that_cannot_be_read_reports_the_reader_error(rule_runner: RuleRunner) -> None:
    """Looking at a file's first form must not hide what is wrong with the file."""
    result = check(rule_runner, "my/broken_script.clj", "(def answer (inc 41)\n")

    assert result.exit_code == 1
    assert "Failed to load my/broken_script.clj" in result.stdout
    assert "EOF while reading" in result.stdout


def test_data_readers_file_is_not_code_to_check(rule_runner: RuleRunner) -> None:
    """`data_readers.clj` at a classpath root is a map Clojure reads itself, not a file to load."""
    result = check(rule_runner, "data_readers.clj", "{my/tag my.readers/read-tag}\n")

    assert result.exit_code == 0, result.stdout
    assert "Skipped: data_readers.clj" in result.stdout


@pytest.mark.parametrize("path, ns_form", [("my/app.clj", "(ns my.app)\n"), ("my/script.clj", "")])
def test_file_that_starts_if_it_is_given_arguments_is_only_loaded(rule_runner: RuleRunner, path: str, ns_form: str) -> None:
    """A common way for a script to start. Those of the program that checks it are not its own."""
    result = check(rule_runner, path, f'{ns_form}(when (seq *command-line-args*) (throw (Exception. "it started")))\n')

    assert result.exit_code == 0, result.stdout


# ===== An `ns` form, but not a plain one =====


def test_file_with_two_ns_forms_is_checked_as_the_namespace_at_its_path(rule_runner: RuleRunner) -> None:
    """`my/app.clj` is what `(require 'my.app)` loads, whatever else the file goes on to declare.

    The last `ns` form in the file used to be taken, so this required `my.app.extra`, which is
    not at any path.
    """
    result = check(rule_runner, "my/app.clj", "(ns my.app)\n\n(def answer 42)\n\n(ns my.app.extra)\n\n(def more 43)\n")

    assert result.exit_code == 0, result.stdout
    assert "Loaded: my.app" in result.stdout
    assert "my.app.extra" not in result.stdout


def test_cljc_file_whose_ns_form_is_for_clojurescript_alone(rule_runner: RuleRunner) -> None:
    """Clojure can never `require` it, so there is nothing for `check` to hold it to.

    The second `def` is outside any reader conditional, as ClojureScript-only files often are;
    loaded as Clojure it would fail on `js/document`.
    """
    result = check(rule_runner, "my/ui.cljc", "#?(:cljs (ns my.ui))\n\n(def root js/document)\n")

    assert result.exit_code == 0, result.stdout
    assert "Skipped: my/ui.cljc" in result.stdout


# ===== A file that does not finish loading =====


def test_file_that_blocks_when_loaded_is_stopped_by_the_timeout(rule_runner: RuleRunner) -> None:
    """Loading a file runs its top-level forms, and one of them may never return.

    With `[clojure-check].timeout` set, the check is stopped and says which target it was and
    what can be done. The form here sleeps for ten minutes; the timeout is two seconds.
    """
    result = check(
        rule_runner,
        "my/server.clj",
        "(ns my.server)\n\n(Thread/sleep 600000)\n",
        options=("--clojure-check-timeout=2",),
    )

    assert result.exit_code != 0
    assert "src:it did not finish loading within 2 seconds" in result.stderr
    assert "[clojure-check].timeout" in result.stderr
    assert "skip_clojure_check" in result.stderr


def test_timeout_leaves_a_file_that_loads_in_time_alone(rule_runner: RuleRunner) -> None:
    result = check(rule_runner, "my/app.clj", "(ns my.app)\n\n(def answer 42)\n", options=("--clojure-check-timeout=600",))

    assert result.exit_code == 0, result.stdout
    assert "Loaded: my.app" in result.stdout
    assert "did not finish loading" not in result.stderr


def test_status_lines_are_plain_ascii(rule_runner: RuleRunner) -> None:
    """Pants runs the check without a locale, and a JVM may then print anything else as `?`.

    So the status of a file is said in words, at the start of a line, and not with a tick or a cross.
    """
    passed = check(rule_runner, "my/app.clj", "(ns my.app)\n")
    failed = check(rule_runner, "my/broken.clj", "(ns my.broken)\n\n(undefined-function)\n")

    assert passed.stdout.isascii()
    assert "Loaded: my.app" in passed.stdout.splitlines()
    assert failed.stdout.isascii()
    assert any(line.startswith("Failed to load my.broken: ") for line in failed.stdout.splitlines())


def test_jvm_options_reach_the_jvm_that_loads_the_code(rule_runner: RuleRunner) -> None:
    """`[clojure-check].jvm_options`, each as it is written: an option is not split into words."""
    content = (
        "(ns my.app)\n\n"
        '(when-not (= "hello world" (System/getProperty "check.property"))\n'
        '  (throw (ex-info "the option did not arrive" {})))\n'
    )

    result = check(rule_runner, "my/app.clj", content, options=("--clojure-check-jvm-options=['-Dcheck.property=hello world']",))

    assert result.exit_code == 0, result.stdout
    assert "Loaded: my.app" in result.stdout
