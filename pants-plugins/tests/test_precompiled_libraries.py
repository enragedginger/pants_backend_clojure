"""Tests of the libraries that are compiled ahead for `pants test`."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from textwrap import dedent

import pytest
from pants.core.goals.package import rules as package_rules
from pants.core.goals.test import TestResult
from pants.core.goals.test import rules as core_test_rules
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.fs import EMPTY_DIGEST
from pants.engine.rules import QueryRule
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.jdk_rules import JdkRequest
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants.util.frozendict import FrozenDict
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from pants_backend_clojure.goals.test import rules as clojure_test_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.precompiled_libraries import PrecompiledLibraries, PrecompiledLibrariesRequest, PrecompiledLibrary
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)
from tests.clojure_test_fixtures import CLOJURE_LOCKFILE, JVM_BASE_RULES, JVM_RESOLVES, local_jar_artifacts, write_clojure_project

_LOCKFILE = JVM_RESOLVES["jvm-default"]


@pytest.fixture
def rule_runner() -> RuleRunner:
    return RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *artifact_mapper.rules(),
            *clojure_test_rules(),
            *external_tool.rules(),
            *namespace_analysis_rules(),
            *core_test_rules(),
            *package_rules(),
            QueryRule(TestResult, [ClojureTestRequest.Batch]),
            QueryRule(PrecompiledLibraries, [PrecompiledLibrariesRequest]),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            ClojureTestTarget,
            ClojureTestsGeneratorTarget,
            JvmArtifactTarget,
        ],
    )


# Each test file below asserts, as it runs, where it got the code of its libraries. What Clojure
# compiles as it runs has a class loader of Clojure's own.
_LOADED_FROM = """\
(defn loaded-from [f]
  (if (instance? clojure.lang.DynamicClassLoader (.getClassLoader (class f))) :source :classes))
