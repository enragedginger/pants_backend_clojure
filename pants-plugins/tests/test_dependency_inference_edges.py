"""Tests for the corners of Clojure dependency inference that the other files leave out.

The dependency every Clojure target has on the Clojure runtime; how an ambiguous third-party
namespace or class is settled; a namespace and a class under one `packages` pattern; and what
the user is told when the analysis of some file fails.
"""

from __future__ import annotations

import logging

import pytest
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import InferredDependencies
from pants.jvm import jdk_rules
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.resolve import jvm_tool
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.clojure_symbol_mapping import rules as clojure_symbol_mapping_rules
from pants_backend_clojure.dependency_inference import (
    ClojureRuntimeDependencyInferenceFieldSet,
    ClojureSourceDependenciesInferenceFieldSet,
    InferClojureRuntimeDependencyRequest,
    InferClojureSourceDependencies,
)
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourceTarget, ClojureTestTarget
from tests.clojure_test_fixtures import EMPTY_LOCKFILE, JVM_BASE_RULES, local_jar_artifacts


def _make_rule_runner(bootstrap_args: tuple[str, ...] = ()) -> RuleRunner:
    rule_runner = RuleRunner(
        bootstrap_args=bootstrap_args,
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *jvm_tool.rules(),
            *dependency_inference_rules(),
            *clojure_symbol_mapping_rules(),
            *namespace_analysis_rules(),
            *jdk_rules.rules(),
            *artifact_mapper.rules(),
            *jvm_symbol_mapper.rules(),
            QueryRule(InferredDependencies, [InferClojureSourceDependencies]),
            QueryRule(InferredDependencies, [InferClojureRuntimeDependencyRequest]),
        ],
        target_types=[ClojureSourceTarget, ClojureTestTarget, JvmArtifactTarget],
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _make_rule_runner()


_TWO_RESOLVES = ["--jvm-resolves={'one': '3rdparty/jvm/one.lock', 'two': '3rdparty/jvm/two.lock'}", "--jvm-default-resolve=one"]


def _clojure(name: str, resolve: str | None = None, version: str = "1.12.3") -> str:
    resolve_field = f", resolve={resolve!r}" if resolve else ""
    return f"jvm_artifact(name={name!r}, group='org.clojure', artifact='clojure', version={version!r}{resolve_field})\n"


def _artifact(name: str, directory: str = "3rdparty/jvm") -> Address:
    return Address(directory, target_name=name)


def _infer_runtime(rule_runner: RuleRunner, address: Address) -> InferredDependencies:
    field_set = ClojureRuntimeDependencyInferenceFieldSet.create(rule_runner.get_target(address))
    return rule_runner.request(InferredDependencies, [InferClojureRuntimeDependencyRequest(field_set)])


def _infer_sources(rule_runner: RuleRunner, address: Address) -> InferredDependencies:
    field_set = ClojureSourceDependenciesInferenceFieldSet.create(rule_runner.get_target(address))
    return rule_runner.request(InferredDependencies, [InferClojureSourceDependencies(field_set)])


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# ===== The Clojure runtime =====


@pytest.mark.parametrize("target_type", ["clojure_source", "clojure_test"])
def test_clojure_target_depends_on_the_clojure_artifact_of_its_resolve(rule_runner: RuleRunner, target_type: str) -> None:
    """Nothing in a Clojure file says it needs Clojure, so every target is given the dependency."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": _clojure("clojure") + "jvm_artifact(name='other', group='org.acme', artifact='other', version='1.0')\n",
            "src/BUILD": f"{target_type}(name='it', source='my/app_test.clj')\n",
            "src/my/app_test.clj": "(ns my.app-test)\n",
        }
    )

    assert _infer_runtime(rule_runner, Address("src", target_name="it")) == InferredDependencies([_artifact("clojure")])


def test_clojure_artifact_is_taken_from_the_target_s_own_resolve(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": _clojure("clojure-one", "one", "1.11.4") + _clojure("clojure-two", "two"),
            "src/BUILD": "clojure_source(name='a', source='my/a.clj', resolve='one')\n"
            "clojure_source(name='b', source='my/b.clj', resolve='two')\n",
            "src/my/a.clj": "(ns my.a)\n",
            "src/my/b.clj": "(ns my.b)\n",
        }
    )
    rule_runner.set_options(_TWO_RESOLVES, env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert _infer_runtime(rule_runner, Address("src", target_name="a")) == InferredDependencies([_artifact("clojure-one")])
    assert _infer_runtime(rule_runner, Address("src", target_name="b")) == InferredDependencies([_artifact("clojure-two")])


def test_resolve_without_a_clojure_artifact_is_an_error(rule_runner: RuleRunner) -> None:
    """The resolve of a Clojure target must hold `org.clojure:clojure`; the error says so.

    Another resolve having one does not help.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": _clojure("clojure-two", "two")
            + "jvm_artifact(name='other', group='org.acme', artifact='other', version='1.0')\n",
            "src/BUILD": "clojure_source(name='a', source='my/a.clj')\n",
            "src/my/a.clj": "(ns my.a)\n",
        }
    )
    rule_runner.set_options(_TWO_RESOLVES, env_inherit=PYTHON_BOOTSTRAP_ENV)

    with pytest.raises(ExecutionError) as raised:
        _infer_runtime(rule_runner, Address("src", target_name="a"))

    message = str(raised.value)
    assert "The JVM resolve `one` is missing one or more requirements for the Clojure runtime" in message
    assert "org.clojure" in message


