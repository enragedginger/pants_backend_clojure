"""Tests for what clj-kondo knows about other namespaces when it lints a file.

clj-kondo checks a call against the function called: how many arguments it takes, whether it
exists, whether it is private. For that it has to have analysed the namespace the function is
in. These tests go through the plugin's real partition rule, which builds that knowledge for a
resolve (from its JARs, then from its first-party sources) before any file is linted.
"""

from __future__ import annotations

from collections.abc import Iterable
from textwrap import dedent
from typing import Any

import pytest
from pants.core.goals.lint import LintResult
from pants.core.util_rules import config_files, external_tool, source_files
from pants.core.util_rules.partitions import Partitions
from pants.engine.addresses import Address
from pants.engine.fs import EMPTY_DIGEST, Digest
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.process import Process
from pants.engine.rules import QueryRule
from pants.jvm import classpath, jvm_common, non_jvm_dependencies
from pants.jvm.resolve.coursier_fetch import rules as coursier_fetch_rules
from pants.jvm.resolve.coursier_setup import rules as coursier_setup_rules
from pants.jvm.target_types import JvmArtifactTarget
from pants.jvm.util_rules import rules as jdk_util_rules
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure import clj_kondo_analysis
from pants_backend_clojure.clj_kondo_analysis import clj_kondo_process, may_configure_macros
from pants_backend_clojure.clj_kondo_user_config import libraries_configured_in
from pants_backend_clojure.git_dependencies import ClojureGitDepTarget
from pants_backend_clojure.goals.lint import CljKondoRequest
from pants_backend_clojure.goals.lint import rules as lint_rules
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestTarget,
)
from pants_backend_clojure.target_types import rules as target_types_rules
from tests.clojure_test_fixtures import EMPTY_LOCKFILE, local_jar_artifacts


def _rule_runner(bootstrap_args: tuple[str, ...] = ()) -> RuleRunner:
    return RuleRunner(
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
        target_types=[ClojureGitDepTarget, ClojureSourceTarget, ClojureSourcesGeneratorTarget, ClojureTestTarget, JvmArtifactTarget],
    )


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _rule_runner()


@pytest.fixture
def rule_runner_that_sees_clj_kondo_config() -> RuleRunner:
    """Pants ignores directories whose names start with a dot. A repository that has a
    `.clj-kondo/` directory for Pants to use un-ignores it, as this does."""
    return _rule_runner(bootstrap_args=("--pants-ignore=+['!/.clj-kondo/']",))


def lint(
    rule_runner: RuleRunner,
    files: list[str],
    *,
    options: tuple[str, ...] = (),
    one_batch_per_file: bool = False,
    resolves: dict[str, str] | None = None,
) -> str:
    """Lint the Clojure `files` (paths of files under `clojure_sources` targets) and return what clj-kondo printed.

    As `pants lint <files>` would: the partition rule is asked first, and each batch is then
    linted with what the partition rule made for it. `one_batch_per_file` lints every file in
    a process of its own, as a small `--lint-batch-size` would.
    """
    resolves = resolves or {"jvm-default": "3rdparty/jvm/default.lock"}
    rule_runner.set_options(
        [
            "--backend-packages=pants_backend_clojure",
            f"--jvm-resolves={resolves!r}",
            f"--jvm-default-resolve={next(iter(resolves))}",
            *options,
        ],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )
    field_sets = []
    for path in files:
        directory, _, name = path.rpartition("/")
        target = rule_runner.get_target(Address(directory, target_name="src", relative_file_path=name))
        field_sets.append(CljKondoRequest.field_set_type.create(target))
    partitions = rule_runner.request(Partitions, [CljKondoRequest.PartitionRequest(tuple(field_sets))])
    output = []
    for partition in partitions:
        batches = [(element,) for element in partition.elements] if one_batch_per_file else [tuple(partition.elements)]
        for batch in batches:
            result = rule_runner.request(LintResult, [CljKondoRequest.Batch("", batch, partition_metadata=partition.metadata)])
            output.append(result.stdout + result.stderr)
    return "\n".join(output)


def findings(output: str) -> list[str]:
    """The findings in clj-kondo's output, without its closing summary line."""
    return sorted(line for line in output.splitlines() if ": error: " in line or ": warning: " in line)


_SOURCES_BUILD = "clojure_sources(name='src')\n"

# A library with a function of one argument, and an application that calls it with two.
_LIBRARY = {"lib": {"lib/core.clj": "(ns lib.core)\n\n(defn f [x] x)\n"}}
_CALLS_LIBRARY_WRONGLY = dedent(
    """\
    (ns app.core
      (:require [lib.core :as l]))

    (defn run []
      (l/f 1 2))
    """
)


