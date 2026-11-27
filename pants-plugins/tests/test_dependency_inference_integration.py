"""Integration tests for Clojure dependency inference.

These tests verify that dependency inference works end-to-end by using RuleRunner,
following the same pattern as Pants' own JVM dependency inference tests.
"""

from __future__ import annotations

import ast
import logging
import os
from textwrap import dedent

import pytest
from pants.core.goals.package import rules as package_rules
from pants.core.goals.test import TestResult
from pants.core.goals.test import rules as test_goal_rules
from pants.core.target_types import FilesGeneratorTarget, FileTarget, GenericTarget, ResourcesGeneratorTarget, ResourceTarget
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address, Addresses
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import (
    DependenciesRequest,
    ExplicitlyProvidedDependencies,
    InferDependenciesRequest,
    InferredDependencies,
)
from pants.engine.unions import UnionMembership
from pants.jvm import jdk_rules
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.resolve import jvm_tool
from pants.jvm.target_types import JvmArtifactTarget, JvmDependenciesField
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.clojure_symbol_mapping import rules as clojure_symbol_mapping_rules
from pants_backend_clojure.dependency_inference import (
    ClojureResourceDependencyInferenceFieldSet,
    ClojureSourceDependenciesInferenceFieldSet,
    InferClojureResourceDependencyRequest,
    InferClojureSourceDependencies,
)
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.goals.test import ClojureTestRequest
from pants_backend_clojure.goals.test import rules as test_runner_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, JVM_BASE_RULES, JVM_RESOLVES


def maybe_skip_jdk_test(func):
    """Skip JDK tests based on environment variable."""
    run_jdk_tests = bool(ast.literal_eval(os.environ.get("PANTS_RUN_JDK_TESTS", "True")))
    return pytest.mark.skipif(not run_jdk_tests, reason="Skip JDK tests")(func)


@pytest.fixture
def rule_runner() -> RuleRunner:
    """Set up a RuleRunner for Clojure dependency inference tests."""
    rule_runner = RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *jvm_tool.rules(),
            *dependency_inference_rules(),
            *clojure_symbol_mapping_rules(),
            *namespace_analysis_rules(),
            *test_runner_rules(),
            *test_goal_rules(),
            *package_rules(),
            *jdk_rules.rules(),
            *artifact_mapper.rules(),
            *jvm_symbol_mapper.rules(),
            QueryRule(Addresses, [DependenciesRequest]),
            QueryRule(ExplicitlyProvidedDependencies, [DependenciesRequest]),
            QueryRule(InferredDependencies, [InferClojureSourceDependencies]),
            QueryRule(InferredDependencies, [InferClojureResourceDependencyRequest]),
            QueryRule(TestResult, [ClojureTestRequest.Batch]),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            ClojureTestTarget,
            ClojureTestsGeneratorTarget,
            JvmArtifactTarget,
            ResourcesGeneratorTarget,
            ResourceTarget,
            FilesGeneratorTarget,
            FileTarget,
            GenericTarget,
        ],
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


@maybe_skip_jdk_test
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
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
        ],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )

    app_target = rule_runner.get_target(Address("", target_name="app", relative_file_path="app.clj"))

    with pytest.raises(Exception) as exc_info:
        rule_runner.request(
            InferredDependencies,
            [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(app_target))],
        )

    error_text = str(exc_info.value)
    # Primary: the error names the offending local jar path.
    assert "missing.jar" in error_text
    # Secondary: it comes from the `jar=` validation, not an incidental failure.
    assert "the `jar=` field of `jvm_artifact` targets" in error_text


