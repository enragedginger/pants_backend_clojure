"""Libraries that come out differently by what is there as they are compiled.

They are compiled with every library of the resolve, in a JVM of their own. A test may have fewer of
them, and load them in another order. It has to get what it would get from their source.
"""

from __future__ import annotations

import dataclasses
import io
import struct
import zipfile
from collections.abc import Iterable

import pytest
from pants.engine.fs import CreateDigest, FileContent
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure import precompiled_libraries
from pants_backend_clojure.scripts import script_namespaces
from tests.precompiled_libraries_fixtures import (
    LOADED_FROM,
    SHAPES,
    libraries_rule_runner,
    names_of,
    precompile,
    run_test_file,
    warnings_in,
    write_libraries,
)


@pytest.fixture
def rule_runner() -> RuleRunner:
    return libraries_rule_runner()


def _jar_with_java_class(name: str) -> bytes:
    """A JAR with one empty public class."""

    def text(value: str) -> bytes:
        return struct.pack(">BH", 1, len(value)) + value.encode()

    path = name.replace(".", "/")
    constants = text(path) + struct.pack(">BH", 7, 1) + text("java/lang/Object") + struct.pack(">BH", 7, 3)
    content = struct.pack(">IHHH", 0xCAFEBABE, 0, 52, 5) + constants + struct.pack(">HHHHHHH", 0x21, 2, 4, 0, 0, 0, 0)
    jar = io.BytesIO()
    with zipfile.ZipFile(jar, "w") as file:
        file.writestr(f"{path}.class", content)
    return jar.getvalue()


def _asks(there: str, *, requires: str = "") -> dict[str, str]:
    """A library with a macro that expands to the value of `there`."""
    return {"asks/core.clj": f"(ns asks.core {requires})\n(defmacro there? [] {there})\n(defn answer [] (there?))\n"}


def _test_of(name: str, answer: str, loaded_from: str, *, requires: Iterable[str] = ("asks.core",)) -> str:
    return (
        f"(ns {name} (:require [clojure.test :refer [deftest is]] {' '.join(requires)}))\n{LOADED_FROM}\n"
        f"(deftest answers (is (= {answer} (asks.core/answer))) (is (= {loaded_from} (loaded-from asks.core/answer))))\n"
    )


ANOTHER = {"another/core.clj": "(ns another.core)\n(defrecord Thing [])\n(defn f [] 1)\n"}


@pytest.mark.parametrize(
    "there",
    [
        "(some? (find-ns 'another.core))",
        "(try (some? (the-ns 'another.core)) (catch Exception _ false))",
        "(some? (resolve 'another.core/f))",
        "(try (some? (find-var 'another.core/f)) (catch Exception _ false))",
        "(try (some? (seq (ns-publics 'another.core))) (catch Exception _ false))",
        "(contains? (loaded-libs) 'another.core)",
    ],
)
def test_library_that_asks_whether_another_is_loaded(rule_runner: RuleRunner, caplog, there: str) -> None:
    write_libraries(
        rule_runner,
        {"another": ANOTHER, "asks": _asks(there)},
        {
            "without_test.clj": _test_of("without-test", "false", ":source"),
            "before_test.clj": _test_of("before-test", "true", ":source", requires=("another.core", "asks.core")),
            "after_test.clj": _test_of("after-test", "false", ":source", requires=("asks.core", "another.core")),
        },
        uses={"without_test.clj": ["asks"]},
    )
    run_test_file(rule_runner, "without_test")
    run_test_file(rule_runner, "before_test")
    run_test_file(rule_runner, "after_test")
    assert not warnings_in(caplog)


@pytest.mark.parametrize(
    "there",
    [
        "(some? (resolve 'another.core/f))",
        "(some? (resolve 'another/f))",
        "(some? (find-ns 'clojure.string))",
        "(nil? (find-ns 'no.such.library))",
        # As core.async does for each `go`.
        "(boolean (seq (all-ns)))",
    ],
)
def test_library_whose_question_has_one_answer_only_is_compiled(rule_runner: RuleRunner, there: str) -> None:
    write_libraries(
        rule_runner,
        {"another": ANOTHER, "asks": _asks(there, requires="(:require [another.core :as another])")},
        {"asks_test.clj": _test_of("asks-test", "true", ":classes")},
    )
    run_test_file(rule_runner, "asks_test")


