"""Tests for the Clojure namespace analysis rule."""

from __future__ import annotations

import json
from collections.abc import Iterable
from textwrap import dedent
from types import SimpleNamespace

import pytest
from pants.engine.fs import EMPTY_DIGEST
from pants.engine.process import FallibleProcessResult, Process, ProcessCacheScope
from pants.engine.rules import QueryRule
from pants.testutil.rule_runner import RuleRunner, run_rule_with_mocks
from pants.util.frozendict import FrozenDict
from pants_backend_clojure.namespace_analysis import (
    ClojureNamespaceAnalysis,
    ClojureNamespaceAnalysisError,
    ClojureNamespaceAnalysisProcess,
    ClojureNamespaceAnalysisRequest,
    analyze_clojure_namespaces,
)
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from tests.clojure_test_fixtures import clojure_rule_runner


def _make_rule_runner(bootstrap_args: Iterable[str] = ()) -> RuleRunner:
    return clojure_rule_runner(
        *namespace_analysis_rules(),
        QueryRule(ClojureNamespaceAnalysis, [ClojureNamespaceAnalysisRequest]),
        QueryRule(ClojureNamespaceAnalysisProcess, [ClojureNamespaceAnalysisRequest]),
        QueryRule(FallibleProcessResult, [Process]),
        bootstrap_args=bootstrap_args,
    )


@pytest.fixture
def rule_runner() -> RuleRunner:
    return _make_rule_runner()


def _analysis_request(
    rule_runner: RuleRunner,
    files: dict[str, str],
    sources: Iterable[str] | None,
) -> ClojureNamespaceAnalysisRequest:
    """Write every file to the build root and build a request for `sources` (default: all)."""
    rule_runner.write_files(files)
    snapshot = rule_runner.make_snapshot({path: files[path] for path in sources} if sources is not None else files)
    return ClojureNamespaceAnalysisRequest(snapshot)


def analyze_files(
    rule_runner: RuleRunner,
    files: dict[str, str],
    *,
    sources: Iterable[str] | None = None,
) -> ClojureNamespaceAnalysis:
    """Helper to analyze Clojure files and return the analysis result."""
    return rule_runner.request(ClojureNamespaceAnalysis, [_analysis_request(rule_runner, files, sources)])


def run_clj_kondo(
    rule_runner: RuleRunner,
    files: dict[str, str],
    *,
    sources: Iterable[str] | None = None,
) -> tuple[Process, FallibleProcessResult]:
    """Run the real clj-kondo process the analysis rule would run; return it and its result."""
    request = _analysis_request(rule_runner, files, sources)
    process = rule_runner.request(ClojureNamespaceAnalysisProcess, [request]).process
    return process, rule_runner.request(FallibleProcessResult, [process])


