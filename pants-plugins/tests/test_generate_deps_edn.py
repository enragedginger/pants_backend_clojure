"""Tests of the `generate-deps-edn` goal, run as a user runs it.

What the file's parts look like, one by one, is tested in test_deps_edn_format.py.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest
from pants.core.target_types import ResourcesGeneratorTarget, ResourceTarget
from pants.engine.fs import PathGlobs, Snapshot
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.jvm.target_types import JvmArtifactExclusion
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, GoalRuleResult, RuleRunner
from pants_backend_clojure.goals.generate_deps import GENERATED_HEADER, GenerateDepsEdn
from pants_backend_clojure.goals.generate_deps import rules as generate_deps_edn_rules
from pants_backend_clojure.target_types import ClojureTestsGeneratorTarget, ClojureTestTarget
from tests.clojure_test_fixtures import CLOJURE_LOCKFILE, deploy_jar_rule_runner, write_clojure_project

_RESOLVES = ["--jvm-resolves={'jvm-default': '3rdparty/jvm/default.lock'}", "--jvm-default-resolve=jvm-default"]
_TARGET_TYPES = [ClojureTestTarget, ClojureTestsGeneratorTarget, ResourcesGeneratorTarget, ResourceTarget]


@pytest.fixture
def rule_runner() -> RuleRunner:
    """A runner with dependency inference, as a repository that uses the plugin has it."""
    return deploy_jar_rule_runner(extra_rules=generate_deps_edn_rules(), extra_target_types=_TARGET_TYPES)


def _generate(
    rule_runner: RuleRunner, files: dict[str, str] | None = None, options: tuple[str, ...] = (), at: str = "deps.edn"
) -> GoalRuleResult:
    """Run the goal in a repository of `files`, with `options` besides the resolve's."""
    if files is not None:
        write_clojure_project(rule_runner, files)
    return rule_runner.run_goal_rule(
        GenerateDepsEdn, global_args=[*_RESOLVES, *options], args=[f"--output-path={at}"], env_inherit=PYTHON_BOOTSTRAP_ENV
    )


def _written(rule_runner: RuleRunner, at: str = "deps.edn") -> str:
    return Path(rule_runner.build_root, at).read_text()


def _strings(vector: str | None) -> list[str]:
    return re.findall(r'"([^"]*)"', vector or "")


def _paths(content: str) -> tuple[list[str], list[str]]:
    """The `:paths` of a deps.edn and the `:extra-paths` of its `:test` alias."""
    paths = re.search(r":paths \[(.*?)\]", content, re.DOTALL)
    extra_paths = re.search(r":test \{:extra-paths \[(.*?)\]", content, re.DOTALL)
    return _strings(paths.group(1) if paths else None), _strings(extra_paths.group(1) if extra_paths else None)


_REQUIRES = "(:require [clojure.test :refer [deftest is]])"
_PROJECT = {
    "project/BUILD": (
        "clojure_sources(name='lib', sources=['src/**/*.clj'], dependencies=['3rdparty/jvm:org.clojure_clojure'])\n"
        "clojure_tests(name='tests', sources=['test/**/*.clj'], dependencies=[':lib', '3rdparty/jvm:org.clojure_clojure'])\n"
    ),
    "project/src/app/core.clj": "(ns app.core)\n",
    "project/src/app/util.clj": "(ns app.util)\n",
    "project/src/scripts/run.clj": "(println :no-namespace-here)\n",
    "project/test/app/core_test.clj": f"(ns app.core-test\n  {_REQUIRES})\n\n(deftest t\n  (is true))\n",
}
_ROOTS = "--source-root-patterns=['src', 'test', 'resources', 'test-resources']"


# -----------------------------------------------------------------------------------------------
# :paths
# -----------------------------------------------------------------------------------------------


def test_paths_are_the_source_roots_of_pants(rule_runner: RuleRunner) -> None:
    """One path for each root, however many files it has, and whether or not a file names a namespace."""
    result = _generate(rule_runner, _PROJECT, (_ROOTS,))

    assert result.exit_code == 0
    assert _paths(_written(rule_runner)) == (["project/src"], ["project/test"])


def test_paths_follow_pants_where_it_has_not_been_told_of_a_root_and_pants_says_so(rule_runner: RuleRunner, caplog) -> None:
    """Pants knows a directory named `src` for a source root unless told otherwise, and not one named `test`.

    Where it knows of none, the root is the build root, and `pants test` looks namespaces up from
    there too. The paths say what Pants has, and not what the namespaces would have it be: and
    the warning that every goal which loads code gives of such a repository is given here.
    """
    _generate(rule_runner, _PROJECT)

    assert _paths(_written(rule_runner)) == (["project/src"], ["."])
    [warning] = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "source root" in r.getMessage()]
    assert "project/test/app/core_test.clj declares `app.core-test`" in warning
    assert 'root_patterns = ["/", "src", "test"]' in warning