"""

# A protocol, code that extends it, and code that calls it: all three compiled, or none.
_SHAPES = {
    "shapes": {"shapes/core.clj": "(ns shapes.core)\n(defprotocol Shape (area [this]))\n(defn describe [s] (str (area s)))\n"},
    "squares": {
        "squares/core.clj": "(ns squares.core (:require [shapes.core :as shapes]))\n"
        "(defrecord Square [side] shapes/Shape (area [_] (* side side)))\n(defn square [side] (->Square side))\n"
    },
}

_THROWS_WHEN_COMPILED = '(when *compile-files* (throw (Exception. "not ahead of time")))\n'


def _write(
    rule_runner: RuleRunner,
    libraries: Mapping[str, Mapping[str, str]],
    first_party: Mapping[str, str],
    *,
    uses: Mapping[str, list[str]] | None = None,
) -> None:
    """Write `libraries`, one JAR each, and first-party files that depend on all of them, or on those in `uses`."""
    build = []
    for path in first_party:
        dependencies = [f"3rdparty/local:{name}" for name in (uses or {}).get(path, libraries)]
        target = "clojure_test" if path.endswith("_test.clj") else "clojure_source"
        name = path.removesuffix(".clj").replace("/", ".")
        others = [f":{other.removesuffix('.clj').replace('/', '.')}" for other in first_party if not other.endswith("_test.clj")]
        dependencies += [other for other in others if other != f":{name}"]
        build.append(f"{target}(name={name!r}, source={path!r}, dependencies={['3rdparty/jvm:org.clojure_clojure', *dependencies]!r})\n")
    write_clojure_project(
        rule_runner,
        {
            **local_jar_artifacts(libraries, directory="3rdparty/local", lockfile=_LOCKFILE, extra_lockfile=CLOJURE_LOCKFILE),  # type: ignore[dict-item]
            "BUILD": "".join(build),
            **first_party,
        },
    )


def _set_options(rule_runner: RuleRunner, *options: str) -> None:
    rule_runner.set_options(
        [f"--jvm-resolves={JVM_RESOLVES!r}", "--jvm-default-resolve=jvm-default", *options],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )


def _run(rule_runner: RuleRunner, name: str, *options: str) -> None:
    """Run the test file of the target `name`, which has to pass."""
    _set_options(rule_runner, *options)
    target = rule_runner.get_target(Address("", target_name=name))
    result = rule_runner.request(TestResult, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(target),), None)])
    assert result.exit_code == 0, (result.stdout_bytes + result.stderr_bytes).decode()


def _precompile(rule_runner: RuleRunner, *, exclude: tuple[str, ...] = ()) -> PrecompiledLibraries:
    _set_options(rule_runner)
    with open(f"{rule_runner.build_root}/{_LOCKFILE}") as lockfile:
        digest = rule_runner.make_snapshot({_LOCKFILE: lockfile.read()}).digest
    key = CoursierResolveKey("jvm-default", _LOCKFILE, digest)
    return rule_runner.request(PrecompiledLibraries, [PrecompiledLibrariesRequest(key, JdkRequest.SOURCE_DEFAULT, exclude=exclude)])


def _names(precompiled: PrecompiledLibraries) -> set[str]:
    return {jar.removeprefix("com.example_").removesuffix("_1.0.jar") for jar in precompiled.libraries}


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "precompile" in r.getMessage()]


def _shapes_test(expected: str) -> str:
    return dedent(
        """\
        (ns shapes-test
          (:require [clojure.test :refer [deftest is]]
                    [shapes.core :as shapes]
                    [squares.core :as squares]))
        """
    ) + (
        f"{_LOADED_FROM}\n(deftest uses-libraries\n"
        f"  (is (= {expected} [(loaded-from shapes/describe) (loaded-from squares/square)]))\n"
        '  (is (= "9" (shapes/describe (squares/square 3)))))\n'
    )


def test_libraries_are_compiled_ahead_unless_turned_off(rule_runner: RuleRunner, caplog) -> None:
    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test("[:classes :classes]")})
    _run(rule_runner, "shapes_test")

    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test("[:source :source]")})
    _run(rule_runner, "shapes_test", "--no-clojure-test-runner-precompile-libraries")
    assert not _warnings(caplog)


@pytest.mark.parametrize(
    "excluded, expected",
    [
        # What requires it is source as well: compiled, it would not find the protocol.
        ("shapes.core", "[:source :source]"),
        ("shapes.**", "[:source :source]"),
        ("squares.core", "[:classes :source]"),
        # Not a pattern, and there is no such namespace.
        ("shapes", "[:classes :classes]"),
    ],
)
def test_excluded_library_is_loaded_from_source_with_what_requires_it(
    rule_runner: RuleRunner, caplog, excluded: str, expected: str
) -> None:
    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test(expected)})
    _run(rule_runner, "shapes_test", f"--clojure-test-runner-precompile-exclude={excluded}")
    assert not _warnings(caplog)


@pytest.mark.parametrize(
    "breaks",
    [
        pytest.param(_THROWS_WHEN_COMPILED, id="does-not-compile"),
        # As midje: it compiles, and cannot be loaded from its classes.
        pytest.param(
            """(when (and (not *compile-files*) (.getResource (clojure.lang.RT/baseLoader) "shapes/core__init.class"))
                 (throw (Exception. "not from \\"classes\\"")))\n""",
            id="does-not-load",
        ),
    ],
)
def test_library_that_cannot_be_precompiled_is_loaded_from_source_and_named(rule_runner: RuleRunner, caplog, breaks: str) -> None:
    source = _SHAPES["shapes"]["shapes/core.clj"].replace("(ns shapes.core)\n", f"(ns shapes.core)\n{breaks}")
    libraries = {
        **_SHAPES,
        "shapes": {"shapes/core.clj": source},
        "other": {"other/core.clj": "(ns other.core)\n(defn f [] 1)\n"},
    }
    other_test = (
        f"(ns other-test (:require [clojure.test :refer [deftest is]] [other.core :as other]))\n{_LOADED_FROM}\n"
        "(deftest uses-other (is (= :classes (loaded-from other/f))))\n"
    )
    _write(rule_runner, libraries, {"shapes_test.clj": _shapes_test("[:source :source]"), "other_test.clj": other_test})
    _run(rule_runner, "shapes_test")
    _run(rule_runner, "other_test")

    [warning] = set(_warnings(caplog))
    assert "1 library namespace of the resolve `jvm-default` cannot be precompiled" in warning
    assert re.search(r"^  shapes\.core: .*not (ahead of time|from \"classes\")", warning, re.MULTILINE)
    # It is not at fault.
    assert "squares" not in warning


def test_library_that_ends_the_jvm_leaves_all_of_them_as_source(rule_runner: RuleRunner, caplog) -> None:
    exits = {"exits/core.clj": "(ns exits.core)\n(when *compile-files* (System/exit 3))\n(defn f [] 1)\n"}
    exits_test = "(ns exits-test (:require [clojure.test :refer [deftest is]] [exits.core :as e]))\n(deftest works (is (= 1 (e/f))))\n"
    _write(rule_runner, {**_SHAPES, "exits": exits}, {"shapes_test.clj": _shapes_test("[:source :source]"), "exits_test.clj": exits_test})
    _run(rule_runner, "exits_test")
    _run(rule_runner, "shapes_test")
    [warning] = set(_warnings(caplog))
    assert "exit code 3" in warning


def test_library_namespace_that_first_party_code_replaces(rule_runner: RuleRunner) -> None:
    """The project's own `shapes.core` is the one that is loaded, and `squares.core` works with it."""
    replacement = (
        "(ns shapes.core)\n(defprotocol Shape (area [this]))\n"
        '(defn describe [s] (str "replaced " (area s)))\n'
    )  # fmt: skip
    shapes_test = _shapes_test("[:source :source]").replace('(= "9"', '(= "replaced 9"')
    _write(rule_runner, _SHAPES, {"shapes/core.clj": replacement, "shapes_test.clj": shapes_test})
    _run(rule_runner, "shapes_test")