def test_what_is_read_from_each_kind_of_file(rule_runner: RuleRunner) -> None:
    """A file whose namespace or requires are read wrongly goes without its dependencies. The
    names of the files say what each is about."""
    analysis = analyze_files(
        rule_runner,
        {
            "requires.clj": "(ns example.requires (:require [clojure.string :as str] [clojure.set :refer [union]]))\n(str/trim (union))\n",
            "required_twice.clj": "(ns example.required-twice (:require [clojure.string :as str] [clojure.string :as s]))\n",
            "prefix_list.clj": "(ns example.prefix-list (:require [clojure [string :as str] [set :as set]]))\n",
            "imports.clj": "(ns example.imports (:import [java.util Date UUID] [java.io File]))\n(defn now [] (Date.))\n",
            "metadata.clj": '(ns ^:deprecated example.old-api\n  "Deprecated."\n  (:require [clojure.string :as str]))\n',
            # Neither name is the one for the file's path, so the file is known by the first.
            "two_ns_forms.clj": "(ns example.first)\n(defn f [] 1)\n(ns example.second)\n(defn g [] 2)\n",
            # `check` reports the compile error of such a file against its namespace, and `package`
            # finds the main namespace's file by it.
            "cannot_be_read_to_the_end.clj": "(ns example.malformed)\n\n(defn broken [\n  ; Missing closing bracket\n",
            "no_ns_form.clj": '(defn standalone-fn []\n  "A function without a namespace")\n',
            "empty.clj": "",
        },
    )

    assert analysis.namespace_definitions == FrozenDict(
        {
            "requires.clj": ("example.requires",),
            "required_twice.clj": ("example.required-twice",),
            "prefix_list.clj": ("example.prefix-list",),
            "imports.clj": ("example.imports",),
            "metadata.clj": ("example.old-api",),
            "two_ns_forms.clj": ("example.first", "example.second"),
            "cannot_be_read_to_the_end.clj": ("example.malformed",),
        }
    )
    assert analysis.namespaces == FrozenDict({path: names[0] for path, names in analysis.namespace_definitions.items()})
    assert analysis.requires == FrozenDict(
        {
            "requires.clj": ("clojure.set", "clojure.string"),
            "required_twice.clj": ("clojure.string",),
            "prefix_list.clj": ("clojure.set", "clojure.string"),
            "metadata.clj": ("clojure.string",),
        }
    )
    assert analysis.java_classes == FrozenDict({"imports.clj": ("java.io.File", "java.util.Date", "java.util.UUID")})


