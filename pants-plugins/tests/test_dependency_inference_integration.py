"""Integration tests for Clojure dependency inference.

These tests verify that dependency inference works end-to-end by using RuleRunner,
following the same pattern as Pants' own JVM dependency inference tests.
"""

from __future__ import annotations

import logging
import os
from textwrap import dedent

import pytest
from pants.engine.addresses import Address, Addresses
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import (
    DependenciesRequest,
    InferredDependencies,
)
from pants.jvm.target_types import JvmDependenciesField
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.dependency_inference import (
    ClojureResourceDependencyInferenceFieldSet,
    ClojureSourceDependenciesInferenceFieldSet,
    InferClojureResourceDependencyRequest,
    InferClojureSourceDependencies,
)
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.first_party_namespaces import FirstPartyClojureNamespaces, FirstPartyClojureNamespacesRequest
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, EMPTY_LOCKFILE, clojure_rule_runner, set_options


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(
        *dependency_inference_rules(),
        QueryRule(Addresses, [DependenciesRequest]),
        QueryRule(InferredDependencies, [InferClojureSourceDependencies]),
        QueryRule(FirstPartyClojureNamespaces, [FirstPartyClojureNamespacesRequest]),
        QueryRule(InferredDependencies, [InferClojureResourceDependencyRequest]),
    )


def test_missing_local_jar_raises_clear_error(rule_runner: RuleRunner) -> None:
    """A `jvm_artifact` with a missing local `jar=` file fails dependency inference
    with a clear error naming the missing path, rather than a cryptic IndexError
    from deep inside Coursier.

    The broken artifact lives in `jvm-default`, which has a valid, non-empty
    lockfile (CLOJURE_LOCKFILE), so `build_third_party_clojure_namespace_mapping`
    reaches the validation call rather than short-circuiting on a missing/empty
    lockfile. After scoping the validation to the resolve being built, it fires
    for any artifact in that resolve; the `clojure_source` need not depend on the
    broken artifact.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD
            + dedent(
                """\
                jvm_artifact(
                    name="brokenjar",
                    group="com.example",
                    artifact="broken",
                    version="1.0.0",
                    jar="missing.jar",
                    resolve="jvm-default",
                )
                """
            ),
            "3rdparty/jvm/default.lock": CLOJURE_LOCKFILE,
            "BUILD": dedent(
                """\
                clojure_source(
                    name='app',
                    source='app.clj',
                )
                """
            ),
            "app.clj": "(ns app)\n",
            # Note: 3rdparty/jvm/missing.jar is intentionally not created.
        }
    )

    # Point the default resolve at the non-empty lockfile so the namespace-mapping
    # build runs (the fixture default sets no resolves).
    app_target = rule_runner.get_target(Address("", target_name="app", relative_file_path="app.clj"))

    with pytest.raises(ExecutionError) as exc_info:
        rule_runner.request(
            InferredDependencies,
            [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(app_target))],
        )

    error_text = str(exc_info.value)
    # Primary: the error names the offending local jar path.
    assert "missing.jar" in error_text
    # Secondary: it comes from the `jar=` validation, not an incidental failure.
    assert "the `jar=` field of `jvm_artifact` targets" in error_text


# ===== Sibling resources inference tests =====


def _infer_sibling_resources(rule_runner: RuleRunner, address: Address) -> InferredDependencies:
    return rule_runner.request(
        InferredDependencies,
        [InferClojureResourceDependencyRequest(ClojureResourceDependencyInferenceFieldSet.create(rule_runner.get_target(address)))],
    )


_3RDPARTY_WITH_NOTHING_LOCKED = {
    "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
    "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
}


@pytest.mark.parametrize(
    ("directory", "target_type", "inferred_names"),
    [
        pytest.param("src", "clojure_source", ["resources"], id="src"),
        pytest.param("test", "clojure_test", ["resources"], id="test"),
        pytest.param("lib", "clojure_source", [], id="neither src nor test"),
        pytest.param("", "clojure_source", [], id="the root itself"),
    ],
)
def test_infer_sibling_resources_at_the_repo_root(
    rule_runner: RuleRunner, directory: str, target_type: str, inferred_names: list[str]
) -> None:
    """A top-level `src/` or `test/` depends on a top-level `resources/`, and no other directory does.

    This is the plain deps.edn layout, `{:paths ["src" "resources"]}` at the root of the repo.
    It used to infer nothing: only a nested `.../src` was recognised.
    """
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            os.path.join(directory, "BUILD"): f"{target_type}(name='lib', source='my/core_test.clj')",
            os.path.join(directory, "my/core_test.clj"): "(ns my.core-test)\n",
            "resources/BUILD": "resources(name='resources', sources=['**/*'])",
            "resources/config.edn": "{}\n",
        }
    )

    inferred = _infer_sibling_resources(rule_runner, Address(directory, target_name="lib"))

    assert inferred == InferredDependencies([Address("resources", target_name=name) for name in inferred_names])


def test_no_sibling_resources_at_the_repo_root(rule_runner: RuleRunner) -> None:
    """A top-level `src/` with no `resources/` directory infers nothing and raises nothing."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "src/my/core.clj": "(ns my.core)\n",
        }
    )

    assert _infer_sibling_resources(rule_runner, Address("src", target_name="lib")) == InferredDependencies([])


