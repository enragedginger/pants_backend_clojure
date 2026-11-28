"""Tests that `(comment ...)` blocks are left out of the namespace analysis.

A rich-comment block is where REPL experiments live: requires of dev-only tools, scratch `ns`
forms, imports. None of it is loaded when the file is, so none of it is a dependency. The
analysis run tells clj-kondo to skip comment blocks, whatever the user's own config says.
"""

from __future__ import annotations

import pytest
from pants.core.util_rules import config_files, external_tool, source_files
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner
from pants.util.frozendict import FrozenDict
from pants_backend_clojure.namespace_analysis import ClojureNamespaceAnalysis, ClojureNamespaceAnalysisRequest
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourceTarget


@pytest.fixture
def rule_runner() -> RuleRunner:
    """A RuleRunner that can see `.clj-kondo/`, as a repo that un-ignores it in pants.toml can."""
    return RuleRunner(
        bootstrap_args=["--pants-ignore=+['!/.clj-kondo/']"],
        rules=[
            *config_files.rules(),
            *external_tool.rules(),
            *source_files.rules(),
            *namespace_analysis_rules(),
            QueryRule(ClojureNamespaceAnalysis, [ClojureNamespaceAnalysisRequest]),
        ],
        target_types=[ClojureSourceTarget],
    )


def analyze(rule_runner: RuleRunner, sources: dict[str, str], *, user_config: str | None = None) -> ClojureNamespaceAnalysis:
    """Analyse `sources`, with `user_config` as the repo's `.clj-kondo/config.edn` if given."""
    rule_runner.set_options(["--backend-packages=pants_backend_clojure"], env_inherit={"PATH", "PYENV_ROOT", "HOME"})
    rule_runner.write_files({**sources, **({".clj-kondo/config.edn": user_config} if user_config is not None else {})})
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


_NS_METADATA_SOURCE = _PROFILED.replace("(ns example.core\n", "(ns example.core\n  {:clj-kondo/config '{:skip-comments false}}\n")


@pytest.mark.parametrize(
    ("user_config", "source"),
    [
        ("{:skip-comments false}", _PROFILED),
        ("{:config-in-comment {:skip-comments false}}", _PROFILED),
        ("{:config-in-ns {example.core {:skip-comments false}}}", _PROFILED),
        (None, _NS_METADATA_SOURCE),
    ],
    ids=["top level", "config-in-comment", "config-in-ns", "ns metadata"],
)
def test_user_config_cannot_bring_comment_blocks_back(rule_runner: RuleRunner, user_config: str | None, source: str) -> None:
    """Someone may want their comment blocks linted; that is no statement about dependencies.

    `:skip-comments true` at the top of the analysis config beats the first of these. The
    other three still brought comment blocks back; it is the `:config-in-comment
    {:skip-comments true}` in the analysis config that beats those.
    """
    assert _PROFILED != _NS_METADATA_SOURCE

    analysis = analyze(rule_runner, {"example/core.clj": source}, user_config=user_config)

    assert analysis.requires == FrozenDict({"example/core.clj": ("clojure.string",)})
    assert analysis.java_classes == FrozenDict({"example/core.clj": ("java.util.UUID",)})


_OPTED_IN = "{:config-in-comment {:skip-comments false}}"
_OPTED_IN_BY_METADATA = _PROFILED.replace("(ns example.core\n", f"(ns example.core\n  {{:clj-kondo/config '{_OPTED_IN}}}\n")


@pytest.mark.parametrize(
    ("user_config", "source"),
    [(None, _OPTED_IN_BY_METADATA), (f"{{:config-in-ns {{example.core {_OPTED_IN}}}}}", _PROFILED)],
    ids=["ns metadata", "config-in-ns"],
)
def test_namespace_scoped_config_in_comment_brings_comment_blocks_back(
    rule_runner: RuleRunner, user_config: str | None, source: str
) -> None:
    """The known exception: `:config-in-comment {:skip-comments false}` scoped to a namespace.

    clj-kondo merges namespace-scoped config after the analysis config, so this outranks the
    analysis config's own `:config-in-comment`, and that namespace's comment blocks are read.
    This pins the behaviour so that a clj-kondo upgrade that changes it is noticed. The
    `config-in-ns` case also shows that this fixture's `.clj-kondo/config.edn` is read at all,
    which the cases above rely on.
    """
    assert _OPTED_IN_BY_METADATA != _PROFILED

    analysis = analyze(rule_runner, {"example/core.clj": source}, user_config=user_config)

    assert analysis.requires == FrozenDict({"example/core.clj": ("clj-async-profiler.core", "clojure.string")})