def test_library_that_lacks_another_is_left_as_source_without_a_warning(rule_runner: RuleRunner, caplog) -> None:
    """It may be first-party code that has what the library needs, and then the library does load in a test."""
    libraries = {
        "plugins": {"plugins/core.clj": "(ns plugins.core (:require [app.plugin :as plugin]))\n(defn describe [_] (plugin/name-of))\n"},
        "squares": {"squares/core.clj": "(ns squares.core (:require [plugins.core]))\n(defn square [_] 1)\n"},
    }
    test = (
        "(ns app.plugin-test (:require [clojure.test :refer [deftest is]] [plugins.core :as plugins] [squares.core :as squares]))\n"
        f"{_LOADED_FROM}\n(deftest works\n  (is (= [:source :source] [(loaded-from plugins/describe) (loaded-from squares/square)]))\n"
        '  (is (= "ours" (plugins/describe nil))))\n'
    )
    _write(rule_runner, libraries, {"app/plugin.clj": '(ns app.plugin)\n(defn name-of [] "ours")\n', "app/plugin_test.clj": test})
    _run(rule_runner, "app.plugin_test")
    assert not _warnings(caplog)


def test_library_that_needs_the_specs_of_clojure_itself(rule_runner: RuleRunner, caplog) -> None:
    """They ship as source, and another library of the resolve has an old copy of them (as `clojure-future-spec` does)."""
    libraries = {
        "old": {"clojure/core/specs/alpha.clj": "(ns clojure.core.specs.alpha)\n"},
        "macros": {
            "macros/core.clj": "(ns macros.core (:require [clojure.core.specs.alpha :as specs] [clojure.spec.alpha :as s]))\n"
            '(when-not (s/get-spec ::specs/params+body) (throw (Exception. "an old copy")))\n(defn f [] 1)\n'
        },
    }
    test = (
        f"(ns macros-test (:require [clojure.test :refer [deftest is]] [macros.core :as macros]))\n{_LOADED_FROM}\n"
        "(deftest works (is (= :classes (loaded-from macros/f))))\n"
    )
    _write(rule_runner, libraries, {"macros_test.clj": test}, uses={"macros_test.clj": ["macros"]})
    _run(rule_runner, "macros_test")
    assert not _warnings(caplog)
    assert "org.clojure_core.specs.alpha_0.4.74.jar" in _precompile(rule_runner).libraries["com.example_macros_1.0.jar"].needs


def test_debug_log_says_why_each_namespace_is_loaded_from_source(rule_runner: RuleRunner, caplog) -> None:
    """Also of those that no warning names, for an exclusion or a gap can take much more with it than one expects."""
    caplog.set_level(logging.DEBUG)
    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test("[:source :source]")})
    _precompile(rule_runner, exclude=("shapes.core",))
    [message] = {r.getMessage() for r in caplog.records if "are precompiled, and" in r.getMessage()}
    assert "0 library namespaces of the resolve `jvm-default` are precompiled, and 2 are loaded from source:" in message
    assert "\n  shapes.core: excluded\n  squares.core: it needs shapes.core" in message


