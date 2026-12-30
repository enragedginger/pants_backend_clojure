from __future__ import annotations

from collections.abc import Iterable
from textwrap import dedent
from types import SimpleNamespace

import pytest
from pants.backend.java.target_types import JavaSourcesGeneratorTarget
from pants.core.goals.repl import ReplImplementation, ReplRequest
from pants.core.target_types import GenericTarget
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.fs import DigestContents
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import Target
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest
from pants.jvm.target_types import JvmArtifactTarget, JvmJdkField
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.goals.repl import (
    ClojureNRepl,
    ClojureRebelRepl,
    ClojureRepl,
    NReplSubsystem,
    _jdk_requests_for,
    _newest_jdk,
)
from pants_backend_clojure.goals.repl import rules as repl_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)
from pants_backend_clojure.workspace_jvm import java_env
from tests.clojure_test_fixtures import CLOJURE_LOCKFILE, JVM_BASE_RULES, JVM_RESOLVES, write_clojure_project


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *namespace_analysis_rules(),
            *repl_rules(),
            QueryRule(ReplRequest, [ClojureRepl]),
            QueryRule(ReplRequest, [ClojureNRepl]),
            QueryRule(ReplRequest, [ClojureRebelRepl]),
            QueryRule(NReplSubsystem, []),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            ClojureTestTarget,
            ClojureTestsGeneratorTarget,
            JvmArtifactTarget,
            JavaSourcesGeneratorTarget,
        ],
    )
    return rule_runner


def test_repl_request_includes_clojure_main(rule_runner: RuleRunner) -> None:
    """Test that REPL request includes clojure.main command."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example.clj": dedent(
                """\
                (ns example)

                (defn greet [name]
                  (str "Hello, " name "!"))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="lib", relative_file_path="example.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify command includes clojure.main
    assert "clojure.main" in request.args
    assert "--repl" in request.args

    # Verify runs in workspace
    assert request.run_in_workspace is True


def test_repl_request_includes_source_files(rule_runner: RuleRunner) -> None:
    """Test that REPL request includes project source files."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example.clj": dedent(
                """\
                (ns example)

                (defn add [x y]
                  (+ x y))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="lib", relative_file_path="example.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify digest is not empty (contains source files and dependencies)
    assert request.digest is not None
    assert request.digest.fingerprint != ""

    # Verify JDK environment is set up
    assert request.extra_env is not None
    assert len(request.immutable_input_digests) > 0