@pytest.mark.parametrize(
    "resources_dir_files",
    [
        pytest.param({"mylib/resources/config.edn": "{}\n"}, id="no BUILD file"),
        pytest.param(
            {
                "mylib/resources/BUILD": "resources(name='data', sources=['**/*'])",
                "mylib/resources/config.edn": "{}\n",
            },
            id="no target named resources",
        ),
    ],
)
def test_sibling_directory_without_a_resources_target(rule_runner: RuleRunner, resources_dir_files: dict[str, str]) -> None:
    """A `resources/` directory that defines no `resources` target infers nothing and raises nothing."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "mylib/src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            **resources_dir_files,
        }
    )

    assert _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib")) == InferredDependencies([])


@pytest.mark.parametrize(
    ("resources_target", "inferred_names"),
    [
        pytest.param("resources(name='resources', sources=['*.edn'])", ["resources"], id="resources"),
        pytest.param("resource(name='resources', source='config.edn')", ["resources"], id="resource"),
        pytest.param("files(name='resources', sources=['*.edn'])", ["resources"], id="files"),
        pytest.param("file(name='resources', source='config.edn')", ["resources"], id="file"),
        pytest.param("resources(name='data', sources=['*.edn'])\ntarget(name='resources', dependencies=[':data'])", ["data"], id="target"),
        pytest.param(
            "resources(name='data', sources=['*.edn'])\nfiles(name='loose', sources=['*.edn'])\n"
            "target(name='group', dependencies=[':loose', '//3rdparty/jvm:org.clojure_clojure'])\n"
            "target(name='resources', dependencies=[':data', ':group'])",
            ["data", "loose"],
            id="nested targets",
        ),
    ],
)
def test_infer_sibling_resources_of_each_kind(rule_runner: RuleRunner, resources_target: str, inferred_names: list[str]) -> None:
    """The target may be a `resources`, `resource`, `files`, `file` or `target`.

    `files` are not put on the classpath, but the test goal copies them into the sandbox for
    tests that read them by path, so a `files` target next to `src/` is a dependency too. A
    generic `target` groups resources and files under one name. Those are the dependencies, and
    not the `target`, which Pants fails to put on a JVM classpath.
    """
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "mylib/src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            "mylib/resources/BUILD": resources_target,
            "mylib/resources/config.edn": "{}\n",
        }
    )

    inferred = _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib"))

    assert inferred == InferredDependencies([Address("mylib/resources", target_name=name) for name in inferred_names])


@pytest.mark.parametrize(
    ("ignored", "inferred_names"),
    [("resources", []), ("group", ["data"]), ("data", ["loose"])],
)
def test_what_is_ignored_of_a_grouping_target_named_resources(rule_runner: RuleRunner, ignored: str, inferred_names: list[str]) -> None:
    """Ignoring a group ignores what it groups. Pants itself only leaves out the address that is named."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "mylib/src/BUILD": f"clojure_source(name='lib', source='my/core.clj', dependencies=['!mylib/resources:{ignored}'])",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            "mylib/resources/BUILD": (
                "resources(name='data', sources=['*.edn'])\nfiles(name='loose', sources=['*.edn'])\n"
                "target(name='group', dependencies=[':loose'])\ntarget(name='resources', dependencies=[':data', ':group'])\n"
            ),
            "mylib/resources/config.edn": "{}\n",
        }
    )

    inferred = _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib"))

    assert inferred == InferredDependencies([Address("mylib/resources", target_name=name) for name in inferred_names])