def test_a_test_is_given_only_the_libraries_that_it_depends_on(rule_runner: RuleRunner) -> None:
    libraries = {name: {f"{name}/core.clj": f"(ns {name}.core)\n(defn f [] 1)\n"} for name in ("one", "two")}
    tests = {
        f"{name}_test.clj": f"(ns {name}-test (:require [clojure.java.io :as io] [clojure.test :refer [deftest is]] [{name}.core]))\n"
        f'(deftest classes (is (io/resource "{name}/core__init.class")) (is (nil? (io/resource "{other}/core__init.class"))))\n'
        for name, other in (("one", "two"), ("two", "one"))
    }
    _write(rule_runner, libraries, tests, uses={"one_test.clj": ["one"], "two_test.clj": ["two"]})
    _run(rule_runner, "one_test")
    _run(rule_runner, "two_test")


def test_classes_do_not_depend_on_what_else_is_compiled(rule_runner: RuleRunner) -> None:
    """So a library that is added, or used for the first time, leaves the results of other tests cached."""
    steady = """\
        (ns steady.core)
        (defn close-over [a b c d e f g h] (fn [] (fn [] [h g f e d c b a])))
        (defmacro twice [x] `(let [x# ~x] (+ x# x#)))
        (defn four [] (map (fn [x] (twice x)) [2]))
        (defn random ^java.util.Random [] (proxy [java.util.Random] [] (nextInt [] 4)))
        """
    steady_jar = {"steady/core.clj": dedent(steady)}
    first = {"first/core.clj": "(ns first.core)\n(defn f [] (fn [] (fn [] 1)))\n(defn r [] (proxy [java.util.Random] [] (nextInt [] 1)))\n"}
    libraries = {"first": first, "steady": steady_jar}
    steady_test = "(ns steady-test (:require [clojure.test :refer [deftest is]] [steady.core]))\n(deftest works (is true))\n"

    _write(rule_runner, libraries, {"steady_test.clj": steady_test})
    alone = _precompile(rule_runner)
    assert _names(alone) == {"steady"}

    first_test = "(ns a-test (:require [clojure.test :refer [deftest is]] [first.core]))\n(deftest works (is true))\n"
    _write(rule_runner, libraries, {"steady_test.clj": steady_test, "a_test.clj": first_test})
    together = _precompile(rule_runner)
    assert _names(together) == {"first", "steady"}
    [name] = alone.libraries
    assert alone.libraries[name] == together.libraries[name]


def test_only_what_is_required_is_compiled(rule_runner: RuleRunner, caplog) -> None:
    """A namespace that nothing requires may need a library that is not there, and that is no fault."""
    libraries = {
        "lib": {
            "lib/core.clj": "(ns lib.core)\n(defn f [] 1)\n",
            "lib/extra.clj": "(ns lib.extra (:require [not.there]))\n",
        }
    }
    lib_test = "(ns lib-test (:require [clojure.test :refer [deftest is]] [lib.core :as lib]))\n(deftest works (is (= 1 (lib/f))))\n"
    _write(rule_runner, libraries, {"lib_test.clj": lib_test})
    assert _names(_precompile(rule_runner)) == {"lib"}
    assert not _warnings(caplog)


def test_what_a_library_was_compiled_against_is_recorded(rule_runner: RuleRunner) -> None:
    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test("[:classes :classes]")})
    precompiled = _precompile(rule_runner)
    squares = precompiled.libraries["com.example_squares_1.0.jar"]
    assert "com.example_shapes_1.0.jar" in squares.needs
    assert "com.example_squares_1.0.jar" not in squares.needs


def test_library_is_source_where_the_classpath_lacks_what_it_was_compiled_against() -> None:
    def library(*needs: str) -> PrecompiledLibrary:
        return PrecompiledLibrary(EMPTY_DIGEST, needs)

    libraries = PrecompiledLibraries(
        FrozenDict(
            {
                "a.jar": library("java.jar"),
                "b.jar": library("a.jar"),
                "c.jar": library("b.jar"),
                "alone.jar": library(),
                # Two that need each other.
                "x.jar": library("y.jar"),
                "y.jar": library("x.jar"),
            }
        )
    )
    assert list(libraries.for_classpath(["a.jar", "b.jar", "c.jar", "java.jar", "other.jar"])) == ["a.jar", "b.jar", "c.jar"]
    assert list(libraries.for_classpath(["a.jar", "b.jar", "c.jar", "alone.jar"])) == ["alone.jar"]
    assert list(libraries.for_classpath(["dir/x.jar", "dir/y.jar"])) == ["x.jar", "y.jar"]
    assert list(libraries.for_classpath(["x.jar"])) == []
