"""Tests of the libraries that are compiled ahead for `pants test`."""

from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from textwrap import dedent

import pytest
from pants.engine.fs import EMPTY_DIGEST
from pants.testutil.rule_runner import RuleRunner
from pants.util.frozendict import FrozenDict
from pants_backend_clojure import precompiled_libraries
from pants_backend_clojure.jar_entries import JarEntries
from pants_backend_clojure.precompiled_libraries import PrecompiledLibraries, PrecompiledLibrary, names_to_leave_as_source
from tests.clojure_test_fixtures import CLOJURE_1_8
from tests.precompiled_libraries_fixtures import (
    LOADED_FROM,
    LOCKFILE,
    SHAPES,
    THROWS_WHEN_COMPILED,
    libraries_rule_runner,
    names_of,
    precompile,
    run_test_file,
    warnings_in,
    with_classes,
    write_libraries,
)


@pytest.fixture
def rule_runner() -> RuleRunner:
    return libraries_rule_runner()


def _shapes_test(expected: str) -> str:
    return dedent(
        """\
        (ns shapes-test
          (:require [clojure.test :refer [deftest is]]
                    [shapes.core :as shapes]
                    [squares.core :as squares]))
        """
    ) + (
        f"{LOADED_FROM}\n(deftest uses-libraries\n"
        f"  (is (= {expected} [(loaded-from shapes/describe) (loaded-from squares/square)]))\n"
        '  (is (= "9" (shapes/describe (squares/square 3)))))\n'
    )


def test_libraries_are_compiled_ahead_unless_turned_off(rule_runner: RuleRunner, caplog) -> None:
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test("[:classes :classes]")})
    run_test_file(rule_runner, "shapes_test")

    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test("[:source :source]")})
    run_test_file(rule_runner, "shapes_test", "--no-clojure-test-runner-precompile-libraries")
    assert not warnings_in(caplog)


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
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test(expected)})
    run_test_file(rule_runner, "shapes_test", f"--clojure-test-runner-precompile-exclude={excluded}")
    assert not warnings_in(caplog)


@pytest.mark.parametrize(
    "breaks",
    [
        pytest.param(THROWS_WHEN_COMPILED, id="does-not-compile"),
        # As midje: it compiles, and cannot be loaded from its classes.
        pytest.param(
            """(when (and (not *compile-files*) (.getResource (clojure.lang.RT/baseLoader) "shapes/core__init.class"))
                 (throw (Exception. "not from \\"classes\\"")))\n""",
            id="does-not-load",
        ),
    ],
)
def test_library_that_cannot_be_precompiled_is_loaded_from_source_and_named(rule_runner: RuleRunner, caplog, breaks: str) -> None:
    source = SHAPES["shapes"]["shapes/core.clj"].replace("(ns shapes.core)\n", f"(ns shapes.core)\n{breaks}")
    libraries = {
        **SHAPES,
        "shapes": {"shapes/core.clj": source},
        "other": {"other/core.clj": "(ns other.core)\n(defn f [] 1)\n"},
    }
    other_test = (
        f"(ns other-test (:require [clojure.test :refer [deftest is]] [other.core :as other]))\n{LOADED_FROM}\n"
        "(deftest uses-other (is (= :classes (loaded-from other/f))))\n"
    )
    write_libraries(rule_runner, libraries, {"shapes_test.clj": _shapes_test("[:source :source]"), "other_test.clj": other_test})
    run_test_file(rule_runner, "shapes_test")
    run_test_file(rule_runner, "other_test")

    [warning] = set(warnings_in(caplog))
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
    write_libraries(rule_runner, {"lib": library}, {"lib_test.clj": "(ns lib-test (:require [lib.a2] [lib.broken] [lib.fine] [lib.z]))\n"})
    assert names_of(precompile(rule_runner)) == {"lib"}
    [warning] = set(warnings_in(caplog))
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
    write_libraries(rule_runner, {"lib": library}, {"lib_test.clj": test})
    assert names_of(precompile(rule_runner)) == {"lib"}
    [warning] = set(warnings_in(caplog))
    assert re.findall(r"^  ([\w.]+): ", warning, re.M) == ["broken.core", "circle.a", "circle.b", "late.x", "late.y"]