@maybe_skip_jdk_test
def test_infer_clojure_source_dependency(rule_runner: RuleRunner) -> None:
    """Test that Clojure sources can infer dependencies on other Clojure sources."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "BUILD": dedent(
                """\
                clojure_source(
                    name='utils',
                    source='my/utils.clj',
                )

                clojure_test(
                    name='test',
                    source='my/utils_test.clj',
                    # Dependency on :utils should be inferred
                )
                """
            ),
            "my/utils.clj": dedent(
                """\
                (ns my.utils)

                (defn add [a b]
                  (+ a b))
                """
            ),
            "my/utils_test.clj": dedent(
                """\
                (ns my.utils-test
                  (:require [clojure.test :refer [deftest is]]
                            [my.utils :as utils]))

                (deftest test-add
                  (is (= 5 (utils/add 2 3))))
                """
            ),
        }
    )

    # Get the test target
    test_target = rule_runner.get_target(Address("", target_name="test", relative_file_path="my/utils_test.clj"))
    utils_target = rule_runner.get_target(Address("", target_name="utils", relative_file_path="my/utils.clj"))

    # Request inference for the test
    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(test_target))],
    )

    # Should infer dependency on utils
    assert inferred == InferredDependencies([utils_target.address]), f"Expected {utils_target.address} to be inferred, but got {inferred}"


@maybe_skip_jdk_test
def test_infer_clojure_test_dependency(rule_runner: RuleRunner) -> None:
    """Test that Clojure tests can infer dependencies on Clojure sources."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "BUILD": dedent(
                """\
                clojure_source(
                    name='calculator',
                    source='calculator.clj',
                )

                clojure_test(
                    name='test',
                    source='calculator_test.clj',
                    # Dependency on :calculator should be inferred
                )
                """
            ),
            "calculator.clj": dedent(
                """\
                (ns calculator)

                (defn add [a b]
                  (+ a b))
                """
            ),
            "calculator_test.clj": dedent(
                """\
                (ns calculator-test
                  (:require [clojure.test :refer [deftest is]]
                            [calculator :as calc]))

                (deftest test-add
                  (is (= 5 (calc/add 2 3))))
                """
            ),
        }
    )

    # Get the test target
    test_target = rule_runner.get_target(Address("", target_name="test", relative_file_path="calculator_test.clj"))
    calculator_target = rule_runner.get_target(Address("", target_name="calculator", relative_file_path="calculator.clj"))

    # Request inference for the test
    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(test_target))],
    )

    # Should infer dependency on calculator
    assert inferred == InferredDependencies([calculator_target.address]), (
        f"Expected {calculator_target.address} to be inferred, but got {inferred}"
    )


# ===== Sibling resources inference tests =====


@maybe_skip_jdk_test
def test_infer_sibling_resources_from_src(rule_runner: RuleRunner) -> None:
    """Test that clojure_sources in src/ auto-depends on sibling resources/."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "mylib/src/BUILD": dedent(
                """\
                clojure_source(
                    name='lib',
                    source='my/core.clj',
                )
                """
            ),
            "mylib/src/my/core.clj": "(ns my.core)\n",
            "mylib/resources/BUILD": dedent(
                """\
                resources(
                    name='resources',
                    sources=['**/*'],
                )
                """
            ),
            "mylib/resources/config.edn": '{:key "value"}\n',
        }
    )

    source_target = rule_runner.get_target(Address("mylib/src", target_name="lib", relative_file_path="my/core.clj"))

    from pants_backend_clojure.dependency_inference import ClojureResourceDependencyInferenceFieldSet

    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureResourceDependencyRequest(ClojureResourceDependencyInferenceFieldSet.create(source_target))],
    )

    # Should find the resources target
    assert Address("mylib/resources", target_name="resources") in inferred.include


@maybe_skip_jdk_test
def test_infer_sibling_resources_from_test(rule_runner: RuleRunner) -> None:
    """Test that clojure_test in test/ auto-depends on sibling resources/."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "mylib/test/BUILD": dedent(
                """\
                clojure_test(
                    name='tests',
                    source='my/core_test.clj',
                )
                """
            ),
            "mylib/test/my/core_test.clj": dedent(
                """\
                (ns my.core-test
                  (:require [clojure.test :refer [deftest is]]))
                (deftest dummy (is true))
                """
            ),
            "mylib/resources/BUILD": dedent(
                """\
                resources(
                    name='resources',
                    sources=['**/*'],
                )
                """
            ),
            "mylib/resources/test-data.edn": "{}\n",
        }
    )

    test_target = rule_runner.get_target(Address("mylib/test", target_name="tests", relative_file_path="my/core_test.clj"))

    from pants_backend_clojure.dependency_inference import ClojureResourceDependencyInferenceFieldSet

    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureResourceDependencyRequest(ClojureResourceDependencyInferenceFieldSet.create(test_target))],
    )

    assert Address("mylib/resources", target_name="resources") in inferred.include