def test_source_written_with_a_leading_dot_provides_its_namespace(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "src/app/BUILD": "clojure_source(name='util', source='./util.clj')\nclojure_source(name='core', source='./core.clj')",
            "src/app/util.clj": "(ns app.util)\n",
            "src/app/core.clj": "(ns app.core (:require [app.util]))\n",
        }
    )
    target = rule_runner.get_target(Address("src/app", target_name="core"))

    inferred = rule_runner.request(
        InferredDependencies, [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(target))]
    )

    assert inferred == InferredDependencies([Address("src/app", target_name="util")])


def test_sibling_target_named_resources_must_hold_resources_or_files(rule_runner: RuleRunner) -> None:
    """A target that is merely named `resources` is not a dependency.

    The rule exists to bring in resource and data files; it must not tie a Clojure target to
    whatever other kind of target happens to carry that name.
    """
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "mylib/src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            "mylib/resources/BUILD": "clojure_source(name='resources', source='other.clj')",
            "mylib/resources/other.clj": "(ns other)\n",
        }
    )

    assert _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib")) == InferredDependencies([])


def test_broken_sibling_build_file_is_an_error(rule_runner: RuleRunner) -> None:
    """A `resources/BUILD` that cannot be parsed must surface, not be read as "no resources"."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "mylib/src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            "mylib/resources/BUILD": "resources(name='resources', sources=['**/*']",
            "mylib/resources/config.edn": "{}\n",
        }
    )

    with pytest.raises(ExecutionError) as exc_info:
        _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib"))

    assert "mylib/resources/BUILD" in str(exc_info.value)


# -----------------------------------------------------------------------------------------------
# Java class imports
# -----------------------------------------------------------------------------------------------

_SERVLET_API_ARTIFACT = dedent(
    """\
    jvm_artifact(
        name="servlet-api",
        group="javax.servlet",
        artifact="javax.servlet-api",
        version="4.0.1",
    )
    """
)


def _infer_source_dependencies(rule_runner: RuleRunner, address: Address) -> InferredDependencies:
    return rule_runner.request(
        InferredDependencies,
        [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(rule_runner.get_target(address)))],
    )


def test_infer_third_party_javax_import(rule_runner: RuleRunner) -> None:
    """A `javax.` class from a third-party artifact is inferred.

    `javax.` is not only the JDK: servlet, inject, annotation and others are ordinary artifacts.
    Inference used to skip every `javax.` import as a JDK class, so this found nothing.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD + _SERVLET_API_ARTIFACT,
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "BUILD": "clojure_source(name='handler', source='my/handler.clj')",
            "my/handler.clj": dedent(
                """\
                (ns my.handler
                  (:import [javax.servlet.http HttpServletRequest]))

                (defn path [^HttpServletRequest request]
                  (.getRequestURI request))
                """
            ),
        }
    )

    inferred = _infer_source_dependencies(rule_runner, Address("", target_name="handler"))

    assert inferred == InferredDependencies([Address("3rdparty/jvm", target_name="servlet-api")])


