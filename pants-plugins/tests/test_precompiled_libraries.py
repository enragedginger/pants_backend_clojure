"""Tests of the libraries that are compiled ahead for `pants test`."""

from __future__ import annotations

import hashlib
import io
import logging
import re
import zipfile
from collections.abc import Mapping
from textwrap import dedent

import pytest
from pants.core.goals.package import rules as package_rules
from pants.core.goals.test import TestResult
from pants.core.goals.test import rules as core_test_rules
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.fs import EMPTY_DIGEST, DigestContents
from pants.engine.rules import QueryRule
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.jdk_rules import JdkRequest
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants.util.frozendict import FrozenDict
from pants_backend_clojure import precompiled_libraries
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from pants_backend_clojure.goals.test import rules as clojure_test_rules
from pants_backend_clojure.jar_entries import JarEntries
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.precompiled_libraries import (
    PrecompiledLibraries,
    PrecompiledLibrariesRequest,
    PrecompiledLibrary,
    names_to_leave_as_source,
)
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
    libraries: Mapping[str, Mapping[str, str] | bytes],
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


def _precompile(rule_runner: RuleRunner, *, exclude: tuple[str, ...] = (), jvm_options: tuple[str, ...] = ()) -> PrecompiledLibraries:
    _set_options(rule_runner)
    with open(f"{rule_runner.build_root}/{_LOCKFILE}") as lockfile:
        digest = rule_runner.make_snapshot({_LOCKFILE: lockfile.read()}).digest
    key = CoursierResolveKey("jvm-default", _LOCKFILE, digest)
    return rule_runner.request(PrecompiledLibraries, [PrecompiledLibrariesRequest(key, JdkRequest.SOURCE_DEFAULT, jvm_options, exclude)])


def _with_classes(rule_runner: RuleRunner, name: str, sources: Mapping[str, str]) -> bytes:
    """A JAR that ships the classes of `sources` as well, taken from the library `name` as it is precompiled now."""
    classes = _precompile(rule_runner).libraries[f"com.example_{name}_1.0.jar"].digest
    [jar_of_classes] = rule_runner.request(DigestContents, [classes])
    # Dated as a library's are: its classes later than its source, and both before the project's own files.
    jar = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(jar_of_classes.content)) as classes_only, zipfile.ZipFile(jar, "w") as shipped:
        for path, source in sources.items():
            shipped.writestr(zipfile.ZipInfo(path, (2019, 1, 1, 0, 0, 0)), source)
        for path in classes_only.namelist():
            shipped.writestr(zipfile.ZipInfo(path, (2020, 1, 1, 0, 0, 0)), classes_only.read(path))
    return jar.getvalue()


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


def test_warning_names_what_fails_and_not_what_requires_it(rule_runner: RuleRunner, caplog) -> None:
    """Clojure says of a namespace that failed to load, when it is required once more, that it is "not found"."""
    library = {
        "lib/broken.clj": '(ns lib.broken)\n(throw (Exception. "of its own"))\n',
        **{f"lib/a{i}.clj": f"(ns lib.a{i} (:require [lib.broken :as broken]))\n" for i in range(3)},
        "lib/z.clj": "(ns lib.z (:require [lib.a0 :as a0] [lib.a1 :as a1]))\n",
        "lib/fine.clj": "(ns lib.fine)\n(defn f [] 1)\n",
    }
    _write(rule_runner, {"lib": library}, {"lib_test.clj": "(ns lib-test (:require [lib.a2] [lib.broken] [lib.fine] [lib.z]))\n"})
    assert _names(_precompile(rule_runner)) == {"lib"}
    [warning] = set(_warnings(caplog))
    assert "1 library namespace of the resolve `jvm-default` cannot be precompiled" in warning
    assert "  lib.broken: java.lang.Exception: of its own" in warning


