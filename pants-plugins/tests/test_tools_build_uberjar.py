"""Tests for tools.build uberjar creation."""

from __future__ import annotations

import io
import re
import zipfile
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.util_rules import external_tool, source_files
from pants.core.util_rules.stripped_source_files import StrippedSourceFiles
from pants.engine.addresses import Addresses
from pants.engine.fs import EMPTY_DIGEST, DigestContents
from pants.engine.rules import QueryRule
from pants.engine.target import Targets
from pants.jvm.classpath import Classpath
from pants.jvm.resolve import jvm_tool
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.goals.check import CHECK_REQUEST_FILE
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.provided_dependencies import rules as provided_dependencies_rules
from pants_backend_clojure.scripts import read_script
from pants_backend_clojure.subsystems.tools_build import rules as tools_build_rules
from pants_backend_clojure.target_types import ClojureSourceField, ClojureSourceTarget
from pants_backend_clojure.tools_build_uberjar import (
    AOT_ENTRY,
    AOT_ENTRY_DIRECTORY,
    AOT_NAMESPACES_FILE,
    BUILD_SETTINGS_FILE,
    SCRIPT_WARNING,
    ToolsBuildUberjarRequest,
    ToolsBuildUberjarResult,
    build_settings,
    jars_in_precedence_order,
)
from pants_backend_clojure.tools_build_uberjar import (
    rules as tools_build_uberjar_rules,
)
from pants_backend_clojure.utils.namespace_parser import munge_namespace
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, JVM_BASE_RULES

_JVM_RESOLVES = {
    "java17": "locks/jvm/java17.lock.jsonc",
}


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        target_types=[ClojureSourceTarget, JvmArtifactTarget],
        rules=[
            *JVM_BASE_RULES,
            *tools_build_uberjar_rules(),
            *tools_build_rules(),
            *namespace_analysis_rules(),
            *provided_dependencies_rules(),
            *external_tool.rules(),
            *jvm_tool.rules(),
            QueryRule(ToolsBuildUberjarResult, [ToolsBuildUberjarRequest]),
            QueryRule(Classpath, [Addresses]),
            QueryRule(Targets, [Addresses]),
            QueryRule(StrippedSourceFiles, [source_files.SourceFilesRequest]),
        ],
    )
    return rule_runner


def setup_rule_runner(rule_runner: RuleRunner) -> None:
    """Configure rule_runner with JVM options."""
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(_JVM_RESOLVES)}",
            "--jvm-default-resolve=java17",
        ],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )


def test_build_settings() -> None:
    """What the build script is told, in Clojure's own notation."""
    settings = build_settings(
        main_ns="my.app.core",
        java_cmd="/path/to/java",
        class_dir="target/classes",
        uber_file="server.jar",
        direct_linking=True,
    )

    assert ':main-ns "my.app.core"\n' in settings
    assert ':java-cmd "/path/to/java"\n' in settings
    assert ':class-dir "target/classes"\n' in settings
    assert ':uber-file "server.jar"\n' in settings
    assert ":aot true\n" in settings
    assert ":direct-linking true\n" in settings
    assert ":reproducible false\n" in settings
    assert ":provided-namespaces []\n" in settings
    assert ":manifest {}\n" in settings
    assert f':warning-marker "{SCRIPT_WARNING}"\n' in settings


def test_build_script_reads_every_setting_that_there_is() -> None:
    script = read_script("build.clj").decode()

    assert f'(slurp "{BUILD_SETTINGS_FILE}")' in script
    written = set(re.findall(r"^[{ ](:[a-z-]+) ", build_settings(main_ns="a.b", java_cmd="java"), re.MULTILINE))
    assert len(written) == 16
    assert written == set(re.findall(r"\((:[a-z-]+) settings\)", script))


def test_scripts_have_the_names_that_python_has() -> None:
    """Each of these is written in Python and in Clojure."""
    build = read_script("build.clj").decode()

    assert f'(io/file "{AOT_NAMESPACES_FILE}")' in build
    assert f'["{AOT_ENTRY_DIRECTORY}"]' in build
    assert f"'{AOT_ENTRY})" in build
    assert f'(resource-path "{AOT_ENTRY}")' in build
    entry = read_script(f"{munge_namespace(AOT_ENTRY)}.clj").decode()
    assert f"(ns {AOT_ENTRY})" in entry
    assert f'(slurp "{AOT_NAMESPACES_FILE}")' in entry
    assert f'(slurp "{CHECK_REQUEST_FILE}")' in read_script("pants_clojure_check.clj").decode()


def test_build_settings_are_data_and_not_code() -> None:
    """A namespace or a file name with a quote or a parenthesis in it stays a string."""
    settings = build_settings(
        main_ns='my.app") (System/exit 1) ("',
        java_cmd='/path/with "quotes"/java',
        compile_jvm_options=('-Dgreeting="hello there"',),
        manifest=(("Add-Opens", 'a "b"'), ("X", "y")),
    )

    assert r""":main-ns "my.app\") (System/exit 1) (\"" """.strip() in settings
    assert r""":java-cmd "/path/with \"quotes\"/java" """.strip() in settings
    assert r""":compile-jvm-options ["-Dgreeting=\"hello there\""]""" in settings
    assert r""":manifest {"Add-Opens" "a \"b\"", "X" "y"}""" in settings