def test_jdk_imports_infer_nothing_and_stay_quiet(rule_runner: RuleRunner, caplog) -> None:
    """JDK imports infer nothing and cause no warnings.

    A control, true with or without a filter on JDK package names: it shows that looking JDK
    classes up like any other class, as inference now does, adds no noise. No artifact claims
    their packages, so the lookup is empty. The servlet artifact is here to show that a `javax.` artifact in the resolve does not
    attract the JDK's own `javax.` classes.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD + _SERVLET_API_ARTIFACT,
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "BUILD": "clojure_source(name='jdk_user', source='my/jdk_user.clj')",
            "my/jdk_user.clj": dedent(
                """\
                (ns my.jdk-user
                  (:import [java.util Date]
                           [javax.net.ssl SSLContext]
                           [sun.misc Unsafe]
                           [jdk.jfr Event]))

                (defn now [] (Date.))
                """
            ),
        }
    )
    caplog.clear()

    inferred = _infer_source_dependencies(rule_runner, Address("", target_name="jdk_user"))

    assert inferred == InferredDependencies([])
    # Compare by level number: Pants names the warning level "WARN", not "WARNING".
    warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert warnings == []


# -----------------------------------------------------------------------------------------------
# One inference request per target
#
# `clojure_test`'s source field subclasses `clojure_source`'s, so a request for "Clojure sources"
# applies to tests as well. A second, test-only request used to exist alongside it, and every
# test target was then analysed twice and warned twice.
# -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("target_type", ["clojure_source", "clojure_test"])
def test_all_dependencies_of_a_target_and_one_warning_of_an_ambiguous_require(rule_runner: RuleRunner, caplog, target_type: str) -> None:
    """What `pants dependencies` lists, and warns of, is the same for a test as for a source.

    Clojure and the resources next door are there, and the ambiguous require is reported once.
    """
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "BUILD": "clojure_source(name='utils_a', source='my/utils.clj')\nclojure_source(name='utils_b', source='my/utils.clj')\n",
            "my/utils.clj": "(ns my.utils)\n",
            "src/BUILD": f"{target_type}(name='it', source='my/utils_test.clj')\n",
            "src/my/utils_test.clj": "(ns my.utils-test (:require [my.utils :as utils]))\n",
            "resources/BUILD": "resources(name='resources', sources=['*.edn'])\n",
            "resources/config.edn": "{}\n",
        }
    )
    target = rule_runner.get_target(Address("src", target_name="it"))
    caplog.clear()

    dependencies = rule_runner.request(Addresses, [DependenciesRequest(target[JvmDependenciesField])])

    # Two targets own my/utils.clj, so the require cannot be resolved to either.
    assert set(dependencies) == {
        Address("3rdparty/jvm", target_name="org.clojure_clojure"),
        Address("resources", target_name="resources"),
    }
    ambiguity_warnings = _ambiguity_warnings(caplog, "my.utils")
    assert len(ambiguity_warnings) == 1, ambiguity_warnings


# -----------------------------------------------------------------------------------------------
# First-party namespaces
#
# A required namespace is looked up in a map of the namespaces the resolve's files declare. A
# file provides a namespace only if it declares it and sits at the path `require` would load it
# from. Files used to be found by path suffix alone, whatever they declared.
# -----------------------------------------------------------------------------------------------


def _source(name: str, source: str, **fields: str) -> str:
    extra = "".join(f", {key}={value!r}" for key, value in fields.items())
    return f"clojure_source(name={name!r}, source={source!r}{extra})\n"


def _first_party_namespaces(rule_runner: RuleRunner, resolve: str = "jvm-default") -> dict[str, tuple[Address, ...]]:
    return dict(rule_runner.request(FirstPartyClojureNamespaces, [FirstPartyClojureNamespacesRequest(resolve)]).mapping)


def _ambiguity_warnings(caplog, namespace: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and f"`{namespace}`" in r.getMessage()]


def test_infer_first_party_under_a_source_root(rule_runner: RuleRunner) -> None:
    """The ordinary layout: sources under `<project>/src`, far from the repo root."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "project/src/BUILD": _source("util", "my_app/util.cljc")
            + _source("core", "my_app/core.clj")
            + _source("main", "my_app/main.cljc"),
            "project/src/my_app/util.cljc": "(ns my-app.util)\n",
            "project/src/my_app/core.clj": "(ns my-app.core (:require [my-app.util :as util]))\n",
            "project/src/my_app/main.cljc": "(ns my-app.main (:require [my-app.core :as core]))\n",
        }
    )

    for name, required in (("main", "core"), ("core", "util")):
        inferred = _infer_source_dependencies(rule_runner, Address("project/src", target_name=name))
        assert inferred == InferredDependencies([Address("project/src", target_name=required)]), name
    # Dashes in the namespace are underscores in the path, and .clj and .cljc both count.
    assert _first_party_namespaces(rule_runner) == {
        "my-app.core": (Address("project/src", target_name="core"),),
        "my-app.main": (Address("project/src", target_name="main"),),
        "my-app.util": (Address("project/src", target_name="util"),),
    }