def test_repl_request_includes_dependencies(rule_runner: RuleRunner) -> None:
    """Test that REPL request includes dependencies in classpath."""
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example.clj": dedent(
                """\
                (ns example)

                (defn identity-fn [x] x)
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="lib", relative_file_path="example.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify classpath includes current directory
    assert "." in request.args or any("." in str(arg) for arg in request.args)

    # Verify command structure is correct
    assert len(request.args) > 0
    assert request.args[-2] == "clojure.main"
    assert request.args[-1] == "--repl"


def test_repl_request_with_test_sources(rule_runner: RuleRunner) -> None:
    """Test that REPL request can include test sources."""
    write_clojure_project(
        rule_runner,
        {
            "src/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "src/example.clj": dedent(
                """\
                (ns example)

                (defn greet [name]
                  (str "Hello, " name "!"))
                """
            ),
            "test/BUILD": dedent(
                """\
                clojure_tests(
                    name='tests',
                    dependencies=[
                        'src:lib',
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "test/example_test.clj": dedent(
                """\
                (ns example-test
                  (:require [clojure.test :refer [deftest is]]
                            [example :refer [greet]]))

                (deftest test-greet
                  (is (= "Hello, World!" (greet "World"))))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    # Get test target
    test_tgt = rule_runner.get_target(Address(spec_path="test", target_name="tests", relative_file_path="example_test.clj"))

    repl = ClojureRepl(targets=(test_tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify REPL request is created successfully
    assert "clojure.main" in request.args
    assert "--repl" in request.args
    assert request.run_in_workspace is True


def test_repl_request_with_multiple_targets(rule_runner: RuleRunner) -> None:
    """Test that REPL request can handle multiple targets."""
    write_clojure_project(
        rule_runner,
        {
            "foo/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "foo/foo.clj": dedent(
                """\
                (ns foo)

                (defn foo-fn [] "foo")
                """
            ),
            "bar/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "bar/bar.clj": dedent(
                """\
                (ns bar)

                (defn bar-fn [] "bar")
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    # Get both targets
    foo_tgt = rule_runner.get_target(Address(spec_path="foo", target_name="lib", relative_file_path="foo.clj"))
    bar_tgt = rule_runner.get_target(Address(spec_path="bar", target_name="lib", relative_file_path="bar.clj"))

    repl = ClojureRepl(targets=(foo_tgt, bar_tgt))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify REPL request is created successfully with multiple targets
    assert "clojure.main" in request.args
    assert "--repl" in request.args
    assert request.run_in_workspace is True
    assert request.digest is not None


def test_repl_uses_workspace_for_live_reloading(rule_runner: RuleRunner) -> None:
    """Test that REPL uses run_in_workspace=True to support live file reloading.

    This is critical for Clojure REPL-driven development where you edit files
    and reload namespaces to see changes immediately.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example.clj": dedent(
                """\
                (ns example)

                (defn greet [name]
                  (str "Hello, " name "!"))
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="lib", relative_file_path="example.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Critical: run_in_workspace must be True for live reloading
    assert request.run_in_workspace is True, "REPL must run in workspace to see live file changes during development"


def test_repl_argv_includes_jdk_paths(rule_runner: RuleRunner) -> None:
    """Test that REPL argv properly handles JDK paths with chroot prefixing.

    This ensures the JDK preparation script can be found when running in workspace.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example.clj": dedent(
                """\
                (ns example)

                (defn identity-fn [x] x)
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="lib", relative_file_path="example.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify JDK paths are properly handled
    argv_str = " ".join(request.args)

    # Should contain {chroot} prefix for JDK paths when run_in_workspace=True
    assert "{chroot}/__jdk/jdk.sh" in request.args, "JDK paths must use {chroot} prefix for run_in_workspace=True"
    assert "{chroot}/__java_home/bin/java" in request.args
    assert "{chroot}" in argv_str

    # Should still reference bash and clojure.main
    assert any("bash" in arg for arg in request.args)
    assert "clojure.main" in request.args


def test_repl_environment_includes_chroot_prefix(rule_runner: RuleRunner) -> None:
    """Test that REPL environment properly configures PANTS_INTERNAL_ABSOLUTE_PREFIX.

    This is required for the JDK preparation script to create correct symlinks.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "example.clj": "(ns example)",
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="lib", relative_file_path="example.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify environment setup
    assert request.extra_env is not None
    assert request.extra_env["PANTS_INTERNAL_ABSOLUTE_PREFIX"] == "{chroot}/"
    # And Coursier's cache, which the JDK preparation script reads the JDK from, is Pants' too.
    assert request.extra_env["COURSIER_CACHE"].startswith("{chroot}/.cache/")


def test_repl_classpath_includes_source_roots(rule_runner: RuleRunner) -> None:
    """Test that REPL classpath includes source roots for namespace resolution.

    This is critical - Clojure needs the source root directories in the classpath
    to resolve namespaces. For example, if you have:
    - File: src/example/core.clj
    - Namespace: (ns example.core)
    Then 'src' must be in the classpath, not 'src/example'.
    """
    write_clojure_project(
        rule_runner,
        {
            "BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            # File at root with simple namespace
            "example.clj": "(ns example)",
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    tgt = rule_runner.get_target(Address(spec_path="", target_name="lib", relative_file_path="example.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Find the -cp argument and verify it contains the source root
    argv = request.args
    for i, arg in enumerate(argv):
        if arg == "-cp" and i + 1 < len(argv):
            classpath = argv[i + 1]
            classpath_entries = classpath.split(":")

            # For a file at the root with namespace 'example', the source root should be "."
            assert "." in classpath_entries, f"Classpath must include source root '.'. Got: {classpath_entries}"
            break
    else:
        pytest.fail("-cp argument not found in argv")


def test_repl_env_only_prefixes_coursier_cache_paths() -> None:
    """Non-path `COURSIER_*` values must pass through the workspace rewrite untouched.

    The rewrite visits every env var whose name starts with `COURSIER`. Pants sets cache
    locations there (which need the `{chroot}/` prefix), and since Pants 2.34 also the plain
    flag `COURSIER_MAVEN_SETTINGS=false` (pantsbuild/pants#23792). Prefixing that flag would
    corrupt it.
    """
    env = {
        "COURSIER_CACHE": ".cache/0f3a9c/jdk",
        "COURSIER_ARCHIVE_CACHE": ".cache/arc",
        "COURSIER_JVM_CACHE": ".cache/v1",
        "COURSIER_MAVEN_SETTINGS": "false",
        "LANG": "en_US.UTF-8",
    }
    # Only these attributes of JdkEnvironment are read; the values mirror Pants's ClassVars.
    jdk = SimpleNamespace(env=env, coursier=SimpleNamespace(cache_dir=".cache"))

    prefixed_env = java_env(jdk)  # type: ignore[arg-type]

    assert prefixed_env["COURSIER_CACHE"] == "{chroot}/.cache/0f3a9c/jdk"
    assert prefixed_env["COURSIER_ARCHIVE_CACHE"] == "{chroot}/.cache/arc"
    assert prefixed_env["COURSIER_JVM_CACHE"] == "{chroot}/.cache/v1"
    assert prefixed_env["COURSIER_MAVEN_SETTINGS"] == "false"
    assert prefixed_env["LANG"] == "en_US.UTF-8"
    assert prefixed_env["PANTS_INTERNAL_ABSOLUTE_PREFIX"] == "{chroot}/"
    # The caller's dict is not mutated.
    assert env["COURSIER_CACHE"] == ".cache/0f3a9c/jdk"


# -----------------------------------------------------------------------------------------------
# The command line of a REPL
#
# A REPL runs in the workspace, so that it sees the source files as they are edited. What Pants
# provides for it (the JDK, the JARs) is elsewhere, under a directory that Pants names when it
# starts the process and that is written `{chroot}` until then.
# -----------------------------------------------------------------------------------------------

_CLOJARS = "--coursier-repos=['https://repo.clojars.org/', 'https://repo1.maven.org/maven2']"
_MAIN = {
    ClojureRepl: ("clojure.main", "--repl"),
    ClojureNRepl: ("clojure.main", "-m", "nrepl.cmdline", "--bind", "127.0.0.1", "--port", "0"),
}


def _repl_request(rule_runner: RuleRunner, repl_type: type[ReplImplementation], options: Iterable[str] = ()) -> ReplRequest:
    write_clojure_project(
        rule_runner,
        {
            "src/app/BUILD": "clojure_sources(name='lib', dependencies=['3rdparty/jvm:org.clojure_clojure'])",
            "src/app/core.clj": "(ns app.core)\n",
        },
    )
    rule_runner.set_options(
        [f"--jvm-resolves={JVM_RESOLVES!r}", "--jvm-default-resolve=jvm-default", "--source-root-patterns=['src']", _CLOJARS, *options],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    tgt = rule_runner.get_target(Address(spec_path="src/app", target_name="lib", relative_file_path="core.clj"))
    return rule_runner.request(ReplRequest, [repl_type(targets=(tgt,))])


@pytest.mark.parametrize("repl_type", [ClojureRepl, ClojureNRepl])
def test_repl_command_line(rule_runner: RuleRunner, repl_type: type[ReplImplementation]) -> None:
    request = _repl_request(rule_runner, repl_type)

    bash, prepare_jdk, java, cp_flag, classpath, *rest = request.args
    assert bash.endswith("/bash")
    assert (prepare_jdk, java, cp_flag) == ("{chroot}/__jdk/jdk.sh", "{chroot}/__java_home/bin/java", "-cp")
    # The source root is in the workspace, as it is written; every JAR is Pants' to provide.
    entries = classpath.split(":")
    assert entries[0] == "src"
    assert len(entries) > 1
    assert all(entry.startswith("{chroot}/") and entry.endswith(".jar") for entry in entries[1:])
    assert any("org.clojure_clojure" in entry for entry in entries)
    # Then the options of the JVM, and what it is to run.
    assert tuple(rest) == ("-Dclojure.main.report=stderr", *_MAIN[repl_type])


@pytest.mark.parametrize("repl_type", [ClojureRepl, ClojureNRepl])
def test_repl_jvm_options_are_the_global_ones_and_then_the_repls_own(rule_runner: RuleRunner, repl_type: type[ReplImplementation]) -> None:
    """`[jvm].global_options` are for every JVM that Pants starts, and a REPL is one.

    They come first, and `[clojure-repl].jvm_options` last: a JVM takes the last of two settings
    of one thing. An option is passed on as it is written, whatever is in it: one that names a
    JAR by its path is not a classpath, and is not Pants' to rewrite.
    """
    request = _repl_request(
        rule_runner,
        repl_type,
        [
            "--jvm-global-options=['-Dfor.every.jvm=1', '-Dclojure.main.report=file']",
            "--clojure-repl-jvm-options=['-Xmx3g', '-javaagent:/opt/agents/profiler.jar=port=1:2', '-Dwith.space=a b']",
        ],
    )

    options = request.args[5 : -len(_MAIN[repl_type])]
    assert options == (
        "-Dfor.every.jvm=1",
        "-Dclojure.main.report=file",
        "-Dclojure.main.report=stderr",
        "-Xmx3g",
        "-javaagent:/opt/agents/profiler.jar=port=1:2",
        "-Dwith.space=a b",
    )
    assert request.args[-len(_MAIN[repl_type]) :] == _MAIN[repl_type]


def test_which_repls_take_arguments_after_the_targets() -> None:
    """`pants repl ... -- args` puts `args` at the end of the command line.

    `clojure.main --repl` hands them to the session as `*command-line-args*`, and so does
    `clojure.main -m rebel-readline.main` (measured with a main of that shape: it is `clojure.main`
    that sets them, before the main runs). `nrepl.cmdline` reads them as more of its own options.
    """
    assert ClojureRepl.supports_args is True
    assert ClojureNRepl.supports_args is True
    assert ClojureRebelRepl.supports_args is True


# The Rebel Readline REPL has its tests in test_repl_rebel.py.


def test_repl_load_resolve_sources_enabled_by_default(rule_runner: RuleRunner) -> None:
    """Test that --clojure-repl-load-resolve-sources is enabled by default.

    When enabled, the REPL should include ALL Clojure source roots in the same resolve,
    not just transitive dependencies. This allows requiring any namespace without
    explicit BUILD dependencies.
    """
    write_clojure_project(
        rule_runner,
        {
            # Project A - will be the target we run REPL for
            "project_a/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "project_a/a.clj": dedent(
                """\
                (ns project-a)

                (defn a-fn [] "a")
                """
            ),
            # Project B - in same resolve, but NOT a dependency of A
            "project_b/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "project_b/b.clj": dedent(
                """\
                (ns project-b)

                (defn b-fn [] "b")
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
        # Each project directory is a source root: Pants is told so, as pants.toml would tell it.
        "--source-marker-filenames=['BUILD']",
        # Note: NOT setting --no-clojure-repl-load-resolve-sources
        # Default should be True
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    # Run REPL for project A only
    tgt = rule_runner.get_target(Address(spec_path="project_a", target_name="lib", relative_file_path="a.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify REPL was created successfully
    assert "clojure.main" in request.args
    assert request.run_in_workspace is True

    # CRITICAL: Verify that BOTH project_a and project_b source roots are in classpath
    # This is the key behavior - all sources in the resolve should be available
    argv = request.args
    for i, arg in enumerate(argv):
        if arg == "-cp" and i + 1 < len(argv):
            classpath = argv[i + 1]
            classpath_entries = classpath.split(":")

            # Both project directories should be source roots in the classpath
            assert "project_a" in classpath_entries, f"project_a source root must be in classpath. Got: {classpath_entries}"
            assert "project_b" in classpath_entries, (
                f"project_b source root must be in classpath (load_resolve_sources=True). Got: {classpath_entries}"
            )
            break
    else:
        pytest.fail("-cp argument not found in argv")


def test_repl_load_resolve_sources_disabled_hermetic_mode(rule_runner: RuleRunner) -> None:
    """Test that --no-clojure-repl-load-resolve-sources enables hermetic mode.

    When disabled, the REPL should only include transitive dependencies from the
    BUILD file, not all targets in the resolve. This is "hermetic" - strictly
    respecting the dependency graph.
    """
    write_clojure_project(
        rule_runner,
        {
            # Project A - will be the target we run REPL for
            "project_a/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "project_a/a.clj": dedent(
                """\
                (ns project-a)

                (defn a-fn [] "a")
                """
            ),
            # Project B - in same resolve, but NOT a dependency of A
            "project_b/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "project_b/b.clj": dedent(
                """\
                (ns project-b)

                (defn b-fn [] "b")
                """
            ),
        },
    )

    args = [
        f"--jvm-resolves={repr(JVM_RESOLVES)}",
        "--jvm-default-resolve=jvm-default",
        # Each project directory is a source root: Pants is told so, as pants.toml would tell it.
        "--source-marker-filenames=['BUILD']",
        "--no-clojure-repl-load-resolve-sources",  # Disable resolve-wide loading
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    # Run REPL for project A only
    tgt = rule_runner.get_target(Address(spec_path="project_a", target_name="lib", relative_file_path="a.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Verify REPL was created successfully in hermetic mode
    assert "clojure.main" in request.args
    assert request.run_in_workspace is True

    # CRITICAL: Verify that project_b is NOT in the classpath in hermetic mode
    # Only project_a should be included since it's the target we're running
    argv = request.args
    for i, arg in enumerate(argv):
        if arg == "-cp" and i + 1 < len(argv):
            classpath = argv[i + 1]
            classpath_entries = classpath.split(":")

            # project_a should be in classpath (it's the target we're running)
            assert "project_a" in classpath_entries, f"project_a source root must be in classpath. Got: {classpath_entries}"

            # project_b should NOT be in classpath (hermetic mode, not a dependency)
            assert "project_b" not in classpath_entries, f"project_b should NOT be in classpath in hermetic mode. Got: {classpath_entries}"
            break
    else:
        pytest.fail("-cp argument not found in argv")


def test_repl_load_resolve_sources_with_multiple_resolves(rule_runner: RuleRunner) -> None:
    """Test that load_resolve_sources only loads targets from the same resolve.

    When multiple resolves exist, loading resolve sources should only include
    targets from the same resolve, not from other resolves.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": dedent(
                """\
                jvm_artifact(
                    name="org.clojure_clojure",
                    group="org.clojure",
                    artifact="clojure",
                    version="1.12.3",
                    resolve="resolve-a",
                )
                jvm_artifact(
                    name="org.clojure_clojure_resolve_b",
                    group="org.clojure",
                    artifact="clojure",
                    version="1.12.3",
                    resolve="resolve-b",
                )
                """
            ),
            "3rdparty/jvm/resolve-a.lock": CLOJURE_LOCKFILE,
            "3rdparty/jvm/resolve-b.lock": CLOJURE_LOCKFILE,
            # Project A - in resolve-a
            "project_a/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    resolve='resolve-a',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure',
                    ],
                )
                """
            ),
            "project_a/a.clj": dedent(
                """\
                (ns project-a)

                (defn a-fn [] "a")
                """
            ),
            # Project B - in resolve-b (different resolve)
            "project_b/BUILD": dedent(
                """\
                clojure_sources(
                    name='lib',
                    resolve='resolve-b',
                    dependencies=[
                        '3rdparty/jvm:org.clojure_clojure_resolve_b',
                    ],
                )
                """
            ),
            "project_b/b.clj": dedent(
                """\
                (ns project-b)

                (defn b-fn [] "b")
                """
            ),
        }
    )

    args = [
        "--jvm-resolves={'resolve-a': '3rdparty/jvm/resolve-a.lock', 'resolve-b': '3rdparty/jvm/resolve-b.lock'}",
        "--jvm-default-resolve=resolve-a",
        # Each project directory is a source root: Pants is told so, as pants.toml would tell it.
        "--source-marker-filenames=['BUILD']",
        # load_resolve_sources is enabled by default
    ]
    rule_runner.set_options(args, env_inherit=PYTHON_BOOTSTRAP_ENV)

    # Run REPL for project A (resolve-a)
    tgt = rule_runner.get_target(Address(spec_path="project_a", target_name="lib", relative_file_path="a.clj"))

    repl = ClojureRepl(targets=(tgt,))
    request = rule_runner.request(ReplRequest, [repl])

    # Only project_a, of resolve-a, is loaded: project_b is of the other resolve.
    classpath = request.args[request.args.index("-cp") + 1].split(":")
    assert [entry for entry in classpath if not entry.startswith("{chroot}/")] == ["project_a"]
    assert any("org.clojure_clojure" in entry for entry in classpath)
    assert "clojure.main" in request.args
    assert request.run_in_workspace is True


def test_repl_nrepl_load_resolve_sources(rule_runner: RuleRunner) -> None:
    """Test that nREPL also respects --clojure-repl-load-resolve-sources flag."""

    def project(name: str) -> dict[str, str]:
        return {
            f"{name}/BUILD": "clojure_sources(name='lib', dependencies=['3rdparty/jvm:org.clojure_clojure'])",
            f"{name}/{name}.clj": f"(ns {name})\n",
        }

    write_clojure_project(rule_runner, {**project("project_a"), **project("project_b")})
    # nREPL is published on Clojars, which is not among Pants' default Coursier repositories, so
    # the test has to name it (as a repo using the plugin does in pants.toml).
    coursier_repos = [
        "https://repo.clojars.org/",
        "https://maven-central.storage-download.googleapis.com/maven2",
        "https://repo1.maven.org/maven2",
    ]
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
            # Each project directory is a source root: Pants is told so, as pants.toml would tell it.
            "--source-marker-filenames=['BUILD']",
            f"--coursier-repos={repr(coursier_repos)}",
        ],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    tgt = rule_runner.get_target(Address(spec_path="project_a", target_name="lib", relative_file_path="project_a.clj"))

    request = rule_runner.request(ReplRequest, [ClojureNRepl(targets=(tgt,))])

    # Starts an nREPL server by nREPL's own command line, with the nREPL jar on the classpath.
    assert request.args[-7:] == ("clojure.main", "-m", "nrepl.cmdline", "--bind", "127.0.0.1", "--port", "0")
    classpath = request.args[request.args.index("-cp") + 1].split(":")
    assert any("nrepl" in entry and entry.endswith(".jar") for entry in classpath)
    assert request.run_in_workspace is True
    # load_resolve_sources is on by default: project_b comes along with the requested project_a.
    assert {"project_a", "project_b"} <= set(classpath)


def test_nrepl_host_and_port_are_arguments_of_nrepls_own_command_line(rule_runner: RuleRunner) -> None:
    """The server is started by `nrepl.cmdline`, which is what writes `.nrepl-port` for editors to find.

    Host and port are arguments to it, each as it was given: with port 0 it is nREPL that takes
    a free port and says which, in what it prints and in that file. Nothing of either is
    written into Clojure code, so a host is whatever the user typed and nothing more.
    """
    write_clojure_project(
        rule_runner,
        {
            "app/BUILD": "clojure_sources(name='lib', dependencies=['3rdparty/jvm:org.clojure_clojure'])",
            "app/app.clj": "(ns app)\n",
        },
    )
    host = 'odd") (System/exit 1) ("'
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
            "--coursier-repos=['https://repo.clojars.org/', 'https://repo1.maven.org/maven2']",
            f"--nrepl-host={host}",
            "--nrepl-port=0",
        ],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    tgt = rule_runner.get_target(Address(spec_path="app", target_name="lib", relative_file_path="app.clj"))

    request = rule_runner.request(ReplRequest, [ClojureNRepl(targets=(tgt,))])

    assert request.args[-7:] == ("clojure.main", "-m", "nrepl.cmdline", "--bind", host, "--port", "0")
    assert request.run_in_workspace is True


# -----------------------------------------------------------------------------------------------
# What an editor adds to the nREPL server: `[nrepl].extra_artifacts` and `[nrepl].middleware`
#
# CIDER, for one, starts a server with its own middleware, cider-nrepl, which depends on nREPL.
# -----------------------------------------------------------------------------------------------

_CIDER_NREPL = "cider:cider-nrepl:0.64.1"


@pytest.mark.parametrize(
    "nrepl_version, expected_jar",
    [
        # cider-nrepl 0.64.1 depends on nREPL 1.7.0: the higher of the two is the one.
        ("1.4.0", "nrepl_nrepl_1.7.0.jar"),
        ("1.8.0", "nrepl_nrepl_1.8.0.jar"),
    ],
)
def test_nrepl_extra_artifacts_are_on_the_classpath_with_one_nrepl(
    rule_runner: RuleRunner,
    nrepl_version: str,
    expected_jar: str,
) -> None:
    """The extra artifacts are resolved together with nREPL, so the classpath has one nREPL.

    Resolved apart, cider-nrepl would bring its own nREPL beside the one of `[nrepl].version`,
    and which of the two a namespace was loaded from would depend on the order of the JARs.
    """
    request = _repl_request(
        rule_runner,
        ClojureNRepl,
        [f"--nrepl-version={nrepl_version}", f"--nrepl-extra-artifacts={_CIDER_NREPL}"],
    )

    classpath = request.args[request.args.index("-cp") + 1].split(":")
    jars = [entry.rsplit("/", 1)[-1] for entry in classpath]

    # Only nREPL's own JAR is `nrepl_nrepl_...`: cider-nrepl's is `cider_cider-nrepl_...`.
    assert [jar for jar in jars if jar.startswith("nrepl_nrepl_")] == [expected_jar]
    assert jars.count("cider_cider-nrepl_0.64.1.jar") == 1

    # After the code's JARs, as nREPL's are: a library the code's resolve has too is the resolve's.
    clojure = next(i for i, jar in enumerate(jars) if jar.startswith("org.clojure_clojure_"))
    assert clojure < jars.index("cider_cider-nrepl_0.64.1.jar")


def test_nrepl_extra_artifacts_append_on_the_command_line(rule_runner: RuleRunner) -> None:
    """A bare `--nrepl-extra-artifacts=x` adds to the artifacts that were set before it.

    Pants does this for every list option. A value in `[...]` replaces them instead. Here, what
    was set before is an earlier flag. A bare flag adds to the lists in `pants.toml` and
    `~/.pants.rc` too, so an editor's artifacts join a team's.

    This looks at the option only, so nothing is downloaded. The test above checks that an extra
    artifact gets onto the classpath.
    """
    rule_runner.set_options(
        [
            "--nrepl-extra-artifacts=['org.clojure:data.json:2.5.1']",
            f"--nrepl-extra-artifacts={_CIDER_NREPL}",
        ],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )

    requirements = rule_runner.request(NReplSubsystem, []).extra_artifact_requirements()

    coordinates = [requirement.coordinate.to_coord_str() for requirement in requirements]
    assert coordinates == ["org.clojure:data.json:2.5.1", _CIDER_NREPL]


@pytest.mark.parametrize(
    "element",
    [
        "cider/cider-nrepl",
        # Two in one element: the second must not be dropped without a word.
        f"{_CIDER_NREPL} refactor-nrepl:refactor-nrepl:3.11.0",
    ],
)
def test_nrepl_extra_artifact_that_is_no_coordinate_says_which(rule_runner: RuleRunner, element: str) -> None:
    with pytest.raises(ExecutionError) as raised:
        _repl_request(rule_runner, ClojureNRepl, [f"--nrepl-extra-artifacts={element}"])

    message = str(raised.value.wrapped_exceptions[0])
    expected = f"`[nrepl].extra_artifacts` has {element!r}, which is not a Maven coordinate"
    assert expected in message
    assert "`group:artifact:version`" in message


def test_nrepl_middleware_is_one_option_of_nrepls_command_line(rule_runner: RuleRunner) -> None:
    """All of the middleware is passed as one vector, after host and port.

    It is the last of the arguments here, so that arguments after `--`, which Pants appends,
    come after it.
    """
    request = _repl_request(
        rule_runner,
        ClojureNRepl,
        [
            "--nrepl-middleware=cider.nrepl/cider-middleware",
            "--nrepl-middleware=refactor-nrepl.middleware/wrap-refactor",
        ],
    )

    assert request.args[-9:] == (
        *_MAIN[ClojureNRepl],
        "--middleware",
        "[cider.nrepl/cider-middleware refactor-nrepl.middleware/wrap-refactor]",
    )


def test_nrepl_without_middleware_passes_none(rule_runner: RuleRunner) -> None:
    """With `[nrepl].middleware` empty, nREPL's own config files say what the middleware is."""
    request = _repl_request(rule_runner, ClojureNRepl)

    assert "--middleware" not in request.args


# -----------------------------------------------------------------------------------------------
# Which JDK the REPL runs on
#
# The JDK comes from the targets the user asked for. With `load_resolve_sources` on (the
# default) every Clojure target in the resolve is loaded too, and those must not decide it.
# -----------------------------------------------------------------------------------------------

_ALL_REPLS = [ClojureRepl, ClojureNRepl, ClojureRebelRepl]

# No such JDK exists. That makes the JDK a REPL request settles on observable without
# downloading a second real JDK: see `_jdk_asked_of_coursier`.
_NO_SUCH_JDK = "nosuchvendor:99"


def _jdk_asked_of_coursier(rule_runner: RuleRunner, repl: ReplImplementation) -> str:
    """Text that names the JDK Coursier was asked for when the REPL was prepared.

    Pants finds a JDK with `$(cs java-home --jvm=ID)/bin/java -version`. For an ID that does not
    exist Coursier prints nothing, and what happens next depends on the machine:

    - Where there is no `/bin/java` (macOS), the command fails, and the error names the ID.
    - Where there is one (most Linux systems), the command passes and the REPL is prepared on
      that Java. The ID is then in the script Pants writes to put the JDK in place.

    So this returns the error in the first case and the script in the second. Either names
    the JDK that was asked for, and no other.
    """
    try:
        request = rule_runner.request(ReplRequest, [repl])
    except ExecutionError as e:
        return str(e)
    scripts = rule_runner.request(DigestContents, [request.immutable_input_digests[JdkEnvironment.bin_dir]])
    return next(file.content.decode() for file in scripts if file.path == "jdk.sh")


def _two_project_repl(
    rule_runner: RuleRunner, *, jdk_of_a: str | None, jdk_of_z: str | None, extra_args: Iterable[str] = ()
) -> dict[str, Target]:
    """Write projects `a` and `z` in one resolve, each with an optional `jdk`; return their targets."""

    def project(name: str, jdk: str | None) -> dict[str, str]:
        jdk_field = f"jdk='{jdk}', " if jdk else ""
        dependencies = "dependencies=['3rdparty/jvm:org.clojure_clojure']"
        return {
            f"{name}/BUILD": f"clojure_source(name='lib', source='{name}.clj', {jdk_field}{dependencies})",
            f"{name}/{name}.clj": f"(ns {name})\n",
        }

    write_clojure_project(rule_runner, {**project("a", jdk_of_a), **project("z", jdk_of_z)})
    rule_runner.set_options(
        [
            f"--jvm-resolves={repr(JVM_RESOLVES)}",
            "--jvm-default-resolve=jvm-default",
            # Each project directory is a source root: Pants is told so, as pants.toml would tell it.
            "--source-marker-filenames=['BUILD']",
            # Where preparing the missing JDK does not fail, the nREPL and Rebel jars are fetched too.
            _CLOJARS,
            *extra_args,
        ],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    return {name: rule_runner.get_target(Address(name, target_name="lib")) for name in ("a", "z")}


def test_repl_jdk_ignores_targets_that_were_not_requested(rule_runner: RuleRunner) -> None:
    """A target loaded only because it shares the resolve does not choose the JDK.

    `a` sorts before the requested `z` and names a JDK that does not exist. The REPL for `z`
    must start on `z`'s JDK (the default, as `z` names none), so the request succeeds and
    `a`'s JDK is never asked for.
    """
    targets = _two_project_repl(rule_runner, jdk_of_a=_NO_SUCH_JDK, jdk_of_z=None)
    repl = ClojureRepl(targets=(targets["z"],))

    request = rule_runner.request(ReplRequest, [repl])

    assert "clojure.main" in request.args
    asked_for = _jdk_asked_of_coursier(rule_runner, repl)
    assert "--jvm=" in asked_for
    assert _NO_SUCH_JDK not in asked_for
    # `a` really was loaded alongside `z`: its source root is on the classpath.
    classpath_entries = request.args[request.args.index("-cp") + 1].split(":")
    assert {"a", "z"} <= set(classpath_entries)


@pytest.mark.parametrize("repl_type", _ALL_REPLS)
def test_repl_jdk_comes_from_the_requested_target(rule_runner: RuleRunner, repl_type: type[ReplImplementation]) -> None:
    """The requested target's `jdk` is the one prepared, for every shell.

    The requested `z` names a JDK that does not exist, while `a`, which sorts first and is
    loaded with it, names none. Preparing the REPL must therefore ask Coursier for `z`'s JDK.
    """
    targets = _two_project_repl(rule_runner, jdk_of_a=None, jdk_of_z=_NO_SUCH_JDK)

    assert _NO_SUCH_JDK in _jdk_asked_of_coursier(rule_runner, repl_type(targets=(targets["z"],)))


def test_repl_jdk_comes_from_the_requested_target_in_hermetic_mode(rule_runner: RuleRunner) -> None:
    """The same holds with `load_resolve_sources` off, where only the requested targets are loaded."""
    targets = _two_project_repl(rule_runner, jdk_of_a=None, jdk_of_z=_NO_SUCH_JDK, extra_args=["--no-clojure-repl-load-resolve-sources"])

    assert _NO_SUCH_JDK in _jdk_asked_of_coursier(rule_runner, ClojureRepl(targets=(targets["z"],)))


def _jvm_target(name: str, jdk: str | None) -> Target:
    return ClojureSourceTarget({"source": f"{name}.clj", **({"jdk": jdk} if jdk else {})}, Address(name, target_name="lib"))


def test_jdk_requests_for_targets_are_distinct_and_in_order() -> None:
    targets = [
        _jvm_target("a", None),
        _jvm_target("b", "temurin:21"),
        _jvm_target("c", None),
        _jvm_target("d", "temurin:21"),
        _jvm_target("e", "system"),
    ]

    assert _jdk_requests_for(targets) == (JdkRequest.SOURCE_DEFAULT, JdkRequest("temurin:21"), JdkRequest.SYSTEM)


def test_jdk_requests_for_no_jvm_targets_is_the_default() -> None:
    not_a_jvm_target = GenericTarget({}, Address("misc", target_name="group"))
    assert not not_a_jvm_target.has_field(JvmJdkField)

    assert _jdk_requests_for([]) == (JdkRequest.SOURCE_DEFAULT,)
    assert _jdk_requests_for([not_a_jvm_target]) == (JdkRequest.SOURCE_DEFAULT,)


def test_jdk_request_for_a_jvm_target_without_a_jdk_is_the_default() -> None:
    """Any target with a `jdk` field counts, a `jvm_artifact` included; leaving it unset means the default."""
    artifact = JvmArtifactTarget({"group": "g", "artifact": "a", "version": "1"}, Address("3rdparty", target_name="a"))
    assert artifact.has_field(JvmJdkField)

    assert _jdk_requests_for([artifact, _jvm_target("b", "temurin:21")]) == (JdkRequest.SOURCE_DEFAULT, JdkRequest("temurin:21"))


def test_newest_jdk_wins_when_requested_targets_disagree() -> None:
    """Requested targets that name different JDKs get the one with the highest major version.

    That is what Pants' Scala REPL does. A target that names no JDK counts as the default JDK,
    whatever version that turns out to be.
    """
    jdk_11, jdk_21, jdk_17 = (SimpleNamespace(jre_major_version=version) for version in (11, 21, 17))

    assert _newest_jdk([jdk_11, jdk_21, jdk_17]) is jdk_21  # type: ignore[list-item]
    assert _newest_jdk([jdk_17]) is jdk_17  # type: ignore[list-item]

    # Two vendors' builds of one version: the first requested wins.
    other_17 = SimpleNamespace(jre_major_version=17)
    assert _newest_jdk([jdk_11, jdk_17, other_17]) is jdk_17  # type: ignore[list-item]
    assert _newest_jdk([other_17, jdk_17]) is other_17  # type: ignore[list-item]


# -----------------------------------------------------------------------------------------------
# Source roots
#
# The first-party code of a REPL is read from the workspace, by the directories on its classpath
# that namespaces are looked up from. Those are Pants' source roots (`[source]` in pants.toml),
# as they are for `test`, `check` and `package`: a namespace that a REPL can load is then one
# that a test can load, and the other way about.
# -----------------------------------------------------------------------------------------------

_LIB = "clojure_sources(name='lib', dependencies=['3rdparty/jvm:org.clojure_clojure'])"


def _source_roots_of_repl(rule_runner: RuleRunner, files: dict[str, str], address: Address, options: Iterable[str] = ()) -> list[str]:
    write_clojure_project(rule_runner, files)
    rule_runner.set_options(
        [f"--jvm-resolves={JVM_RESOLVES!r}", "--jvm-default-resolve=jvm-default", *options],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    request = rule_runner.request(ReplRequest, [ClojureRepl(targets=(rule_runner.get_target(address),))])
    classpath = request.args[request.args.index("-cp") + 1].split(":")
    return [entry for entry in classpath if not entry.startswith("{chroot}/")]


@pytest.mark.parametrize(
    "options, files, address, source_roots",
    [
        pytest.param(
            ["--source-root-patterns=['src']"],
            {"src/app/BUILD": _LIB, "src/app/core.clj": "(ns app.core)\n"},
            Address("src/app", target_name="lib", relative_file_path="core.clj"),
            ["src"],
            id="a root pattern, and namespaces that follow it",
        ),
        pytest.param(
            ["--source-marker-filenames=['SRC_ROOT']"],
            {"lib/SRC_ROOT": "", "lib/app/BUILD": _LIB, "lib/app/core.clj": "(ns app.core)\n"},
            Address("lib/app", target_name="lib", relative_file_path="core.clj"),
            ["lib"],
            id="a marker file, and namespaces that follow it",
        ),
        pytest.param(
            [],
            {"lib/app/BUILD": _LIB, "lib/app/core.clj": "(ns app.core)\n"},
            Address("lib/app", target_name="lib", relative_file_path="core.clj"),
            ["."],
            id="no root that Pants knows of but the build root, whatever the namespace says",
        ),
        pytest.param(
            ["--source-marker-filenames=['BUILD']"],
            {"lib/app/BUILD": _LIB, "lib/app/core.clj": "(ns app.core)\n"},
            Address("lib/app", target_name="lib", relative_file_path="core.clj"),
            ["lib/app"],
            id="a marker file inside the package directory",
        ),
        pytest.param(
            ["--source-root-patterns=['src']"],
            {"src/scripts/BUILD": _LIB, "src/scripts/run.clj": "(println 1)\n"},
            Address("src/scripts", target_name="lib", relative_file_path="run.clj"),
            ["src"],
            id="a file with no namespace has the root Pants gives it",
        ),
        pytest.param(
            ["--source-root-patterns=['src', 'test']"],
            {
                "src/app/BUILD": _LIB,
                "src/app/core.clj": "(ns app.core)\n",
                "test/app/BUILD": "clojure_tests(name='tests', dependencies=['src/app:lib', '3rdparty/jvm:org.clojure_clojure'])",
                "test/app/core_test.clj": "(ns app.core-test\n  (:require [app.core]))\n",
            },
            Address("test/app", target_name="tests", relative_file_path="core_test.clj"),
            ["src", "test"],
            id="a test, and the source it depends on",
        ),
    ],
)
def test_repl_source_roots_are_those_of_pants(
    rule_runner: RuleRunner, options: list[str], files: dict[str, str], address: Address, source_roots: list[str]
) -> None:
    assert _source_roots_of_repl(rule_runner, files, address, options) == source_roots


def test_repl_does_not_analyse_the_code_to_start() -> None:
    """A REPL is put together without an analysis of anybody's namespaces.

    Here the rules that analyse namespaces, and those that fetch clj-kondo for them, are not
    there to be asked. Finding the source roots used to run clj-kondo on every file that the REPL
    could reach, which is every Clojure file of the resolve.
    """
    rule_runner = RuleRunner(
        rules=[*JVM_BASE_RULES, *repl_rules(), QueryRule(ReplRequest, [ClojureRepl])],
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget, JvmArtifactTarget],
    )

    roots = _source_roots_of_repl(
        rule_runner,
        {"src/app/BUILD": _LIB, "src/app/core.clj": "(ns app.core)\n"},
        Address("src/app", target_name="lib", relative_file_path="core.clj"),
        ["--source-root-patterns=['src']"],
    )

    assert roots == ["src"]