@pytest.mark.parametrize("found", ["(Class/forName name)", "(resolve (symbol name))"])
def test_library_that_uses_a_class_of_another_if_it_is_there(rule_runner: RuleRunner, caplog, found: str) -> None:
    there = f'(let [name "another.core.Thing"] (if (try {found} (catch Exception _)) `(.getName ~(symbol name)) "none"))'
    write_libraries(
        rule_runner,
        {"another": ANOTHER, "asks": _asks(there)},
        {
            "with_test.clj": _test_of("with-test", '"another.core.Thing"', ":classes", requires=("another.core", "asks.core")),
            "without_test.clj": _test_of("without-test", '"none"', ":source"),
        },
        uses={"without_test.clj": ["asks"]},
    )
    run_test_file(rule_runner, "without_test")
    assert not warnings_in(caplog)


def test_library_with_a_case_on_classes(rule_runner: RuleRunner, caplog) -> None:
    """Their hash codes are other ones in each JVM, and `case` has them in what it compiles to."""
    library = """\
        (ns kinds.core)
        (defmacro kind-of [x & clauses]
          `(case (class ~x) ~@(mapcat (fn [[c k]] [(if (symbol? c) (resolve c) (map resolve c)) k]) (partition 2 clauses)) :other))
        (defn one [x] (kind-of x String :string Long :long))
        (defn several [x] (kind-of x (String Character) :text Long :long))
        """
    test = f"""\
        (ns kinds-test (:require [clojure.test :refer [deftest is]] [kinds.core :as kinds]))
        {LOADED_FROM}
        (deftest classes
          (is (= [:string :long :other] (map kinds/one ["a" 1 :a])))
          (is (= [:text :text :long :other] (map kinds/several ["a" \\a 1 :a])))
          (is (= :source (loaded-from kinds/one))))
        """
    write_libraries(rule_runner, {"kinds": {"kinds/core.clj": library}}, {"kinds_test.clj": test})
    run_test_file(rule_runner, "kinds_test")
    assert not warnings_in(caplog)


def test_library_with_a_case_on_anything_else_is_compiled(rule_runner: RuleRunner) -> None:
    library = """\
        (ns kinds.core)
        (defn kind [x]
          (case x 1 :int 1.5 :double 2M :decimal "a" :string \\a :char :a :keyword a/b :symbol true :boolean nil :nil
                (2 3) :either [1 [2 #{3}]] :vector {:a "b"} :map #inst "2020-01-01" :date :other))
        """
    test = f"""\
        (ns kinds-test (:require [clojure.test :refer [deftest is]] [kinds.core :as kinds]))
        {LOADED_FROM}
        (deftest constants
          (is (= [:int :double :decimal :string :char :keyword :symbol :boolean :nil :either :vector :map :date :other]
                 (map kinds/kind [1 1.5 2M "a" \\a :a 'a/b true nil 3 [1 [2 #{{3}}]] {{:a "b"}} #inst "2020-01-01" :b])))
          (is (= :classes (loaded-from kinds/kind))))
        """
    write_libraries(rule_runner, {"kinds": {"kinds/core.clj": library}}, {"kinds_test.clj": test})
    run_test_file(rule_runner, "kinds_test")


def test_library_that_asks_as_it_is_loaded_is_compiled(rule_runner: RuleRunner) -> None:
    """Such as one for logging that looks for what to log with. Its classes ask again in each test."""
    found = '(try (Class/forName "another.core.Thing") true (catch ClassNotFoundException _ false))'
    java = '(try (eval \'(.getName com.example.Backend)) (catch Exception _ "none"))'
    library = f"(ns asks.core)\n(def loaded? (some? (find-ns 'another.core)))\n(def java {java})\n(defn answer [] [loaded? {found} java])\n"
    write_libraries(
        rule_runner,
        {"another": ANOTHER, "asks": {"asks/core.clj": library}, "backend": _jar_with_java_class("com.example.Backend")},
        {
            "with_test.clj": _test_of("with-test", '[true true "com.example.Backend"]', ":classes", requires=("another.core", "asks.core")),
            "without_test.clj": _test_of("without-test", '[false false "none"]', ":classes"),
        },
        uses={"without_test.clj": ["asks"]},
    )
    run_test_file(rule_runner, "with_test")
    run_test_file(rule_runner, "without_test")