def test_warning_names_all_that_are_at_fault_and_no_others(rule_runner: RuleRunner, caplog) -> None:
    library = {
        # Each is at fault, and what needs them is not.
        "circle/a.clj": "(ns circle.a (:require [circle.b :as b]))\n",
        "circle/b.clj": "(ns circle.b (:require [circle.a :as a]))\n",
        "circle/outside.clj": "(ns circle.outside (:require [circle.a :as a]))\n",
        # Clojure has other words for each way to miss `broken.core`.
        "broken/core.clj": '(ns broken.core)\n(throw (Exception. "of its own"))\n',
        "broken/refers0.clj": "(ns broken.refers0 (:require [broken.core :refer [f]]))\n",
        "broken/refers1.clj": "(ns broken.refers1 (:require [broken.core :refer [f]]))\n",
        "broken/aliases.clj": "(ns broken.aliases (:require [broken.core]))\n(alias 'core 'broken.core)\n",
        # A `delay` throws the same exception each time, here to two that do not need each other.
        "late/config.clj": '(ns late.config)\n(def config (delay (throw (Exception. "no config"))))\n',
        "late/x.clj": "(ns late.x (:require [late.config :as c]))\n@c/config\n",
        "late/y.clj": "(ns late.y (:require [late.config :as c]))\n@c/config\n",
        # Loads, though what it requires requires it.
        "optional/a.clj": "(ns optional.a (:require [optional.b :as b]))\n",
        "optional/b.clj": "(ns optional.b)\n(try (require 'optional.a) (catch Exception _))\n",
    }
    names = [path.removesuffix(".clj").replace("/", ".") for path in library]
    test = f"(ns lib-test (:require {' '.join(f'[{name}]' for name in names)}))\n"
    _write(rule_runner, {"lib": library}, {"lib_test.clj": test})
    assert _names(_precompile(rule_runner)) == {"lib"}
    [warning] = set(_warnings(caplog))
    assert re.findall(r"^  ([\w.]+): ", warning, re.M) == ["broken.core", "circle.a", "circle.b", "late.x", "late.y"]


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


def test_library_namespace_with_classes_in_its_jar_that_first_party_code_replaces(rule_runner: RuleRunner) -> None:
    """The classes that `shapes` ships are not those of the project's `shapes.core`, which `squares` has to work with."""
    test = _shapes_test("[:source :source]").replace('(= "9"', '(= "replaced 9"')
    _write(rule_runner, _SHAPES, {"shapes_test.clj": test})
    jar = _with_classes(rule_runner, "shapes", _SHAPES["shapes"])
    replacement = '(ns shapes.core)\n(defprotocol Shape (area [this]))\n(defn describe [s] (str "replaced " (area s)))\n'
    _write(rule_runner, {**_SHAPES, "shapes": jar}, {"shapes/core.clj": replacement, "shapes_test.clj": test})
    _run(rule_runner, "shapes_test")


def test_long_chain_of_libraries_that_lack_another(rule_runner: RuleRunner) -> None:
    """Each is tried twice, compiled and from source. If each tried the next twice as well, this would not end."""
    length = 16
    chain = {f"chain/n{i}.clj": f"(ns chain.n{i} (:require [chain.n{i + 1}]))\n" for i in range(length)}
    chain[f"chain/n{length}.clj"] = f"(ns chain.n{length} (:require [app.plugin]))\n"
    chain |= {f"chain/other{i}.clj": f"(ns chain.other{i} (:require [chain.n0]))\n" for i in range(3)}
    chain["chain/fine.clj"] = "(ns chain.fine)\n(defn f [] 1)\n"
    required = " ".join(f"[chain.{name}]" for name in ("fine", "n0", "other0", "other1", "other2"))
    _write(rule_runner, {"chain": chain}, {"chain_test.clj": f"(ns chain-test (:require {required}))\n"})
    assert _names(_precompile(rule_runner)) == {"chain"}


# What the lockfile of the fixtures says of Clojure -> what it would say of an old one.
_OLDER_CLOJURE = {
    "1.12.3": "1.10.3",
    "cb2a1a3db1c2cd76ef4fa4a545d5a65f10b1b48b7f7672f0a109f5476f057166": "7f12472daed8f6b517498aaa2ab13a562475c3edf51478e4581cc761e98979a3",
    "4230055": "3914649",
    "0.4.74": "0.2.56",
    "eb73ac08cf49ba840c88ba67beef11336ca554333d9408808d78946e0feb9ddb": "fcf442bde02b04a863f2fcc58ee6a2a30c4cf0c970f7dab85634f0ab711166b6",
    "4306": "4316",
    "0.5.238": "0.2.194",
    "94cd99b6ea639641f37af4860a643b6ed399ee5a8be5d717cff0b663c8d75077": "cf6899f985298c64b13ea129946ad9028dee8dadf0eab9ae18e455027d38249c",
    "636643": "620651",
}


