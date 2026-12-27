"""End-to-end tests for `pants run` of a `clojure_deploy_jar`."""

from __future__ import annotations

import os
from dataclasses import dataclass
from textwrap import dedent

import pytest
from pants.backend.adhoc import adhoc_tool
from pants.backend.adhoc.target_types import AdhocToolTarget
from pants.build_graph.address import Address
from pants.core.goals import package
from pants.core.goals.run import RunRequest
from pants.core.util_rules import adhoc_process_support
from pants.engine.fs import DigestContents
from pants.engine.process import InteractiveProcess
from pants.engine.rules import QueryRule
from pants.engine.target import GeneratedSources
from pants.testutil.rule_runner import RuleRunner, mock_console
from pants_backend_clojure.goals.package import ClojureDeployJarFieldSet
from pants_backend_clojure.goals.run import rules as run_rules
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    set_deploy_jar_options,
)

# Prints what the tests ask about, and ends with the exit code it is given.
_MAIN = """\
(defn -main [& args]
  (prn (vec args))
  (println "java" (System/getProperty "java.specification.version"))
  (println "dir" (.getCanonicalPath (java.io.File. ".")))
  (println "marker" (System/getProperty "marker"))
  (println "variable" (System/getenv "MARKER"))
  (println "options" (.getInputArguments (java.lang.management.ManagementFactory/getRuntimeMXBean)))
  (flush)
  (System/exit (if (= "fail" (first args)) 3 0)))
"""


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner(
        extra_rules=[
            *package.rules(),
            *run_rules(),
            *adhoc_process_support.rules(),
            *adhoc_tool.rules(),
            QueryRule(RunRequest, [ClojureDeployJarFieldSet]),
            QueryRule(GeneratedSources, [adhoc_tool.GenerateFilesFromAdhocToolRequest]),
        ],
        extra_target_types=[AdhocToolTarget],
    )


def _write(rule_runner: RuleRunner, build: str, sources: dict[str, str]) -> None:
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/myapp/BUILD": build,
            **sources,
        }
    )


@dataclass(frozen=True)
class _Ran:
    exit_code: int
    stdout: str
    stderr: str


def _run(rule_runner: RuleRunner, *args: str, env: dict[str, str] | None = None) -> _Ran:
    """Run `src/myapp:jar` with `args`, starting the process as the `run` goal does.

    The goal itself needs the terminal, which `RuleRunner.run_goal_rule` does not give it.
    """
    target = rule_runner.get_target(Address("src/myapp", target_name="jar"))
    request = rule_runner.request(RunRequest, [ClojureDeployJarFieldSet.create(target)])
    with mock_console(rule_runner.options_bootstrapper) as (_, stdio):
        result = rule_runner.run_interactive_process(
            InteractiveProcess(
                argv=(*request.args, *args),
                env={"PATH": os.environ["PATH"], **(env or {}), **request.extra_env},
                input_digest=request.digest,
                run_in_workspace=True,
                immutable_input_digests=request.immutable_input_digests,
                append_only_caches=request.append_only_caches,
            )
        )
        return _Ran(result.exit_code, stdio.get_stdout(), stdio.get_stderr())


def test_runs_the_compiled_jar(rule_runner: RuleRunner) -> None:
    """The class is one that only the jar's manifest names, from a namespace with a dash."""
    _write(
        rule_runner,
        dedent(
            """\
            clojure_sources(name="lib")
            clojure_deploy_jar(name="jar", main="myapp.the-main", dependencies=[":lib"], jdk="temurin:1.21", output_path="out dir/app.jar")
            """
        ),
        {"src/myapp/the_main.clj": f"(ns myapp.the-main (:gen-class :name com.example.Started))\n{_MAIN}"},
    )

    set_deploy_jar_options(rule_runner, ["--jvm-global-options=-Dmarker=from-global-options", "--jvm-reproducible-jars"])
    result = _run(rule_runner, "--foo", "two words", "", env={"MARKER": "from-the-environment", "JAVA_TOOL_OPTIONS": "-Xmx99m"})

    assert result.exit_code == 0, result.stderr
    lines = result.stdout.splitlines()
    assert lines[0] == '["--foo" "two words" ""]'
    assert "java 21" in lines
    assert f"dir {rule_runner.build_root}" in lines
    assert "marker from-global-options" in lines
    assert "variable from-the-environment" in lines
    # The heap is the user's to set: there is no limit of Pants' for the processes of a build.
    [options] = [line for line in lines if line.startswith("options ")]
    assert "-Xmx99m" in options
    assert options.count("-Xmx") == 1

    assert _run(rule_runner, "fail").exit_code == 3


def test_runs_a_namespace_of_a_source_only_jar(rule_runner: RuleRunner) -> None:
    _write(
        rule_runner,
        dedent(
            """\
            clojure_sources(name="lib")
            clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":lib"])
            """
        ),
        {"src/myapp/core.clj": f"(ns myapp.core)\n{_MAIN}"},
    )

    result = _run(rule_runner, "-m", "myapp.core", "--foo", "bar")

    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines()[0] == '["--foo" "bar"]'


def test_a_target_that_runs_a_tool_can_run_the_jar(rule_runner: RuleRunner) -> None:
    """In a sandbox, as the `runnable` of an `adhoc_tool`."""
    _write(
        rule_runner,
        dedent(
            """\
            clojure_sources(name="lib")
            clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":lib"], restartable=True)
            adhoc_tool(name="generated", runnable=":jar", args=["some text"], output_files=["written.txt"])
            """
        ),
        {
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core (:gen-class))
                (defn -main [text] (spit "written.txt" text))
                """
            )
        },
    )
    target = rule_runner.get_target(Address("src/myapp", target_name="generated"))
    generated = rule_runner.request(GeneratedSources, [adhoc_tool.GenerateFilesFromAdhocToolRequest(rule_runner.make_snapshot({}), target)])
    [file] = rule_runner.request(DigestContents, [generated.snapshot.digest])

    assert (file.path, file.content) == ("src/myapp/written.txt", b"some text")
