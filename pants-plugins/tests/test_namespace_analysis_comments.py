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


_NS_METADATA_SOURCE = _PROFILED.replace("(ns example.core\n", "(ns example.core\n  {:clj-kondo/config '{:skip-comments false}}\n")


_OPTED_IN = "{:config-in-comment {:skip-comments false}}"
_OPTED_IN_BY_METADATA = _PROFILED.replace("(ns example.core\n", f"(ns example.core\n  {{:clj-kondo/config '{_OPTED_IN}}}\n")


@pytest.mark.parametrize(
    ("user_config", "source"),
    [
        ("{:skip-comments false}", _PROFILED),
        (_OPTED_IN, _PROFILED),
        ("{:config-in-ns {example.core {:skip-comments false}}}", _PROFILED),
        (f"{{:config-in-ns {{example.core {_OPTED_IN}}}}}", _PROFILED),
        (f"{{:config-in-call {{clojure.core/do {_OPTED_IN}}}}}", _PROFILED.replace("(comment\n", "(do (comment\n") + ")\n"),
        (None, _NS_METADATA_SOURCE),
        (None, _OPTED_IN_BY_METADATA),
    ],
    ids=[
        "top level",
        "config-in-comment",
        "config-in-ns",
        "config-in-comment in config-in-ns",
        "config-in-comment in config-in-call",
        "ns metadata",
        "config-in-comment in ns metadata",
    ],
)
def test_user_config_cannot_bring_comment_blocks_back(rule_runner: RuleRunner, user_config: str | None, source: str) -> None:
    """Someone may want their comment blocks linted; that is no statement about dependencies."""
    assert _PROFILED not in (_NS_METADATA_SOURCE, _OPTED_IN_BY_METADATA)

    analysis = analyze(rule_runner, {"example/core.clj": source}, user_config=user_config)

    assert analysis.requires == FrozenDict({"example/core.clj": ("clojure.string",)})
    assert analysis.java_classes == FrozenDict({"example/core.clj": ("java.util.UUID",)})


def test_user_config_is_read(rule_runner: RuleRunner) -> None:
    """The tests above would pass if this fixture's `.clj-kondo/config.edn` were never seen."""
    source = '(ns example.core (:require [example.dev :as dev]))\n(dev/note (java.io.File. "notes"))\n'

    without_config = analyze(rule_runner, {"example/core.clj": source})
    with_config = analyze(rule_runner, {"example/core.clj": source}, user_config="{:lint-as {example.dev/note clojure.core/comment}}")

    assert without_config.java_classes == FrozenDict({"example/core.clj": ("java.io.File",)})
    assert with_config.java_classes == FrozenDict({})
