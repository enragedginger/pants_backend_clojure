"""Tests of the Rebel Readline REPL: the command line it is started with, and where its JARs come from.

Rebel Readline wants a terminal, so no test here starts one. What Pants would start is in the
`ReplRequest`, and that is what is looked at.
"""

from __future__ import annotations

import importlib.resources
from collections.abc import Iterable
from pathlib import Path

import pytest
from pants.core.goals import generate_lockfiles
from pants.core.goals.generate_lockfiles import GenerateLockfilesGoal
from pants.core.goals.repl import ReplRequest
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.jvm.resolve.coursier_fetch import CoursierResolvedLockfile
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.goals.repl import ClojureRebelRepl
from pants_backend_clojure.goals.repl import rules as repl_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourcesGeneratorTarget, ClojureSourceTarget
from tests.clojure_test_fixtures import JVM_BASE_RULES, JVM_RESOLVES, write_clojure_project

_MAIN = ("clojure.main", "-m", "rebel-readline.main")
_REBEL = "com.bhauman_rebel-readline_0.1.4.jar"
# Rebel Readline is on Clojars, which is not among the repositories Pants has unless it is told.
_CLOJARS = "--coursier-repos=['https://repo.clojars.org/', 'https://repo1.maven.org/maven2']"


@pytest.fixture
def rule_runner() -> RuleRunner:
    return RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *namespace_analysis_rules(),
            *repl_rules(),
            *generate_lockfiles.rules(),
            QueryRule(ReplRequest, [ClojureRebelRepl]),
        ],
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget, JvmArtifactTarget],
    )


def _shipped() -> bytes:
    """The lockfile that comes with the plugin, found as the rule finds it: beside the code."""
    return importlib.resources.files("pants_backend_clojure.subsystems").joinpath("rebel_readline.lock").read_bytes()


