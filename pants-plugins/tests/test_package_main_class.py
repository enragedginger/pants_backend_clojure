"""End-to-end tests for the main class of a compiled deploy jar.

The jar's `Main-Class` is the class that the main namespace's `:gen-class` generates. Which
class that is, and whether it can be started, comes from Clojure as it compiles the namespace.
"""

from __future__ import annotations

import logging
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.engine.internals.scheduler import ExecutionError
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.deploy_jar import SCRIPT_ERROR, SCRIPT_WARNING, script_messages
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    built_jar_entries,
    deploy_jar_rule_runner,
    jar_path,
    open_built_jar,
    package_deploy_jar,
    run_built_jar,
)

_JAR = Address("src/myapp", target_name="jar")


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


def _package(
    rule_runner: RuleRunner, core: str, *, file: str = "core.clj", main: str = "myapp.core", more: dict[str, str] | None = None
) -> BuiltPackage:
    """Package `src/myapp:jar`, whose main namespace `main` has the source `core`."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_sources(name="lib")
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":lib"])
                """
            ),
            f"src/myapp/{file}": core,
            **(more or {}),
        }
    )
    return package_deploy_jar(rule_runner, _JAR)


def _main_class(rule_runner: RuleRunner, built: BuiltPackage) -> str:
    with open_built_jar(rule_runner, built) as jar:
        manifest = jar.read("META-INF/MANIFEST.MF").decode()
    [line] = [line for line in manifest.splitlines() if line.startswith("Main-Class: ")]
    return line.removeprefix("Main-Class: ")


def _java_jar(rule_runner: RuleRunner, built: BuiltPackage) -> str:
    """What `java -jar <the jar>` prints."""
    result = run_built_jar(rule_runner, built, ["-jar", jar_path(built)])
    assert result.exit_code == 0, result.stderr.decode()
    return result.stdout.decode().strip()


def _error(rule_runner: RuleRunner, core: str, **kwargs) -> str:
    with pytest.raises(ExecutionError) as raised:
        _package(rule_runner, core, **kwargs)
    return str(raised.value.wrapped_exceptions[0])


@pytest.mark.parametrize("metadata", ["^:no-doc", '^{:author "someone"}'], ids=["keyword", "map"])
def test_metadata_on_the_ns_form_is_no_obstacle(rule_runner: RuleRunner, metadata: str) -> None:
    built = _package(
        rule_runner,
        dedent(
            f"""\
            (ns {metadata} myapp.core
              "The application."
              (:gen-class))

            (defn -main [& args]
              (println "started"))
            """
        ),
    )

    assert _main_class(rule_runner, built) == "myapp.core"
    assert _java_jar(rule_runner, built) == "started"


@pytest.mark.parametrize(
    "decoy",
    [";; TODO (:gen-class)", "(comment (ns other (:gen-class)))", '"(ns myapp.core (:gen-class))"'],
    ids=["line_comment", "comment_form", "string"],
)
def test_gen_class_that_clojure_does_not_see_does_not_count(rule_runner: RuleRunner, decoy: str) -> None:
    """Text that looks like a `:gen-class` is not one, and the jar would have nothing to start."""
    message = _error(
        rule_runner,
        dedent(
            f"""\
            (ns myapp.core)

            {decoy}

            (defn -main [& args]
              (println "started"))
            """
        ),
    )

    assert "`myapp.core` has no `:gen-class`" in message
    assert 'main="clojure.main"' in message


def test_name_with_metadata_is_the_main_class(rule_runner: RuleRunner) -> None:
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class
                :implements [java.io.Serializable]
                :name ^{:doc "The entry point."} com.example.Main))

            (defn -main [& args]
              (println "started"))
            """
        ),
    )

    assert _main_class(rule_runner, built) == "com.example.Main"
    assert "com/example/Main.class" in built_jar_entries(rule_runner, built)
    assert _java_jar(rule_runner, built) == "started"


def test_gen_class_name_in_a_comment_is_ignored(rule_runner: RuleRunner) -> None:
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class))

            (defn -main [& args]
              (println "started"))

            (comment
              (:gen-class :name com.other.Thing))
            ;; (:gen-class :name com.other.Commented)
            """
        ),
    )

    assert _main_class(rule_runner, built) == "myapp.core"
    assert _java_jar(rule_runner, built) == "started"