def test_library_that_ends_the_jvm_leaves_all_of_them_as_source(rule_runner: RuleRunner, caplog) -> None:
    exits = {"exits/core.clj": "(ns exits.core)\n(when *compile-files* (System/exit 3))\n(defn f [] 1)\n"}
    exits_test = "(ns exits-test (:require [clojure.test :refer [deftest is]] [exits.core :as e]))\n(deftest works (is (= 1 (e/f))))\n"
    write_libraries(
        rule_runner, {**SHAPES, "exits": exits}, {"shapes_test.clj": _shapes_test("[:source :source]"), "exits_test.clj": exits_test}
    )
    run_test_file(rule_runner, "exits_test")
    run_test_file(rule_runner, "shapes_test")
    [warning] = set(warnings_in(caplog))
    assert "exit code 3" in warning


def test_library_namespace_that_first_party_code_replaces(rule_runner: RuleRunner) -> None:
    """The project's own `shapes.core` is the one that is loaded, and `squares.core` works with it."""
    replacement = (
        "(ns shapes.core)\n(defprotocol Shape (area [this]))\n"
        '(defn describe [s] (str "replaced " (area s)))\n'
    )  # fmt: skip
    shapes_test = _shapes_test("[:source :source]").replace('(= "9"', '(= "replaced 9"')
    write_libraries(rule_runner, SHAPES, {"shapes/core.clj": replacement, "shapes_test.clj": shapes_test})
    run_test_file(rule_runner, "shapes_test")


def test_library_namespace_with_classes_in_its_jar_that_first_party_code_replaces(rule_runner: RuleRunner) -> None:
    """The classes that `shapes` ships are not those of the project's `shapes.core`, which `squares` has to work with."""
    test = _shapes_test("[:source :source]").replace('(= "9"', '(= "replaced 9"')
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": test})
    jar = with_classes(rule_runner, "shapes", SHAPES["shapes"])
    replacement = '(ns shapes.core)\n(defprotocol Shape (area [this]))\n(defn describe [s] (str "replaced " (area s)))\n'
    write_libraries(rule_runner, {**SHAPES, "shapes": jar}, {"shapes/core.clj": replacement, "shapes_test.clj": test})
    run_test_file(rule_runner, "shapes_test")


@pytest.mark.parametrize("loads", ['(load "some_parts/first")', '(load "/whole/some_parts/first")'])
@pytest.mark.parametrize("ships_classes", [False, True])
def test_part_of_a_library_namespace_that_first_party_code_replaces(rule_runner: RuleRunner, loads: str, ships_classes: bool) -> None:
    """A file that begins with `in-ns` declares no namespace of its own. It is found by its path."""
    library: dict[str, str] | bytes = {
        "whole/core.clj": f"(ns whole.core)\n{loads}\n(defn f [] (part))\n",
        "whole/some_parts/first.clj": "(in-ns 'whole.core)\n(defn part [] :library)\n",
    }
    user = {"user/core.clj": "(ns user.core (:require [whole.core :as whole]))\n(defn f [] (whole/f))\n"}

    def test_that_finds(what: str) -> str:
        return (
            f"(ns whole-test (:require [clojure.test :refer [deftest is]] [user.core :as user]))\n{LOADED_FROM}\n"
            f"(deftest works (is (= [{what}] [(loaded-from user/f) (user/f)])))\n"
        )

    write_libraries(rule_runner, {"whole": library, "user": user}, {"whole_test.clj": test_that_finds(":classes :library")})
    run_test_file(rule_runner, "whole_test")
    if ships_classes:
        assert isinstance(library, dict)
        library = with_classes(rule_runner, "whole", library)
    replacement = {"whole/some_parts/first.clj": "(in-ns 'whole.core)\n(defn part [] :ours)\n"}
    first_party = {**replacement, "whole_test.clj": test_that_finds(":source :ours")}
    write_libraries(rule_runner, {"whole": library, "user": user}, first_party)
    run_test_file(rule_runner, "whole_test")