@maybe_skip_jdk_test
def test_no_sibling_resources_no_error(rule_runner: RuleRunner) -> None:
    """Test that missing sibling resources/ directory doesn't cause errors."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "mylib/src/BUILD": dedent(
                """\
                clojure_source(
                    name='lib',
                    source='my/core.clj',
                )
                """
            ),
            "mylib/src/my/core.clj": "(ns my.core)\n",
            # No resources/ directory at all
        }
    )

    source_target = rule_runner.get_target(Address("mylib/src", target_name="lib", relative_file_path="my/core.clj"))

    from pants_backend_clojure.dependency_inference import ClojureResourceDependencyInferenceFieldSet

    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureResourceDependencyRequest(ClojureResourceDependencyInferenceFieldSet.create(source_target))],
    )

    # Should return empty, not error
    assert inferred == InferredDependencies([])


@maybe_skip_jdk_test
def test_no_resources_inference_for_non_brick_paths(rule_runner: RuleRunner) -> None:
    """Test that resources inference only triggers for src/ and test/ directories."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "BUILD": dedent(
                """\
                clojure_source(
                    name='lib',
                    source='core.clj',
                )
                """
            ),
            "core.clj": "(ns core)\n",
        }
    )

    source_target = rule_runner.get_target(Address("", target_name="lib", relative_file_path="core.clj"))

    from pants_backend_clojure.dependency_inference import ClojureResourceDependencyInferenceFieldSet

    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureResourceDependencyRequest(ClojureResourceDependencyInferenceFieldSet.create(source_target))],
    )

    # Root-level target has no parent/src path, so no inference
    assert inferred == InferredDependencies([])


def _infer_sibling_resources(rule_runner: RuleRunner, address: Address) -> InferredDependencies:
    return rule_runner.request(
        InferredDependencies,
        [InferClojureResourceDependencyRequest(ClojureResourceDependencyInferenceFieldSet.create(rule_runner.get_target(address)))],
    )


_STUB_3RDPARTY = {
    "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
    "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
}


@pytest.mark.parametrize("directory", ["src", "test"])
def test_infer_sibling_resources_at_the_repo_root(rule_runner: RuleRunner, directory: str) -> None:
    """A top-level `src/` or `test/` depends on a top-level `resources/`.

    This is the plain deps.edn layout, `{:paths ["src" "resources"]}` at the root of the repo.
    It used to infer nothing: only a nested `.../src` was recognised.
    """
    rule_runner.write_files(
        {
            **_STUB_3RDPARTY,
            f"{directory}/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            f"{directory}/my/core.clj": "(ns my.core)\n",
            "resources/BUILD": "resources(name='resources', sources=['**/*'])",
            "resources/config.edn": "{}\n",
        }
    )

    inferred = _infer_sibling_resources(rule_runner, Address(directory, target_name="lib"))

    assert inferred == InferredDependencies([Address("resources", target_name="resources")])


def test_no_sibling_resources_at_the_repo_root(rule_runner: RuleRunner) -> None:
    """A top-level `src/` with no `resources/` directory infers nothing and raises nothing."""
    rule_runner.write_files(
        {
            **_STUB_3RDPARTY,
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
            **_STUB_3RDPARTY,
            "mylib/src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            **resources_dir_files,
        }
    )

    assert _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib")) == InferredDependencies([])