def test_library_that_expands_to_a_java_class_if_it_is_there(rule_runner: RuleRunner, caplog) -> None:
    there = '(if (try (Class/forName "com.example.Backend") (catch Exception _)) \'(.getName com.example.Backend) "none")'
    write_libraries(
        rule_runner,
        {"asks": _asks(there), "backend": _jar_with_java_class("com.example.Backend")},
        {
            "with_test.clj": _test_of("with-test", '"com.example.Backend"', ":classes"),
            "without_test.clj": _test_of("without-test", '"none"', ":source"),
        },
        uses={"without_test.clj": ["asks"]},
    )
    run_test_file(rule_runner, "with_test")
    run_test_file(rule_runner, "without_test")
    assert not warnings_in(caplog)


def test_library_that_names_a_class_and_gives_java_a_function(rule_runner: RuleRunner, caplog) -> None:
    """The name of a class is only a text here. For the function, Clojure 1.12 has an instruction that older versions do not know."""
    library = """\
        (ns asks.core)
        (defn answer []
          (let [names (java.util.ArrayList. ["another.core.Thing" "x"])]
            (.removeIf names (fn [n] (= n "x")))
            (vec names)))
        """
    write_libraries(
        rule_runner,
        {"another": ANOTHER, "asks": {"asks/core.clj": library}},
        {"asks_test.clj": _test_of("asks-test", '["another.core.Thing"]', ":classes", requires=("another.core", "asks.core"))},
    )
    run_test_file(rule_runner, "asks_test")
    assert not warnings_in(caplog)


@pytest.mark.parametrize(
    "helper",
    [
        # The JVM knows the class from the first time, and does not look for it again.
        '(defn there? [] (try (Class/forName "com.example.Backend") true (catch ClassNotFoundException _ false)))',
        '(def answered (delay (try (Class/forName "com.example.Backend") true (catch ClassNotFoundException _ false))))\n'
        "(defn there? [] @answered)",
        "(def there? (memoize (fn [] (some? (find-ns 'another.core)))))",
        # A record of another library. What the macro expands to does not name its class.
        '(def answered (delay (try (Class/forName "another.core.Thing") true (catch ClassNotFoundException _ false))))\n'
        "(defn there? [] @answered)",
    ],
)
def test_libraries_that_ask_by_way_of_another(rule_runner: RuleRunner, caplog, helper: str) -> None:
    """Only the first to ask is seen to ask."""
    asks = {
        name: {
            f"{name}/core.clj": f"(ns {name}.core (:require [helper.core :as helper]))\n(defn answer [] (helper/if-there :there :not))\n"
        }
        for name in ("first", "second")
    }
    tests = {
        f"{name}_test.clj": f"(ns {name}-test (:require [clojure.test :refer [deftest is]] [{name}.core]))\n"
        f"(deftest answers (is (= :not ({name}.core/answer))))\n"
        for name in asks
    }
    write_libraries(
        rule_runner,
        {
            "another": ANOTHER,
            "backend": _jar_with_java_class("com.example.Backend"),
            "helper": {"helper/core.clj": f"(ns helper.core)\n{helper}\n(defmacro if-there [then else] (if (there?) then else))\n"},
            **asks,
        },
        # For the namespace of `another` to be loaded before the others are compiled.
        {**tests, "all_test.clj": "(ns all-test (:require [another.core] [first.core] [second.core]))\n"},
        uses={f"{name}_test.clj": ["helper", name] for name in asks},
    )
    run_test_file(rule_runner, "first_test")
    run_test_file(rule_runner, "second_test")
    assert not warnings_in(caplog)


def test_class_of_a_library_that_always_comes_along(rule_runner: RuleRunner) -> None:
    """A helper that finds it is not one that depends on what a test has."""
    write_libraries(
        rule_runner,
        {
            "backend": _jar_with_java_class("com.example.Backend"),
            "helper": {"helper/core.clj": "(ns helper.core)\n(defmacro name-of [c] (.getName ^Class (resolve c)))\n"},
            "asks": {
                "asks/core.clj": "(ns asks.core (:require [helper.core]))\n(defn answer [] (helper.core/name-of com.example.Backend))\n"
            },
        },
        {"asks_test.clj": _test_of("asks-test", '"com.example.Backend"', ":classes")},
        depends_on={"asks": ["backend", "helper"]},
    )
    run_test_file(rule_runner, "asks_test")
    libraries = precompile(rule_runner).libraries
    assert "com.example_backend_1.0.jar" not in libraries["com.example_helper_1.0.jar"].needs