def test_call_into_a_dependency_is_checked_against_the_dependency(rule_runner: RuleRunner) -> None:
    """The JAR's namespaces are analysed, so a call with the wrong number of arguments is found."""
    rule_runner.write_files(
        {
            **local_jar_artifacts(_LIBRARY),
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/core.clj": _CALLS_LIBRARY_WRONGLY,
        }
    )

    output = lint(rule_runner, ["src/app/core.clj"])

    assert findings(output) == ["src/app/core.clj:5:3: error: lib.core/f is called with 2 args but expects 1"]


@pytest.mark.parametrize(
    "jar_is_there, message",
    [
        (False, "Run `pants fetch-git-deps 3rdparty/jvm:lib`"),
        (True, "the lockfile 3rdparty/jvm/default.lock has version 1.0 of it. Run `pants generate-lockfiles"),
    ],
)
def test_git_library_that_is_not_ready(rule_runner: RuleRunner, jar_is_there: bool, message: str) -> None:
    """Its JAR was not fetched, or its commit was changed since the lockfile was made. Coursier's own errors say neither."""
    sha = "a" * 40
    files = local_jar_artifacts(_LIBRARY, coordinates={"lib": ("acme", "lib")})
    files["3rdparty/jvm/BUILD"] = (
        f"clojure_git_dep(name='lib', group='acme', artifact='lib', git_url='https://example.com/lib', git_sha='{sha}')\n"
    )
    if jar_is_there:
        files[f"3rdparty/jvm/git/acme_lib-{sha[:12]}.jar"] = ""
    rule_runner.write_files({**files, "app/BUILD": _SOURCES_BUILD, "app/core.clj": _CALLS_LIBRARY_WRONGLY})

    with pytest.raises(ExecutionError) as error:
        lint(rule_runner, ["app/core.clj"])
    assert message in str(error.value)

    # Nor are the JARs needed where they are not used.
    lint(rule_runner, ["app/core.clj"], options=("--no-clj-kondo-use-classpath",))


def test_without_use_classpath_nothing_is_known_about_dependencies(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            **local_jar_artifacts(_LIBRARY),
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/core.clj": _CALLS_LIBRARY_WRONGLY,
        }
    )

    rule_runner.write_files({"src/app/core.clj": _CALLS_LIBRARY_WRONGLY + "\n(defn other [unused] 1)\n"})

    output = lint(rule_runner, ["src/app/core.clj"], options=("--no-clj-kondo-use-classpath",))

    # The file is linted, as the finding of its own shows. The call into the library is not judged.
    assert findings(output) == ["src/app/core.clj:7:14: warning: unused binding unused"]


def test_each_resolve_is_linted_against_its_own_jars(rule_runner: RuleRunner) -> None:
    """`lib.core/f` takes one argument in one resolve's library and two in the other's."""
    rule_runner.write_files(
        {
            **local_jar_artifacts(_LIBRARY, resolve="one", directory="3rdparty/one", lockfile="3rdparty/one.lock"),
            **local_jar_artifacts(
                {"lib": {"lib/core.clj": "(ns lib.core)\n\n(defn f [x y] x)\n"}},
                resolve="two",
                directory="3rdparty/two",
                lockfile="3rdparty/two.lock",
            ),
            "src/one/BUILD": "clojure_sources(name='src', resolve='one')\n",
            "src/one/core.clj": _CALLS_LIBRARY_WRONGLY.replace("app.core", "one.core"),
            "src/two/BUILD": "clojure_sources(name='src', resolve='two')\n",
            "src/two/core.clj": _CALLS_LIBRARY_WRONGLY.replace("app.core", "two.core"),
        }
    )

    output = lint(rule_runner, ["src/one/core.clj", "src/two/core.clj"], resolves={"one": "3rdparty/one.lock", "two": "3rdparty/two.lock"})

    assert findings(output) == ["src/one/core.clj:5:3: error: lib.core/f is called with 2 args but expects 1"]


# A library whose macro defines a var, with the clj-kondo configuration that says so. A JAR
# ships such configuration under `clj-kondo.exports/<organisation>/<library>/`.
_LIBRARY_WITH_A_MACRO = {
    "macros": {
        "macros/core.clj": "(ns macros.core)\n\n(defmacro defthing [name value] `(def ~name ~value))\n",
        "clj-kondo.exports/acme/macros/config.edn": "{:lint-as {macros.core/defthing clojure.core/def}}\n",
    }
}
_USES_THE_MACRO = dedent(
    """\
    (ns app.things
      (:require [macros.core :as m]))

    (m/defthing answer 42)

    (defn double-it []
      (* 2 answer))
    """
)
# (clj-kondo reports an unresolved symbol where it first meets it, and not again.)
_WITHOUT_THE_CONFIG = ["src/app/things.clj:4:13: error: Unresolved symbol: answer"]