def test_java_classes_named_without_an_import_are_collected(rule_runner: RuleRunner) -> None:
    """Every class the file names counts, once, however it is named and however often.

    Only classes in an `:import` used to be kept. `String` and `Thread` are resolved by clj-kondo
    to their `java.lang` names, and a nested class keeps its `$`.
    """
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns example.core
                  (:import (java.util Date Map$Entry)))

                (def log (org.slf4j.LoggerFactory/getLogger "example"))
                (def also-log (org.slf4j.LoggerFactory/getLogger "again"))
                (def thing (org.acme.Thing.))
                (def other (new org.acme.Other 1))
                (def limit org.acme.Outer$Inner/MAX)
                (defn f [^org.acme.Hinted x ^String s]
                  (Thread/sleep 1)
                  (instance? org.acme.Checked x))
                """
            ),
        },
    )

    assert analysis.java_classes == FrozenDict(
        {
            "example.clj": (
                "java.lang.String",
                "java.lang.Thread",
                "java.util.Date",
                "java.util.Map$Entry",
                "org.acme.Checked",
                "org.acme.Hinted",
                "org.acme.Other",
                "org.acme.Outer$Inner",
                "org.acme.Thing",
                "org.slf4j.LoggerFactory",
            )
        }
    )


# -----------------------------------------------------------------------------------------------
# The clj-kondo process: exit codes, caching and failures
#
# Pants only caches a process that exits 0, and clj-kondo exits 2 or 3 when it has lint findings.
# The analysis run therefore turns every linter off. These tests run the real binary.
# -----------------------------------------------------------------------------------------------

_WARNING_SOURCE = dedent(
    """\
    (ns example.core
      (:require [clojure.string :as str]))

    (defn shout [s]
      (let [unused 10]
        (str/upper-case s)))
    """
)


def test_files_with_lint_findings_exit_zero_so_pants_caches_them(rule_runner: RuleRunner) -> None:
    """A warning in one file, and another that cannot be read to the end.

    This shows the process is one Pants caches (exit 0, default scope), not that Pants then stores it.
    """
    process, result = run_clj_kondo(
        rule_runner, {"example.clj": _WARNING_SOURCE, "malformed.clj": "(ns example.malformed)\n\n(defn broken [\n"}
    )

    assert result.exit_code == 0
    assert process.cache_scope == ProcessCacheScope.SUCCESSFUL


@pytest.mark.parametrize(
    "config",
    [
        "{:linters {:missing-docstring {:level :error}}}",
        "{:hooks {:analyze-call {clojure.core/defn hooks.nowhere/defn}}}",
        "{:cljc {:features [:cljs]}}",
        "not a map",
    ],
)
@pytest.mark.parametrize("where", ["in the repository", "in the ns form"])
def test_configuration_has_no_effect(config: str, where: str) -> None:
    """Each of these would make clj-kondo exit with something else than 0, or leave something out."""
    rule_runner = _make_rule_runner(bootstrap_args=["--pants-ignore=+['!/.clj-kondo/']"])
    metadata = f"{{:clj-kondo/config '{config}}}" if where == "in the ns form" else ""
    files = {
        ".clj-kondo/config.edn": config if where == "in the repository" else "{}",
        "example.cljc": f"(ns example\n  {metadata}\n  (:require #?(:clj [jvm.only :as j] :cljs [cljs.only :as c])))\n(defn f [] 1)\n",
    }

    _, result = run_clj_kondo(rule_runner, files, sources=["example.cljc"])
    analysis = analyze_files(rule_runner, files, sources=["example.cljc"])

    assert result.exit_code == 0
    assert b"hook" not in result.stderr
    assert analysis.namespaces == FrozenDict({"example.cljc": "example"})
    assert analysis.requires == FrozenDict({"example.cljc": ("jvm.only",)})


_ANALYSIS_JSON = b'{"analysis": {"namespace-definitions": [{"filename": "example.clj", "name": "example.core"}]}}'


def _analyze_with_canned_result(rule_runner: RuleRunner, *, exit_code: int, stdout: bytes) -> ClojureNamespaceAnalysis:
    """Run the analysis rule with clj-kondo replaced by a canned exit code and stdout."""
    process = Process(["./clj-kondo"], description="canned", input_digest=EMPTY_DIGEST)
    return run_rule_with_mocks(
        analyze_clojure_namespaces,
        rule_args=[ClojureNamespaceAnalysisRequest(rule_runner.make_snapshot({"example.clj": "(ns example.core)\n"}))],
        mock_calls={
            "pants_backend_clojure.namespace_analysis.clojure_namespace_analysis_process": (
                lambda _: ClojureNamespaceAnalysisProcess(process)
            ),
            # Stands in for a FallibleProcessResult; the rule reads only these three attributes.
            "pants.engine.intrinsics.execute_process": (
                lambda _: SimpleNamespace(exit_code=exit_code, stdout=stdout, stderr=b"WARNING: noise\n" * 1000 + b"canned stderr")
            ),
        },
    )


def test_namespace_definitions_are_grouped_by_file_in_order_without_repeats(rule_runner: RuleRunner) -> None:
    stdout = json.dumps(
        {
            "analysis": {
                "namespace-definitions": [
                    {"filename": "a.cljc", "name": "a.core", "lang": "clj"},
                    {"filename": "b.clj", "name": "b.second"},
                    {"filename": "a.cljc", "name": "a.core", "lang": "cljs"},
                    {"filename": "b.clj", "name": "b.first"},
                    {"filename": "b.clj", "name": "b.second"},
                ]
            }
        }
    ).encode()

    analysis = _analyze_with_canned_result(rule_runner, exit_code=0, stdout=stdout)

    assert analysis.namespace_definitions == FrozenDict({"a.cljc": ("a.core",), "b.clj": ("b.second", "b.first")})
    assert analysis.namespaces == FrozenDict({"a.cljc": "a.core", "b.clj": "b.second"})


def test_file_with_several_ns_forms_is_named_by_the_one_at_its_path(rule_runner: RuleRunner) -> None:
    """`.namespaces` holds the namespace `require` loads the file for; failing that, the first.

    It used to hold the last one declared.
    """
    stdout = json.dumps(
        {
            "analysis": {
                "namespace-definitions": [
                    {"filename": "src/my/app.clj", "name": "my.app"},
                    {"filename": "src/my/app.clj", "name": "my.app.extra"},
                    {"filename": "src/my/late.clj", "name": "scratch"},
                    {"filename": "src/my/late.clj", "name": "my.late"},
                    {"filename": "src/elsewhere.clj", "name": "first.declared"},
                    {"filename": "src/elsewhere.clj", "name": "second.declared"},
                ]
            }
        }
    ).encode()

    analysis = _analyze_with_canned_result(rule_runner, exit_code=0, stdout=stdout)

    assert analysis.namespaces == FrozenDict(
        {"src/my/app.clj": "my.app", "src/my/late.clj": "my.late", "src/elsewhere.clj": "first.declared"}
    )
    assert analysis.namespace_definitions["src/my/late.clj"] == ("scratch", "my.late")


@pytest.mark.parametrize("exit_code", [0, 2, 3])
def test_analysis_is_used_whether_or_not_there_were_findings(rule_runner: RuleRunner, exit_code: int) -> None:
    analysis = _analyze_with_canned_result(rule_runner, exit_code=exit_code, stdout=_ANALYSIS_JSON)

    assert analysis.namespaces == FrozenDict({"example.clj": "example.core"})


@pytest.mark.parametrize(
    ("exit_code", "stdout"),
    [
        pytest.param(124, _ANALYSIS_JSON, id="unexpected exit code"),
        pytest.param(1, _ANALYSIS_JSON, id="exit code 1"),
        pytest.param(0, b"", id="empty output"),
        pytest.param(0, b"clj-kondo v2026.01.19\n\nOptions:\n\n  --lint <file>: ...\n", id="usage text"),
        pytest.param(0, b"[1, 2, 3]", id="json but not an object"),
        pytest.param(0, b'{"findings": []}', id="no analysis key"),
        pytest.param(2, b"not json", id="findings exit code without an analysis"),
    ],
)
def test_unusable_clj_kondo_result_raises(rule_runner: RuleRunner, exit_code: int, stdout: bytes) -> None:
    """Anything short of a JSON analysis is a failure that names the files and shows the output.

    clj-kondo prints JSON with an "analysis" key even for an empty file, so output without one
    means the run did not do what was asked; its usage text, printed with exit code 0 when the
    arguments are wrong, is one such case.
    """
    with pytest.raises(ClojureNamespaceAnalysisError) as exc_info:
        _analyze_with_canned_result(rule_runner, exit_code=exit_code, stdout=stdout)

    message = str(exc_info.value)
    assert "example.clj" in message
    assert f"exit code {exit_code}" in message
    assert "canned stderr" in message


# -----------------------------------------------------------------------------------------------
# `.cljc` files: only what the JVM reads
#
# clj-kondo reads a `.cljc` file once as Clojure and once as ClojureScript, and marks what it
# reports with `lang`. This backend builds for the JVM, so the ClojureScript reading is left out.
# -----------------------------------------------------------------------------------------------


def test_cljc_requires_of_the_cljs_branch_are_left_out(rule_runner: RuleRunner) -> None:
    analysis = analyze_files(
        rule_runner,
        {
            "split.cljc": "(ns split (:require #?(:clj [jvm.only :as j] :cljs [cljs.only :as c]) [both.langs :as b]))\n",
            "clj_branch.cljc": "(ns clj-branch #?(:clj (:require [jvm.only :as j])))\n",
            "cljs_branch.cljc": "(ns cljs-branch #?(:cljs (:require [cljs.only :as c])))\n",
            "default_branch.cljc": "(ns default-branch (:require #?(:default [default.only :as d])))\n",
            "body.cljc": "(ns body)\n#?(:cljs (require '[cljs.body :as cb]) :clj (require '[jvm.body :as jb]))\n",
        },
    )

    assert analysis.requires == FrozenDict(
        {
            "split.cljc": ("both.langs", "jvm.only"),
            "clj_branch.cljc": ("jvm.only",),
            "default_branch.cljc": ("default.only",),
            "body.cljc": ("jvm.body",),
        }
    )


def test_cljc_require_macros_is_not_a_jvm_require(rule_runner: RuleRunner) -> None:
    """`:require-macros` is ClojureScript's; on the JVM a macro namespace is an ordinary require.

    The second file is the usual way to ship macros with a `.cljc` namespace: it requires its
    own macros, for ClojureScript only.
    """
    analysis = analyze_files(
        rule_runner,
        {
            "uses_macros.cljc": "(ns uses-macros #?(:cljs (:require-macros [macro.ns :as m])))\n",
            "my/macros.cljc": "(ns my.macros #?(:cljs (:require-macros [my.macros])))\n(defmacro twice [x] `(do ~x ~x))\n",
        },
    )

    assert analysis.requires == FrozenDict({})
    assert analysis.namespaces == FrozenDict({"uses_macros.cljc": "uses-macros", "my/macros.cljc": "my.macros"})


def test_cljc_unconditional_require_and_import_are_reported_once(rule_runner: RuleRunner) -> None:
    analysis = analyze_files(
        rule_runner,
        {"uncond.cljc": "(ns uncond (:require [clojure.string :as str]) (:import (java.util Date)))\n"},
    )

    assert analysis.requires == FrozenDict({"uncond.cljc": ("clojure.string",)})
    assert analysis.java_classes == FrozenDict({"uncond.cljc": ("java.util.Date",)})
    assert analysis.namespace_definitions == FrozenDict({"uncond.cljc": ("uncond",)})


def test_cljc_imports_of_the_cljs_branch_are_left_out(rule_runner: RuleRunner) -> None:
    """Google Closure imports look like Java classes to clj-kondo."""
    analysis = analyze_files(
        rule_runner,
        {"imports.cljc": "(ns imports #?(:clj (:import (java.util Date)) :cljs (:import [goog.date DateTime] (goog Uri))))\n"},
    )

    assert analysis.java_classes == FrozenDict({"imports.cljc": ("java.util.Date",)})


def test_cljc_namespace_named_per_language(rule_runner: RuleRunner) -> None:
    """A file may name its namespace differently per language; the JVM's name is the one it has."""
    analysis = analyze_files(
        rule_runner,
        {
            "diff_ns.cljc": "(ns #?(:clj diff-ns.jvm :cljs diff-ns.js))\n",
            "cljs_only.cljc": "#?(:cljs (ns cljs-only.core))\n",
        },
    )

    assert analysis.namespaces == FrozenDict({"diff_ns.cljc": "diff-ns.jvm"})
    assert analysis.namespace_definitions == FrozenDict({"diff_ns.cljc": ("diff-ns.jvm",)})


