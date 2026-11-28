"""Tests of tools.build as a JVM tool of Pants: its lockfile, and the options of its two JVMs.

tools.build runs in one JVM, which Pants starts, and compiles the application in another, which
tools.build starts.
"""

from __future__ import annotations

import importlib.resources
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.jvm.resolve.coursier_fetch import CoursierResolvedLockfile, ToolClasspath
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.subsystems.tools_build import ToolsBuildClasspathRequest
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    package_deploy_jar,
    set_deploy_jar_options,
)

_JAR = Address("src/myapp", target_name="jar")


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner(extra_rules=[QueryRule(ToolClasspath, [ToolsBuildClasspathRequest])])


def _write(rule_runner: RuleRunner, core: str) -> None:
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/myapp/BUILD": 'clojure_sources(name="lib")\nclojure_deploy_jar(name="jar", dependencies=[":lib"], main="myapp.core")\n',
            "src/myapp/core.clj": core,
        }
    )


def test_tools_build_is_made_of_the_jars_of_the_lockfile_that_comes_with_the_plugin(rule_runner: RuleRunner) -> None:
    """With nothing set, the classpath is that of the lockfile shipped as a resource of the package.

    Every JAR of it has a checksum there, and nothing is resolved to find out which JARs they are.
    """
    classpath = rule_runner.request(ToolClasspath, [ToolsBuildClasspathRequest()])

    jars = list(classpath.classpath_entries())
    # The lockfile is found as the rule finds it: beside the code, here in the test's own files.
    shipped = importlib.resources.files("pants_backend_clojure.subsystems").joinpath("tools_build.lock").read_bytes()
    assert sorted(jars) == sorted(entry.file_name for entry in CoursierResolvedLockfile.from_serialized(shipped).entries)
    assert "io.github.clojure_tools.build_0.10.11.jar" in jars
    # What tools.build needs of its own: Clojure to run in, and tools.deps.
    assert any(jar.startswith("org.clojure_clojure_") for jar in jars)
    assert any(jar.startswith("org.clojure_tools.deps_") for jar in jars)


def test_tools_build_is_made_of_what_its_lockfile_names_and_of_nothing_else(rule_runner: RuleRunner) -> None:
    """A lockfile with two of the shipped one's entries gives a classpath of those two JARs.

    Were the JARs worked out from the tool's coordinate, as they used to be, there would be
    sixty-odd of them whatever the lockfile said.
    """
    shipped = importlib.resources.files("pants_backend_clojure.subsystems").joinpath("tools_build.lock").read_text()
    header, *entries = shipped.split("\n[[entries]]\n")
    two = ['file_name = "io.github.clojure_tools.build_0.10.11.jar"', 'file_name = "org.clojure_tools.namespace_1.5.0.jar"']
    kept = [entry for entry in entries if any(name in entry for name in two)]
    assert len(kept) == 2
    rule_runner.write_files({"locks/two.lock": header + "".join(f"\n[[entries]]\n{entry}" for entry in kept)})
    set_deploy_jar_options(rule_runner, ["--clojure-tools-build-lockfile=locks/two.lock"])

    classpath = rule_runner.request(ToolClasspath, [ToolsBuildClasspathRequest()])

    assert sorted(classpath.classpath_entries()) == ["io.github.clojure_tools.build_0.10.11.jar", "org.clojure_tools.namespace_1.5.0.jar"]


def test_another_version_with_no_lockfile_for_it_says_what_to_do(rule_runner: RuleRunner) -> None:
    """`[clojure-tools-build].version` used to be all there was to set. It now wants a lockfile beside it."""
    set_deploy_jar_options(rule_runner, ["--clojure-tools-build-version=0.10.9"])

    with pytest.raises(ExecutionError) as raised:
        rule_runner.request(ToolClasspath, [ToolsBuildClasspathRequest()])

    message = str(raised.value.wrapped_exceptions[0])
    assert "`[clojure-tools-build].version` is set to 0.10.9" in message
    assert "is for tools.build 0.10.11" in message
    assert "`[clojure-tools-build].lockfile`" in message
    assert "pants generate-lockfiles --resolve=clojure-tools-build" in message


# A namespace that looks, as it is compiled, at the JVM it is compiled in.
_LOOKS_AT_ITS_COMPILER = dedent(
    """\
    (ns myapp.core
      (:gen-class))

    (when *compile-files*
      (let [megabytes (quot (.maxMemory (Runtime/getRuntime)) 1048576)
            seen [(System/getProperty "for.every.jvm")
                  (System/getProperty "for.the.compiler")
                  (System/getProperty "for.tools.build")
                  (< 200 megabytes 400)]]
        (when (not= ["yes" "yes" nil true] seen)
          (throw (ex-info (str "the compiler's JVM has " seen " and " megabytes " MB") {})))))

    (defn -main [& args]
      (println "started"))
    """
)


def test_compile_jvm_options_are_those_of_the_jvm_that_compiles(rule_runner: RuleRunner) -> None:
    """The compiler's JVM is tools.build's to start, and Pants' rules for a JVM's options do not reach it.

    It gets `[jvm].global_options`, as every JVM does, and `[clojure-tools-build].compile_jvm_options`,
    where `-Xmx` is what sets its heap: Pants sets none for it, and refuses `-Xmx` elsewhere. It
    does not get `[clojure-tools-build].jvm_options`, which are for the JVM tools.build runs in.
    """
    _write(rule_runner, _LOOKS_AT_ITS_COMPILER)
    set_deploy_jar_options(
        rule_runner,
        [
            "--jvm-global-options=['-Dfor.every.jvm=yes']",
            "--clojure-tools-build-compile-jvm-options=['-Dfor.the.compiler=yes', '-Xmx300m']",
            "--clojure-tools-build-jvm-options=['-Dfor.tools.build=yes']",
        ],
    )

    built = package_deploy_jar(rule_runner, _JAR)

    assert built.artifacts[0].relpath == "src.myapp/jar.jar"


def test_compile_jvm_options_are_not_there_unless_set(rule_runner: RuleRunner) -> None:
    """The same namespace, compiled with nothing set, finds none of it: so the test above tests something."""
    _write(rule_runner, _LOOKS_AT_ITS_COMPILER)
    set_deploy_jar_options(rule_runner)

    with pytest.raises(ExecutionError) as raised:
        package_deploy_jar(rule_runner, _JAR)

    assert "the compiler's JVM has [nil nil nil" in str(raised.value.wrapped_exceptions[0])


def test_jvm_options_are_those_of_the_jvm_that_runs_tools_build(rule_runner: RuleRunner) -> None:
    """`[clojure-tools-build].jvm_options` go to the JVM Pants starts, and not to the compiler's.

    An option that no JVM knows stops the one it is given to, which is how this can be seen:
    it is tools.build's own JVM that does not start.
    """
    _write(rule_runner, "(ns myapp.core (:gen-class))\n\n(defn -main [& args] (println :started))\n")
    set_deploy_jar_options(rule_runner, ["--clojure-tools-build-jvm-options=['-XX:+NoSuchOptionOfAnyJvm']"])

    with pytest.raises(ExecutionError) as raised:
        package_deploy_jar(rule_runner, _JAR)

    message = str(raised.value.wrapped_exceptions[0])
    assert "Unrecognized VM option 'NoSuchOptionOfAnyJvm'" in message
    assert "Compiling" not in message