def test_build_script_is_told_the_jars_in_the_order_given() -> None:
    """The script is told the JARs and their order. It does not list a directory to find them."""
    settings = build_settings(
        main_ns="my.app.core",
        java_cmd="/path/to/java",
        compile_jars=("compile-libs/b.jar", "compile-libs/a.jar"),
        uber_jars=("uber-libs/z.jar", "uber-libs/a.jar", "uber-libs/m.jar"),
    )

    assert ':compile-jars ["compile-libs/b.jar" "compile-libs/a.jar"]' in settings
    assert ':uber-jars ["uber-libs/z.jar" "uber-libs/a.jar" "uber-libs/m.jar"]' in settings
    assert b"listFiles" not in read_script("build.clj")


def test_jars_in_precedence_order_puts_first_party_jars_before_third_party_ones() -> None:
    classpath = ["lib_b_1.0.jar", "myapp/core.clj", "src.myapp.res.resources.jar", "lib_a_1.0.jar", "src.java.javac.jar", "lib_b_1.0.jar"]

    ordered = jars_in_precedence_order(classpath, third_party_jars={"lib_a_1.0.jar", "lib_b_1.0.jar"})

    # First-party before third-party; within each, the order they came in; loose files and
    # repeats dropped.
    assert ordered == ("src.myapp.res.resources.jar", "src.java.javac.jar", "lib_b_1.0.jar", "lib_a_1.0.jar")


def test_jars_in_precedence_order_follows_the_order_it_is_given() -> None:
    """The classpath says which JARs there are; `jar_order` says in what order, where it knows."""
    classpath = ["lib_c_1.0.jar", "lib_b_1.0.jar", "unranked_1.0.jar", "second.resources.jar", "lib_a_1.0.jar", "first.resources.jar"]
    third_party = {"lib_a_1.0.jar", "lib_b_1.0.jar", "lib_c_1.0.jar", "unranked_1.0.jar"}

    ordered = jars_in_precedence_order(
        classpath,
        third_party,
        jar_order=[
            "lib_a_1.0.jar",
            "first.resources.jar",
            "lib_b_1.0.jar",
            "not_on_this_classpath.jar",
            "second.resources.jar",
            "lib_c_1.0.jar",
        ],
    )

    assert ordered == (
        "first.resources.jar",
        "second.resources.jar",
        "lib_a_1.0.jar",
        "lib_b_1.0.jar",
        "lib_c_1.0.jar",
        "unranked_1.0.jar",
    )


def test_build_simple_uberjar(rule_runner: RuleRunner) -> None:
    """Test building a simple uberjar with tools.build."""
    setup_rule_runner(rule_runner)
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/hello/BUILD": dedent(
                """\
                clojure_source(
                    name="core",
                    source="core.clj",
                    dependencies=["3rdparty/jvm:org.clojure_clojure"],
                )
                """
            ),
            "src/hello/core.clj": dedent(
                """\
                (ns hello.core
                  (:gen-class))

                (defn -main
                  [& args]
                  (println "Hello, World!"))
                """
            ),
        }
    )

    # Get the target and its classpath
    target_addresses = Addresses([Address("src/hello", target_name="core")])
    targets = rule_runner.request(Targets, [target_addresses])

    # Get stripped source files
    source_fields = [tgt[ClojureSourceField] for tgt in targets if tgt.has_field(ClojureSourceField)]
    stripped_sources = rule_runner.request(
        StrippedSourceFiles,
        [source_files.SourceFilesRequest(source_fields)],
    )

    # Get classpath
    classpath_result = rule_runner.request(Classpath, [target_addresses])

    # Build the uberjar (no provided deps in this test)
    request = ToolsBuildUberjarRequest(
        main_namespace="hello.core",
        compile_classpath=classpath_result,
        runtime_classpath=classpath_result,
        source_digest=stripped_sources.snapshot.digest,
        provided_source_digest=EMPTY_DIGEST,
        provided_namespaces=(),
    )

    result = rule_runner.request(ToolsBuildUberjarResult, [request])

    # Verify the result
    assert result.jar_path == "app.jar"
    assert result.digest is not None

    # Check JAR contents
    contents = rule_runner.request(DigestContents, [result.digest])
    assert len(contents) == 1
    jar_content = contents[0]
    assert jar_content.path == "app.jar"

    # Open the JAR and verify contents
    jar_bytes = io.BytesIO(jar_content.content)
    with zipfile.ZipFile(jar_bytes, "r") as jar:
        jar_entries = jar.namelist()

        # Check for expected entries
        assert "META-INF/MANIFEST.MF" in jar_entries

        # Check that main class is included
        assert "hello/core.class" in jar_entries or "hello/core__init.class" in jar_entries

        # Check that Clojure is included
        clojure_classes = [e for e in jar_entries if e.startswith("clojure/")]
        assert len(clojure_classes) > 0, "Expected Clojure classes in uberjar"

        # Check manifest
        manifest = jar.read("META-INF/MANIFEST.MF").decode("utf-8")
        assert "Main-Class:" in manifest
        assert "hello.core" in manifest


