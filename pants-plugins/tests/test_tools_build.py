"""Tests of the tools.build subsystem with nothing else registered but what a JVM tool needs.

The classpath of the default version is tested in test_tools_build_tool.py, among the tests of
how tools.build is run. Here is the path of a user who wants another version of it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pants.core.goals import generate_lockfiles
from pants.core.goals.generate_lockfiles import GenerateLockfilesGoal
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.jvm.resolve import coursier_fetch
from pants.jvm.resolve.coursier_fetch import ToolClasspath
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.subsystems.tools_build import ToolsBuildClasspathRequest
from pants_backend_clojure.subsystems.tools_build import rules as tools_build_rules


@pytest.fixture
def rule_runner() -> RuleRunner:
    return RuleRunner(
        rules=[
            *tools_build_rules(),
            *coursier_fetch.rules(),
            *generate_lockfiles.rules(),
            QueryRule(ToolClasspath, [ToolsBuildClasspathRequest]),
        ],
    )


_ANOTHER_VERSION = ["--clojure-tools-build-version=0.10.5", "--clojure-tools-build-lockfile=locks/tools-build.lock"]


def test_another_version_is_used_once_it_has_a_lockfile(rule_runner: RuleRunner) -> None:
    """What the error for a version with no lockfile tells the user to do, done.

    `[clojure-tools-build].version` and `.lockfile` set, `pants generate-lockfiles
    --resolve=clojure-tools-build` run, and the tools.build of that lockfile is the one used.
    """
    generated = rule_runner.run_goal_rule(
        GenerateLockfilesGoal, global_args=_ANOTHER_VERSION, args=["--resolve=clojure-tools-build"], env_inherit=PYTHON_BOOTSTRAP_ENV
    )
    assert generated.exit_code == 0
    lockfile = Path(rule_runner.build_root, "locks/tools-build.lock").read_text()
    assert '"io.github.clojure:tools.build:0.10.5,url=not_provided,jar=not_provided"' in lockfile

    # The goal wrote the file to the workspace behind the back of the test's scheduler, which
    # watches no files: writing it again, with what it has, is how a test tells it of a change.
    rule_runner.write_files({"locks/tools-build.lock": lockfile})
    rule_runner.set_options(_ANOTHER_VERSION, env_inherit=PYTHON_BOOTSTRAP_ENV)
    jars = list(rule_runner.request(ToolClasspath, [ToolsBuildClasspathRequest()]).classpath_entries())

    assert "io.github.clojure_tools.build_0.10.5.jar" in jars
    assert not any("tools.build_0.10.11" in jar for jar in jars)


def test_lockfile_that_is_not_there_yet_says_how_to_make_it(rule_runner: RuleRunner) -> None:
    rule_runner.set_options(_ANOTHER_VERSION, env_inherit=PYTHON_BOOTSTRAP_ENV)

    with pytest.raises(ExecutionError) as raised:
        rule_runner.request(ToolClasspath, [ToolsBuildClasspathRequest()])

    message = str(raised.value.wrapped_exceptions[0])
    assert "No lockfile found at locks/tools-build.lock" in message
    assert "generate-lockfiles --resolve=clojure-tools-build" in message


def test_default_lockfile_cannot_be_regenerated_in_place_by_its_resolve_name_alone(rule_runner: RuleRunner) -> None:
    """Pants refuses to generate a lockfile for a tool that uses the one shipped with it, and says why.

    That is why docs/releasing.md has a command with `--clojure-tools-build-lockfile=<the file
    in this repository>` for regenerating the shipped one.
    """
    with pytest.raises(ExecutionError) as raised:
        rule_runner.run_goal_rule(GenerateLockfilesGoal, args=["--resolve=clojure-tools-build"], env_inherit=PYTHON_BOOTSTRAP_ENV)

    message = str(raised.value)
    assert "clojure-tools-build is a tool using its default lockfile" in message
    assert "`[clojure-tools-build].lockfile`" in message