def test_files_are_analysed_in_batches_and_a_change_redoes_only_its_own(rule_runner: RuleRunner) -> None:
    """Starting clj-kondo costs more than analysing a file, so it is not started for each. But
    one run over all the files would have to be done again whenever any of them changed."""
    count = 400
    files = {f"src/app/n{i}.clj": f"(ns app.n{i} (:require [app.n{(i + 1) % count}]))\n" for i in range(count)}
    rule_runner.write_files({**_3RDPARTY_WITH_NOTHING_LOCKED, "src/BUILD": "clojure_sources(name='app', sources=['app/*.clj'])\n", **files})

    def processes_run() -> int:
        metrics = rule_runner.scheduler.get_metrics()
        return metrics.get("local_execution_requests", 0) + metrics.get("local_cache_requests_cached", 0)

    def dependencies_of(i: int) -> InferredDependencies:
        return _infer_source_dependencies(rule_runner, Address("src", target_name="app", relative_file_path=f"app/n{i}.clj"))

    def address(i: int) -> Address:
        return Address("src", target_name="app", relative_file_path=f"app/n{i}.clj")

    assert dependencies_of(7) == InferredDependencies([address(8)])
    first = processes_run()
    assert 1 < first < 40

    assert dependencies_of(200) == InferredDependencies([address(201)])
    assert processes_run() == first

    rule_runner.write_files({"src/app/n7.clj": "(ns app.n7 (:require [app.n9]))\n"})
    assert dependencies_of(7) == InferredDependencies([address(9)])
    assert processes_run() == first + 1


def test_path_suffix_alone_does_not_provide_a_namespace(rule_runner: RuleRunner) -> None:
    """`myapp/config/core.clj` is not `config.core`, so the third-party artifact is found.

    The file's path ends in `config/core.clj`, which used to make it the owner of `config.core`
    and stop the lookup before the artifact that really provides that namespace.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD
            + "jvm_artifact(name='config', group='com.example', artifact='config', version='1.0', packages=['config.**'])\n",
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/BUILD": _source("own_config", "myapp/config/core.clj") + _source("app", "myapp/app.clj"),
            "src/myapp/config/core.clj": "(ns myapp.config.core)\n",
            "src/myapp/app.clj": "(ns myapp.app (:require [config.core :as config]))\n",
        }
    )

    inferred = _infer_source_dependencies(rule_runner, Address("src", target_name="app"))

    assert inferred == InferredDependencies([Address("3rdparty/jvm", target_name="config")])


def test_first_party_namespace_wins_over_third_party(rule_runner: RuleRunner) -> None:
    """A first-party file that does provide the namespace is preferred to an artifact that also does."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD
            + "jvm_artifact(name='config', group='com.example', artifact='config', version='1.0', packages=['config.**'])\n",
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/BUILD": _source("own_config", "config/core.clj") + _source("app", "myapp/app.clj"),
            "src/config/core.clj": "(ns config.core)\n",
            "src/myapp/app.clj": "(ns myapp.app (:require [config.core :as config]))\n",
        }
    )

    inferred = _infer_source_dependencies(rule_runner, Address("src", target_name="app"))

    assert inferred == InferredDependencies([Address("src", target_name="own_config")])