def test_file_that_pants_has_no_source_root_for_stops_the_goal(rule_runner: RuleRunner) -> None:
    """`root_patterns` that leave a Clojure file with no root: as `check` and `package` stop there, so does this."""
    with pytest.raises(ExecutionError) as raised:
        _generate(rule_runner, _PROJECT, ("--source-root-patterns=['src']",))

    assert "No source root found for `project/test/app/core_test.clj`" in str(raised.value)


def test_paths_are_written_from_where_the_file_is(rule_runner: RuleRunner) -> None:
    """tools.deps reads the paths of a deps.edn from the directory the file is in, not from the build root."""
    result = _generate(rule_runner, _PROJECT, (_ROOTS,), at="ide/clojure/deps.edn")

    assert result.exit_code == 0
    content = _written(rule_runner, "ide/clojure/deps.edn")
    assert _paths(content) == (["../../project/src"], ["../../project/test"])
    # The command in its first line writes it there again, and not to the root.
    assert content.splitlines()[0].endswith("(pants generate-deps-edn --resolve=jvm-default --output-path=ide/clojure/deps.edn)")
    # It is for `clj` run in that directory, and the goal says so, and what `clj` will say of it.
    assert "Run `clj` in ide/clojure, where the file is" in result.stdout
    assert "deprecated" in result.stdout


def test_file_that_is_not_named_deps_edn_is_one_the_clojure_cli_does_not_read(rule_runner: RuleRunner) -> None:
    result = _generate(rule_runner, _PROJECT, (_ROOTS,), at="deps-java21.edn")

    assert result.exit_code == 0
    assert _written(rule_runner, "deps-java21.edn").startswith(GENERATED_HEADER)
    assert "The Clojure CLI reads a file named deps.edn" in result.stdout
    assert "clj -M:nrepl" not in result.stdout


def test_resources_that_the_code_depends_on_are_paths(rule_runner: RuleRunner) -> None:
    """`(io/resource "config.edn")` finds the file in `pants repl`, and is to find it in an editor's REPL.

    A `resources` target has no resolve. Those of a resolve are the ones its Clojure code
    depends on, by saying so or by the rule that `src` and `test` depend on a `resources`
    directory beside them. Resources that only the tests depend on go with the tests.
    """
    files = {
        "project/src/BUILD": "clojure_sources(sources=['**/*.clj'], dependencies=['3rdparty/jvm:org.clojure_clojure'])\n",
        "project/src/app/core.clj": "(ns app.core)\n",
        "project/resources/BUILD": "resources(name='resources', sources=['**/*.edn'])\n",
        "project/resources/config.edn": "{}\n",
        "project/test/BUILD": (
            "clojure_tests(sources=['**/*_test.clj'], "
            "dependencies=['project/test-resources:fixtures', '3rdparty/jvm:org.clojure_clojure'])\n"
        ),
        "project/test/app/core_test.clj": f"(ns app.core-test\n  {_REQUIRES})\n\n(deftest t\n  (is true))\n",
        "project/test-resources/BUILD": "resources(name='fixtures', sources=['**/*.edn'])\n",
        "project/test-resources/fixture.edn": "{}\n",
        # Nothing depends on these.
        "elsewhere/resources/BUILD": "resources(name='resources', sources=['**/*.edn'])\n",
        "elsewhere/resources/other.edn": "{}\n",
    }

    result = _generate(rule_runner, files, (_ROOTS,))

    assert result.exit_code == 0
    assert _paths(_written(rule_runner)) == (["project/resources", "project/src"], ["project/test", "project/test-resources"])


# -----------------------------------------------------------------------------------------------
# :deps, :mvn/repos, :aliases
# -----------------------------------------------------------------------------------------------


def test_dependencies_are_the_jvm_artifacts_of_the_resolve(rule_runner: RuleRunner) -> None:
    """The lockfile of the test repository has Clojure and the two JARs it brings. Clojure is what is declared."""
    _generate(rule_runner, _PROJECT, (_ROOTS,))

    content = _written(rule_runner)
    assert ' :deps {org.clojure/clojure {:mvn/version "1.12.3"}}\n' in content
    assert "spec.alpha" not in content
    assert "*/*" not in content