def test_first_party_file_with_a_wrong_name_in_its_ns_form(rule_runner: RuleRunner) -> None:
    """Clojure takes the file for that of `shapes.core`, by its path, and stops. The library's is no way out."""
    write_libraries(rule_runner, SHAPES, {"shapes/core.clj": "(ns shapes.croe)\n", "shapes_test.clj": _shapes_test("[:source :source]")})
    with pytest.raises(AssertionError, match="namespace 'shapes.core' not found"):
        run_test_file(rule_runner, "shapes_test")


def test_library_namespace_that_a_file_among_resources_replaces(rule_runner: RuleRunner) -> None:
    """The file is found by its path from the source root, whichever target it is that has it."""
    libraries = {**SHAPES, "other": {"other/some_name.clj": "(ns other.some-name)\n(defn f [] 1)\n"}}
    test = _shapes_test("[:source :source]").replace('(= "9"', '(= "replaced 9"')
    write_libraries(rule_runner, libraries, {"shapes_test.clj": test, "other_test.clj": "(ns other-test (:require [other.some-name]))\n"})
    # This directory sorts before that of the libraries, and so comes first on the classpath.
    replacement = '(ns shapes.core)\n(defprotocol Shape (area [this]))\n(defn describe [s] (str "replaced " (area s)))\n'
    build = Path(rule_runner.build_root, "BUILD").read_text()
    rule_runner.write_files(
        {
            "BUILD": build.replace("dependencies=[", "dependencies=['0resources:shapes', "),
            "0resources/BUILD": "resource(name='shapes', source='shapes/core.clj')\nresource(name='unrelated', source='text.txt')\n",
            "0resources/shapes/core.clj": replacement,
            "0resources/text.txt": "",
        }
    )
    roots = "--source-root-patterns=['/', '/0resources']"
    run_test_file(rule_runner, "shapes_test", roots)
    assert names_of(precompile(rule_runner, roots)) == {"other"}

    replaces_other = "resource(name='shapes', source='other/some_name.clj')\n"
    rule_runner.write_files({"0resources/BUILD": replaces_other, "0resources/other/some_name.clj": ""})
    assert names_of(precompile(rule_runner, roots)) == {"shapes", "squares"}


def test_long_chain_of_libraries_that_lack_another(rule_runner: RuleRunner) -> None:
    """Each is tried twice, compiled and from source. If each tried the next twice as well, this would not end."""
    length = 16
    chain = {f"chain/n{i}.clj": f"(ns chain.n{i} (:require [chain.n{i + 1}]))\n" for i in range(length)}
    chain[f"chain/n{length}.clj"] = f"(ns chain.n{length} (:require [app.plugin]))\n"
    chain |= {f"chain/other{i}.clj": f"(ns chain.other{i} (:require [chain.n0]))\n" for i in range(3)}
    chain["chain/fine.clj"] = "(ns chain.fine)\n(defn f [] 1)\n"
    required = " ".join(f"[chain.{name}]" for name in ("fine", "n0", "other0", "other1", "other2"))
    write_libraries(rule_runner, {"chain": chain}, {"chain_test.clj": f"(ns chain-test (:require {required}))\n"})
    assert names_of(precompile(rule_runner)) == {"chain"}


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