def test_same_path_suffix_in_two_services_is_not_ambiguous(rule_runner: RuleRunner, caplog) -> None:
    """`db.core` and `billing.db.core` are different namespaces although both files end in `db/core.clj`."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "svc_a/src/BUILD": _source("db", "db/core.clj") + _source("app", "app.clj"),
            "svc_a/src/db/core.clj": "(ns db.core)\n",
            "svc_a/src/app.clj": "(ns app (:require [db.core :as db]))\n",
            "svc_b/src/BUILD": _source("db", "billing/db/core.clj") + _source("app", "billing/app.clj"),
            "svc_b/src/billing/db/core.clj": "(ns billing.db.core)\n",
            "svc_b/src/billing/app.clj": "(ns billing.app (:require [billing.db.core :as db]))\n",
        }
    )
    caplog.clear()

    assert _infer_source_dependencies(rule_runner, Address("svc_a/src", target_name="app")) == InferredDependencies(
        [Address("svc_a/src", target_name="db")]
    )
    assert _infer_source_dependencies(rule_runner, Address("svc_b/src", target_name="app")) == InferredDependencies(
        [Address("svc_b/src", target_name="db")]
    )
    assert _ambiguity_warnings(caplog, "db.core") == []
    assert _ambiguity_warnings(caplog, "billing.db.core") == []


_TWO_RESOLVES = ["--jvm-resolves={'one': '3rdparty/jvm/one.lock', 'two': '3rdparty/jvm/two.lock'}", "--jvm-default-resolve=one"]


def test_no_inference_across_resolves(rule_runner: RuleRunner) -> None:
    """A first-party file in another resolve does not provide a namespace here.

    It used to: with no owner in the target's own resolve, owners in any resolve were taken.
    That dependency failed later, when a classpath was built, and it hid the artifact that
    provides the namespace in the target's own resolve.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": "jvm_artifact(name='my', group='com.example', artifact='my', version='1.0', "
            "packages=['my.util'], resolve='one')\n",
            "3rdparty/jvm/one.lock": EMPTY_LOCKFILE,
            "3rdparty/jvm/two.lock": EMPTY_LOCKFILE,
            "src/BUILD": _source("util", "my/util.clj", resolve="two") + _source("app", "my/app.clj", resolve="one"),
            "src/my/util.clj": "(ns my.util)\n",
            "src/my/app.clj": "(ns my.app (:require [my.util :as util]))\n",
        }
    )
    set_options(rule_runner, _TWO_RESOLVES)

    assert _infer_source_dependencies(rule_runner, Address("src", target_name="app")) == InferredDependencies(
        [Address("3rdparty/jvm", target_name="my")]
    )
    assert _first_party_namespaces(rule_runner, "one") == {"my.app": (Address("src", target_name="app"),)}
    assert _first_party_namespaces(rule_runner, "two") == {"my.util": (Address("src", target_name="util"),)}


