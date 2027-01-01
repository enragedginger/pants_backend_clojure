"""Tests that `(comment ...)` blocks are left out of the namespace analysis.

A rich-comment block is where REPL experiments live: requires of dev-only tools, scratch `ns`
forms, imports. None of it is loaded when the file is, so none of it is a dependency. The
analysis run tells clj-kondo to skip comment blocks, whatever configuration says.
"""

from __future__ import annotations

import pytest
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner
from pants.util.frozendict import FrozenDict
from pants_backend_clojure.namespace_analysis import ClojureNamespaceAnalysis, ClojureNamespaceAnalysisRequest
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from tests.clojure_test_fixtures import clojure_rule_runner


@pytest.fixture
def rule_runner() -> RuleRunner:
    return clojure_rule_runner(*namespace_analysis_rules(), QueryRule(ClojureNamespaceAnalysis, [ClojureNamespaceAnalysisRequest]))


def analyze(rule_runner: RuleRunner, sources: dict[str, str]) -> ClojureNamespaceAnalysis:
    return rule_runner.request(ClojureNamespaceAnalysis, [ClojureNamespaceAnalysisRequest(rule_runner.make_snapshot(sources))])


_PROFILED = """\
(ns example.core
  (:require [clojure.string :as str])
  (:import (java.util UUID)))

(defn shout [s]
  (str/upper-case s))

(comment
  (require '[clj-async-profiler.core :as prof])
  (import '(java.util Date))
  (java.io.File. "profile.html")
  (prof/profile (shout "hello")))
"""


def test_requires_and_imports_in_a_comment_block_are_left_out(rule_runner: RuleRunner) -> None:
    """The dev-only profiler is not a dependency; what the `ns` form requires still is."""
    analysis = analyze(rule_runner, {"example/core.clj": _PROFILED})

    assert analysis.requires == FrozenDict({"example/core.clj": ("clojure.string",)})
    assert analysis.java_classes == FrozenDict({"example/core.clj": ("java.util.UUID",)})


def test_comment_block_in_a_cljc_file_is_left_out(rule_runner: RuleRunner) -> None:
    source = (
        "(ns example.shared (:require [clojure.set :as set]))\n"
        "(comment (require '[dev.tool :as tool]))\n"
        "#?(:clj (comment (require '[jvm.dev.tool :as jvm-tool])))\n"
    )

    analysis = analyze(rule_runner, {"example/shared.cljc": source})

    assert analysis.requires == FrozenDict({"example/shared.cljc": ("clojure.set",)})


@pytest.mark.parametrize(
    "source",
    [
        "(ns example.core)\n\n(comment\n  (ns scratch.pad (:require [dev.tool :as tool]) (:import (java.io File))))\n",
        "(comment (ns scratch.pad))\n\n(ns example.core)\n",
    ],
    ids=["after the ns form", "before the ns form"],
)
def test_ns_form_in_a_comment_block_does_not_name_the_file(rule_runner: RuleRunner, source: str) -> None:
    """A scratch `ns` form in a comment used to count as a namespace the file declares.

    Placed after the real one, it became the file's namespace.
    """
    analysis = analyze(rule_runner, {"example/core.clj": source})

    assert analysis.namespaces == FrozenDict({"example/core.clj": "example.core"})
    assert analysis.namespace_definitions == FrozenDict({"example/core.clj": ("example.core",)})
    assert analysis.requires == FrozenDict({})
    assert analysis.java_classes == FrozenDict({})


@pytest.mark.parametrize("config", ["{:skip-comments false}", "{:config-in-comment {:skip-comments false}}"])
def test_configuration_cannot_bring_comment_blocks_back(rule_runner: RuleRunner, config: str) -> None:
    """Someone may want their comment blocks linted; that is no statement about dependencies."""
    source = _PROFILED.replace("(ns example.core\n", f"(ns example.core\n  {{:clj-kondo/config '{config}}}\n")
    assert source != _PROFILED

    analysis = analyze(rule_runner, {"example/core.clj": source})

    assert analysis.requires == FrozenDict({"example/core.clj": ("clojure.string",)})
    assert analysis.java_classes == FrozenDict({"example/core.clj": ("java.util.UUID",)})