@pytest.mark.parametrize(
    "clojure, loaded_from",
    [pytest.param(_OLDER_CLOJURE, "[:classes :classes]", id="1.10"), pytest.param(CLOJURE_1_8, "[:source :source]", id="1.8")],
)
def test_older_clojure(rule_runner: RuleRunner, caplog, clojure: dict[str, str], loaded_from: str) -> None:
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test(loaded_from)})
    for path in (LOCKFILE, "3rdparty/jvm/BUILD"):
        with open(f"{rule_runner.build_root}/{path}") as file:
            content = file.read()
        for new, old in clojure.items():
            content = content.replace(new, old)
        rule_runner.write_files({path: content})
    run_test_file(rule_runner, "shapes_test")
    assert not warnings_in(caplog)


def test_java_8_loads_libraries_from_source(rule_runner: RuleRunner, caplog) -> None:
    """Without a warning, for there is nothing that the user can do about it."""
    java_version = '(deftest java-8 (is (= "1.8" (System/getProperty "java.specification.version"))))\n'
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test("[:source :source]") + java_version})
    run_test_file(rule_runner, "shapes_test", "--jvm-jdk=zulu:8")
    assert not warnings_in(caplog)


def test_first_party_namespaces_count_only_if_a_library_has_them() -> None:
    """Else every first-party file that is added would have all libraries compiled again."""
    jars = [JarEntries(("my_lib/core.clj", "my_lib/util.cljc")), JarEntries(("other/core__init.class", "other/core.clj"))]
    first_party = ["app.core", "my_lib.core", "other.core"]
    assert names_to_leave_as_source(["x.**"], first_party, jars) == ("my_lib.core", "other.core", "x.**")
    assert names_to_leave_as_source(["x.**"], [*first_party, "app.new_test"], jars) == ("my_lib.core", "other.core", "x.**")


def test_jar_that_cannot_be_fetched_fails_only_what_needs_it(rule_runner: RuleRunner, caplog) -> None:
    libraries = {**SHAPES, "private": {"private/core.clj": "(ns private.core)\n"}}
    test = {"shapes_test.clj": _shapes_test("[:source :source]")}
    write_libraries(rule_runner, libraries, test, uses={"shapes_test.clj": ["shapes", "squares"]})
    # What is fetched for `private` is not what the lockfile says: an error, and one without a network.
    with open(f"{rule_runner.build_root}/3rdparty/local/private.jar", "rb") as jar:
        digest = hashlib.sha256(jar.read()).hexdigest()
    with open(f"{rule_runner.build_root}/{LOCKFILE}") as file:
        lockfile = file.read()
    assert digest in lockfile
    rule_runner.write_files({LOCKFILE: lockfile.replace(digest, "0" * 64)})
    run_test_file(rule_runner, "shapes_test")
    [warning] = set(warnings_in(caplog))
    assert "one could not be fetched" in warning
    assert "artifact='private'" in warning


def test_agents_of_the_tests_are_not_loaded(rule_runner: RuleRunner, caplog) -> None:
    """The file of one can be there only for the tests that depend on it."""
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test("[]")})
    agents = ("-javaagent:tools/agent.jar", "-agentpath:tools/agent.so", "-agentlib:jdwp=transport=dt_socket,server=y,suspend=y")
    assert names_of(precompile(rule_runner, jvm_options=agents)) == {"shapes", "squares"}
    assert not warnings_in(caplog)