def test_build_uberjar_with_transitive_deps(rule_runner: RuleRunner) -> None:
    """Test building an uberjar with transitive dependencies."""
    setup_rule_runner(rule_runner)
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/utils/BUILD": dedent(
                """\
                clojure_source(
                    name="helper",
                    source="helper.clj",
                    dependencies=["3rdparty/jvm:org.clojure_clojure"],
                )
                """
            ),
            "src/utils/helper.clj": dedent(
                """\
                (ns utils.helper)

                (defn greet [name]
                  (str "Hello, " name "!"))
                """
            ),
            "src/app/BUILD": dedent(
                """\
                clojure_source(
                    name="core",
                    source="core.clj",
                    dependencies=[
                        "3rdparty/jvm:org.clojure_clojure",
                        "src/utils:helper",
                    ],
                )
                """
            ),
            "src/app/core.clj": dedent(
                """\
                (ns app.core
                  (:require [utils.helper :as h])
                  (:gen-class))

                (defn -main
                  [& args]
                  (println (h/greet "World")))
                """
            ),
        }
    )

    # Get all targets
    all_addresses = Addresses(
        [
            Address("src/app", target_name="core"),
            Address("src/utils", target_name="helper"),
        ]
    )
    targets = rule_runner.request(Targets, [all_addresses])

    # Get stripped source files
    source_fields = [tgt[ClojureSourceField] for tgt in targets if tgt.has_field(ClojureSourceField)]
    stripped_sources = rule_runner.request(
        StrippedSourceFiles,
        [source_files.SourceFilesRequest(source_fields)],
    )

    # Get classpath
    classpath_result = rule_runner.request(Classpath, [all_addresses])

    # Build the uberjar
    request = ToolsBuildUberjarRequest(
        main_namespace="app.core",
        compile_classpath=classpath_result,
        runtime_classpath=classpath_result,
        source_digest=stripped_sources.snapshot.digest,
        provided_source_digest=EMPTY_DIGEST,
        provided_namespaces=(),
    )

    result = rule_runner.request(ToolsBuildUberjarResult, [request])

    # Verify the result
    assert result.jar_path == "app.jar"

    # Check JAR contents
    contents = rule_runner.request(DigestContents, [result.digest])
    jar_bytes = io.BytesIO(contents[0].content)
    with zipfile.ZipFile(jar_bytes, "r") as jar:
        jar_entries = jar.namelist()

        # Both namespaces should be compiled
        assert any("app/core" in e for e in jar_entries), "Expected app.core classes"
        assert any("utils/helper" in e for e in jar_entries), "Expected utils.helper classes"


def test_build_uberjar_with_hyphenated_namespace(rule_runner: RuleRunner) -> None:
    """Test building an uberjar with hyphenated namespace."""
    setup_rule_runner(rule_runner)
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/my_app/BUILD": dedent(
                """\
                clojure_source(
                    name="core",
                    source="core.clj",
                    dependencies=["3rdparty/jvm:org.clojure_clojure"],
                )
                """
            ),
            "src/my_app/core.clj": dedent(
                """\
                (ns my-app.core
                  (:gen-class))

                (defn -main
                  [& args]
                  (println "Hello from hyphenated namespace!"))
                """
            ),
        }
    )

    target_addresses = Addresses([Address("src/my_app", target_name="core")])
    targets = rule_runner.request(Targets, [target_addresses])

    source_fields = [tgt[ClojureSourceField] for tgt in targets if tgt.has_field(ClojureSourceField)]
    stripped_sources = rule_runner.request(
        StrippedSourceFiles,
        [source_files.SourceFilesRequest(source_fields)],
    )

    classpath_result = rule_runner.request(Classpath, [target_addresses])

    request = ToolsBuildUberjarRequest(
        main_namespace="my-app.core",
        compile_classpath=classpath_result,
        runtime_classpath=classpath_result,
        source_digest=stripped_sources.snapshot.digest,
        provided_source_digest=EMPTY_DIGEST,
        provided_namespaces=(),
    )

    result = rule_runner.request(ToolsBuildUberjarResult, [request])

    # Check JAR contents
    contents = rule_runner.request(DigestContents, [result.digest])
    jar_bytes = io.BytesIO(contents[0].content)
    with zipfile.ZipFile(jar_bytes, "r") as jar:
        jar_entries = jar.namelist()

        # Clojure converts hyphens to underscores
        assert any("my_app/core" in e for e in jar_entries), f"Expected my_app/core classes (hyphen -> underscore), got: {jar_entries}"