def test_configuration_that_a_library_ships_takes_effect(rule_runner: RuleRunner) -> None:
    """Without the library's configuration clj-kondo cannot know that `defthing` defines `answer`."""
    rule_runner.write_files(
        {
            **local_jar_artifacts(_LIBRARY_WITH_A_MACRO),
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/things.clj": _USES_THE_MACRO,
        }
    )

    assert findings(lint(rule_runner, ["src/app/things.clj"])) == []
    # And it is the configuration that does it: with no knowledge of dependencies, there is none.
    assert findings(lint(rule_runner, ["src/app/things.clj"], options=("--no-clj-kondo-use-classpath",))) == _WITHOUT_THE_CONFIG


@pytest.mark.parametrize("nested_config", [".clj-kondo/config/modules", ".clj-kondo/other/library"], ids=["own", "of_a_library"])
def test_configuration_that_a_library_ships_takes_effect_beside_nested_config_of_the_repository(
    rule_runner_that_sees_clj_kondo_config: RuleRunner, nested_config: str
) -> None:
    """With a `config.edn` two directories down in `.clj-kondo/`, clj-kondo copies what libraries
    ship to its older place, `.clj-kondo/<org>/<lib>/`, and not to `.clj-kondo/imports/`."""
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        {
            **local_jar_artifacts(_LIBRARY_WITH_A_MACRO),
            ".clj-kondo/config.edn": "{}\n",
            f"{nested_config}/config.edn": "{}\n",
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/things.clj": _USES_THE_MACRO,
        }
    )

    assert findings(lint(rule_runner, ["src/app/things.clj"])) == []


def test_library_configs_only_takes_the_configuration_and_not_the_code(rule_runner: RuleRunner) -> None:
    library = _LIBRARY_WITH_A_MACRO["macros"]
    rule_runner.write_files(
        {
            **local_jar_artifacts({"macros": {**library, "macros/core.clj": library["macros/core.clj"] + "\n(defn f [x] x)\n"}}),
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/things.clj": _USES_THE_MACRO + "\n(defn wrong [] (m/f 1 2))\n",
        }
    )

    # `answer` is known to be defined either way. Only one of them knows how many arguments `f` takes.
    assert findings(lint(rule_runner, ["src/app/things.clj"])) == [
        "src/app/things.clj:9:16: error: macros.core/f is called with 2 args but expects 1"
    ]
    assert findings(lint(rule_runner, ["src/app/things.clj"], options=("--clj-kondo-library-configs-only",))) == []


@pytest.mark.parametrize("committed_at", [".clj-kondo/imports/acme/macros", ".clj-kondo/acme/macros"], ids=["imports", "older_layout"])
def test_configuration_committed_for_a_library_wins_over_what_the_library_ships(
    rule_runner_that_sees_clj_kondo_config: RuleRunner, committed_at: str
) -> None:
    """A repository can commit its own copy of a library's configuration, in either place clj-kondo reads.

    That copy is the one in force, and the library's is not added beside it. Here the committed
    copy says nothing about `defthing`, so the symbol it defines is unresolved again.
    """
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        {
            **local_jar_artifacts(_LIBRARY_WITH_A_MACRO),
            f"{committed_at}/config.edn": "{:linters {:unused-binding {:level :warning}}}\n",
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/things.clj": _USES_THE_MACRO,
        }
    )

    assert findings(lint(rule_runner, ["src/app/things.clj"])) == _WITHOUT_THE_CONFIG


_A = "(ns app.a)\n\n(defn f [x] x)\n"
_B_CALLS_A_WRONGLY = "(ns app.b\n  (:require [app.a :as a]))\n\n(defn run []\n  (a/f 1 2))\n"
_B_FINDING = "src/app/b.clj:5:3: error: app.a/f is called with 2 args but expects 1"


def _first_party(extra: dict[str, str] | None = None) -> dict[str, str]:
    return {
        "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
        "src/app/BUILD": _SOURCES_BUILD,
        "src/app/a.clj": _A,
        "src/app/b.clj": _B_CALLS_A_WRONGLY,
        **(extra or {}),
    }


def test_call_into_another_first_party_file_is_checked_when_they_are_linted_apart(rule_runner: RuleRunner) -> None:
    """Pants lints files in batches. Two files in different batches are in different processes."""
    rule_runner.write_files(_first_party())

    output = lint(rule_runner, ["src/app/a.clj", "src/app/b.clj"], one_batch_per_file=True)

    assert findings(output) == [_B_FINDING]