def test_gen_class_without_a_main_function_fails_when_packaging(rule_runner: RuleRunner) -> None:
    """Such a jar starts and stops with "myapp.core/-main not defined". Better to hear it now."""
    message = _error(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class))

            (defn main [& args]
              (println "started"))
            """
        ),
    )

    assert "`myapp.core` has `:gen-class` but does not define `-main`" in message
    assert "(defn -main" in message


def test_class_used_through_an_interface_packages_with_a_warning(rule_runner: RuleRunner, caplog) -> None:
    """A handler class for a platform to call (an AWS Lambda, say) has no `-main` and needs none."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class
                :name myapp.Handler
                :implements [java.util.concurrent.Callable]))

            (defn -call [this]
              "handled")
            """
        ),
    )

    assert "myapp/Handler.class" in built_jar_entries(rule_runner, built)
    assert _main_class(rule_runner, built) == "myapp.Handler"
    [warning] = [w for w in _warnings(caplog) if "-main" in w]
    assert "`myapp.core`" in warning
    assert ":main false" in warning


def test_main_false_says_the_class_is_not_started_and_nothing_is_warned(rule_runner: RuleRunner, caplog) -> None:
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class
                :name myapp.Handler
                :implements [java.util.concurrent.Callable]
                :main false))

            (defn -call [this]
              "handled")
            """
        ),
    )

    assert "myapp/Handler.class" in built_jar_entries(rule_runner, built)
    assert _warnings(caplog) == []


def test_prefix_changes_the_name_of_the_main_function(rule_runner: RuleRunner) -> None:
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class :prefix "app-"))

            (defn app-main [& args]
              (println "started with a prefix"))
            """
        ),
    )

    assert _java_jar(rule_runner, built) == "started with a prefix"


def test_prefix_without_its_main_function_fails_and_names_it(rule_runner: RuleRunner) -> None:
    message = _error(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class :prefix "app-"))

            (defn -main [& args]
              (println "started"))
            """
        ),
    )

    assert "does not define `app-main`" in message


def test_main_function_that_is_not_a_defn_counts(rule_runner: RuleRunner) -> None:
    """`(def -main ...)` compiles no class called `-main`; the source says it is there."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class))

            (defn run [greeting & args]
              (println greeting))

            (def -main (partial run "started by a partial"))
            """
        ),
    )

    assert _java_jar(rule_runner, built) == "started by a partial"


def test_top_level_gen_class_form_is_the_main_class(rule_runner: RuleRunner) -> None:
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core)

            (gen-class :name myapp.Launcher :main true)

            (defn -main [& args]
              (println "started by a top-level gen-class"))
            """
        ),
    )

    assert _main_class(rule_runner, built) == "myapp.Launcher"
    assert _java_jar(rule_runner, built) == "started by a top-level gen-class"


def test_gen_class_in_a_reader_conditional_of_a_cljc_file(rule_runner: RuleRunner) -> None:
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              #?(:clj (:gen-class :name myapp.Jvm)
                 :cljs (:require [cljs.nodejs :as node])))

            (defn -main [& args]
              (println "started from cljc"))
            """
        ),
        file="core.cljc",
    )

    assert _main_class(rule_runner, built) == "myapp.Jvm"
    assert _java_jar(rule_runner, built) == "started from cljc"


def test_source_that_does_not_compile_fails_with_the_compilers_message(rule_runner: RuleRunner) -> None:
    """Nothing is said about `:gen-class` when the real trouble is the code."""
    message = _error(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class))

            (defn -main [& args]
              (println (undefined-function "x")))
            """
        ),
    )

    assert "undefined-function" in message
    assert "has no `:gen-class`" not in message
    assert "does not define" not in message


def test_gen_class_with_a_constructor_state_and_a_declared_method(rule_runner: RuleRunner, caplog) -> None:
    """The fuller options of `:gen-class` compile and package, and the class has what they declare."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class
                :name myapp.Counter
                :init init
                :state state
                :constructors {[long] []}
                :methods [[total [] long]]))

            (defn -init [start]
              [[] (atom start)])

            (defn -total [this]
              @(.state this))

            (defn -main [& args]
              ;; By reflection: the class is being made by this very namespace's compilation.
              (let [counter (clojure.lang.Reflector/invokeConstructor (Class/forName "myapp.Counter") (object-array [41]))]
                (println "total:" (clojure.lang.Reflector/invokeInstanceMethod counter "total" (object-array 0)))))
            """
        ),
    )

    assert _main_class(rule_runner, built) == "myapp.Counter"
    assert _java_jar(rule_runner, built) == "total: 41"
    assert _warnings(caplog) == []


def test_class_of_a_namespace_with_a_dash_has_an_underscore(rule_runner: RuleRunner) -> None:
    """The namespace `myapp.my-core` makes the class `myapp.my_core`. The JVM finds no other."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.my-core
              (:gen-class))

            (defn -main [& args]
              (println "started under an underscore"))
            """
        ),
        file="my_core.clj",
        main="myapp.my-core",
    )

    assert "myapp/my_core.class" in built_jar_entries(rule_runner, built)
    assert _main_class(rule_runner, built) == "myapp.my_core"
    assert _java_jar(rule_runner, built) == "started under an underscore"


def test_class_name_with_a_dash_is_the_main_class_as_written(rule_runner: RuleRunner) -> None:
    """`:name my-app.Main` makes `my-app/Main.class`, and the JVM starts a class of that name.

    Only the default name, taken from the namespace, has its dashes turned into underscores.
    """
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:gen-class :name my-app.Main))

            (defn -main [& args]
              (println "started under a dashed name"))
            """
        ),
    )

    assert "my-app/Main.class" in built_jar_entries(rule_runner, built)
    assert _main_class(rule_runner, built) == "my-app.Main"
    assert _java_jar(rule_runner, built) == "started under a dashed name"


