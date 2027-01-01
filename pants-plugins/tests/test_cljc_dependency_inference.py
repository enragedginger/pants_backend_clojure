"""Tests for dependency inference on `.cljc` files.

A `.cljc` file is read by Clojure and by ClojureScript, and may require different namespaces
for each. This backend builds for the JVM, so only what Clojure reads becomes a dependency.
What is read from each form of such a file is tested in test_namespace_analysis.py.
"""

from __future__ import annotations

import logging

import pytest
from pants.engine.addresses import Address
from pants.engine.rules import QueryRule
from pants.engine.target import InferredDependencies
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.dependency_inference import ClojureSourceDependenciesInferenceFieldSet, InferClojureSourceDependencies
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from tests.clojure_test_fixtures import EMPTY_LOCKFILE, clojure_rule_runner


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(*dependency_inference_rules(), QueryRule(InferredDependencies, [InferClojureSourceDependencies]))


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
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# Artifacts found through their `packages` patterns, so the lockfile need not pin anything.
_ARTIFACTS = {
    "3rdparty/jvm/BUILD": _artifact("jvm-lib", "jvm.lib.**") + _artifact("cljs-lib", "cljs.lib.**") + _artifact("closure", "goog.**"),
    "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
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