@pytest.mark.parametrize(
    "resources_target",
    [
        pytest.param("resource(name='resources', source='config.edn')", id="resource"),
        pytest.param("files(name='resources', sources=['*.edn'])", id="files"),
        pytest.param("file(name='resources', source='config.edn')", id="file"),
        pytest.param("resources(name='data', sources=['*.edn'])\ntarget(name='resources', dependencies=[':data'])", id="target"),
    ],
)
def test_infer_sibling_resources_of_other_kinds(rule_runner: RuleRunner, resources_target: str) -> None:
    """Besides a `resources` generator, the target may be a `resource`, `files`, `file` or `target`.

    `files` are not put on the classpath, but the test goal copies them into the sandbox for
    tests that read them by path, so a `files` target next to `src/` is a dependency too. A
    generic `target` has no sources of its own; it groups resources and files under one name.
    """
    rule_runner.write_files(
        {
            **_STUB_3RDPARTY,
            "mylib/src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            "mylib/resources/BUILD": resources_target,
            "mylib/resources/config.edn": "{}\n",
        }
    )

    inferred = _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib"))

    assert inferred == InferredDependencies([Address("mylib/resources", target_name="resources")])


def test_sibling_target_named_resources_must_hold_resources_or_files(rule_runner: RuleRunner) -> None:
    """A target that is merely named `resources` is not a dependency.

    The rule exists to bring in resource and data files; it must not tie a Clojure target to
    whatever other kind of target happens to carry that name.
    """
    rule_runner.write_files(
        {
            **_STUB_3RDPARTY,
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
            **_STUB_3RDPARTY,
            "mylib/src/BUILD": "clojure_source(name='lib', source='my/core.clj')",
            "mylib/src/my/core.clj": "(ns my.core)\n",
            "mylib/resources/BUILD": "resources(name='resources', sources=['**/*']",
            "mylib/resources/config.edn": "{}\n",
        }
    )

    with pytest.raises(ExecutionError) as exc_info:
        _infer_sibling_resources(rule_runner, Address("mylib/src", target_name="lib"))

    assert "mylib/resources/BUILD" in str(exc_info.value)


# ===== .cljc dependency inference tests =====


