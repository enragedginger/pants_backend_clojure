"""Tests of libraries that classes cannot stand for: those that define something twice, or change each other.

Apart from `test_precompiled_libraries.py`, for together they take longer than a test file has in CI.
"""

from __future__ import annotations

from collections.abc import Mapping
from textwrap import dedent

import pytest
from pants.testutil.rule_runner import RuleRunner
from tests.precompiled_libraries_fixtures import (
    LOADED_FROM,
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
    write_libraries(rule_runner, libraries, {"once_test.clj": dedent(test)})
    assert names_of(precompile(rule_runner)) == {"fine"}
    assert not warnings_in(caplog)
    run_test_file(rule_runner, "once_test")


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
    write_libraries(rule_runner, {"names": library}, {"names_test.clj": dedent(test)})
    run_test_file(rule_runner, "names_test")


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
    write_libraries(rule_runner, libraries, tests)


@pytest.mark.parametrize("patch", ["patch.core", "orig", "orig.core.more"])
@pytest.mark.parametrize("jars", [("both", "both"), ("a", "b"), ("b", "a")])
def test_library_that_changes_another(rule_runner: RuleRunner, caplog, patch: str, jars: tuple[str, str]) -> None:
    libraries: dict[str, dict[str, str]] = {"user": {"user/of/orig.clj": _USER}, **{jar: {} for jar in jars}}
    libraries[jars[0]]["orig/core.clj"] = _ORIGINAL
    libraries[jars[1]][f"{patch.replace('.', '/')}.clj"] = _PATCH.replace("patch.core", patch)
    _write_patched(rule_runner, libraries, patch)
    run_test_file(rule_runner, "orig_test")
    run_test_file(rule_runner, "patch_test")
    assert not warnings_in(caplog)


@pytest.mark.parametrize("same_jar", [True, False])
def test_library_that_changes_another_with_classes_in_its_jar(rule_runner: RuleRunner, caplog, same_jar: bool) -> None:
    orig = {"orig/core.clj": _ORIGINAL}
    write_libraries(rule_runner, {"orig": orig}, {"a_test.clj": "(ns a-test (:require [orig.core]))\n"})
    patch = {"patch/core.clj": _PATCH}
    jar = with_classes(rule_runner, "orig", {**orig, **(patch if same_jar else {})})
    _write_patched(rule_runner, {"orig": jar, "user": {"user/of/orig.clj": _USER}, **({} if same_jar else {"patch": patch})})
    run_test_file(rule_runner, "orig_test")
    run_test_file(rule_runner, "patch_test")
    assert not warnings_in(caplog)


def test_library_that_defines_a_record_of_another_anew(rule_runner: RuleRunner, caplog) -> None:
    """The JAR has the class of the first one, and code that was compiled against that would use it."""
    orig = {"orig/core.clj": "(ns orig.core)\n(defrecord Rec [a])\n"}
    write_libraries(rule_runner, {"orig": orig}, {"a_test.clj": "(ns a-test (:require [orig.core]))\n"})
    libraries: dict[str, dict[str, str] | bytes] = {
        "orig": with_classes(rule_runner, "orig", orig),
        "patch": {"patch/core.clj": "(ns patch.core (:require [orig.core]))\n(in-ns 'orig.core)\n(defrecord Rec [b])\n"},
        "user": {"user/core.clj": "(ns user.core (:require [orig.core]) (:import (orig.core Rec)))\n(defn fields [] (keys (Rec. 1)))\n"},
    }
    test = (
        "(ns {}-test (:require [clojure.test :refer [deftest is]] {}[user.core :as user]))\n(deftest works (is (= [{}] (user/fields))))\n"
    )
    tests = {"orig_test.clj": test.format("orig", "", ":a"), "patch_test.clj": test.format("patch", "[patch.core] ", ":b")}
    write_libraries(rule_runner, libraries, tests)
    run_test_file(rule_runner, "orig_test")
    run_test_file(rule_runner, "patch_test")
    assert not warnings_in(caplog)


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
        "broken": macro + THROWS_WHEN_COMPILED,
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
        {LOADED_FROM.replace(chr(10), " ")}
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
    write_libraries(rule_runner, libraries, tests)
    exclude = "--clojure-test-runner-precompile-exclude=excluded.z-patch"
    run_test_file(rule_runner, "orig_test", exclude)
    run_test_file(rule_runner, "patch_test", exclude)
    run_test_file(rule_runner, "function_test", exclude)
    [warning] = set(warnings_in(caplog))
    assert "broken.a_patch: java.lang.Exception: not ahead of time" in warning
    assert "broken.orig" not in warning


def test_library_that_two_others_change_and_that_cannot_be_compiled(rule_runner: RuleRunner, caplog) -> None:
    """It stays as source for both reasons, and the warning is still there."""
    libraries = {
        "orig": {"orig/core.clj": THROWS_WHEN_COMPILED.join(["(ns orig.core)\n", "(defn f [] :original)\n"])},
        **{
            name: {f"{name}/core.clj": f"(ns {name}.core (:require [orig.core]))\n(in-ns 'orig.core)\n(defn f [] :{name})\n"}
            for name in "ab"
        },
    }
    write_libraries(rule_runner, libraries, {"ab_test.clj": "(ns ab-test (:require [a.core] [b.core] [orig.core]))\n"})
    assert names_of(precompile(rule_runner)) == set()
    [warning] = set(warnings_in(caplog))
    assert "orig.core: java.lang.Exception: not ahead of time" in warning


def test_library_that_defines_a_function_twice(rule_runner: RuleRunner, caplog) -> None:
    library = "(ns twice.core)\n(defn f [] 1)\n(def first-f f)\n(def before (f))\n(defn f [] 2)\n"
    test = """\
        (ns twice-test (:require [clojure.test :refer [deftest is]] [twice.core :as twice]))
        (deftest works (is (= [1 1 2] [twice/before (twice/first-f) (twice/f)])))
        """
    write_libraries(rule_runner, {"twice": {"twice/core.clj": library}}, {"twice_test.clj": dedent(test)})
    run_test_file(rule_runner, "twice_test")
    assert not warnings_in(caplog)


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
        {LOADED_FROM.replace(chr(10), " ")}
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
    write_libraries(rule_runner, libraries, {name: dedent(test) for name, test in tests.items()}, uses={"bb_test.clj": ["bb"]})
    for name in tests:
        run_test_file(rule_runner, name.removesuffix(".clj"))
    # Not `cc`, which only requires one that does.
    assert precompile(rule_runner).turn_assertions_off == ("com.example_aa_1.0.jar", "com.example_dd_1.0.jar")
    assert not warnings_in(caplog)