def test_library_that_lacks_another_is_left_as_source_without_a_warning(rule_runner: RuleRunner, caplog) -> None:
    """It may be first-party code that has what the library needs, and then the library does load in a test."""
    libraries = {
        "plugins": {"plugins/core.clj": "(ns plugins.core (:require [app.plugin :as plugin]))\n(defn describe [_] (plugin/name-of))\n"},
        "squares": {"squares/core.clj": "(ns squares.core (:require [plugins.core]))\n(defn square [_] 1)\n"},
    }
    test = (
        "(ns app.plugin-test (:require [clojure.test :refer [deftest is]] [plugins.core :as plugins] [squares.core :as squares]))\n"
        f"{LOADED_FROM}\n(deftest works\n  (is (= [:source :source] [(loaded-from plugins/describe) (loaded-from squares/square)]))\n"
        '  (is (= "ours" (plugins/describe nil))))\n'
    )
    write_libraries(rule_runner, libraries, {"app/plugin.clj": '(ns app.plugin)\n(defn name-of [] "ours")\n', "app/plugin_test.clj": test})
    run_test_file(rule_runner, "app.plugin_test")
    assert not warnings_in(caplog)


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
        f"(ns macros-test (:require [clojure.test :refer [deftest is]] [macros.core :as macros]))\n{LOADED_FROM}\n"
        "(deftest works (is (= :classes (loaded-from macros/f))))\n"
    )
    write_libraries(rule_runner, libraries, {"macros_test.clj": test}, uses={"macros_test.clj": ["macros"]})
    run_test_file(rule_runner, "macros_test")
    assert not warnings_in(caplog)
    assert "org.clojure_core.specs.alpha_0.4.74.jar" in precompile(rule_runner).libraries["com.example_macros_1.0.jar"].needs


def test_debug_log_says_why_each_namespace_is_loaded_from_source(rule_runner: RuleRunner, caplog) -> None:
    """Also of those that no warning names, for an exclusion or a gap can take much more with it than one expects."""
    caplog.set_level(logging.DEBUG)
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test("[:source :source]")})
    precompile(rule_runner, exclude=("shapes.core",))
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
    write_libraries(rule_runner, libraries, tests, uses={"one_test.clj": ["one"], "two_test.clj": ["two"]})
    run_test_file(rule_runner, "one_test")
    run_test_file(rule_runner, "two_test")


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

    write_libraries(rule_runner, libraries, {"steady_test.clj": steady_test})
    alone = precompile(rule_runner)
    assert names_of(alone) == {"steady"}

    first_test = "(ns a-test (:require [clojure.test :refer [deftest is]] [first.core]))\n(deftest works (is true))\n"
    write_libraries(rule_runner, libraries, {"steady_test.clj": steady_test, "a_test.clj": first_test})
    together = precompile(rule_runner)
    assert names_of(together) == {"first", "steady"}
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
        {LOADED_FROM.replace(chr(10), " ")}
        (deftest works (is (= [:classes :right] [(loaded-from ids/answer) (ids/answer)])))
        """
    write_libraries(rule_runner, {"ids": {"ids/core.clj": dedent(core)}}, {"ids_test.clj": dedent(test)})
    run_test_file(rule_runner, "ids_test")


def test_calls_of_protocols_are_not_slow_as_libraries_are_compiled(rule_runner: RuleRunner) -> None:
    """Clojure caches what a protocol does for a class by one of these, and looks for it by the other."""
    core = """\
        (ns hashes.core (:import [clojure.lang Util]))
        (defmacro same [] (= (Util/hash String) (Util/hasheq String)))
        (defn same? [] (same))
        """
    test = f"""\
        (ns hashes-test (:require [clojure.test :refer [deftest is]] [hashes.core :as hashes]))
        {LOADED_FROM.replace(chr(10), " ")}
        (deftest works (is (= [:classes true] [(loaded-from hashes/same?) (hashes/same?)])))
        """
    write_libraries(rule_runner, {"hashes": {"hashes/core.clj": dedent(core)}}, {"hashes_test.clj": dedent(test)})
    run_test_file(rule_runner, "hashes_test")


def test_clojure_under_another_name(rule_runner: RuleRunner, caplog, monkeypatch) -> None:
    """As a fork of it has."""
    monkeypatch.setattr(precompiled_libraries, "_CLOJURE_ITSELF", set())
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test("[:classes :classes]")})
    assert names_of(precompile(rule_runner)) == {"shapes", "squares"}
    assert not warnings_in(caplog)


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
    write_libraries(rule_runner, {"writes": {"writes/core.clj": dedent(writes)}}, {"writes_test.clj": dedent(test)})
    run_test_file(rule_runner, "writes_test")
    assert not warnings_in(caplog)


_WRITES_A_CLASS = """\
(let [writer (doto (clojure.asm.ClassWriter. 0) (.visit 52 1 "ships/core/Made" nil "java/lang/Object" nil) (.visitEnd))
      content (.toByteArray writer)]
  (def made (.defineClass (clojure.lang.DynamicClassLoader. (clojure.lang.RT/baseLoader)) "ships.core.Made" content nil))
  (when *compile-files*
    (let [file (clojure.java.io/file *compile-path* "ships/core/Made.class")]
      (clojure.java.io/make-parents file)
      (clojure.java.io/copy content file))))
