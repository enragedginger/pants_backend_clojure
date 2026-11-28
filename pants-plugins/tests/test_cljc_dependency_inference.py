"""Tests for dependency inference on `.cljc` files.

A `.cljc` file is read by Clojure and by ClojureScript, and may require different namespaces
for each. This backend builds for the JVM, so only what Clojure reads becomes a dependency.
"""

from __future__ import annotations

import logging

import pytest
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.rules import QueryRule
from pants.engine.target import InferredDependencies
from pants.jvm import jdk_rules
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.resolve import jvm_tool
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.clojure_symbol_mapping import rules as clojure_symbol_mapping_rules
from pants_backend_clojure.dependency_inference import ClojureSourceDependenciesInferenceFieldSet, InferClojureSourceDependencies
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourceTarget
from tests.clojure_test_fixtures import JVM_BASE_RULES


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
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
        ],
        target_types=[ClojureSourceTarget, JvmArtifactTarget],
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


def _source(name: str, source: str) -> str:
    return f"clojure_source(name={name!r}, source={source!r})\n"


def _artifact(name: str, packages: str) -> str:
    return f"jvm_artifact(name={name!r}, group='com.example', artifact={name!r}, version='1.0', packages=[{packages!r}])\n"


def _infer(rule_runner: RuleRunner, target_name: str) -> InferredDependencies:
    target = rule_runner.get_target(Address("src", target_name=target_name))
    return rule_runner.request(
        InferredDependencies, [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(target))]
    )


def _warnings(caplog) -> list[str]:
    # The stub lockfile cannot be parsed, which the mapping rule reports; that is not about inference.
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "Could not parse lockfile" not in r.getMessage()]


# Artifacts found through their `packages` patterns, so the lockfile can be a stub.
_ARTIFACTS = {
    "3rdparty/jvm/BUILD": _artifact("jvm-lib", "jvm.lib.**") + _artifact("cljs-lib", "cljs.lib.**") + _artifact("closure", "goog.**"),
    "3rdparty/jvm/default.lock": "# Empty lockfile for testing\n",
}


def test_cljs_branch_of_a_require_is_not_a_dependency(rule_runner: RuleRunner, caplog) -> None:
    """Only the Clojure branch of a reader conditional is a dependency, first-party or third-party.

    Both branches used to be. A library for ClojureScript alone was put on the JVM classpath and
    into uberjars, and a first-party ClojureScript namespace became a dependency of JVM code.
    """
    rule_runner.write_files(
        {
            **_ARTIFACTS,
            "src/BUILD": _source("app", "my/app.cljc")
            + _source("jvm_impl", "my/jvm_impl.clj")
            + _source("js_impl", "my/js_impl.cljc")
            + _source("shared", "my/shared.cljc"),
            "src/my/jvm_impl.clj": "(ns my.jvm-impl)\n",
            "src/my/js_impl.cljc": "(ns my.js-impl)\n",
            "src/my/shared.cljc": "(ns my.shared)\n",
            "src/my/app.cljc": (
                "(ns my.app\n"
                "  (:require [my.shared :as shared]\n"
                "            #?(:clj [my.jvm-impl :as impl] :cljs [my.js-impl :as impl])\n"
                "            #?(:clj [jvm.lib.core :as lib] :cljs [cljs.lib.core :as lib]))\n"
                "  #?(:clj (:import (java.util Date)) :cljs (:import [goog.date DateTime])))\n"
            ),
        }
    )

    inferred = _infer(rule_runner, "app")

    assert inferred == InferredDependencies(
        [Address("3rdparty/jvm", target_name="jvm-lib"), Address("src", target_name="jvm_impl"), Address("src", target_name="shared")]
    )
    assert _warnings(caplog) == []


def test_cljs_only_requires_infer_nothing(rule_runner: RuleRunner, caplog) -> None:
    """A file whose requires are all for ClojureScript has no dependencies on the JVM."""
    rule_runner.write_files(
        {
            **_ARTIFACTS,
            "src/BUILD": _source("ui", "my/ui.cljc") + _source("macros", "my/macros.clj") + _source("js_impl", "my/js_impl.cljc"),
            "src/my/macros.clj": "(ns my.macros)\n",
            "src/my/js_impl.cljc": "(ns my.js-impl)\n",
            "src/my/ui.cljc": (
                "(ns my.ui\n"
                "  #?(:cljs (:require [my.js-impl :as impl] [cljs.lib.core :as lib]))\n"
                "  #?(:cljs (:require-macros [my.macros :as macros]))\n"
                "  #?(:cljs (:import [goog.date DateTime])))\n"
            ),
        }
    )

    assert _infer(rule_runner, "ui") == InferredDependencies([])
    assert _warnings(caplog) == []


def test_namespace_that_requires_its_own_macros_has_no_dependency(rule_runner: RuleRunner, caplog) -> None:
    """`(ns my.macros #?(:cljs (:require-macros [my.macros])))`, the usual way to ship macros.

    A file is never a dependency of itself, whatever it requires, so this inferred nothing
    before as well. It is here to pin the pattern down.
    """
    rule_runner.write_files(
        {
            **_ARTIFACTS,
            "src/BUILD": _source("macros", "my/macros.cljc"),
            "src/my/macros.cljc": "(ns my.macros #?(:cljs (:require-macros [my.macros])))\n(defmacro twice [x] `(do ~x ~x))\n",
        }
    )

    assert _infer(rule_runner, "macros") == InferredDependencies([])
    assert _warnings(caplog) == []


def test_requiring_own_macros_does_not_depend_on_the_clj_file_of_the_same_name(rule_runner: RuleRunner, caplog) -> None:
    """The macros in `my/macros.clj`, the functions in `my/macros.cljc`: another common layout.

    The ClojureScript self-require used to be read as a JVM require of `my.macros`, which made the
    `.cljc` file depend on the `.clj` one.
    """
    rule_runner.write_files(
        {
            **_ARTIFACTS,
            "src/BUILD": _source("macros_cljc", "my/macros.cljc") + _source("macros_clj", "my/macros.clj"),
            "src/my/macros.clj": "(ns my.macros)\n(defmacro twice [x] `(do ~x ~x))\n",
            "src/my/macros.cljc": "(ns my.macros #?(:cljs (:require-macros [my.macros])))\n",
        }
    )

    assert _infer(rule_runner, "macros_cljc") == InferredDependencies([])
    assert _warnings(caplog) == []


def test_unconditional_require_in_cljc_is_inferred_once(rule_runner: RuleRunner, caplog) -> None:
    """A require outside any reader conditional is read for both languages, and is one dependency."""
    rule_runner.write_files(
        {
            **_ARTIFACTS,
            "src/BUILD": _source("app", "my/app.cljc") + _source("shared", "my/shared.cljc"),
            "src/my/shared.cljc": "(ns my.shared)\n",
            "src/my/app.cljc": "(ns my.app (:require [my.shared :as shared] [jvm.lib.core :as lib]))\n",
        }
    )

    assert _infer(rule_runner, "app") == InferredDependencies(
        [Address("3rdparty/jvm", target_name="jvm-lib"), Address("src", target_name="shared")]
    )
    assert _warnings(caplog) == []
