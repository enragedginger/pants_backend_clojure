"""End-to-end tests for the main class of a compiled deploy jar.

The jar's `Main-Class` is the class that the main namespace's `:gen-class` generates. Which
class that is, and whether it can be started, is read from the namespace's source by the
Clojure reader after compiling, so what counts is what Clojure sees: not comments, not text
that looks like a `:gen-class`.
"""

from __future__ import annotations

import logging
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.engine.fs import Digest, MergeDigests
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import QueryRule
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess
from pants.jvm.resolve.coursier_fetch import ToolClasspath
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.scripts import read_script
from pants_backend_clojure.subsystems.tools_build import ToolsBuildClasspathRequest
from pants_backend_clojure.tools_build_uberjar import BUILD_SETTINGS_FILE, SCRIPT_ERROR, SCRIPT_WARNING, build_settings, script_messages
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
    return deploy_jar_rule_runner(extra_rules=[QueryRule(ToolClasspath, [ToolsBuildClasspathRequest])])


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


def _package(rule_runner: RuleRunner, core: str, *, file: str = "core.clj", more: dict[str, str] | None = None) -> BuiltPackage:
    """Package `src/myapp:jar`, whose main namespace `myapp.core` has the source `core`."""
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/myapp/BUILD": dedent(
                """\
                clojure_sources(name="lib")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":lib"])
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
    """What such a form says cannot be read, but the class it made is there to see."""
    built = _package(
        rule_runner,
        dedent(
            """\
            (ns myapp.core)

            (when true
              (gen-class :name myapp.core :impl-ns myapp.core :main true))

            (defn -main [& args]
              (println "started by a nested gen-class"))
            """
        ),
    )

    assert _main_class(rule_runner, built) == "myapp.core"
    assert _java_jar(rule_runner, built) == "started by a nested gen-class"


# What the build script reads out of a source file: the classes it generates (name, whether
# with a main method, the prefix, the implementing namespace), then whether `-main` occurs.
_READ_FROM_SOURCE = {
    "(ns a.b (:gen-class))": "a.b main=true prefix=- impl=a.b | false",
    "(ns my-app.core (:gen-class))": "my_app.core main=true prefix=- impl=my-app.core | false",
    '(ns ^:x a.b "doc" {:added "1"} (:require [clojure.string]) (:gen-class :name c.D))': "c.D main=true prefix=- impl=a.b | false",
    '(ns a.b (:gen-class :name ^{:doc "d"} c.D :implements [java.io.Serializable]))': "c.D main=true prefix=- impl=a.b | false",
    '(ns a.b (:gen-class :name "c.Str"))': "c.Str main=true prefix=- impl=a.b | false",
    # gen-class takes its options in pairs, and a later one replaces an earlier.
    "(ns a.b (:gen-class :name c.First :name c.Second))": "c.Second main=true prefix=- impl=a.b | false",
    "(ns a.b (:gen-class :name))": "a.b main=true prefix=- impl=a.b | false",
    # ns acts on the first :gen-class clause only.
    "(ns a.b (:gen-class :name c.First) (:gen-class :name c.Second))": "c.First main=true prefix=- impl=a.b | false",
    "(ns a.b (:gen-class :main false))": "a.b main=false prefix=- impl=a.b | false",
    '(ns a.b (:gen-class :prefix "x-" :impl-ns other.ns))': "a.b main=true prefix=x- impl=other.ns | false",
    # Outside ns, gen-class makes no main method unless asked. It too looks in the current namespace.
    "(ns a.b) (gen-class :name c.D :main true) (clojure.core/gen-class :name c.E)": (
        "c.D main=true prefix=- impl=a.b; c.E main=false prefix=- impl=a.b | false"
    ),
    "(ns a.b (:gen-class)) (gen-class :name c.D)": "a.b main=true prefix=- impl=a.b; c.D main=false prefix=- impl=a.b | false",
    "(ns a.b) (gen-class :name c.D :impl-ns x.y) (gen-class :extends java.lang.Object)": "c.D main=false prefix=- impl=x.y | false",
    # What Clojure does not see.
    "(ns a.b #_(:gen-class))": " | false",
    "(ns a.b) (comment (ns c.d (:gen-class)) (defn -main []))": " | false",
    "(ns a.b) ;; (:gen-class) -main": " | false",
    '(ns a.b) "(ns a.b (:gen-class)) -main"': " | false",
    "(ns a.b) (when true (gen-class :name c.D))": " | false",
    "(ns a.b #?(:clj (:gen-class :name c.Jvm) :cljs (:require [x.y])))": "c.Jvm main=true prefix=- impl=a.b | false",
    # Where `-main` counts as there.
    "(ns a.b (:gen-class)) (defn -main [& args])": "a.b main=true prefix=- impl=a.b | true",
    "(ns a.b (:gen-class)) (def -main (partial println 1))": "a.b main=true prefix=- impl=a.b | true",
    "(ns a.b (:gen-class)) (def handlers {:start [#{-main}]})": "a.b main=true prefix=- impl=a.b | true",
    "(ns a.b (:gen-class)) (defn main [& args]) (defn -main-helper [])": "a.b main=true prefix=- impl=a.b | false",
    # A form this reader will not read (Clojure itself does) ends the reading, and that is known.
    "(ns a.b (:gen-class)) (def x #=(+ 1 2)) (defn -main [])": "a.b main=true prefix=- impl=a.b | false | not all read",
}


def test_what_the_build_script_reads_from_a_source_file(rule_runner: RuleRunner) -> None:
    """The reading itself, case by case, in one JVM: the script's own functions run on small files.

    The tests above each build a jar to show one outcome from end to end. This one covers how
    `ns` and `gen-class` forms are read, which is where the outcomes are decided.
    """
    cases = list(_READ_FROM_SOURCE)
    functions, entry_point, _ = read_script("build.clj").decode().rpartition("(uberjar nil)")
    assert entry_point, "the build script no longer ends by calling (uberjar nil)"
    driver = functions + dedent(
        """
        (doseq [file (sort-by #(.getName %) (.listFiles (io/file "cases")))]
          (let [[forms all-read?] (read-all-forms file)
                classes (for [c (gen-classes forms)]
                          (str (:name c) " main=" (boolean (:main c)) " prefix=" (:prefix c) " impl=" (:impl-ns c)))]
            (println (str "CASE " (.getName file) " " (str/join "; " classes) " | " (mentions? forms '-main)
                          (when-not all-read? " | not all read")))))
        (System/exit 0)
        """
    )
    files = rule_runner.make_snapshot(
        {
            "driver.clj": driver,
            BUILD_SETTINGS_FILE: build_settings(main_ns="driver", java_cmd="java"),
            **{f"cases/{index:02d}.cljc": source for index, source in enumerate(cases)},
        }
    )
    tools = rule_runner.request(ToolClasspath, [ToolsBuildClasspathRequest()])
    jdk = rule_runner.request(JdkEnvironment, [JdkRequest.SOURCE_DEFAULT])
    process = rule_runner.request(
        Process,
        [
            JvmProcess(
                jdk=jdk,
                classpath_entries=tools.classpath_entries("__toolcp"),
                argv=["clojure.main", "driver.clj"],
                input_digest=rule_runner.request(Digest, [MergeDigests([files.digest])]),
                extra_immutable_input_digests={"__toolcp": tools.digest},
                description="Run the build script's reading functions",
                use_nailgun=False,
            )
        ],
    )
    result = rule_runner.request(FallibleProcessResult, [process])
    assert result.exit_code == 0, result.stderr.decode() + result.stdout.decode()

    read = {}
    for line in result.stdout.decode().splitlines():
        if line.startswith("CASE "):
            name, _, rest = line.removeprefix("CASE ").partition(" ")
            read[cases[int(name.removesuffix(".cljc"))]] = rest
    assert read == _READ_FROM_SOURCE


def test_script_messages_are_read_back_as_the_script_wrote_them() -> None:
    """A message leaves the build script as one marked line holding a Clojure string."""
    stdout = "\n".join(
        [
            "Compiling myapp.core...",
            SCRIPT_WARNING + '"The namespace `a.b` has \\"quotes\\" and\\na second line."',
            "PANTS-CLOJURE-WARNING is mentioned here, but this is not a marked line",
            SCRIPT_WARNING + '"Another one."',
            SCRIPT_ERROR + '"It stopped: C:\\\\path"',
            SCRIPT_ERROR + "not a string at all",
        ]
    )

    assert script_messages(stdout, SCRIPT_WARNING) == ['The namespace `a.b` has "quotes" and\na second line.', "Another one."]
    assert script_messages(stdout, SCRIPT_ERROR) == ["It stopped: C:\\path", "not a string at all"]
