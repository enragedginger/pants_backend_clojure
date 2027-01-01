"""Tests of looking up the namespaces of files in the analysis of their resolve, as `test`, `check` and `package` do."""

from __future__ import annotations

import pytest
from pants.build_graph.address import Address
from pants.core.environments.rules import rules as environments_rules
from pants.core.environments.target_types import DockerEnvironmentTarget
from pants.engine.environment import EnvironmentName
from pants.engine.internals.parametrize import Parametrize
from pants.engine.internals.scheduler import ExecutionError
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, QueryRule, RuleRunner
from pants_backend_clojure.first_party_namespaces import NamespacesOfFiles, NamespacesOfFilesRequest
from pants_backend_clojure.first_party_namespaces import rules as first_party_namespaces_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourcesGeneratorTarget, ClojureSourceTarget
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    JVM_BASE_RULES,
    built_jar_entries,
    deploy_jar_rule_runner,
    package_deploy_jar,
    set_deploy_jar_options,
)

_TWO_RESOLVES = "--jvm-resolves={'java17': 'locks/jvm/java17.lock.jsonc', 'other': 'locks/jvm/other.lock'}"


def _rule_runner(inherent_environment: EnvironmentName, options: tuple[str, ...] = ()) -> RuleRunner:
    rule_runner = RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *environments_rules(),
            *first_party_namespaces_rules(),
            *namespace_analysis_rules(),
            QueryRule(NamespacesOfFiles, [NamespacesOfFilesRequest]),
        ],
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget, DockerEnvironmentTarget],
        objects={"parametrize": Parametrize},
        inherent_environment=inherent_environment,
    )
    rule_runner.set_options([_TWO_RESOLVES, "--jvm-default-resolve=java17", *options], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


def _namespaces(rule_runner: RuleRunner, *files: str, resolve: str = "java17") -> dict[str, str]:
    return dict(rule_runner.request(NamespacesOfFiles, [NamespacesOfFilesRequest(resolve, files)]).by_file)


_FILES = {
    "src/BUILD": 'clojure_sources(name="lib", sources=["*.clj", "*.cljc"])\n',
    "src/b.clj": "(ns b)\n",
    "src/a.clj": "(ns a)\n",
    "src/browser.cljc": "#?(:cljs (ns browser))\n",
    "other/BUILD": 'clojure_sources(name="lib", resolve="other")\n',
    "other/c.clj": "(ns c)\n",
}


def test_only_the_files_asked_for_and_in_order_of_path() -> None:
    rule_runner = _rule_runner(EnvironmentName(None))
    rule_runner.write_files(_FILES)

    found = _namespaces(rule_runner, "src/b.clj", "src/a.clj", "src/browser.cljc")
    assert list(found.items()) == [("src/a.clj", "a"), ("src/b.clj", "b")]
    assert _namespaces(rule_runner, "src/b.clj") == {"src/b.clj": "b"}
    assert _namespaces(rule_runner, "other/c.clj") == {}
    assert _namespaces(rule_runner, "other/c.clj", resolve="other") == {"other/c.clj": "c"}


def test_file_of_a_target_in_two_resolves() -> None:
    rule_runner = _rule_runner(EnvironmentName(None))
    rule_runner.write_files({"src/BUILD": 'clojure_sources(name="lib", resolve=parametrize("java17", "other"))\n', "src/a.clj": "(ns a)\n"})

    for resolve in ("java17", "other"):
        assert _namespaces(rule_runner, "src/a.clj", resolve=resolve) == {"src/a.clj": "a"}


def test_no_analysis_for_no_files() -> None:
    """A jar without Clojure files of its own is built without clj-kondo, which cannot run here."""
    rule_runner = _rule_runner(EnvironmentName(None), ("--clj-kondo-version=none",))
    rule_runner.write_files(_FILES)

    assert _namespaces(rule_runner) == {}
    with pytest.raises(ExecutionError, match="clj-kondo"):
        _namespaces(rule_runner, "src/a.clj")


def test_analysis_is_done_in_the_local_environment() -> None:
    """A target with `environment=` asks from its own. This one has an image that does not exist: nothing can run in it."""
    rule_runner = _rule_runner(EnvironmentName("container"), ("--environments-preview-names={'container': '//:container'}",))
    rule_runner.write_files({**_FILES, "BUILD": 'docker_environment(name="container", image="pants-clojure.invalid/none:1")\n'})

    assert _namespaces(rule_runner, "src/a.clj") == {"src/a.clj": "a"}


def _package(main: str, *dependencies: str) -> set[str]:
    """Package a jar of the resolve `java17`, and return what is in it."""
    rule_runner = deploy_jar_rule_runner()
    set_deploy_jar_options(rule_runner, [_TWO_RESOLVES])
    program = "(ns {} (:gen-class))\n(defn -main [& _])\n"
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/other/BUILD": CLOJURE_3RDPARTY_BUILD.replace("jvm_artifact(", 'jvm_artifact(resolve="other",'),
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "locks/jvm/other.lock": CLOJURE_LOCKFILE,
            "src/app/core.clj": program.format("app.core"),
            "src/app/unused.clj": program.format("app.unused"),
            "src/app/BUILD": (
                'clojure_source(name="core", source="core.clj")\n'
                'clojure_source(name="unused", source="unused.clj")\n'
                f'clojure_deploy_jar(name="jar", main="{main}", dependencies={list(dependencies)})\n'
            ),
            "src/elsewhere/core.clj": program.format("elsewhere.core"),
            "src/elsewhere/BUILD": 'clojure_source(name="core", source="core.clj", resolve="other")\n',
        }
    )
    return built_jar_entries(rule_runner, package_deploy_jar(rule_runner, Address("src/app", target_name="jar")))


def test_main_namespace_that_the_resolve_has_and_the_jar_does_not() -> None:
    with pytest.raises(ExecutionError, match="Could not find source file for main namespace 'app.unused'"):
        _package("app.unused", ":core")


def test_jar_whose_code_is_all_in_another_resolve() -> None:
    assert "elsewhere/core.class" in _package("elsewhere.core", "src/elsewhere:core")


def test_jar_whose_code_is_in_two_resolves() -> None:
    """The error is about the resolves, and not that the namespace cannot be found."""
    with pytest.raises(ExecutionError) as raised:
        _package("elsewhere.core", ":core", "src/elsewhere:core")

    [error] = raised.value.wrapped_exceptions
    assert type(error).__name__ == "NoCompatibleResolve"