def test_oldest_clojure(rule_runner: RuleRunner, caplog) -> None:
    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test("[:classes :classes]")})
    for path in (_LOCKFILE, "3rdparty/jvm/BUILD"):
        with open(f"{rule_runner.build_root}/{path}") as file:
            content = file.read()
        for new, old in _OLDER_CLOJURE.items():
            content = content.replace(new, old)
        rule_runner.write_files({path: content})
    _run(rule_runner, "shapes_test")
    assert not _warnings(caplog)


def test_first_party_namespaces_count_only_if_a_library_has_them() -> None:
    """Else every first-party file that is added would have all libraries compiled again."""
    jars = [JarEntries(("my_lib/core.clj", "my_lib/util.cljc")), JarEntries(("other/core__init.class", "other/core.clj"))]
    first_party = ["app.core", "my-lib.core", "other.core"]
    assert names_to_leave_as_source(["x.**"], first_party, jars) == ("my-lib.core", "other.core", "x.**")
    assert names_to_leave_as_source(["x.**"], [*first_party, "app.new-test"], jars) == ("my-lib.core", "other.core", "x.**")


def test_jar_that_cannot_be_fetched_fails_only_what_needs_it(rule_runner: RuleRunner, caplog) -> None:
    libraries = {**_SHAPES, "private": {"private/core.clj": "(ns private.core)\n"}}
    test = {"shapes_test.clj": _shapes_test("[:source :source]")}
    _write(rule_runner, libraries, test, uses={"shapes_test.clj": ["shapes", "squares"]})
    # What is fetched for `private` is not what the lockfile says: an error, and one without a network.
    with open(f"{rule_runner.build_root}/3rdparty/local/private.jar", "rb") as jar:
        digest = hashlib.sha256(jar.read()).hexdigest()
    with open(f"{rule_runner.build_root}/{_LOCKFILE}") as file:
        lockfile = file.read()
    assert digest in lockfile
    rule_runner.write_files({_LOCKFILE: lockfile.replace(digest, "0" * 64)})
    _run(rule_runner, "shapes_test")
    [warning] = set(_warnings(caplog))
    assert "one could not be fetched" in warning
    assert "artifact='private'" in warning