def test_two_clojure_artifacts_in_a_resolve_give_one_dependency(rule_runner: RuleRunner) -> None:
    """Pants takes the first target it finds for the coordinate, so the target depends on one.

    Two targets for one coordinate in a resolve is a mistake Pants reports itself when it
    resolves the classpath. This pins that inference does not make it worse by adding both.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": _clojure("clojure-a") + _clojure("clojure-b"),
            "src/BUILD": "clojure_source(name='a', source='my/a.clj')\n",
            "src/my/a.clj": "(ns my.a)\n",
        }
    )

    inferred = _infer_runtime(rule_runner, Address("src", target_name="a"))

    assert len(inferred.include) == 1
    assert set(inferred.include) <= {_artifact("clojure-a"), _artifact("clojure-b")}


# ===== Settling an ambiguity =====


@pytest.mark.parametrize(
    ("dependencies", "expected", "warns"),
    [
        ("", [], True),
        # Naming one of them is the answer; it is already a dependency, so nothing is inferred.
        ("dependencies=['3rdparty/jvm:x']", [], False),
        # Ruling one out leaves the other to be inferred.
        ("dependencies=['!3rdparty/jvm:x']", ["y"], False),
    ],
    ids=["unsettled", "one named", "one ignored"],
)
def test_namespace_in_two_jars_is_settled_by_the_target_s_dependencies(
    rule_runner: RuleRunner, caplog, dependencies: str, expected: list[str], warns: bool
) -> None:
    rule_runner.write_files(
        {
            **local_jar_artifacts({"x": ["shared/core.clj"], "y": ["shared/core.clj"]}),
            "src/BUILD": f"clojure_source(name='app', source='my/app.clj', {dependencies})\n",
            "src/my/app.clj": "(ns my.app (:require [shared.core :as shared]))\n",
        }
    )

    inferred = _infer_sources(rule_runner, Address("src", target_name="app"))

    assert inferred == InferredDependencies([_artifact(name) for name in expected])
    assert (len(_warnings(caplog)) == 1) is warns, _warnings(caplog)


@pytest.mark.parametrize(
    ("dependencies", "expected", "warns"),
    [
        ("", [], True),
        ("dependencies=['3rdparty/jvm:acme-core']", [], False),
        ("dependencies=['!3rdparty/jvm:acme-core']", ["acme-extras"], False),
    ],
    ids=["unsettled", "one named", "one ignored"],
)
def test_class_in_two_artifacts_is_settled_by_the_target_s_dependencies(
    rule_runner: RuleRunner, caplog, dependencies: str, expected: list[str], warns: bool
) -> None:
    """Two artifacts in one group both cover its classes, by Pants' default mapping."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": "jvm_artifact(name='acme-core', group='org.acme', artifact='core', version='1.0')\n"
            "jvm_artifact(name='acme-extras', group='org.acme', artifact='extras', version='1.0')\n",
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/BUILD": f"clojure_source(name='app', source='my/app.clj', {dependencies})\n",
            "src/my/app.clj": "(ns my.app (:import (org.acme Thing)))\n",
        }
    )

    inferred = _infer_sources(rule_runner, Address("src", target_name="app"))

    assert inferred == InferredDependencies([_artifact(name) for name in expected])
    assert (len(_warnings(caplog)) == 1) is warns, _warnings(caplog)


# ===== One `packages` pattern, a namespace and a class =====


def test_namespace_and_class_under_one_packages_pattern(rule_runner: RuleRunner, caplog) -> None:
    """`packages` feeds both lookups: namespaces here, classes in Pants' own mapping.

    A file that requires a namespace and names a class under the same pattern gets the one
    artifact, once, and a namespace spelled like a class's package is no conflict.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": "jvm_artifact(name='widgets', group='com.example', artifact='widgets', version='1.0', "
            "packages=['acme.widgets.**'])\n",
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/BUILD": "clojure_source(name='app', source='my/app.clj')\n",
            "src/my/app.clj": "(ns my.app (:require [acme.widgets :as w] [acme.widgets.core :as core]) (:import (acme.widgets Widget)))\n"
            "(def w (acme.widgets.core.Gadget.))\n",
        }
    )

    assert _infer_sources(rule_runner, Address("src", target_name="app")) == InferredDependencies([_artifact("widgets")])
    assert _warnings(caplog) == []


# ===== When the analysis of some file fails =====


def test_clj_kondo_failure_stops_inference_and_says_what_failed() -> None:
    """Inference reads every Clojure file in the resolve, so a clj-kondo failure anywhere stops it.

    The error must say that it was clj-kondo, which files it was reading, and where to look.
    Here clj-kondo cannot start at all: its config file is not a map.
    """
    rule_runner = _make_rule_runner(bootstrap_args=("--pants-ignore=+['!/.clj-kondo/']",))
    rule_runner.write_files(
        {
            ".clj-kondo/config.edn": "not a map",
            "3rdparty/jvm/BUILD": _clojure("clojure"),
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/BUILD": "clojure_source(name='app', source='my/app.clj')\nclojure_source(name='util', source='my/util.clj')\n",
            "src/my/app.clj": "(ns my.app (:require [my.util :as util]))\n",
            "src/my/util.clj": "(ns my.util)\n",
        }
    )

    with pytest.raises(ExecutionError) as raised:
        _infer_sources(rule_runner, Address("src", target_name="app"))

    message = str(raised.value)
    assert "clj-kondo failed" in message
    assert "src/my/" in message
    assert ".clj-kondo/config.edn" in message
