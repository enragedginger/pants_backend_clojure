"""End-to-end tests for the process that makes a deploy jar: its JVM, how long it may take, and where the jar ends up."""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    local_jar_artifacts,
    open_built_jar,
    package_deploy_jar,
    run_built_jar,
    set_deploy_jar_options,
)

_JAR = Address("src/myapp", target_name="jar")
_HELLO = dedent(
    """\
    (ns myapp.core
      (:gen-class))

    (defn -main [& args]
      (println "started"))
    """
)


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


def _write(
    rule_runner: RuleRunner,
    core: str,
    deploy_jar_fields: str = 'main="myapp.core"',
    libraries: dict[str, dict[str, str] | bytes] | None = None,
) -> None:
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            **local_jar_artifacts(
                libraries or {},
                resolve="java17",
                directory="3rdparty/local",
                lockfile="locks/jvm/java17.lock.jsonc",
                extra_lockfile=CLOJURE_LOCKFILE,
            ),
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_sources(name="lib", dependencies={[f"3rdparty/local:{name}" for name in libraries or {}]!r})
                clojure_deploy_jar(name="jar", dependencies=[":lib"], {deploy_jar_fields})
                """
            ),
            "src/myapp/core.clj": core,
        }
    )


def _error(rule_runner: RuleRunner) -> str:
    with pytest.raises(ExecutionError) as raised:
        package_deploy_jar(rule_runner, _JAR)
    return str(raised.value.wrapped_exceptions[0])


def test_failed_compile_says_what_the_compiler_says(rule_runner: RuleRunner) -> None:
    _write(rule_runner, "(ns myapp.core (:gen-class))\n\n(defn -main [& args] (undefined-function))\n")

    message = _error(rule_runner)

    assert "Unable to resolve symbol: undefined-function" in message
    assert "(myapp/core.clj:3:" in message


_LOOKS_AT_ITS_JVM = dedent(
    """\
    (ns myapp.core
      (:gen-class))

    (when *compile-files*
      (let [megabytes (quot (.maxMemory (Runtime/getRuntime)) 1048576)
            seen [(System/getProperty "for.every.jvm") (System/getProperty "for.this.jvm") (< 200 megabytes 400)]]
        (when (not= ["yes" "yes" true] seen)
          (throw (ex-info (str "the JVM has " seen " and " megabytes " MB") {})))))

    (defn -main [& args]
      (println "started"))
    """
)


def test_jvm_options_are_those_of_the_jvm_that_compiles(rule_runner: RuleRunner) -> None:
    """It gets `[jvm].global_options`, as every JVM does, and `[clojure-package].jvm_options`, where `-Xmx` sets its heap."""
    _write(rule_runner, _LOOKS_AT_ITS_JVM)
    set_deploy_jar_options(
        rule_runner,
        ["--jvm-global-options=['-Dfor.every.jvm=yes']", "--clojure-package-jvm-options=['-Dfor.this.jvm=yes', '-Xmx300m']"],
    )

    assert package_deploy_jar(rule_runner, _JAR).artifacts[0].relpath == "src.myapp/jar.jar"


def test_jvm_options_are_not_there_unless_set(rule_runner: RuleRunner) -> None:
    """The same namespace, compiled with nothing set, finds none of it: so the test above tests something."""
    _write(rule_runner, _LOOKS_AT_ITS_JVM)

    assert "the JVM has [nil nil false]" in _error(rule_runner)


def test_code_that_is_compiled_cannot_spoil_the_jar(rule_runner: RuleRunner, caplog: pytest.LogCaptureFixture) -> None:
    """It runs in the JVM that writes the jar. This prints without ending the line, starts a thread, and changes the time zone,
    how much is printed, and where to."""
    _write(
        rule_runner,
        """\
(ns myapp.core (:gen-class :extends java.lang.Object :implements [java.io.Serializable]))