def test_finding_follows_the_other_files_source(rule_runner: RuleRunner) -> None:
    """Nothing about `app.a` is remembered from one run to the next."""
    rule_runner.write_files(_first_party())
    assert findings(lint(rule_runner, ["src/app/b.clj"])) == [_B_FINDING]

    rule_runner.write_files({"src/app/a.clj": "(ns app.a)\n\n(defn f [x y] x)\n"})

    assert findings(lint(rule_runner, ["src/app/b.clj"])) == []


def test_file_gets_the_same_findings_alone_as_with_every_other_file(rule_runner: RuleRunner) -> None:
    """`pants lint b.clj` and `pants lint ::` agree about `b.clj`.

    Every first-party file of the resolve is analysed whatever was asked to be linted, so what
    a file is told about the namespaces it uses does not depend on what else was on the command
    line. `c.clj` uses a namespace it does not require, which clj-kondo reports in its own way;
    that too comes out the same.
    """
    rule_runner.write_files(_first_party({"src/app/c.clj": "(ns app.c)\n\n(defn run []\n  (app.a/f 1 2 3))\n"}))

    everything = findings(lint(rule_runner, ["src/app/a.clj", "src/app/b.clj", "src/app/c.clj"]))
    b_alone = findings(lint(rule_runner, ["src/app/b.clj"]))
    c_alone = findings(lint(rule_runner, ["src/app/c.clj"]))

    assert b_alone == [_B_FINDING]
    assert c_alone == ["src/app/c.clj:4:4: warning: Unresolved namespace app.a. Are you missing a require?"]
    assert everything == sorted(b_alone + c_alone)


def test_file_that_cannot_be_read_does_not_stop_the_others_from_being_linted(rule_runner: RuleRunner) -> None:
    """Every first-party file is analysed before any is linted, a broken one included.

    The broken file's own batch says what is wrong with it. The others are linted as usual,
    and still against what is known of the files that could be read.
    """
    rule_runner.write_files(_first_party({"src/app/broken.clj": "(ns app.broken)\n\n(defn g [x] (\n"}))

    output = lint(rule_runner, ["src/app/a.clj", "src/app/b.clj", "src/app/broken.clj"], one_batch_per_file=True)

    found = findings(output)
    assert _B_FINDING in found
    assert any(finding.startswith("src/app/broken.clj:") and "no matching )" in finding for finding in found)
    assert all(finding.startswith(("src/app/b.clj:", "src/app/broken.clj:")) for finding in found)


@pytest.mark.parametrize(
    "source",
    [
        "(ns a)\n\n(defmacro m {:clj-kondo/lint-as 'clojure.core/def} [x] x)\n",
        "(ns a)\n\n(defmacro ^{:private true :clj-kondo/lint-as 'clojure.core/let} m [x] x)\n",
        "(ns a)\n\n(defn f {:clj-kondo/ignore [:unresolved-symbol]} [x] x)\n",
        "(ns a)\n\n(defmacro m #:clj-kondo{:lint-as 'clojure.core/def} [x] x)\n",
        "(ns a {:clj-kondo/config '{:linters {}}}\n  (:require [b]))\n\n(defmacro m {:clj-kondo/lint-as 'clojure.core/def} [x] x)\n",
        "(defmacro m {:clj-kondo/lint-as 'clojure.core/def} [x] x)\n",
        "(ns a)\n\n#?(:clj (defmacro m {:clj-kondo/lint-as 'clojure.core/def} [x] x))\n",
    ],
)
def test_file_that_may_configure_macros(source: str) -> None:
    assert may_configure_macros(source.encode())


@pytest.mark.parametrize(
    "source",
    [
        "(ns a)\n\n(defn f [x] x)\n",
        "(ns a)\n\n#_:clj-kondo/ignore\n(defn f [x] x)\n",
        "(ns a)\n\n(defn f [x]\n  #_{:clj-kondo/ignore [:unused-binding :redundant-do]}\n  (do x))\n",
        "(ns a\n  {:clj-kondo/config '{:linters {:unused-binding {:level :off}}}}\n  (:require [b]))\n\n(defn f [x] x)\n",
    ],
)
def test_file_that_names_clj_kondo_for_other_reasons(source: str) -> None:
    assert not may_configure_macros(source.encode())


# A macro that says in its own metadata how clj-kondo is to read it, a file that defines a var
# with it, and a file that uses that var and one that is not there.
_MACRO_FILES = {
    "src/app/macros.clj": dedent(
        """\
        (ns app.macros)

        (defmacro defthing
          {:clj-kondo/lint-as 'clojure.core/def}
          [name value]
          `(def ~name ~value))
        """
    ),
    "src/app/uses.clj": "(ns app.uses\n  (:require [app.macros :as m]))\n\n(m/defthing answer 42)\n",
    "src/app/third.clj": dedent(
        """\
        (ns app.third
          (:require [app.uses :as u]))

        (defn twice [] (* 2 u/answer))

        (defn wrong [] (u/nothing))
        """
    ),
}


