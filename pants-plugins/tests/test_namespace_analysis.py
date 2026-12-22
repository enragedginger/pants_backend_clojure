"""Tests for the Clojure namespace analysis rule."""

from __future__ import annotations

import json
from collections.abc import Iterable
from textwrap import dedent
from types import SimpleNamespace

import pytest
from pants.core.util_rules import config_files, external_tool, source_files
from pants.engine.fs import EMPTY_DIGEST
from pants.engine.internals.scheduler import ExecutionError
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
from pants_backend_clojure.target_types import ClojureSourceTarget


def _make_rule_runner(bootstrap_args: Iterable[str] = ()) -> RuleRunner:
    return RuleRunner(
        bootstrap_args=bootstrap_args,
        rules=[
            *config_files.rules(),
            *external_tool.rules(),
            *source_files.rules(),
            *namespace_analysis_rules(),
            QueryRule(ClojureNamespaceAnalysis, [ClojureNamespaceAnalysisRequest]),
            QueryRule(ClojureNamespaceAnalysisProcess, [ClojureNamespaceAnalysisRequest]),
            QueryRule(FallibleProcessResult, [Process]),
        ],
        target_types=[ClojureSourceTarget],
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
    rule_runner.set_options(
        ["--backend-packages=pants_backend_clojure"],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )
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


def test_basic_namespace_extraction(rule_runner: RuleRunner) -> None:
    """Test extracting namespace name from a simple file."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns example.core)

                (defn foo [x]
                  (* x 2))
                """
            ),
        },
    )

    assert "example.clj" in analysis.namespaces
    assert analysis.namespaces["example.clj"] == "example.core"


def test_requires_extraction(rule_runner: RuleRunner) -> None:
    """Test extracting required namespaces."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns example.core
                  (:require [clojure.string :as str]
                            [clojure.set :refer [union]]))

                (defn process [s]
                  (str/upper-case s))
                """
            ),
        },
    )

    assert "example.clj" in analysis.requires
    requires = analysis.requires["example.clj"]
    assert "clojure.string" in requires
    assert "clojure.set" in requires


def test_imports_extraction(rule_runner: RuleRunner) -> None:
    """Test extracting Java imports."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns example.core
                  (:import [java.util Date UUID]
                           [java.io File]))

                (defn now []
                  (Date.))
                """
            ),
        },
    )

    assert "example.clj" in analysis.java_classes
    imports = analysis.java_classes["example.clj"]
    assert "java.util.Date" in imports
    assert "java.util.UUID" in imports
    assert "java.io.File" in imports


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


def test_multiple_files_batch(rule_runner: RuleRunner) -> None:
    """Test analyzing multiple files in a single batch."""
    analysis = analyze_files(
        rule_runner,
        {
            "file1.clj": dedent(
                """\
                (ns example.file1
                  (:require [clojure.string :as str]))

                (defn greet [name]
                  (str "Hello, " name))
                """
            ),
            "file2.clj": dedent(
                """\
                (ns example.file2
                  (:require [clojure.set :as set])
                  (:import [java.util Date]))

                (defn now []
                  (Date.))
                """
            ),
        },
    )

    # Check file1
    assert "file1.clj" in analysis.namespaces
    assert analysis.namespaces["file1.clj"] == "example.file1"
    assert "clojure.string" in analysis.requires.get("file1.clj", ())

    # Check file2
    assert "file2.clj" in analysis.namespaces
    assert analysis.namespaces["file2.clj"] == "example.file2"
    assert "clojure.set" in analysis.requires.get("file2.clj", ())
    assert "java.util.Date" in analysis.java_classes.get("file2.clj", ())


def test_empty_file_handling(rule_runner: RuleRunner) -> None:
    """Test that empty files don't crash the analysis."""
    analysis = analyze_files(
        rule_runner,
        {
            "empty.clj": "",
        },
    )

    # Empty file should not appear in namespaces (no namespace declaration)
    assert "empty.clj" not in analysis.namespaces


def test_file_without_namespace_declaration(rule_runner: RuleRunner) -> None:
    """Test handling of files without namespace declarations."""
    analysis = analyze_files(
        rule_runner,
        {
            "no_ns.clj": dedent(
                """\
                (defn standalone-fn []
                  "A function without a namespace")
                """
            ),
        },
    )

    # File without ns declaration should not appear in namespaces mapping
    assert "no_ns.clj" not in analysis.namespaces
    assert "no_ns.clj" not in analysis.namespace_definitions