def test_target_in_each_resolve_is_inferred_within_its_resolve(rule_runner: RuleRunner) -> None:
    """A file with a target per resolve: each consumer depends on the one in its own resolve."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/one.lock": EMPTY_LOCKFILE,
            "3rdparty/jvm/two.lock": EMPTY_LOCKFILE,
            "src/BUILD": dedent(
                """\
                clojure_source(name='util', source='my/util.clj', resolve=parametrize('one', 'two'))
                clojure_source(name='app_one', source='my/app.clj', resolve='one')
                clojure_source(name='app_two', source='my/app.clj', resolve='two')
                """
            ),
            "src/my/util.clj": "(ns my.util)\n",
            "src/my/app.clj": "(ns my.app (:require [my.util :as util]))\n",
        }
    )
    set_options(rule_runner, _TWO_RESOLVES)

    for resolve in ("one", "two"):
        inferred = _infer_source_dependencies(rule_runner, Address("src", target_name=f"app_{resolve}"))
        assert inferred == InferredDependencies([Address("src", target_name="util", parameters={"resolve": resolve})])


def test_namespace_provided_by_two_files_is_ambiguous(rule_runner: RuleRunner, caplog) -> None:
    """Two files in one resolve providing the same namespace: one warning and no dependency.

    The target settles it in its own `dependencies`: naming one provider silences the warning
    (the dependency is then explicit, so nothing is inferred), and ignoring one with `!` leaves
    the other to be inferred.
    """
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "a/src/BUILD": _source("util", "shared/util.clj"),
            "a/src/shared/util.clj": "(ns shared.util)\n",
            "b/src/BUILD": _source("util", "shared/util.clj"),
            "b/src/shared/util.clj": "(ns shared.util)\n",
            "app/src/BUILD": _source("undecided", "app/core.clj")
            + "clojure_source(name='named', source='app/core.clj', dependencies=['b/src:util'])\n"
            + "clojure_source(name='ignored', source='app/core.clj', dependencies=['!a/src:util'])\n",
            "app/src/app/core.clj": "(ns app.core (:require [shared.util :as util]))\n",
        }
    )
    caplog.clear()

    assert _infer_source_dependencies(rule_runner, Address("app/src", target_name="undecided")) == InferredDependencies([])
    assert len(_ambiguity_warnings(caplog, "shared.util")) == 1

    caplog.clear()
    assert _infer_source_dependencies(rule_runner, Address("app/src", target_name="named")) == InferredDependencies([])
    assert _ambiguity_warnings(caplog, "shared.util") == []

    assert _infer_source_dependencies(rule_runner, Address("app/src", target_name="ignored")) == InferredDependencies(
        [Address("b/src", target_name="util")]
    )
    assert _ambiguity_warnings(caplog, "shared.util") == []


def test_namespace_declared_at_another_path_is_not_provided(rule_runner: RuleRunner) -> None:
    """`(ns foo.bar)` in `other/place.clj` does not provide `foo.bar`: `require` would not load it."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "src/BUILD": _source("place", "other/place.clj") + _source("two", "my/two.clj") + _source("app", "my/app.clj"),
            "src/other/place.clj": "(ns foo.bar)\n",
            # Two ns forms: the file provides the one that matches its path.
            "src/my/two.clj": "(ns my.two)\n(ns my.second)\n",
            "src/my/app.clj": "(ns my.app (:require [foo.bar :as bar] [my.second :as second] [my.two :as two]))\n",
        }
    )

    inferred = _infer_source_dependencies(rule_runner, Address("src", target_name="app"))

    assert inferred == InferredDependencies([Address("src", target_name="two")])
    assert _first_party_namespaces(rule_runner) == {
        "my.app": (Address("src", target_name="app"),),
        "my.two": (Address("src", target_name="two"),),
    }


def test_what_a_test_requires_is_found_in_sources_and_in_other_tests(rule_runner: RuleRunner) -> None:
    """A helper namespace in a test file is an ordinary thing to require, and so is the code under test."""
    rule_runner.write_files(
        {
            **_3RDPARTY_WITH_NOTHING_LOCKED,
            "src/BUILD": _source("core", "my/core.clj"),
            "src/my/core.clj": "(ns my.core)\n",
            "test/BUILD": "clojure_test(name='helpers', source='my/helpers_test.clj')\n"
            "clojure_test(name='core', source='my/core_test.clj')\n",
            "test/my/helpers_test.clj": "(ns my.helpers-test)\n",
            "test/my/core_test.clj": "(ns my.core-test\n"
            "  (:require [clojure.test :refer [deftest]] [my.core :as core] [my.helpers-test :as helpers]))\n",
        }
    )

    inferred = _infer_source_dependencies(rule_runner, Address("test", target_name="core"))

    assert inferred == InferredDependencies([Address("src", target_name="core"), Address("test", target_name="helpers")])


def test_requiring_its_own_namespace_is_not_a_dependency(rule_runner: RuleRunner) -> None:
    """A file that requires its own namespace gets no dependency on itself, and no third-party lookup.

    Its other require is resolved as usual.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD
            + "jvm_artifact(name='my', group='com.example', artifact='my', version='1.0', packages=['my.**'])\n",
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/BUILD": _source("selfish", "my/selfish.clj") + _source("other", "our/other.clj"),
            "src/my/selfish.clj": "(ns my.selfish (:require [my.selfish :as me] [our.other :as other]))\n",
            "src/our/other.clj": "(ns our.other)\n",
        }
    )

    assert _infer_source_dependencies(rule_runner, Address("src", target_name="selfish")) == InferredDependencies(
        [Address("src", target_name="other")]
    )
