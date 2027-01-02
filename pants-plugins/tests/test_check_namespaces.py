"""Tests of `check`: what it loads of a file, and what it says of one that does not load.

Besides the ordinary file, with one `ns` form at the path that matches it, there are files with no
`ns` form at all, with more than one, or with one that only ClojureScript reads. All sit under a
source root, since that is where a path taken at face value goes wrong.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from textwrap import dedent
from typing import Any

import pytest
from pants.core.goals.check import CheckResult, CheckResults
from pants.engine.addresses import Address
from pants.testutil.rule_runner import QueryRule, RuleRunner
from pants_backend_clojure.goals import check as check_goal
from pants_backend_clojure.goals.check import ClojureCheckFieldSet, ClojureCheckRequest
from tests.clojure_test_fixtures import clojure_rule_runner, set_options, write_clojure_project


def _rule_runner(bootstrap_args: Iterable[str] = ()) -> RuleRunner:
    return clojure_rule_runner(*check_goal.rules(), QueryRule(CheckResults, [ClojureCheckRequest]), bootstrap_args=bootstrap_args)


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _rule_runner()


def check_results(
    rule_runner: RuleRunner,
    path: str,
    content: str,
    *,
    more_files: dict[str, str] | None = None,
    options: tuple[str, ...] = (),
) -> tuple[CheckResult, ...]:
    """Run `check` on the file at `src/<path>`, where `src` is a source root."""
    write_clojure_project(
        rule_runner,
        {
            "src/BUILD": f"clojure_source(name='it', source={path!r}, dependencies=['3rdparty/jvm:org.clojure_clojure'])\n",
            f"src/{path}": content,
            **(more_files or {}),
        },
    )
    set_options(rule_runner, ["--source-root-patterns=['src']", *options])
    field_set = ClojureCheckFieldSet.create(rule_runner.get_target(Address("src", target_name="it")))
    return rule_runner.request(CheckResults, [ClojureCheckRequest([field_set])]).results


def check(rule_runner: RuleRunner, path: str, content: str, **kwargs: Any) -> CheckResult:
    """The one result of `check_results`."""
    [result] = check_results(rule_runner, path, content, **kwargs)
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


@pytest.mark.parametrize(
    "path, content",
    [
        pytest.param("my/app.clj", "(ns my.app)\n(System/exit 0)\n(undefined-function)\n", id="a namespace"),
        pytest.param("my/script.clj", "(println 1)\n(System/exit 0)\n(undefined-function)\n", id="a script"),
    ],
)
def test_file_that_ends_the_jvm_as_it_is_loaded_is_not_checked(rule_runner: RuleRunner, path: str, content: str) -> None:
    """What comes after that was not read, whatever the exit code says."""
    result = check(rule_runner, path, content)

    assert result.exit_code == 1
    assert "src:it was not loaded to its end" in result.stderr
    assert "skip_clojure_check=True" in result.stderr


def test_file_that_replaces_what_writes_files(rule_runner: RuleRunner) -> None:
    result = check(rule_runner, "my/app.clj", "(ns my.app)\n(alter-var-root #'spit (constantly (fn [& _])))\n")

    assert result.exit_code == 0, result.stderr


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


@pytest.mark.parametrize(
    "path, ns_form, name",
    [
        pytest.param("my/broken_script.clj", "", "my/broken_script.clj", id="a file without an ns form"),
        pytest.param("my/broken.clj", "(ns my.broken)\n", "my.broken", id="a file with one"),
    ],
)
def test_file_that_cannot_be_read_reports_the_reader_error(rule_runner: RuleRunner, path: str, ns_form: str, name: str) -> None:
    """Looking for a file's namespace, or at its first form, must not hide what is wrong with the file."""
    result = check(rule_runner, path, f"{ns_form}(def answer (inc 41)\n")

    assert result.exit_code == 1
    assert f"Failed to load {name}: " in result.stdout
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


# ===== Whether anything is checked at all =====


def test_nothing_is_checked_with_the_skip_option(rule_runner: RuleRunner) -> None:
    """`[clojure-check].skip`: the file here does not load, and nothing is said of it."""
    assert check_results(rule_runner, "my/broken.clj", "(ns my.broken)\n(defn broken", options=("--clojure-check-skip",)) == ()


def test_edited_file_is_checked_again_under_nailgun() -> None:
    """A file that passed check and was then broken must fail the next check.

    With nailgun enabled (the Pants default) the check used to run in a JVM that Pants keeps
    alive and reuses for later runs with the same classpath. In a JVM that has already loaded a
    namespace, `(require 'my.app)` does nothing, so the edited file was never read and the check
    passed.

    The test can only catch that while the reused JVM survives the check script's `System/exit`,
    which nailgun arranges with a security manager. That holds on the JDK the tests use (11); on
    a JDK without security managers the first check would end the JVM and this test would pass
    with or without the fix.
    """
    # Nailgun is an execution option, read once when the scheduler is created, so it can only be
    # set through bootstrap args (`set_options` is too late). It is on by default; naming it
    # keeps this test meaningful if that default ever changes.
    rule_runner = _rule_runner(bootstrap_args=["--process-execution-local-enable-nailgun"])

    # Unique per run, so neither check can be answered from the process cache: a cache hit on
    # the first check would leave no JVM holding the namespace, and the bug would not show.
    source = f'(ns my.app)\n\n(def run-id "{uuid.uuid4().hex}")\n\n(defn greet [name] %s)\n'

    first = check(rule_runner, "my/app.clj", source % '(str "Hello, " name)')
    assert first.exit_code == 0, first.stdout

    second = check(rule_runner, "my/app.clj", source % "(missing-fn name)")
    assert second.exit_code == 1
    assert "missing-fn" in second.stdout