def test_agents_of_the_tests_are_not_loaded(rule_runner: RuleRunner, caplog) -> None:
    """The file of one can be there only for the tests that depend on it."""
    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test("[]")})
    agents = ("-javaagent:tools/agent.jar", "-agentpath:tools/agent.so", "-agentlib:jdwp=transport=dt_socket,server=y,suspend=y")
    assert _names(_precompile(rule_runner, jvm_options=agents)) == {"shapes", "squares"}
    assert not _warnings(caplog)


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
        (ns steady.core (:gen-class :extends org.xml.sax.helpers.DefaultHandler))
        (defn close-over [a b c d e f g h] (fn [] (fn [] [h g f e d c b a])))
        (defmacro twice [x] `(let [x# ~x] (+ x# x#)))
        (defn four [] (map (fn [x] (twice x)) [2]))
        (defn random ^java.util.Random [] (proxy [java.util.Random] [] (nextInt [] 4)))
        """
    steady_jar = {"steady/core.clj": dedent(steady)}
    # It uses up hash codes of the JVM as well, so that the objects that come after it have others.
    first = {
        "first/core.clj": "(ns first.core)\n(defn f [] (fn [] (fn [] 1)))\n(defn r [] (proxy [java.util.Random] [] (nextInt [] 1)))\n"
        "(dotimes [_ 99] (System/identityHashCode (Object.)))\n"
    }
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


def test_objects_have_their_own_identity_as_libraries_are_compiled(rule_runner: RuleRunner) -> None:
    """A macro that knows by `System/identityHashCode` what it has seen, as a cache may, gives what it gives from source."""
    core = """\
        (ns ids.core)
        (def seen (atom #{}))
        (defn seen? [x] (let [id (System/identityHashCode x)] (or (contains? @seen id) (do (swap! seen conj id) false))))
        (defmacro fresh [] (seen? (Object.)) (if (seen? (Object.)) :wrong :right))
        (defn answer [] (fresh))
        """
    test = f"""\
        (ns ids-test (:require [clojure.test :refer [deftest is]] [ids.core :as ids]))
        {_LOADED_FROM.replace(chr(10), " ")}
        (deftest works (is (= [:classes :right] [(loaded-from ids/answer) (ids/answer)])))
        """
    _write(rule_runner, {"ids": {"ids/core.clj": dedent(core)}}, {"ids_test.clj": dedent(test)})
    _run(rule_runner, "ids_test")


def test_calls_of_protocols_are_not_slow_as_libraries_are_compiled(rule_runner: RuleRunner) -> None:
    """Clojure caches what a protocol does for a class by one of these, and looks for it by the other."""
    core = """\
        (ns hashes.core (:import [clojure.lang Util]))
        (defmacro same [] (= (Util/hash String) (Util/hasheq String)))
        (defn same? [] (same))
        """
    test = f"""\
        (ns hashes-test (:require [clojure.test :refer [deftest is]] [hashes.core :as hashes]))
        {_LOADED_FROM.replace(chr(10), " ")}
        (deftest works (is (= [:classes true] [(loaded-from hashes/same?) (hashes/same?)])))
        """
    _write(rule_runner, {"hashes": {"hashes/core.clj": dedent(core)}}, {"hashes_test.clj": dedent(test)})
    _run(rule_runner, "hashes_test")


def test_library_that_is_loaded_again_as_another_is_loaded(rule_runner: RuleRunner, caplog) -> None:
    """No classes do what its source does: of `once` the first time counts, and of `mode` the second."""
    once = """\
        (ns once.core)
        (defonce defined (atom false))
        (defmacro define-once [] (when (compare-and-set! defined false true) '(defrecord Thing [x])))
        (define-once)
        (defn thing [x] (->Thing x))
        """
    mode = '(ns mode.core)\n(defmacro current [] (System/getProperty "a.mode" "plain"))\n(defn f [] (current))\n'
    reloads = """\
        (ns reloads.core (:require [mode.core] [once.core]))
        (System/setProperty "a.mode" "fast")
        (require 'once.core 'mode.core :reload)
        """
    libraries = {
        "fine": {"fine/core.clj": "(ns fine.core)\n(defn f [] 1)\n"},
        "mode": {"mode/core.clj": mode},
        "once": {"once/core.clj": dedent(once)},
        "reloads": {"reloads/core.clj": dedent(reloads)},
    }
    test = """\
        (ns once-test
          (:require [clojure.test :refer [deftest is]] [fine.core] [mode.core :as mode] [once.core :as once] [reloads.core]))
        (deftest works (is (= 1 (:x (once/thing 1)))) (is (= "fast" (mode/f))))
        """
    _write(rule_runner, libraries, {"once_test.clj": dedent(test)})
    assert _names(_precompile(rule_runner)) == {"fine"}
    assert not _warnings(caplog)
    _run(rule_runner, "once_test")


# By the hash codes of their names, the first two come to the same range of numbers. So do the next two in
# ranges of 100 numbers, and the last two come to ranges side by side.
@pytest.mark.parametrize("names", [("n1453", "n1974"), ("n59", "n370"), ("n7", "n2539"), ("n2539", "n7")])
def test_no_two_namespaces_make_the_same_name(rule_runner: RuleRunner, names: tuple[str, str]) -> None:
    """Each fills a registry, under names that `gensym` makes as it is compiled, and makes more names than a range has."""
    registry = """\
        (ns names.registry)
        (def registered (atom []))
        (defmacro register [] `(swap! registered into ~(mapv name (repeatedly 60 #(gensym "k")))))
        """
    prefix = "g" if "n59" in names else "names"
    library = {
        "names/registry.clj": dedent(registry),
        **{f"{prefix}/{n}.clj": f"(ns {prefix}.{n} (:require [names.registry :as r]))\n" + "(r/register)\n" * 200 for n in names},
    }
    test = f"""\
        (ns names-test
          (:require [clojure.test :refer [deftest is]] [names.registry :as r] [{prefix}.{names[0]}] [{prefix}.{names[1]}]))
        (deftest works (is (= 24000 (count @r/registered) (count (set @r/registered)))))
        """
    _write(rule_runner, {"names": library}, {"names_test.clj": dedent(test)})
    _run(rule_runner, "names_test")


# Clojure names the class of a `defn` by its namespace and its name alone, so that a second one takes the place of the first.
_ORIGINAL = """\
(ns orig.core)
(defprotocol Named (named [this]))
(defmacro m [] :original)
(defn f [] :original)
(defn g [] (f))
"""
_PATCH = """\
(ns patch.core (:require [orig.core]))
(in-ns 'orig.core)
(defprotocol Named (named [this]) (other [this]))
(defmacro m [] :patched)
(defn f [] :patched)
"""
# Compiled after both, and does not ask for the patch.
_USER = """\
(ns user.of.orig (:require [orig.core :as orig]))
(defrecord Thing [] orig/Named (named [_] :named))
(defn all [] [(orig/f) (orig/g) (orig/m) (orig/named (->Thing))])
"""


def _write_patched(rule_runner: RuleRunner, libraries: Mapping[str, Mapping[str, str] | bytes], patch: str = "patch.core") -> None:
    ns = "(:require [clojure.test :refer [deftest is]]"
    tests = {
        "orig_test.clj": f"(ns orig-test {ns} [user.of.orig :as user]))\n"
        "(deftest works (is (= [:original :original :original :named] (user/all))))\n",
        "patch_test.clj": f"(ns patch-test {ns} [{patch}] [user.of.orig :as user]))\n"
        "(deftest works (is (= [:patched :patched :patched :named] (user/all))))\n",
    }
    _write(rule_runner, libraries, tests)


@pytest.mark.parametrize("patch", ["patch.core", "orig", "orig.core.more"])
@pytest.mark.parametrize("jars", [("both", "both"), ("a", "b"), ("b", "a")])
def test_library_that_changes_another(rule_runner: RuleRunner, caplog, patch: str, jars: tuple[str, str]) -> None:
    libraries: dict[str, dict[str, str]] = {"user": {"user/of/orig.clj": _USER}, **{jar: {} for jar in jars}}
    libraries[jars[0]]["orig/core.clj"] = _ORIGINAL
    libraries[jars[1]][f"{patch.replace('.', '/')}.clj"] = _PATCH.replace("patch.core", patch)
    _write_patched(rule_runner, libraries, patch)
    _run(rule_runner, "orig_test")
    _run(rule_runner, "patch_test")
    assert not _warnings(caplog)


@pytest.mark.parametrize("same_jar", [True, False])
def test_library_that_changes_another_with_classes_in_its_jar(rule_runner: RuleRunner, caplog, same_jar: bool) -> None:
    orig = {"orig/core.clj": _ORIGINAL}
    _write(rule_runner, {"orig": orig}, {"a_test.clj": "(ns a-test (:require [orig.core]))\n"})
    patch = {"patch/core.clj": _PATCH}
    jar = _with_classes(rule_runner, "orig", {**orig, **(patch if same_jar else {})})
    _write_patched(rule_runner, {"orig": jar, "user": {"user/of/orig.clj": _USER}, **({} if same_jar else {"patch": patch})})
    _run(rule_runner, "orig_test")
    _run(rule_runner, "patch_test")
    assert not _warnings(caplog)


def test_library_that_changes_another_in_other_ways(rule_runner: RuleRunner, caplog) -> None:
    """Also if what makes the change is source for another reason, so that there is no second class of one name."""
    original = "(ns {0}.orig)\n(def ^:const c :original)\n(defn f [] :original)\n(defmacro m [] (f))\n(defprotocol P (p [_]))\n"
    user = (
        "(ns {0}.user (:require [{0}.orig :as orig]))\n(defrecord R [] orig/P (p [_] :p))\n"
        "(defn all [] [orig/c (orig/m) (first (mapv orig/p [(->R)]))])\n"
    )
    macro = "(in-ns '{0}.orig)\n(defmacro m [] :patched)\n"
    changes = {
        "constant": "(in-ns '{0}.orig)\n(def ^:const c :patched)\n",
        "altered": "(alter-var-root #'{0}.orig/m (fn [_] (fn [_ _] :patched)))\n",
        "protocol": "(in-ns '{0}.orig)\n(defprotocol P (p [_]) (other [_]))\n",
        "excluded": macro,
        "broken": macro + _THROWS_WHEN_COMPILED,
    }
    libraries = {}
    for name, change in changes.items():
        # The change is compiled last in one of them, and otherwise before what uses it.
        patch = f"{name}.{'z' if name == 'excluded' else 'a'}-patch"
        sources = {f"{name}/orig.clj": original, f"{name}/user.clj": user}
        sources[f"{patch.replace('.', '/').replace('-', '_')}.clj"] = f"(ns {patch} (:require [{name}.orig]))\n{change}"
        libraries[name] = {path: source.replace("{0}", name) for path, source in sources.items()}
    patches = " ".join(f"[{name}.{'z' if name == 'excluded' else 'a'}-patch]" for name in changes)
    users = " ".join(f"[{name}.user]" for name in changes)
    ns = "(:require [clojure.test :refer [deftest is]]"
    all_of = f"[{' '.join(f'({name}.user/all)' for name in changes)}]"
    # A function that is replaced is no reason to leave anything as source.
    libraries["function"] = {
        "function/orig.clj": "(ns function.orig)\n(defn f [] :original)\n(defn g [] (f))\n",
        "function/patch.clj": "(ns function.patch (:require [function.orig :as orig]))\n"
        "(alter-var-root #'orig/f (constantly (fn [] :patched)))\n",
    }
    function = dedent(
        f"""\
        (ns function-test (:require [clojure.test :refer [deftest is]] [function.patch] [function.orig :as orig]))
        {_LOADED_FROM.replace(chr(10), " ")}
        (deftest works (is (= [:classes :patched] [(loaded-from orig/g) (orig/g)])))
        """
    )
    changed = {"constant": "[:patched :original :p]", "protocol": "[:original :original :p]"}
    patched = f"[{' '.join(changed.get(name, '[:original :patched :p]') for name in changes)}]"
    unchanged = f"(repeat {len(changes)} [:original :original :p])"
    tests = {
        "orig_test.clj": f"(ns orig-test {ns} {users}))\n(deftest works (is (= {unchanged} {all_of})))\n",
        "patch_test.clj": f"(ns patch-test {ns} {patches} {users}))\n(deftest works (is (= {patched} {all_of})))\n",
        "function_test.clj": function,
    }
    _write(rule_runner, libraries, tests)
    exclude = "--clojure-test-runner-precompile-exclude=excluded.z-patch"
    _run(rule_runner, "orig_test", exclude)
    _run(rule_runner, "patch_test", exclude)
    _run(rule_runner, "function_test", exclude)
    [warning] = set(_warnings(caplog))
    assert "broken.a_patch: java.lang.Exception: not ahead of time" in warning
    assert "broken.orig" not in warning


def test_library_that_two_others_change_and_that_cannot_be_compiled(rule_runner: RuleRunner, caplog) -> None:
    """It stays as source for both reasons, and the warning is still there."""
    libraries = {
        "orig": {"orig/core.clj": _THROWS_WHEN_COMPILED.join(["(ns orig.core)\n", "(defn f [] :original)\n"])},
        **{
            name: {f"{name}/core.clj": f"(ns {name}.core (:require [orig.core]))\n(in-ns 'orig.core)\n(defn f [] :{name})\n"}
            for name in "ab"
        },
    }
    _write(rule_runner, libraries, {"ab_test.clj": "(ns ab-test (:require [a.core] [b.core] [orig.core]))\n"})
    assert _names(_precompile(rule_runner)) == set()
    [warning] = set(_warnings(caplog))
    assert "orig.core: java.lang.Exception: not ahead of time" in warning


def test_library_that_defines_a_function_twice(rule_runner: RuleRunner, caplog) -> None:
    library = "(ns twice.core)\n(defn f [] 1)\n(def first-f f)\n(def before (f))\n(defn f [] 2)\n"
    test = """\
        (ns twice-test (:require [clojure.test :refer [deftest is]] [twice.core :as twice]))
        (deftest works (is (= [1 1 2] [twice/before (twice/first-f) (twice/f)])))
        """
    _write(rule_runner, {"twice": {"twice/core.clj": library}}, {"twice_test.clj": dedent(test)})
    _run(rule_runner, "twice_test")
    assert not _warnings(caplog)


def test_library_that_turns_assertions_off(rule_runner: RuleRunner, caplog) -> None:
    """Clojure does not turn them on again at the end of the file, but what is compiled next is not what a test loads next."""
    f = "(defn f [x] {:pre [x]} x)\n"
    libraries = {
        "aa": {
            "aa/core.clj": f"(ns aa.core)\n(set! *assert* false)\n(require 'aa.impl)\n{f}",
            "aa/impl.clj": f"(ns aa.impl)\n{f}",
        },
        "bb": {"bb/core.clj": f"(ns bb.core)\n{f}"},
        "cc": {"cc/core.clj": "(ns cc.core (:require [aa.core] [dd.core] [bb.core :as bb]))\n(defn g [] (bb/f nil))\n"},
        "dd": {"dd/core.clj": "(ns dd.core)\n(set! *assert* false)\n"},
    }
    aa = """\
        (ns aa-test (:require [clojure.test :refer [deftest is]] [aa.core :as aa] [aa.impl :as impl]))
        (deftest works (is (= [nil nil] [(aa/f nil) (impl/f nil)])))
        """
    bb = f"""\
        (ns bb-test (:require [clojure.test :refer [deftest is]] [bb.core :as bb]))
        {_LOADED_FROM.replace(chr(10), " ")}
        (deftest works (is (= :classes (loaded-from bb/f))) (is (thrown? AssertionError (bb/f nil))))
        """
    # What comes after it in the test itself, or in a library that needs both.
    both = """\
        (ns both-test (:require [clojure.test :refer [deftest is]] [aa.core] [bb.core :as bb]))
        (deftest works (is (nil? (bb/f nil))))
        """
    third = """\
        (ns third-test (:require [clojure.test :refer [deftest is]] [cc.core :as cc]))
        (deftest works (is (nil? (cc/g))))
        """
    tests = {"aa_test.clj": aa, "bb_test.clj": bb, "both_test.clj": both, "third_test.clj": third}
    _write(rule_runner, libraries, {name: dedent(test) for name, test in tests.items()}, uses={"bb_test.clj": ["bb"]})
    for name in tests:
        _run(rule_runner, name.removesuffix(".clj"))
    # Not `cc`, which only requires one that does.
    assert _precompile(rule_runner).turn_assertions_off == ("com.example_aa_1.0.jar", "com.example_dd_1.0.jar")
    assert not _warnings(caplog)


def test_clojure_under_another_name(rule_runner: RuleRunner, caplog, monkeypatch) -> None:
    """As a fork of it has."""
    monkeypatch.setattr(precompiled_libraries, "_CLOJURE_ITSELF", set())
    _write(rule_runner, _SHAPES, {"shapes_test.clj": _shapes_test("[:classes :classes]")})
    assert _names(_precompile(rule_runner)) == {"shapes", "squares"}
    assert not _warnings(caplog)


def test_library_that_writes_classes_of_its_own(rule_runner: RuleRunner, caplog) -> None:
    """Some do as they are compiled, to the directory that is `*compile-path*`."""
    writes = """\
        (ns writes.core (:require [clojure.java.io :as io]))
        (when *compile-files*
          (let [file (io/file *compile-path* "writes" "made" "Thing.class")]
            (io/make-parents file)
            (spit file "made")))
        """
    test = """\
        (ns writes-test (:require [clojure.java.io :as io] [clojure.test :refer [deftest is]] [writes.core]))
        (deftest works (is (= "made" (slurp (io/resource "writes/made/Thing.class")))))
        """
    _write(rule_runner, {"writes": {"writes/core.clj": dedent(writes)}}, {"writes_test.clj": dedent(test)})
    _run(rule_runner, "writes_test")
    assert not _warnings(caplog)


def test_functions_in_functions_in_functions(rule_runner: RuleRunner, caplog) -> None:
    """The name of the class of each has the numbers of all those around it, and is not to be too long for a file."""
    nested = "(fn [] " * 40 + "1" + ")" * 40
    _write(
        rule_runner,
        {"deep": {"deep/core.clj": f"(ns deep.core)\n(defn f [] {nested})\n"}},
        {"deep_test.clj": "(ns deep-test (:require [deep.core]))\n"},
    )
    assert _names(_precompile(rule_runner)) == {"deep"}
    assert not _warnings(caplog)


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