(print "no new line")
(.start (Thread. #(Thread/sleep 600000)))
(java.util.TimeZone/setDefault (java.util.TimeZone/getTimeZone "Asia/Tokyo"))
(set! *print-length* 1)
(alter-var-root #'*out* (constantly (java.io.StringWriter.)))
""",
        'main="myapp.core"',
        {name: {"data_readers.clj": f"{{my/{name} my.{name}/read-it}}\n"} for name in ("one", "two")},
    )
    set_deploy_jar_options(rule_runner, ["--jvm-reproducible-jars"])

    with open_built_jar(rule_runner, package_deploy_jar(rule_runner, _JAR)) as jar:
        times = {entry.date_time for entry in jar.infolist()}
        readers = jar.read("data_readers.clj").decode()

    assert times == {(2000, 1, 1, 0, 0, 0), (2000, 1, 1, 0, 0, 2)}
    assert "my.one/read-it" in readers
    assert "my.two/read-it" in readers
    assert "has `:gen-class` but does not define `-main`" in caplog.text


def test_more_jars_than_a_command_line_can_name(rule_runner: RuleRunner) -> None:
    """Pants puts the arguments of a JVM into a file when they are longer than 64 KiB, and then `-Xmx` is not among them."""
    libraries: dict[str, dict[str, str] | bytes] = {f"library-{number}-{'x' * 180}": {f"library{number}.txt": ""} for number in range(330)}
    _write(rule_runner, _LOOKS_AT_ITS_JVM, libraries=libraries)
    set_deploy_jar_options(
        rule_runner,
        ["--jvm-global-options=['-Dfor.every.jvm=yes']", "--clojure-package-jvm-options=['-Dfor.this.jvm=yes', '-Xmx300m']"],
    )

    with open_built_jar(rule_runner, package_deploy_jar(rule_runner, _JAR)) as jar:
        assert {f"library{number}.txt" for number in range(330)} <= set(jar.namelist())


def test_file_that_is_not_a_jar_is_reported(rule_runner: RuleRunner, caplog: pytest.LogCaptureFixture) -> None:
    _write(rule_runner, _HELLO, libraries={"fine": {"fine.txt": ""}, "broken": b"this is not a JAR"})

    with open_built_jar(rule_runner, package_deploy_jar(rule_runner, _JAR)) as jar:
        assert "fine.txt" in jar.namelist()

    assert caplog.text.count("broken_1.0.jar` cannot be read as a JAR") == 1


def test_source_only_jar_without_clojure(rule_runner: RuleRunner) -> None:
    """Nothing that it is made of leads to Clojure, with which such a jar is started and made."""
    _write(rule_runner, _HELLO, 'main="clojure.main"')
    rule_runner.write_files(
        {
            "src/myapp/BUILD": dedent(
                """\
                resource(name="text", source="text.txt")
                clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":text"])
                """
            ),
            "src/myapp/text.txt": "text\n",
        }
    )

    assert "would have no Clojure" in _error(rule_runner)


def test_code_that_ends_the_jvm_is_named_as_a_reason_for_a_missing_jar(rule_runner: RuleRunner) -> None:
    _write(rule_runner, "(ns myapp.core (:gen-class))\n\n(System/exit 0)\n\n(defn -main [& args])\n")

    message = _error(rule_runner)

    assert "without writing a jar" in message
    assert "(System/exit 0)" in message


def test_build_that_takes_too_long_is_stopped_and_says_which_option_to_raise(rule_runner: RuleRunner) -> None:
    """Compiling loads the namespace, and a top-level form that does not return holds the build up for ever."""
    _write(rule_runner, "(ns myapp.core (:gen-class))\n\n(Thread/sleep 45000)\n\n(defn -main [& args])\n")
    set_deploy_jar_options(rule_runner, ["--clojure-package-timeout=4"])

    message = _error(rule_runner)

    assert "did not finish within 4 seconds" in message
    assert "myapp.core" in message
    assert "[clojure-package].timeout" in message


def test_jar_is_written_where_output_path_says(rule_runner: RuleRunner) -> None:
    """In a directory of its own, and under a name with a space in it."""
    _write(rule_runner, _HELLO, 'main="myapp.core", output_path="releases/v1/my app.jar"')

    built = package_deploy_jar(rule_runner, _JAR)

    assert [artifact.relpath for artifact in built.artifacts] == ["releases/v1/my app.jar"]
    # Opened by that path: the jar is there in the package's files.
    with open_built_jar(rule_runner, built) as jar:
        assert "myapp/core__init.class" in jar.namelist()
    result = run_built_jar(rule_runner, built, ["-jar", "releases/v1/my app.jar"])
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "started"