@maybe_skip_jdk_test
def test_infer_cljc_source_dependency(rule_runner: RuleRunner) -> None:
    """Test that dependency inference works for .cljc files."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "BUILD": dedent(
                """\
                clojure_source(
                    name='utils',
                    source='my/utils.cljc',
                )

                clojure_test(
                    name='test',
                    source='my/utils_test.cljc',
                )
                """
            ),
            "my/utils.cljc": dedent(
                """\
                (ns my.utils)

                (defn add [a b]
                  (+ a b))
                """
            ),
            "my/utils_test.cljc": dedent(
                """\
                (ns my.utils-test
                  (:require [clojure.test :refer [deftest is]]
                            [my.utils :as utils]))

                (deftest test-add
                  (is (= 5 (utils/add 2 3))))
                """
            ),
        }
    )

    test_target = rule_runner.get_target(Address("", target_name="test", relative_file_path="my/utils_test.cljc"))
    utils_target = rule_runner.get_target(Address("", target_name="utils", relative_file_path="my/utils.cljc"))

    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(test_target))],
    )

    assert inferred == InferredDependencies([utils_target.address])


@maybe_skip_jdk_test
def test_infer_clj_test_depending_on_cljc_source(rule_runner: RuleRunner) -> None:
    """Test that a .clj test can infer dependency on a .cljc source."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
            "BUILD": dedent(
                """\
                clojure_source(
                    name='utils',
                    source='my/utils.cljc',
                )

                clojure_test(
                    name='test',
                    source='my/utils_test.clj',
                )
                """
            ),
            "my/utils.cljc": dedent(
                """\
                (ns my.utils)

                (defn add [a b]
                  (+ a b))
                """
            ),
            "my/utils_test.clj": dedent(
                """\
                (ns my.utils-test
                  (:require [clojure.test :refer [deftest is]]
                            [my.utils :as utils]))

                (deftest test-add
                  (is (= 5 (utils/add 2 3))))
                """
            ),
        }
    )

    test_target = rule_runner.get_target(Address("", target_name="test", relative_file_path="my/utils_test.clj"))
    utils_target = rule_runner.get_target(Address("", target_name="utils", relative_file_path="my/utils.cljc"))

    inferred = rule_runner.request(
        InferredDependencies,
        [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(test_target))],
    )

    assert inferred == InferredDependencies([utils_target.address])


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
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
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
    """JDK classes are looked up like any other class, find no owner, and cause no warnings.

    Nothing filters them out by name: no artifact claims their packages, so the lookup is
    empty. The servlet artifact is here to show that a `javax.` artifact in the resolve does not
    attract the JDK's own `javax.` classes.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD + _SERVLET_API_ARTIFACT,
            "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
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
    # Compare by level number: Pants names the warning level "WARN", not "WARNING". The stub
    # lockfile draws a warning of its own from the third-party namespace mapping, which has
    # nothing to do with these imports.
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and "Could not parse lockfile" not in record.getMessage()
    ]
    assert warnings == []


# -----------------------------------------------------------------------------------------------
# One inference request per target
#
# `clojure_test`'s source field subclasses `clojure_source`'s, so a request for "Clojure sources"
# applies to tests as well. A second, test-only request used to exist alongside it, and every
# test target was then analysed twice and warned twice.
# -----------------------------------------------------------------------------------------------

_AMBIGUOUS_UTILS_PROJECT = {
    "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
    "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
    "BUILD": dedent(
        """\
        clojure_source(name='utils_a', source='my/utils.clj')
        clojure_source(name='utils_b', source='my/utils.clj')
        clojure_source(name='app', source='my/app.clj')
        clojure_test(name='test', source='my/utils_test.clj')
        """
    ),
    "my/utils.clj": "(ns my.utils)\n",
    "my/app.clj": "(ns my.app (:require [my.utils :as utils]))\n",
    "my/utils_test.clj": "(ns my.utils-test (:require [my.utils :as utils]))\n",
}


@pytest.mark.parametrize("target_name", ["app", "test"])
def test_plugin_inference_requests_that_apply_to_a_target(rule_runner: RuleRunner, target_name: str) -> None:
    """A source target and a test target get the same three requests, each once."""
    rule_runner.write_files(_AMBIGUOUS_UTILS_PROJECT)
    target = rule_runner.get_target(Address("", target_name=target_name))
    union_membership = rule_runner.request(UnionMembership, [])

    applicable = sorted(
        request_type.__name__
        for request_type in union_membership[InferDependenciesRequest]
        if request_type.__module__.startswith("pants_backend_clojure.") and request_type.infer_from.is_applicable(target)
    )

    assert applicable == [
        "InferClojureResourceDependencyRequest",
        "InferClojureRuntimeDependencyRequest",
        "InferClojureSourceDependencies",
    ]


@pytest.mark.parametrize("target_name", ["app", "test"])
def test_ambiguous_require_warns_once(rule_runner: RuleRunner, caplog, target_name: str) -> None:
    """Resolving a target's dependencies reports an ambiguous require once, for tests as for sources."""
    rule_runner.write_files(_AMBIGUOUS_UTILS_PROJECT)
    target = rule_runner.get_target(Address("", target_name=target_name))
    caplog.clear()

    dependencies = rule_runner.request(Addresses, [DependenciesRequest(target[JvmDependenciesField])])

    # Two targets own my/utils.clj, so the require cannot be resolved to either.
    assert Address("", target_name="utils_a") not in dependencies
    assert Address("", target_name="utils_b") not in dependencies
    ambiguity_warnings = [
        record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING and "`my.utils`" in record.getMessage()
    ]
    assert len(ambiguity_warnings) == 1, ambiguity_warnings