@pytest.fixture
def analyses(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """How many files each analysis of first-party files was given, in the order in which they ran."""
    counts = []

    def recorded(argv: Iterable[str], input_digest: Digest, description: str, *args: Any) -> Process:
        argv = tuple(argv)
        if "--dependencies" in argv:
            counts.append(len(argv) - argv.index("--lint") - 1)
        return clj_kondo_process(argv, input_digest, description, *args)

    monkeypatch.setattr(clj_kondo_analysis, "clj_kondo_process", recorded)
    return counts


def _write_macro_files(rule_runner: RuleRunner, extra: dict[str, str] | None = None) -> list[str]:
    files = {**_MACRO_FILES, **(extra or {})}
    rule_runner.write_files({"3rdparty/jvm/default.lock": EMPTY_LOCKFILE, "src/app/BUILD": _SOURCES_BUILD, **files})
    return [file for file in files if not file.startswith(".")]


_MACRO_FILES_FINDING = "src/app/third.clj:6:17: warning: Unresolved var: u/nothing"
_IN_ONE_PASS = ("--clj-kondo-single-analysis-pass",)


@pytest.mark.parametrize("options, expected", [((), [3, 3]), (_IN_ONE_PASS, [1, 3])])
def test_configuration_in_a_macros_metadata_reaches_the_files_that_use_the_macro(
    rule_runner: RuleRunner, analyses: list[int], options: tuple[str, ...], expected: list[int]
) -> None:
    """clj-kondo notes such configuration down when it analyses the macro, and applies it from its next run on.

    So all three files are analysed twice, or first the one with the macro, and then all three. Each
    file here is then linted in a process of its own: `answer` is known to be defined, in the file
    that defines it and in the one that uses it, and the var that does not exist is found.
    """
    files = _write_macro_files(rule_runner)

    assert findings(lint(rule_runner, files, options=options, one_batch_per_file=True)) == [_MACRO_FILES_FINDING]
    assert analyses == expected


def test_configuration_in_macros_that_is_not_seen_at_first(rule_runner: RuleRunner, analyses: list[int]) -> None:
    """The macro looks like a part of the `ns` form, and the analysis of all files is what finds its configuration."""
    files = _write_macro_files(rule_runner, {"src/app/macros.clj": _MACRO_FILES["src/app/macros.clj"].replace("\n(def", "\n (def")})

    assert findings(lint(rule_runner, files, options=_IN_ONE_PASS, one_batch_per_file=True)) == [_MACRO_FILES_FINDING]
    assert analyses == [3, 3]


# In one pass, this takes the files with macros, all files with what that found, and all files as if that had not been done.
@pytest.mark.parametrize("options, expected", [((), [4]), (_IN_ONE_PASS, [1, 4, 4])])
def test_namespace_of_two_files(
    rule_runner: RuleRunner, analyses: list[int], caplog: pytest.LogCaptureFixture, options: tuple[str, ...], expected: list[int]
) -> None:
    """clj-kondo goes by the last of them, which has no macro, so nothing says that `answer` is defined."""
    files = _write_macro_files(rule_runner, {"test/app/macros.clj": "(ns app.macros)\n", "test/app/BUILD": _SOURCES_BUILD})

    found = findings(lint(rule_runner, [file for file in files if file.endswith(".clj")], options=options, one_batch_per_file=True))

    assert "src/app/uses.clj:4:13: error: Unresolved symbol: answer" in found
    assert analyses == expected
    assert ("`[clj-kondo].single_analysis_pass` does not work for the resolve `jvm-default`" in caplog.text) == bool(options)


@pytest.mark.parametrize("clause", ["(:require [app.macros :refer :all])", "(:use [app.macros])"])
def test_macro_that_is_referred_to_with_all_the_others(rule_runner: RuleRunner, analyses: list[int], clause: str) -> None:
    """Which names `:refer :all` brings, clj-kondo knows only from an earlier run."""
    uses = f"(ns app.uses\n  {clause})\n\n(defthing answer 42)\n\n(defn f [] answer)\n"
    files = _write_macro_files(rule_runner, {"src/app/uses.clj": uses})

    found = findings(lint(rule_runner, files, one_batch_per_file=True))

    # In the file itself there is only the advice not to refer to everything.
    assert [finding for finding in found if not finding.startswith("src/app/uses.clj:2:")] == [_MACRO_FILES_FINDING]
    assert analyses == [3, 3]


@pytest.mark.parametrize("options, expected", [((), [4, 4, 4]), (_IN_ONE_PASS, [2, 4, 4, 4, 4])])
def test_macro_that_defines_another_macro(
    rule_runner: RuleRunner, analyses: list[int], caplog: pytest.LogCaptureFixture, options: tuple[str, ...], expected: list[int]
) -> None:
    """How `defthing` is to be read is known when `defmac` is understood, which takes a run, and is applied in the next."""
    files = _write_macro_files(
        rule_runner,
        {
            "src/app/makes.clj": "(ns app.makes)\n\n(defmacro defmac\n  {:clj-kondo/lint-as 'clojure.core/defmacro}\n"
            "  [& body]\n  `(defmacro ~@body))\n",
            "src/app/macros.clj": _MACRO_FILES["src/app/macros.clj"]
            .replace("(ns app.macros)", "(ns app.macros\n  (:require [app.makes :as makes]))")
            .replace("(defmacro defthing", "(makes/defmac defthing"),
        },
    )

    assert findings(lint(rule_runner, files, options=options, one_batch_per_file=True)) == [_MACRO_FILES_FINDING]
    assert analyses == expected
    assert ("`[clj-kondo].single_analysis_pass` does not work for the resolve `jvm-default`" in caplog.text) == bool(options)


def test_hook_that_defines_what_another_namespace_defines(rule_runner_that_sees_clj_kondo_config: RuleRunner, analyses: list[int]) -> None:
    """The hook asks an earlier run what the other namespace defines, so one analysis of all files is not enough."""
    hook = dedent(
        """\
        (ns hooks.exports
          (:require [clj-kondo.hooks-api :as api]))

        (defn export-all [{:keys [node]}]
          (let [exported (api/sexpr (second (:children node)))]
            {:node (api/list-node
                    (list* (api/token-node 'do)
                           (for [name (filter symbol? (keys (:clj (api/ns-analysis exported))))]
                             (api/list-node [(api/token-node 'def) (api/token-node name) (api/token-node nil)]))))}))
        """
    )
    files = _write_macro_files(
        rule_runner_that_sees_clj_kondo_config,
        {
            ".clj-kondo/config.edn": "{:hooks {:analyze-call {app.exports/export-all hooks.exports/export-all}}}\n",
            ".clj-kondo/hooks/exports.clj": hook,
            "src/app/exports.clj": "(ns app.exports)\n\n(defmacro export-all [_exported] nil)\n",
            "src/app/one.clj": "(ns app.one)\n\n(defn f [] 1)\n",
            "src/app/all.clj": "(ns app.all\n  (:require [app.exports :as e]))\n\n(e/export-all app.one)\n",
            "src/app/last.clj": "(ns app.last\n  (:require [app.all :as a]))\n\n(defn g [] [a/f a/missing])\n",
        },
    )

    found = findings(lint(rule_runner_that_sees_clj_kondo_config, files, one_batch_per_file=True))

    assert found == ["src/app/last.clj:4:17: warning: Unresolved var: a/missing", _MACRO_FILES_FINDING]
    assert analyses == [7, 7]


def test_hook_that_only_reports(rule_runner_that_sees_clj_kondo_config: RuleRunner, analyses: list[int]) -> None:
    """One pass is enough for such a hook."""
    hook = dedent(
        """\
        (ns hooks.known
          (:require [clj-kondo.hooks-api :as api]))

        (defn known [{:keys [node]}]
          (let [name-node (second (:children node))]
            (when-not (:clj (api/ns-analysis (symbol (api/sexpr name-node))))
              (api/reg-finding! (assoc (meta name-node) :message "no such namespace" :type :app/known)))
            {:node node}))
        """
    )
    files = _write_macro_files(
        rule_runner_that_sees_clj_kondo_config,
        {
            ".clj-kondo/config.edn": "{:linters {:app/known {:level :warning}}\n"
            " :hooks {:analyze-call {app.known/known hooks.known/known}}}\n",
            ".clj-kondo/hooks/known.clj": hook,
            "src/app/known.clj": "(ns app.known)\n\n(defmacro known [n] n)\n",
            "src/app/asks.clj": '(ns app.asks\n  (:require [app.known :as k]))\n\n[(k/known "app.uses") (k/known "app.gone")]\n',
        },
    )
    expected = ["src/app/asks.clj:4:32: warning: no such namespace", _MACRO_FILES_FINDING]

    twice = lint(rule_runner_that_sees_clj_kondo_config, files, one_batch_per_file=True)
    assert findings(twice) == expected
    assert analyses == [5, 5]

    analyses.clear()
    once = lint(rule_runner_that_sees_clj_kondo_config, files, options=_IN_ONE_PASS, one_batch_per_file=True)
    assert findings(once) == expected
    assert analyses == [1, 5]


_USES_THE_LIBRARYS_VAR = dedent(
    """\
    (ns app.far
      (:require [macros.things :as t]))

    (defn twice [] (* 2 t/answer))

    (defn wrong [] (t/nothing))
    """
)
_LIBRARY_FILE_THAT_USES_THE_MACRO = "(ns macros.things\n  (:require [macros.core :refer [defthing]]))\n\n(defthing answer 42)\n"


@pytest.mark.parametrize("configured_by", ["exported_config", "macro_metadata"])
def test_a_librarys_own_use_of_its_macro_is_understood(rule_runner: RuleRunner, configured_by: str) -> None:
    """The library defines `answer` with its own macro, and the application uses `answer`.

    How the macro is to be read, the library says in one of two ways: in a configuration file
    it ships, or in the macro's metadata. The second is only applied from the run after the
    one that analyses the macro, so the JARs are then analysed twice. Either way `answer` is
    known to exist, and a var that does not exist is found.
    """
    if configured_by == "exported_config":
        library = {**_LIBRARY_WITH_A_MACRO["macros"], "macros/things.clj": _LIBRARY_FILE_THAT_USES_THE_MACRO}
    else:
        library = {
            "macros/core.clj": dedent(
                """\
                (ns macros.core)

                (defmacro defthing
                  {:clj-kondo/lint-as 'clojure.core/def}
                  [name value]
                  `(def ~name ~value))
                """
            ),
            "macros/things.clj": _LIBRARY_FILE_THAT_USES_THE_MACRO,
        }
    rule_runner.write_files(
        {
            **local_jar_artifacts({"macros": library}),
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/far.clj": _USES_THE_LIBRARYS_VAR,
        }
    )

    assert findings(lint(rule_runner, ["src/app/far.clj"])) == ["src/app/far.clj:6:17: warning: Unresolved var: t/nothing"]


# The first versions of clj-kondo that the plugin supports do not copy macros, so these tests use a newer one.
_CLJ_KONDO_THAT_COPIES_MACROS = (
    "--clj-kondo-version=2026.12.07",
    "--clj-kondo-known-versions="
    + repr(
        [
            "2026.12.07|linux_x86_64|017d945ab796fc47b72a155d3dd4d5d5377f898d2582a77c356d2a229239138f|20402191",
            "2026.12.07|linux_arm64|a7f3b2572906740bc6522d7b9fb3ec39880c7d1ecf2497611d2fec3c7d0384dd|20332410",
            "2026.12.07|macos_x86_64|a41f41b643cde453c683da6700353b04a517e298e126d48cd1c205149ff6db41|18643520",
            "2026.12.07|macos_arm64|96f87a5a4f335a5b4b6127a7849292ad6499dcd149854682c76a770f67b9d2c8|19018215",
        ]
    ),
)
# `(defpair a 1)` defines `a` and `a-pair`, which only its expansion shows. It needs a helper for that.
_PAIR_HELPER = '(defn ^{:clj-kondo/macroexpand-hook true} pair-name [n] (symbol (str n "-pair")))\n'
_PAIR_MACRO = dedent(
    """\
    (defmacro defpair
      {:clj-kondo/macroexpand-hook true}
      [n v]
      `(do (def ~n ~v) (def ~(pair-name n) [~v ~v])))
    """
)
_PAIR_FILES = {
    "macros/pair.clj": f"(ns macros.pair)\n\n{_PAIR_HELPER}\n{_PAIR_MACRO}",
    "macros/things.clj": "(ns macros.things\n  (:require [macros.pair :refer [defpair]]))\n\n(defpair answer 42)\n",
}
_USES_A_PAIR = dedent(
    """\
    (ns app.far
      (:require [macros.things :as t]))

    (defn both [] [t/answer t/answer-pair])

    (defn wrong [] (t/nothing))
    """
)
_PAIR_FINDING = "src/app/far.clj:6:17: warning: Unresolved var: t/nothing"


@pytest.mark.parametrize("options", [(), _IN_ONE_PASS])
@pytest.mark.parametrize("helper_in", ["same_file", "other_file"])
def test_macro_that_clj_kondo_copies_to_expand_it(
    rule_runner: RuleRunner, helper_in: str, options: tuple[str, ...], caplog: pytest.LogCaptureFixture
) -> None:
    """The copy reaches the analysis and the lint: without it, each use of the macro is an error."""
    files = {f"src/{path}": content for path, content in _PAIR_FILES.items()}
    if helper_in == "other_file":
        # `names` comes after `pair` in order of name, so its copy is not there yet when that of `pair` is written.
        files["src/macros/sub/names.clj"] = f"(ns macros.sub.names)\n\n{_PAIR_HELPER}"
        files["src/macros/pair.clj"] = "(ns macros.pair\n  (:require [macros.sub.names :as names]))\n\n" + _PAIR_MACRO.replace(
            "(pair-name", "(names/pair-name"
        )
        files["src/macros/sub/BUILD"] = _SOURCES_BUILD
    rule_runner.write_files(
        {
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/macros/BUILD": _SOURCES_BUILD,
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/far.clj": _USES_A_PAIR,
            **files,
        }
    )

    output = lint(
        rule_runner,
        ["src/app/far.clj", *(path for path in files if path.endswith(".clj"))],
        options=(*_CLJ_KONDO_THAT_COPIES_MACROS, *options),
        one_batch_per_file=True,
    )

    assert findings(output) == [_PAIR_FINDING]
    assert "not found while loading hook" not in output
    assert "single_analysis_pass" not in caplog.text


def test_macro_of_a_library_that_clj_kondo_copies_to_expand_it(rule_runner: RuleRunner) -> None:
    """The library uses its macro, and so does the application."""
    rule_runner.write_files(
        {
            **local_jar_artifacts({"macros": _PAIR_FILES}),
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/far.clj": _USES_A_PAIR,
            "src/app/own.clj": "(ns app.own\n  (:require [macros.pair :as p]))\n\n(p/defpair own 1)\n\n[own own-pair]\n",
        }
    )

    output = lint(rule_runner, ["src/app/far.clj", "src/app/own.clj"], options=_CLJ_KONDO_THAT_COPIES_MACROS, one_batch_per_file=True)

    assert findings(output) == [_PAIR_FINDING]


def test_old_copy_of_a_macro_in_the_workspace_is_not_used(rule_runner_that_sees_clj_kondo_config: RuleRunner) -> None:
    """A developer's own clj-kondo leaves its copies in `.clj-kondo/`, and the macro can have changed since."""
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        {
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            ".clj-kondo/config.edn": "{}\n",
            ".clj-kondo/clj_kondo/gen_macros/macros/pair.clj": "(ns clj-kondo.gen-macros.macros.pair)\n\n(defmacro defpair [n v] nil)\n",
            "src/macros/BUILD": _SOURCES_BUILD,
            "src/app/BUILD": _SOURCES_BUILD,
            "src/app/far.clj": _USES_A_PAIR,
            **{f"src/{path}": content for path, content in _PAIR_FILES.items()},
        }
    )

    output = lint(rule_runner, ["src/app/far.clj"], options=_CLJ_KONDO_THAT_COPIES_MACROS)

    assert findings(output) == [_PAIR_FINDING]