def test_malformed_clojure_syntax(rule_runner: RuleRunner) -> None:
    """Test that malformed Clojure syntax doesn't crash the analysis."""
    # clj-kondo should handle malformed syntax gracefully
    analysis = analyze_files(
        rule_runner,
        {
            "malformed.clj": dedent(
                """\
                (ns example.malformed)

                (defn broken [
                  ; Missing closing bracket
                """
            ),
        },
    )

    # The file cannot be read to the end, but its ns form can, and callers rely on that:
    # `check` uses the namespace to report the compile error against, and `package` uses it to
    # find the main namespace's source file.
    assert analysis.namespaces == FrozenDict({"malformed.clj": "example.malformed"})


def test_empty_snapshot(rule_runner: RuleRunner) -> None:
    """Test handling of empty snapshot (no files)."""
    rule_runner.set_options(
        ["--backend-packages=pants_backend_clojure"],
        env_inherit={"PATH", "PYENV_ROOT", "HOME"},
    )

    # Create empty snapshot
    empty_snapshot = rule_runner.make_snapshot({})

    analysis = rule_runner.request(
        ClojureNamespaceAnalysis,
        [ClojureNamespaceAnalysisRequest(empty_snapshot)],
    )

    assert len(analysis.namespaces) == 0
    assert len(analysis.requires) == 0
    assert len(analysis.java_classes) == 0