def test_main_function_made_by_a_macro_counts(rule_runner: RuleRunner) -> None:
    """The name `-main` is nowhere in the main namespace's source. The class compiled for the function is."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core
              (:require [myapp.macros :refer [defentry]])
              (:gen-class))

            (defentry
              (println "started by a macro"))
            """
        ),
        more={
            "src/myapp/macros.clj": dedent(
                """\
                (ns myapp.macros)

                (defmacro defentry [& body]
                  `(defn ~'-main [& args#] ~@body))
                """
            )
        },
    )

    assert _java_jar(rule_runner, built) == "started by a macro"


def test_top_level_gen_class_looks_for_the_main_function_in_its_own_namespace(rule_runner: RuleRunner) -> None:
    """Without `:impl-ns`, the functions of a `(gen-class ...)` form are those of the namespace it is in."""
    message = _error(
        rule_runner,
        dedent(
            """\
            (ns myapp.core)

            (gen-class :name myapp.Launcher :main true)

            (defn main [& args]
              (println "started"))
            """
        ),
    )

    assert "`myapp.core` has `:gen-class` but does not define `-main`" in message
    assert "`myapp.Launcher`" in message


def test_top_level_gen_class_that_asks_for_no_main_method_is_warned_about(rule_runner: RuleRunner, caplog) -> None:
    """Outside `ns`, `gen-class` makes a `main` method only for `:main true`. Easy to leave out."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core)

            (gen-class :name myapp.Launcher)

            (defn -main [& args]
              (println "never called"))
            """
        ),
    )

    assert _main_class(rule_runner, built) == "myapp.Launcher"
    [warning] = _warnings(caplog)
    assert "does not say `:main true`" in warning
    assert "`myapp.core`" in warning


def test_gen_class_inside_another_form_is_not_mistaken_for_none(rule_runner: RuleRunner) -> None:
    """The form is seen as it is compiled, wherever it is, and so is the name that it gives the class."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core)

            (when true
              (gen-class :name myapp.Nested :impl-ns myapp.core :main true))

            (defn -main [& args]
              (println "started by a nested gen-class"))
            """
        ),
    )

    assert _main_class(rule_runner, built) == "myapp.Nested"
    assert _java_jar(rule_runner, built) == "started by a nested gen-class"


def test_implementing_namespace_that_cannot_be_loaded(rule_runner: RuleRunner) -> None:
    message = _error(rule_runner, "(ns myapp.core (:gen-class :impl-ns myapp.absent))\n")
    assert "`:gen-class` names `myapp.absent` as its `:impl-ns`, and that namespace cannot be loaded" in message
    assert "Could not locate myapp/absent" in message

    broken = {"src/myapp/broken.clj": "(ns myapp.broken)\n\n(undefined-function)\n"}
    message = _error(rule_runner, "(ns myapp.core (:gen-class :impl-ns myapp.broken))\n", more=broken)
    assert "that namespace cannot be loaded" in message
    assert "(myapp/broken.clj:3:" in message


def test_main_function_that_is_only_declared_does_not_count(rule_runner: RuleRunner) -> None:
    assert "does not define `-main`" in _error(rule_runner, "(ns myapp.core (:gen-class))\n\n(declare -main)\n(def handlers [#'-main])\n")


def test_deploy_jar_that_leads_to_no_clojure_code_fails(rule_runner: RuleRunner) -> None:
    """The namespace in `main` is not a dependency: that has to be said."""
    message = _error(
        rule_runner, "(ns myapp.core (:gen-class))\n", more={"src/myapp/BUILD": 'clojure_deploy_jar(name="jar", main="myapp.core")\n'}
    )

    assert "No Clojure source files found for deploy jar at src/myapp:jar" in message


def test_script_messages_are_read_back_as_the_script_wrote_them() -> None:
    """A message leaves the build script as one marked line holding a Clojure string."""
    stdout = "\n".join(
        [
            "no new line",
            SCRIPT_WARNING + '"The namespace `a.b` has \\"quotes\\" and\\na second line."',
            "PANTS-CLOJURE-WARNING is mentioned here, but this is not a marked line",
            SCRIPT_WARNING + '"Another one."',
            SCRIPT_ERROR + '"It stopped: C:\\\\path"',
            SCRIPT_ERROR + "not a string at all",
        ]
    )

    assert script_messages(stdout, SCRIPT_WARNING) == ['The namespace `a.b` has "quotes" and\na second line.', "Another one."]
    assert script_messages(stdout, SCRIPT_ERROR) == ["It stopped: C:\\path", "not a string at all"]