def test_dependencies_have_the_exclusions_of_their_jvm_artifact() -> None:
    rule_runner = deploy_jar_rule_runner(
        extra_rules=generate_deps_edn_rules(), extra_target_types=_TARGET_TYPES, objects={"jvm_exclude": JvmArtifactExclusion}
    )
    declared = (
        "jvm_artifact(name='org.clojure_clojure', group='org.clojure', artifact='clojure', version='1.12.3',\n"
        "    exclusions=[jvm_exclude(group='org.clojure', artifact='tools.unused'), jvm_exclude(group='org.slf4j')])\n"
    )

    # No Clojure code: Pants would otherwise resolve the artifact as declared, to infer from it.
    result = _generate(rule_runner, {"3rdparty/jvm/BUILD": declared})

    assert result.exit_code == 0
    assert ' :deps {org.clojure/clojure {:mvn/version "1.12.3" :exclusions [org.clojure/tools.unused]}}\n' in _written(rule_runner)


def test_what_is_of_another_resolve_is_not_in_the_file(rule_runner: RuleRunner) -> None:
    """One file is for one resolve: the code, the tests and the artifacts of another are not in it."""
    files = {
        **_PROJECT,
        "3rdparty/jvm/other.lock": CLOJURE_LOCKFILE,
        "3rdparty/jvm/other/BUILD": (
            "jvm_artifact(name='clojure', group='org.clojure', artifact='clojure', version='1.12.3', resolve='other')\n"
            "jvm_artifact(name='guava', group='com.google.guava', artifact='guava', version='31.1-jre', resolve='other')\n"
        ),
        "elsewhere/src/BUILD": "clojure_sources(resolve='other', sources=['**/*.clj'], dependencies=['3rdparty/jvm/other:clojure'])\n",
        "elsewhere/src/other/core.clj": "(ns other.core)\n",
        "elsewhere/test/BUILD": "clojure_tests(resolve='other', sources=['**/*_test.clj'], dependencies=['3rdparty/jvm/other:clojure'])\n",
        "elsewhere/test/other/core_test.clj": f"(ns other.core-test\n  {_REQUIRES})\n\n(deftest t\n  (is true))\n",
    }
    write_clojure_project(rule_runner, files)
    resolves = [
        "--jvm-resolves={'jvm-default': '3rdparty/jvm/default.lock', 'other': '3rdparty/jvm/other.lock'}",
        "--jvm-default-resolve=jvm-default",
    ]

    result = rule_runner.run_goal_rule(GenerateDepsEdn, global_args=[*resolves, _ROOTS], args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert result.exit_code == 0
    content = _written(rule_runner)
    assert _paths(content) == (["project/src"], ["project/test"])
    assert "guava" not in content
    assert "elsewhere" not in content
    assert "pants generate-deps-edn --resolve=jvm-default)" in content.splitlines()[0]


def test_repositories_are_those_of_coursier_without_their_credentials(rule_runner: RuleRunner, caplog) -> None:
    repos = "--coursier-repos=['https://repo.clojars.org/', 'https://deploy:s3cr3t@nexus.example.com/releases']"

    # A repository with no Clojure code in it: with code, Pants would work out its dependencies,
    # and go to these repositories for the JARs.
    _generate(rule_runner, {}, (_ROOTS, repos))

    content = _written(rule_runner)
    assert (
        ' :mvn/repos {"clojars" {:url "https://repo.clojars.org/"}\n             "nexus-example-com" {:url "https://nexus.example.com/releases"}}'
        in content
    )
    assert "s3cr3t" not in content
    assert "deploy" not in content
    [warning] = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "password" in r.getMessage()]
    assert "~/.m2/settings.xml" in warning


def test_aliases_start_what_pants_repl_would_at_the_versions_set_for_it(rule_runner: RuleRunner) -> None:
    """The aliases run nREPL's and Rebel Readline's own mains, at the versions of `[nrepl]` and `[rebel-repl]`.

    `clj -M:nrepl -m nrepl.server`, which the goal used to suggest, ends in a NullPointerException:
    that namespace has no `-main`. And an alias with no `:main-opts` starts a plain REPL.
    """
    result = _generate(rule_runner, _PROJECT, (_ROOTS, "--nrepl-version=1.3.1", "--rebel-repl-version=0.1.5"))

    content = _written(rule_runner)
    main_opts = "\n                   :main-opts "
    assert f':nrepl {{:extra-deps {{nrepl/nrepl {{:mvn/version "1.3.1"}}}}{main_opts}["-m" "nrepl.cmdline"]}}' in content
    assert (
        f':rebel {{:extra-deps {{com.bhauman/rebel-readline {{:mvn/version "0.1.5"}}}}{main_opts}["-m" "rebel-readline.main"]}}' in content
    )
    assert "clj -M:nrepl " in result.stdout
    assert "clj -M:rebel " in result.stdout
    assert "nrepl.server" not in result.stdout