"""


@pytest.mark.parametrize("makes", ["(eval '(defrecord Made [x]))\n", _WRITES_A_CLASS], ids=["eval", "writes"])
def test_library_that_makes_classes_that_its_jar_lacks(rule_runner: RuleRunner, caplog, makes: str) -> None:
    """It ships classes, and makes more as it is loaded. What is compiled against those would not find them."""
    ships = {"ships/core.clj": f"(ns ships.core (:require [clojure.java.io]))\n{makes}(defn f [] 1)\n"}
    uses = "(ns uses.core (:require [ships.core]))\n(defn made [] (.getSimpleName ships.core.Made))\n"
    test = """\
        (ns uses-test (:require [clojure.test :refer [deftest is]] [ships.core :as ships] [uses.core :as uses]))
        LOADED_FROM
        (deftest works
          (is (= "Made" (uses/made)))
          (is (= [:classes :source] (map loaded-from [ships/f uses/made]))))
        """
    libraries: dict[str, dict[str, str] | bytes] = {"ships": ships, "uses": {"uses/core.clj": uses}}
    first_party = {"uses_test.clj": dedent(test).replace("LOADED_FROM", LOADED_FROM)}
    write_libraries(rule_runner, libraries, first_party)
    jar = with_classes(rule_runner, "ships", ships, but_not="Made")
    write_libraries(rule_runner, {**libraries, "ships": jar}, first_party)
    run_test_file(rule_runner, "uses_test")
    assert not warnings_in(caplog)


def test_functions_in_functions_in_functions(rule_runner: RuleRunner, caplog) -> None:
    """The name of the class of each has the numbers of all those around it, and is not to be too long for a file."""
    nested = "(fn [] " * 40 + "1" + ")" * 40
    write_libraries(
        rule_runner,
        {"deep": {"deep/core.clj": f"(ns deep.core)\n(defn f [] {nested})\n"}},
        {"deep_test.clj": "(ns deep-test (:require [deep.core]))\n"},
    )
    assert names_of(precompile(rule_runner)) == {"deep"}
    assert not warnings_in(caplog)


def test_only_what_is_required_is_compiled(rule_runner: RuleRunner, caplog) -> None:
    """A namespace that nothing requires may need a library that is not there, and that is no fault."""
    libraries = {
        "lib": {
            "lib/core.clj": "(ns lib.core)\n(defn f [] 1)\n",
            "lib/extra.clj": "(ns lib.extra (:require [not.there]))\n",
        }
    }
    lib_test = "(ns lib-test (:require [clojure.test :refer [deftest is]] [lib.core :as lib]))\n(deftest works (is (= 1 (lib/f))))\n"
    write_libraries(rule_runner, libraries, {"lib_test.clj": lib_test})
    assert names_of(precompile(rule_runner)) == {"lib"}
    assert not warnings_in(caplog)


def test_what_a_library_was_compiled_against_is_recorded(rule_runner: RuleRunner) -> None:
    write_libraries(rule_runner, SHAPES, {"shapes_test.clj": _shapes_test("[:classes :classes]")})
    precompiled = precompile(rule_runner)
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