def test_analysis_is_kept_from_the_configuration_in_a_home_directory(rule_runner: RuleRunner) -> None:
    """The analysis decides which dependencies are inferred. A clj-kondo config in somebody's
    home directory must not be able to change that: see `CLJ_KONDO_ENV`."""
    snapshot = rule_runner.make_snapshot({"example/core.clj": "(ns example.core)\n"})

    process = rule_runner.request(ClojureNamespaceAnalysisProcess, [ClojureNamespaceAnalysisRequest(snapshot)]).process

    assert process.env["XDG_CONFIG_HOME"] == "__no_clj_kondo_config_home"


# clj-kondo cannot write its account of the Java call in this file as JSON: see `_without_clj_kondo_keywords`.
_IGNORE_HINT_BEFORE_A_JAVA_CALL = dedent(
    """\
    (ns example.hinted
      (:require [clojure.string :as str])
      (:import (java.util UUID)))

    (defn now []
      #_{:clj-kondo/ignore [:discouraged-java-method]}
      (System/currentTimeMillis))
    """
)


def test_ignore_hint_before_a_java_call_does_not_stop_the_analysis(rule_runner: RuleRunner) -> None:
    analysis = analyze_files(
        rule_runner, {"example/hinted.clj": _IGNORE_HINT_BEFORE_A_JAVA_CALL, "example/plain.clj": "(ns example.plain)\n"}
    )

    assert analysis.namespaces == FrozenDict({"example/hinted.clj": "example.hinted", "example/plain.clj": "example.plain"})
    assert analysis.requires == FrozenDict({"example/hinted.clj": ("clojure.string",)})
    assert {"java.lang.System", "java.util.UUID"} <= set(analysis.java_classes["example/hinted.clj"])