def test_what_a_developers_own_clj_kondo_left_in_the_workspace_is_not_used(rule_runner_that_sees_clj_kondo_config: RuleRunner) -> None:
    """An editor's clj-kondo keeps its cache, and the configuration it collected from macros, in `.clj-kondo/`.

    Both say what was true when that clj-kondo last ran, on that machine. Here they say
    nonsense, which would stop clj-kondo or change its findings if it were given them.
    """
    rule_runner = rule_runner_that_sees_clj_kondo_config
    rule_runner.write_files(
        _first_party(
            {
                ".clj-kondo/config.edn": "{}\n",
                ".clj-kondo/.cache/v1/clj/app.a.transit.json": "this is not a cache entry",
                ".clj-kondo/inline-configs/app.a.clj/config.edn": "{:linters {:invalid-arity {:level :off}}}\n",
            }
        )
    )

    assert findings(lint(rule_runner, ["src/app/b.clj"])) == [_B_FINDING]


def test_libraries_configured_in_a_config_tree() -> None:
    files = [
        ".clj-kondo/config.edn",
        ".clj-kondo/hooks/my_hook.clj",
        ".clj-kondo/imports/metosin/malli/config.edn",
        ".clj-kondo/imports/metosin/malli/hooks/malli.clj",
        ".clj-kondo/nubank/matcher-combinators/config.edn",
        "src/app/core.clj",
    ]

    assert libraries_configured_in(files) == {("metosin", "malli"), ("nubank", "matcher-combinators")}


def test_clj_kondo_is_kept_from_the_configuration_in_a_home_directory() -> None:
    """clj-kondo also reads a configuration of the user's own, from their home directory.

    What it reports would then differ from one developer to the next, and from what CI reports,
    for the same files. It looks first where `XDG_CONFIG_HOME` says, so every process this goal
    runs sets that, to a directory that is not there.
    """
    process = clj_kondo_process(["./clj-kondo", "--lint", "a.clj"], EMPTY_DIGEST, "lint")

    assert dict(process.env) == {"XDG_CONFIG_HOME": "__no_clj_kondo_config_home"}