_STARTS_THREADS = {"threads/core.clj": "(ns threads.core)\n(def counter (agent 0))\n(send-off counter inc)\n(defn f [] 1)\n"}


@pytest.mark.parametrize("use", ["(instance? Rec r)", "(try (if (instance? Rec r) true :no) (catch Throwable _ :unknown))"])
def test_library_that_imports_a_record_it_does_not_require(rule_runner: RuleRunner, use: str) -> None:
    """The test has the library of the record from source, for that was compiled against a JAR that the test lacks. Classes
    of the one that imports it would not see that record."""
    other = (
        '(ns another.core)\n(defmacro fast? [] (try (Class/forName "com.example.Backend") true (catch ClassNotFoundException _ false)))\n'
        "(defn fast [] (fast?))\n(defrecord Rec [a])\n"
    )
    libraries: dict[str, dict[str, str] | bytes] = {
        "another": {"another/core.clj": other},
        "backend": _jar_with_java_class("com.example.Backend"),
        "user": {"user/core.clj": f"(ns user.core (:import (another.core Rec)))\n(defn x [r] {use})\n"},
    }
    test = (
        "(ns a-test (:require [clojure.test :refer [deftest is]] [another.core :as a] [user.core :as u]))\n"
        "(deftest works (is (= true (u/x (a/->Rec 1)))))\n"
    )
    write_libraries(rule_runner, libraries, {"a_test.clj": test}, uses={"a_test.clj": ["another", "user"]})
    run_test_file(rule_runner, "a_test")


def test_library_that_uses_an_interface_whose_name_does_not_say_who_made_it(rule_runner: RuleRunner) -> None:
    libraries = {
        "another": {"another/core.clj": "(ns another.core)\n(gen-interface :name made.up.Face)\n"},
        "user": {"user/core.clj": "(ns user.core)\n(defn x [r] (instance? made.up.Face r))\n"},
        "requires": {"requires/core.clj": "(ns requires.core (:require [another.core]))\n(defn x [r] (instance? made.up.Face r))\n"},
    }
    write_libraries(rule_runner, libraries, {"a_test.clj": "(ns a-test (:require [another.core] [user.core] [requires.core]))\n"})
    assert names_of(precompile(rule_runner)) == {"another", "requires"}


def test_library_that_takes_the_class_loader_away(rule_runner: RuleRunner, caplog) -> None:
    takes = "(ns takes.core)\n(.setContextClassLoader (Thread/currentThread) nil)\n(defn f [] 1)\n"
    libraries = {"takes": {"takes/core.clj": takes}, "threads": _STARTS_THREADS, **SHAPES}
    requires = " ".join(f"[{name}.core]" for name in libraries)
    test = f"(ns uses-test (:require [clojure.test :refer [deftest is]] {requires}))\n(deftest a (is true))\n"
    write_libraries(rule_runner, libraries, {"uses_test.clj": test})
    assert names_of(precompile(rule_runner)) == set(libraries)
    assert not warnings_in(caplog)


def test_script_that_fails_ends_although_a_library_has_started_threads(rule_runner: RuleRunner, caplog, monkeypatch) -> None:
    def failing_script(directory: str) -> CreateDigest:
        last_step = b'(write-jar (io/file out-dir "classes.jar")'
        files = [file for file in script_namespaces(directory) if isinstance(file, FileContent)]
        assert sum(file.content.count(last_step) for file in files) == 1
        failing = b'(throw (IllegalStateException. "as a test")) ' + last_step
        return CreateDigest(dataclasses.replace(file, content=file.content.replace(last_step, failing)) for file in files)

    monkeypatch.setattr(precompiled_libraries, "script_namespaces", failing_script)
    monkeypatch.setattr(precompiled_libraries, "_TIMEOUT_SECONDS", 90)
    test = "(ns uses-test (:require [clojure.test :refer [deftest is]] [threads.core]))\n(deftest a (is true))\n"
    write_libraries(rule_runner, {"threads": _STARTS_THREADS}, {"uses_test.clj": test})
    assert not names_of(precompile(rule_runner))
    [warning] = warnings_in(caplog)
    assert "exit code 1)" in warning
    assert "java.lang.IllegalStateException: as a test" in warning