def _rebel_request(rule_runner: RuleRunner, options: Iterable[str] = (), files: dict[str, str] | None = None) -> ReplRequest:
    write_clojure_project(
        rule_runner,
        {
            "src/app/BUILD": "clojure_sources(name='lib', dependencies=['3rdparty/jvm:org.clojure_clojure'])",
            "src/app/core.clj": "(ns app.core)\n",
            **(files or {}),
        },
    )
    rule_runner.set_options(
        [f"--jvm-resolves={JVM_RESOLVES!r}", "--jvm-default-resolve=jvm-default", "--source-root-patterns=['src']", _CLOJARS, *options],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    tgt = rule_runner.get_target(Address(spec_path="src/app", target_name="lib", relative_file_path="core.clj"))
    return rule_runner.request(ReplRequest, [ClojureRebelRepl(targets=(tgt,))])


def _jars(request: ReplRequest) -> list[str]:
    """The names of the JARs on the classpath of the command line, in its order."""
    bash, prepare_jdk, java, cp_flag, classpath, *_ = request.args
    assert cp_flag == "-cp"
    source_root, *jars = classpath.split(":")
    assert source_root == "src"
    assert all(jar.startswith("{chroot}/") and jar.endswith(".jar") for jar in jars)
    return [jar.rsplit("/", 1)[-1] for jar in jars]


def test_rebel_is_started_with_the_jars_of_the_lockfile_that_comes_with_the_plugin(rule_runner: RuleRunner) -> None:
    """With nothing set, Rebel Readline is the JARs of the lockfile shipped as a resource of the package.

    That it is the lockfile which says so, and not a resolve that comes to the same JARs, is what
    the next test shows.
    """
    request = _rebel_request(rule_runner)

    bash, prepare_jdk, java, cp_flag, classpath, *rest = request.args
    assert bash.endswith("/bash")
    assert (prepare_jdk, java) == ("{chroot}/__jdk/jdk.sh", "{chroot}/__java_home/bin/java")
    assert tuple(rest) == ("-Dclojure.main.report=stderr", *_MAIN)
    assert request.run_in_workspace is True

    jars = _jars(request)
    of_the_lockfile = [entry.file_name for entry in CoursierResolvedLockfile.from_serialized(_shipped()).entries]
    assert _REBEL in of_the_lockfile
    # Rebel Readline's JARs are the last ones, and all of them are there.
    assert sorted(jars[-len(of_the_lockfile) :]) == sorted(of_the_lockfile)
    # What is before them is the code's own: its Clojure, which is the one that is run. Rebel
    # Readline was built with another, which is among its JARs and comes later.
    of_the_code = jars[: -len(of_the_lockfile)]
    assert "org.clojure_clojure_1.12.3.jar" in of_the_code
    assert [jar for jar in jars if jar.startswith("org.clojure_clojure_")] == [
        "org.clojure_clojure_1.12.3.jar",
        "org.clojure_clojure_1.8.0.jar",
    ]


def test_rebel_is_made_of_what_its_lockfile_names_and_of_nothing_else(rule_runner: RuleRunner) -> None:
    """A lockfile with one of the shipped one's entries gives that one JAR.

    Were the JARs worked out from Rebel Readline's coordinate, as they used to be, there would be
    seventeen of them whatever the lockfile said.
    """
    header, *entries = _shipped().decode().split("\n[[entries]]\n")
    kept = [entry for entry in entries if f'file_name = "{_REBEL}"' in entry]
    assert len(kept) == 1
    one = header + "".join(f"\n[[entries]]\n{entry}" for entry in kept)

    request = _rebel_request(rule_runner, ["--rebel-repl-lockfile=locks/one.lock"], {"locks/one.lock": one})

    jars = _jars(request)
    assert jars[-1] == _REBEL
    assert not any(jar.startswith(("org.jline_", "compliment_", "cljfmt_")) for jar in jars)
    assert [jar for jar in jars if jar.startswith("org.clojure_clojure_")] == ["org.clojure_clojure_1.12.3.jar"]


def test_another_version_of_rebel_is_used_once_it_has_a_lockfile(rule_runner: RuleRunner) -> None:
    """What the error for a version with no lockfile tells the user to do, done.

    `[rebel-repl].version` and `.lockfile` set, `pants generate-lockfiles --resolve=rebel-repl`
    run, and the Rebel Readline of that lockfile is the one the REPL is started with.
    """
    another_version = ["--rebel-repl-version=0.1.5", "--rebel-repl-lockfile=locks/rebel-repl.lock"]

    generated = rule_runner.run_goal_rule(
        GenerateLockfilesGoal, global_args=[_CLOJARS, *another_version], args=["--resolve=rebel-repl"], env_inherit=PYTHON_BOOTSTRAP_ENV
    )
    assert generated.exit_code == 0
    lockfile = Path(rule_runner.build_root, "locks/rebel-repl.lock").read_text()
    assert '"com.bhauman:rebel-readline:0.1.5,url=not_provided,jar=not_provided"' in lockfile

    # The goal wrote the file to the workspace behind the back of the test's scheduler, which
    # watches no files: writing it again, with what it has, is how a test tells it of a change.
    jars = _jars(_rebel_request(rule_runner, another_version, {"locks/rebel-repl.lock": lockfile}))

    assert "com.bhauman_rebel-readline_0.1.5.jar" in jars
    assert _REBEL not in jars


def test_another_version_of_rebel_with_no_lockfile_for_it_says_what_to_do(rule_runner: RuleRunner) -> None:
    """`[rebel-repl].version` used to be all there was to set. It now wants a lockfile beside it."""
    with pytest.raises(ExecutionError) as raised:
        _rebel_request(rule_runner, ["--rebel-repl-version=0.1.5"])

    message = str(raised.value.wrapped_exceptions[0])
    assert "`[rebel-repl].version` is set to 0.1.5" in message
    assert "is for Rebel Readline 0.1.4" in message
    assert "`[rebel-repl].lockfile`" in message
    assert "pants generate-lockfiles --resolve=rebel-repl" in message


def test_rebel_jvm_options_come_after_those_of_any_repl(rule_runner: RuleRunner) -> None:
    """`[rebel-repl].jvm_options` are Rebel Readline's own, and the last: a JVM takes the last of two settings."""
    request = _rebel_request(
        rule_runner,
        [
            "--jvm-global-options=['-Dfor.every.jvm=1']",
            "--clojure-repl-jvm-options=['-Xmx3g', '-Dset.twice=repl']",
            "--rebel-repl-jvm-options=['-Dset.twice=rebel']",
        ],
    )

    assert request.args[5 : -len(_MAIN)] == (
        "-Dfor.every.jvm=1",
        "-Dclojure.main.report=stderr",
        "-Xmx3g",
        "-Dset.twice=repl",
        "-Dset.twice=rebel",
    )
    assert request.args[-len(_MAIN) :] == _MAIN