# -----------------------------------------------------------------------------------------------
# What is there already
# -----------------------------------------------------------------------------------------------

_BY_HAND = '{:paths ["src"]\n :deps {org.clojure/clojure {:mvn/version "1.11.1"}}}\n'


def test_deps_edn_written_by_hand_is_left_alone(rule_runner: RuleRunner) -> None:
    """A project that is moving to Pants has a deps.edn, and it is the project's own."""
    result = _generate(rule_runner, {**_PROJECT, "deps.edn": _BY_HAND}, (_ROOTS,))

    assert result.exit_code == 1
    assert _written(rule_runner) == _BY_HAND
    assert "deps.edn is there already, and was not generated by Pants" in result.stderr
    assert "--generate-deps-edn-output-path" in result.stderr
    assert "--generate-deps-edn-overwrite" in result.stderr


def test_deps_edn_written_by_hand_is_replaced_when_asked(rule_runner: RuleRunner) -> None:
    result = _generate(rule_runner, {**_PROJECT, "deps.edn": _BY_HAND}, (_ROOTS, "--generate-deps-edn-overwrite"))

    assert result.exit_code == 0
    assert _written(rule_runner).startswith(GENERATED_HEADER)


def test_deps_edn_that_was_generated_is_generated_again(rule_runner: RuleRunner) -> None:
    assert _generate(rule_runner, _PROJECT, (_ROOTS,)).exit_code == 0
    first = _written(rule_runner)

    assert _generate(rule_runner, {"project/src/more/thing.clj": "(ns more.thing)\n"}, (_ROOTS,)).exit_code == 0

    assert _written(rule_runner) == first
    assert first.startswith(GENERATED_HEADER)


def test_deps_edn_that_pants_does_not_see_is_seen_all_the_same() -> None:
    """Pants does not see a file that `.gitignore` or `pants_ignore` names, and a deps.edn is often one.

    Asked through Pants whether the file is there, the goal would be told that it is not, and
    would write over it.
    """
    # What Pants ignores is settled when it starts, so the runner is made with it.
    rule_runner = deploy_jar_rule_runner(
        extra_rules=[*generate_deps_edn_rules(), QueryRule(Snapshot, [PathGlobs])],
        extra_target_types=_TARGET_TYPES,
        bootstrap_args=["--pants-ignore=['/deps.edn']"],
    )
    write_clojure_project(rule_runner, {**_PROJECT, "deps.edn": _BY_HAND})
    # The file is on the disk, and Pants, asked for it, has nothing.
    assert Path(rule_runner.build_root, "deps.edn").is_file()
    assert rule_runner.request(Snapshot, [PathGlobs(["deps.edn"])]).files == ()

    result = rule_runner.run_goal_rule(GenerateDepsEdn, global_args=[*_RESOLVES, _ROOTS], args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert result.exit_code == 1
    assert "deps.edn is there already" in result.stderr
    assert _written(rule_runner) == _BY_HAND


@pytest.mark.parametrize(
    "path, said",
    [
        pytest.param("/tmp/deps.edn", "It has to be a path in the repository", id="a path that is not in the repository"),
        pytest.param("../deps.edn", "It has to be a path in the repository", id="a path that leads out of the repository"),
        pytest.param("project", "project is a directory", id="a directory"),
    ],
)
def test_output_path_that_is_no_place_for_the_file(rule_runner: RuleRunner, path: str, said: str) -> None:
    result = _generate(rule_runner, _PROJECT, (_ROOTS,), at=path)

    assert result.exit_code == 1
    assert said in result.stderr


# -----------------------------------------------------------------------------------------------
# What cannot be done
# -----------------------------------------------------------------------------------------------


def test_resolve_that_is_not_one(rule_runner: RuleRunner) -> None:
    write_clojure_project(rule_runner, _PROJECT)

    result = rule_runner.run_goal_rule(GenerateDepsEdn, global_args=_RESOLVES, args=["--resolve=java99"], env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert result.exit_code == 1
    assert "There is no JVM resolve named `java99`" in result.stderr
    assert "jvm-default" in result.stderr


def test_resolve_with_no_lockfile_yet(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(_PROJECT)

    result = rule_runner.run_goal_rule(GenerateDepsEdn, global_args=[*_RESOLVES, _ROOTS], args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert result.exit_code == 1
    assert "The lockfile `3rdparty/jvm/default.lock` of the resolve `jvm-default` does not exist" in result.stderr
    assert "pants generate-lockfiles --resolve=jvm-default" in result.stderr
    assert not Path(rule_runner.build_root, "deps.edn").exists()