def test_cljc_file(rule_runner: RuleRunner) -> None:
    """Test analyzing .cljc files with reader conditionals."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.cljc": dedent(
                """\
                (ns example.portable
                  (:require [clojure.string :as str]))

                (defn portable-fn [x]
                  #?(:clj (.toUpperCase x)
                     :cljs (.toUpperCase x)))
                """
            ),
        },
    )

    assert "example.cljc" in analysis.namespaces
    assert analysis.namespaces["example.cljc"] == "example.portable"
    assert "clojure.string" in analysis.requires.get("example.cljc", ())
    # clj-kondo reports the ns form once for clj and once for cljs; it is one definition.
    assert analysis.namespace_definitions == FrozenDict({"example.cljc": ("example.portable",)})


def test_namespace_with_metadata(rule_runner: RuleRunner) -> None:
    """Test extracting namespace with metadata."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns ^:deprecated example.old-api
                  "This namespace is deprecated."
                  (:require [clojure.string :as str]))

                (defn old-fn []
                  "deprecated")
                """
            ),
        },
    )

    assert "example.clj" in analysis.namespaces
    assert analysis.namespaces["example.clj"] == "example.old-api"


def test_prefix_list_require_syntax(rule_runner: RuleRunner) -> None:
    """Test extracting requires with prefix list notation."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns example.core
                  (:require [clojure [string :as str]
                                     [set :as set]]))

                (defn process []
                  nil)
                """
            ),
        },
    )

    requires = analysis.requires.get("example.clj", ())
    assert "clojure.string" in requires
    assert "clojure.set" in requires


def test_multiple_namespace_declarations(rule_runner: RuleRunner) -> None:
    """Test that every namespace a file declares is reported, in file order."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns example.first)

                (defn fn1 []
                  "first")

                ; Unusual but possible - second ns declaration
                (ns example.second)

                (defn fn2 []
                  "second")
                """
            ),
        },
    )

    assert analysis.namespace_definitions == FrozenDict({"example.clj": ("example.first", "example.second")})
    # `namespaces` holds one name per file. Neither name here is at the file's path
    # (`example/first.clj`, `example/second.clj`), so it is the first one declared.
    assert analysis.namespaces == FrozenDict({"example.clj": "example.first"})


def test_deduplicated_requires(rule_runner: RuleRunner) -> None:
    """Test that duplicate requires are deduplicated."""
    analysis = analyze_files(
        rule_runner,
        {
            "example.clj": dedent(
                """\
                (ns example.core
                  (:require [clojure.string :as str]
                            [clojure.string :as s]))

                (defn process []
                  nil)
                """
            ),
        },
    )

    requires = analysis.requires.get("example.clj", ())
    # Should only appear once, not twice
    assert requires.count("clojure.string") == 1


# -----------------------------------------------------------------------------------------------
# The clj-kondo process: exit codes, caching and failures
#
# Pants only caches a process that exits 0, and clj-kondo exits 2 or 3 when it has lint findings.
# The analysis run therefore turns every linter off. These tests run the real binary to pin the
# clj-kondo behaviour that leans on, and the exceptions to it.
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


@pytest.fixture
def rule_runner_with_user_config() -> RuleRunner:
    """A RuleRunner that can see `.clj-kondo/`, as a repo that un-ignores it in pants.toml can."""
    return _make_rule_runner(bootstrap_args=["--pants-ignore=+['!/.clj-kondo/']"])


def test_file_with_lint_findings_exits_zero_so_pants_caches_it(rule_runner_with_user_config: RuleRunner) -> None:
    """A file with lint findings must still exit 0, even when the user's config makes them errors.

    That, with the default cache scope, is what gets the analysis cached. The inline
    `:linters ^:replace {}` has to win over `.clj-kondo/config.edn`; if it ever stops doing so,
    clj-kondo exits 3 here. This shows the process is one Pants caches (exit 0, default scope),
    not that Pants then stores it; that part is Pants' own behaviour.
    """
    files = {
        ".clj-kondo/config.edn": "{:linters {:unused-binding {:level :error}}}",
        "example.clj": _WARNING_SOURCE,
    }

    process, result = run_clj_kondo(rule_runner_with_user_config, files, sources=["example.clj"])

    assert result.exit_code == 0
    assert process.cache_scope == ProcessCacheScope.SUCCESSFUL

    analysis = analyze_files(rule_runner_with_user_config, files, sources=["example.clj"])
    assert analysis.namespaces == FrozenDict({"example.clj": "example.core"})
    assert analysis.requires == FrozenDict({"example.clj": ("clojure.string",)})


def test_unparseable_file_exits_zero(rule_runner: RuleRunner) -> None:
    """A file that cannot be read to the end is still analysed, with exit code 0.

    `test_malformed_clojure_syntax` covers what the analysis holds; this covers the exit code,
    so that such a file is cached like any other.
    """
    _, result = run_clj_kondo(rule_runner, {"malformed.clj": "(ns example.malformed)\n\n(defn broken [\n"})

    assert result.exit_code == 0


@pytest.mark.parametrize(
    ("ns_metadata", "user_config"),
    [
        ("{:clj-kondo/config '{:linters {:missing-docstring {:level :error}}}}", None),
        ("{:clj-kondo/config '{:hooks {:analyze-call {example.core/shout hooks.nowhere/shout}}}}", None),
        ("", "{:config-in-ns {example.core {:linters {:missing-docstring {:level :error}}}}}"),
        ("", "{:config-in-ns {example.core {:hooks {:analyze-call {example.core/shout hooks.nowhere/shout}}}}}"),
        ("", "{:config-in-call {clojure.core/defn {:linters {:redundant-do {:level :error}}}}}"),
        ("", "{:config-in-tag {my/tag {:linters {:redundant-do {:level :error}}}}}"),
    ],
    ids=[
        "linter in ns metadata",
        "hook in ns metadata",
        "linter in config-in-ns",
        "hook in config-in-ns",
        "linter in config-in-call",
        "linter in config-in-tag",
    ],
)
def test_scoped_config_does_not_keep_the_analysis_from_being_cached(
    rule_runner_with_user_config: RuleRunner, ns_metadata: str, user_config: str | None
) -> None:
    """clj-kondo applies config scoped to a namespace, call or tag after the config it is given, and
    exits 2 or 3 for what a linter turned on there finds, or (from some version after 2026.01.19)
    for a hook that it cannot load."""
    source = (
        f"(ns example.core\n  {ns_metadata}\n  (:require [clojure.string :as str]))\n"
        "(defn shout [s] (do (do (str/upper-case s) 1)))\n(shout 1)\n#my/tag (do (do 1 2))\n"
    )
    files = {"example.clj": source, **({".clj-kondo/config.edn": user_config} if user_config else {})}

    _, result = run_clj_kondo(rule_runner_with_user_config, files, sources=["example.clj"])
    assert result.exit_code == 0

    analysis = analyze_files(rule_runner_with_user_config, files, sources=["example.clj"])
    assert analysis.namespaces == FrozenDict({"example.clj": "example.core"})
    assert analysis.requires == FrozenDict({"example.clj": ("clojure.string",)})


@pytest.mark.parametrize(
    ("ns_metadata", "user_config"),
    [
        ("", "{:lint-as {example.dev/imp clojure.core/import}}"),
        ("", "{:config-in-ns {example.core {:lint-as {example.dev/imp clojure.core/import}}}}"),
        ("{:clj-kondo/config '{:lint-as {example.dev/imp clojure.core/import} :linters {:missing-docstring {:level :error}}}}", None),
    ],
    ids=["top level", "config-in-ns", "ns metadata"],
)
def test_lint_as_says_what_a_macro_does_wherever_it_is_set(
    rule_runner_with_user_config: RuleRunner, ns_metadata: str, user_config: str | None
) -> None:
    """Unlike linters and hooks, `:lint-as` tells clj-kondo of classes that a file imports."""
    source = f"(ns example.core\n  {ns_metadata}\n  (:require [example.dev :as dev]))\n(dev/imp [org.acme Thing Other])\n(defn f [] 1)\n"
    files = {"example.clj": source, **({".clj-kondo/config.edn": user_config} if user_config else {})}

    _, result = run_clj_kondo(rule_runner_with_user_config, files, sources=["example.clj"])
    assert result.exit_code == 0

    analysis = analyze_files(rule_runner_with_user_config, files, sources=["example.clj"])
    assert analysis.java_classes == FrozenDict({"example.clj": ("org.acme.Other", "org.acme.Thing")})


def test_clj_kondo_failure_raises_with_its_stderr(rule_runner_with_user_config: RuleRunner) -> None:
    """When clj-kondo itself fails, the rule must say so rather than return an empty analysis.

    An empty analysis surfaces far away, as "no dependencies inferred" or a missing main
    namespace. The failure here is a config file that is valid EDN but not a map, which makes
    clj-kondo 2026.01.19 exit 124 with a stack trace; any other way of crashing it would do.
    """
    files = {
        ".clj-kondo/config.edn": '"not a map"',
        "example.clj": "(ns example.core)\n",
    }

    _, result = run_clj_kondo(rule_runner_with_user_config, files, sources=["example.clj"])
    assert result.exit_code not in (0, 2, 3)
    assert b"Unexpected error" in result.stderr

    with pytest.raises(ExecutionError) as exc_info:
        analyze_files(rule_runner_with_user_config, files, sources=["example.clj"])

    assert len(exc_info.value.wrapped_exceptions) == 1
    error = exc_info.value.wrapped_exceptions[0]
    assert isinstance(error, ClojureNamespaceAnalysisError)
    assert f"exit code {result.exit_code}" in str(error)
    assert "Unexpected error" in str(error)
    assert "example.clj" in str(error)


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
                lambda _: SimpleNamespace(exit_code=exit_code, stdout=stdout, stderr=b"canned stderr")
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


@pytest.mark.parametrize("features", ["[:cljs]", "[:clj]"])
def test_user_config_cannot_turn_the_clojure_reading_off(rule_runner_with_user_config: RuleRunner, features: str) -> None:
    """`:cljc {:features ...}` in the user's config chooses which languages clj-kondo reads `.cljc` as.

    With `[:cljs]` it reports nothing for Clojure, which would leave every `.cljc` file with no
    namespace and no requires. The rule asks for the Clojure reading itself, whatever the config says.
    (This is the test that needs the inline `:cljc {:features ^:replace [:clj]}`; the tests
    above pass with it alone or with the filter on `lang` alone.)
    """
    files = {
        ".clj-kondo/config.edn": f"{{:cljc {{:features {features}}}}}",
        "split.cljc": "(ns split (:require #?(:clj [jvm.only :as j] :cljs [cljs.only :as c]) [both.langs :as b]))\n",
    }

    analysis = analyze_files(rule_runner_with_user_config, files, sources=["split.cljc"])

    assert analysis.namespaces == FrozenDict({"split.cljc": "split"})
    assert analysis.requires == FrozenDict({"split.cljc": ("both.langs", "jvm.only")})


def test_entries_marked_cljs_are_left_out(rule_runner: RuleRunner) -> None:
    """Without `lang` (a `.clj` file) or with `clj`, an entry counts; with `cljs` it does not."""
    stdout = json.dumps(
        {
            "analysis": {
                "namespace-definitions": [
                    {"filename": "a.clj", "name": "a"},
                    {"filename": "b.cljc", "name": "b.jvm", "lang": "clj"},
                    {"filename": "b.cljc", "name": "b.js", "lang": "cljs"},
                ],
                "namespace-usages": [
                    {"filename": "a.clj", "from": "a", "to": "plain.dep"},
                    {"filename": "b.cljc", "from": "b.jvm", "to": "jvm.dep", "lang": "clj"},
                    {"filename": "b.cljc", "from": "b.js", "to": "cljs.dep", "lang": "cljs"},
                ],
                "java-class-usages": [
                    {"filename": "a.clj", "class": "java.util.Date", "import": True, "lang": "clj"},
                    {"filename": "a.clj", "class": "java.util.UUID", "import": True},
                    {"filename": "a.clj", "class": "java.io.Reader", "call": True, "lang": "clj"},
                    {"filename": "b.cljc", "class": "java.io.File", "import": True, "lang": "clj"},
                    {"filename": "b.cljc", "class": "goog.Uri", "import": True, "lang": "cljs"},
                ],
            }
        }
    ).encode()

    analysis = _analyze_with_canned_result(rule_runner, exit_code=0, stdout=stdout)

    assert analysis.namespaces == FrozenDict({"a.clj": "a", "b.cljc": "b.jvm"})
    assert analysis.namespace_definitions == FrozenDict({"a.clj": ("a",), "b.cljc": ("b.jvm",)})
    assert analysis.requires == FrozenDict({"a.clj": ("plain.dep",), "b.cljc": ("jvm.dep",)})
    assert analysis.java_classes == FrozenDict(
        {"a.clj": ("java.io.Reader", "java.util.Date", "java.util.UUID"), "b.cljc": ("java.io.File",)}
    )


def test_analysis_is_kept_from_the_configuration_in_a_home_directory(rule_runner: RuleRunner) -> None:
    """The analysis decides which dependencies are inferred. A clj-kondo config in somebody's
    home directory must not be able to change that: see `CLJ_KONDO_ENV`."""
    snapshot = rule_runner.make_snapshot({"example/core.clj": "(ns example.core)\n"})

    process = rule_runner.request(ClojureNamespaceAnalysisProcess, [ClojureNamespaceAnalysisRequest(snapshot)]).process

    assert process.env["XDG_CONFIG_HOME"] == "__no_clj_kondo_config_home"


# clj-kondo cannot write its account of the Java call in this file as JSON: see `_without_words_to_clj_kondo`.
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


def test_hooks_whose_code_is_not_there_are_not_looked_for(rule_runner_with_user_config: RuleRunner) -> None:
    """Hooks on `ns` or `defn` concern every file. clj-kondo complains of each that it cannot
    load, and newer versions exit 3 for it, which would keep Pants from caching the analysis."""
    files = {
        ".clj-kondo/config.edn": "{:hooks {:analyze-call {clojure.core/ns hooks.core/ns clojure.core/defn hooks.core/defn}}}",
        "example.clj": "(ns example.core (:require [clojure.string :as str]))\n(defn f [x] (str/trim x))\n",
    }

    _, result = run_clj_kondo(rule_runner_with_user_config, files, sources=["example.clj"])

    assert result.exit_code == 0
    assert b"hook" not in result.stderr


def test_error_about_several_files_names_the_one_at_fault(rule_runner: RuleRunner) -> None:
    """One file is enough to make clj-kondo fail, and it does not say which it was."""
    names = ["a.clj", "bad.clj", "c.clj"]
    snapshot = rule_runner.make_snapshot({name: "" for name in names})
    failed = SimpleNamespace(exit_code=124, stdout=b"", stderr=b"WARNING: noise\n" * 1000 + b"the real reason")
    analysed = SimpleNamespace(exit_code=0, stdout=b'{"analysis": {}}', stderr=b"")

    def process_for(request: ClojureNamespaceAnalysisRequest) -> ClojureNamespaceAnalysisProcess:
        return ClojureNamespaceAnalysisProcess(Process(request.snapshot.files, description="canned", input_digest=EMPTY_DIGEST))

    with pytest.raises(ClojureNamespaceAnalysisError) as raised:
        run_rule_with_mocks(
            analyze_clojure_namespaces,
            rule_args=[ClojureNamespaceAnalysisRequest(snapshot)],
            mock_calls={
                "pants_backend_clojure.namespace_analysis.clojure_namespace_analysis_process": process_for,
                "pants.engine.intrinsics.execute_process": lambda process: failed if "bad.clj" in process.argv else analysed,
                "pants.engine.intrinsics.digest_subset_to_digest": lambda subset: subset.globs.globs[0],
                "pants.engine.intrinsics.digest_to_snapshot": lambda name: rule_runner.make_snapshot({name: ""}),
            },
        )

    message = str(raised.value)
    assert "analysing namespaces in bad.clj. " in message
    assert "a.clj" not in message
    # The end of what clj-kondo said is shown, however much came before it.
    assert "the real reason" in message
