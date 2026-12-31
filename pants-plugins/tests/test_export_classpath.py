"""`pants export --resolve=<resolve>`: the JARs of a JVM resolve and a classpath of them and its source roots."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest
from pants.backend.java.target_types import JavaSourcesGeneratorTarget
from pants.backend.java.target_types import rules as java_target_rules
from pants.core.goals import export as export_goal
from pants.core.goals.export import Export, ExportRequest
from pants.core.target_types import ResourcesGeneratorTarget
from pants.core.target_types import rules as core_target_rules
from pants.core.util_rules import distdir
from pants.engine.fs import EMPTY_DIGEST
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.unions import UnionRule
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, GoalRuleResult, RuleRunner
from pants_backend_clojure import register
from pants_backend_clojure.git_dependencies import ClojureGitDepTarget
from pants_backend_clojure.goals.export import ExportJvmClasspathsRequest
from pants_backend_clojure.goals.export import rules as export_rules
from pants_backend_clojure.target_types import ClojureTestsGeneratorTarget
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, deploy_jar_rule_runner, local_jar_artifacts

_CLOJURE_JARS = [
    "org.clojure_clojure_1.12.3.jar",
    "org.clojure_core.specs.alpha_0.4.74.jar",
    "org.clojure_spec.alpha_0.5.238.jar",
]
_PROJECT = {
    "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
    "3rdparty/jvm/default.lock": CLOJURE_LOCKFILE,
    "project/BUILD": (
        "clojure_sources(name='lib', sources=['src/**/*.clj'], dependencies=[':conf'])\n"
        "clojure_tests(name='tests', sources=['test/**/*.clj'])\n"
        "java_sources(name='java', sources=['java/**/*.java'])\n"
        "resources(name='conf', sources=['resources/**'])\n"
        "resources(name='unused', sources=['unused/**'])\n"
    ),
    "project/src/app/core.clj": "(ns app.core)\n(def answer 42)\n",
    "project/test/app/core_test.clj": "(ns app.core-test (:require [app.core]))\n",
    "project/java/app/Thing.java": "package app; public class Thing {}\n",
    "project/resources/conf.edn": "{}\n",
    "project/unused/other.edn": "{}\n",
}
_ROOTS = "--source-root-patterns=['src', 'test', 'java', 'resources', 'unused']"


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner(
        extra_rules=[*export_goal.rules(), *export_rules(), *distdir.rules(), *core_target_rules(), *java_target_rules()],
        extra_target_types=[ClojureGitDepTarget, ClojureTestsGeneratorTarget, JavaSourcesGeneratorTarget, ResourcesGeneratorTarget],
    )


def _export(
    rule_runner: RuleRunner,
    *resolves: str,
    options: tuple[str, ...] = (_ROOTS,),
    jvm_resolves: dict[str, str] | None = None,
) -> GoalRuleResult:
    return rule_runner.run_goal_rule(
        Export,
        global_args=[
            f"--jvm-resolves={jvm_resolves or {'jvm-default': '3rdparty/jvm/default.lock'}}",
            "--jvm-default-resolve=jvm-default",
            *options,
        ],
        args=[f"--resolve={resolve}" for resolve in resolves],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )


def _classpath(rule_runner: RuleRunner, resolve: str = "jvm-default", dist: str = "dist") -> list[str]:
    """The classpath that was written, from the build root. It has to be one line of absolute paths."""
    content = Path(rule_runner.build_root, dist, "export/jvm", resolve, "classpath").read_text()
    [line, rest] = content.split("\n")
    assert rest == ""
    paths = line.split(os.pathsep)
    for path in paths:
        assert os.path.isabs(path)
        assert os.path.normpath(path) == path
        assert os.path.exists(path)
    return [os.path.relpath(path, rule_runner.build_root) for path in paths]


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


def test_source_roots_and_jars(rule_runner: RuleRunner, caplog) -> None:
    rule_runner.write_files(_PROJECT)

    result = _export(rule_runner, "jvm-default")

    assert result.exit_code == 0
    assert _classpath(rule_runner) == [
        "project/resources",
        "project/src",
        "project/test",
        "project/java",
        *(f"dist/export/jvm/jvm-default/{jar}" for jar in _CLOJURE_JARS),
    ]
    assert "Wrote the classpath of the resolve `jvm-default` (4 source roots, 3 JARs) to dist/export/jvm/jvm-default" in result.stdout
    assert _warnings(caplog) == []


def test_a_jvm_runs_with_it(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(_PROJECT)
    _export(rule_runner, "jvm-default")
    classpath = Path(rule_runner.build_root, "dist/export/jvm/jvm-default/classpath").read_text().strip()

    code = '(require \'app.core) (print app.core/answer (some? (clojure.java.io/resource "conf.edn")))'
    jdk = rule_runner.request(JdkEnvironment, [JdkRequest.SOURCE_DEFAULT])
    process = rule_runner.request(
        Process,
        [
            JvmProcess(
                jdk=jdk,
                classpath_entries=[classpath],
                argv=["clojure.main", "-e", code],
                input_digest=EMPTY_DIGEST,
                description="Load the project's code from the exported classpath",
                use_nailgun=False,
            )
        ],
    )
    ran = rule_runner.request(FallibleProcessResult, [process])

    assert ran.stdout.decode() == "42 true", ran.stderr.decode()


def test_root_that_is_the_build_root(rule_runner: RuleRunner) -> None:
    """The bare path: clojure-lsp compares it, as it is written, with the one it works out itself."""
    rule_runner.write_files({**_PROJECT, "project/BUILD": "clojure_sources(name='lib', sources=['src/**/*.clj'])\n"})

    _export(rule_runner, "jvm-default", options=("--source-root-patterns=['/']",))

    assert _classpath(rule_runner)[0] == "."


def test_other_dist_directory(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(_PROJECT)

    _export(rule_runner, "jvm-default", options=(_ROOTS, "--pants-distdir=out/built"))

    assert _classpath(rule_runner, dist="out/built")[-1] == f"out/built/export/jvm/jvm-default/{_CLOJURE_JARS[-1]}"


def test_resolves_are_kept_apart_and_exported_anew(rule_runner: RuleRunner) -> None:
    resolves = {"jvm-default": "3rdparty/jvm/default.lock", "other": "3rdparty/other/other.lock"}

    def other(jar: str) -> dict:
        return local_jar_artifacts({jar: {"x.txt": "x"}}, resolve="other", directory="3rdparty/other", lockfile="3rdparty/other/other.lock")

    rule_runner.write_files(
        {
            **_PROJECT,
            **other("first"),
            "more/BUILD": "java_sources(name='java', sources=['java/*.java'], resolve='other')\n",
            "more/java/X.java": "public class X {}\n",
        }
    )
    assert _export(rule_runner, "jvm-default", "other", jvm_resolves=resolves).exit_code == 0
    assert _classpath(rule_runner, "other") == ["more/java", "dist/export/jvm/other/com.example_first_1.0.jar"]
    assert "more/java" not in _classpath(rule_runner)

    rule_runner.write_files(other("second"))
    assert _export(rule_runner, "other", jvm_resolves=resolves).exit_code == 0
    assert _classpath(rule_runner, "other") == ["more/java", "dist/export/jvm/other/com.example_second_1.0.jar"]
    exported = os.listdir(os.path.join(rule_runner.build_root, "dist/export/jvm/other"))
    assert sorted(exported) == ["classpath", "com.example_second_1.0.jar"]


def test_lockfile_that_is_behind_the_targets_is_exported_with_a_note(rule_runner: RuleRunner) -> None:
    """On every export, and not only on the first, whose result Pants remembers."""
    added = "jvm_artifact(name='json', group='org.clojure', artifact='data.json', version='2.5.1')\n"
    rule_runner.write_files({**_PROJECT, "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD + added})

    for _ in range(2):
        result = _export(rule_runner, "jvm-default")

        assert result.exit_code == 0
        assert len(_classpath(rule_runner)) == 7
        assert "OUT OF DATE because the `jvm_artifact` targets have changed since `3rdparty/jvm/default.lock`" in result.stdout
        assert "pants generate-lockfiles --resolve=jvm-default" in result.stdout


def test_no_lockfile(rule_runner: RuleRunner) -> None:
    rule_runner.write_files({path: content for path, content in _PROJECT.items() if not path.endswith(".lock")})

    with pytest.raises(ExecutionError) as raised:
        _export(rule_runner, "jvm-default")

    assert "The lockfile `3rdparty/jvm/default.lock` of the resolve `jvm-default` does not exist" in str(raised.value)
    assert "pants generate-lockfiles --resolve=jvm-default" in str(raised.value)


def _error(rule_runner: RuleRunner, *resolves: str, jvm_resolves: dict[str, str] | None = None) -> str:
    with pytest.raises(ExecutionError) as raised:
        _export(rule_runner, *resolves, jvm_resolves=jvm_resolves)
    return str(raised.value.wrapped_exceptions[0])


def test_error_says_which_resolve_has_the_unreadable_lockfile(rule_runner: RuleRunner) -> None:
    rule_runner.write_files({**_PROJECT, "3rdparty/bad.lock": f"<<<<<<< HEAD\n{CLOJURE_LOCKFILE}"})

    message = _error(
        rule_runner, "jvm-default", "bad", jvm_resolves={"jvm-default": "3rdparty/jvm/default.lock", "bad": "3rdparty/bad.lock"}
    )

    assert "The lockfile `3rdparty/bad.lock` of the resolve `bad` cannot be read" in message
    assert "pants generate-lockfiles --resolve=bad" in message


@pytest.mark.parametrize("what", ["file_gone", "target_gone", "target_is_no_local_jar_now", "file_replaced"])
def test_local_jar_that_the_lockfile_is_wrong_about(rule_runner: RuleRunner, what: str) -> None:
    """Pants' own errors for these are of an index, an address or a checksum, and name no resolve."""
    files = local_jar_artifacts({"kept": {"a.txt": "a"}, "changed": {"b.txt": "b"}})
    lines = str(files["3rdparty/jvm/BUILD"]).splitlines(keepends=True)
    match what:
        case "file_gone":
            del files["3rdparty/jvm/changed.jar"]
        case "target_gone":
            files["3rdparty/jvm/BUILD"] = lines[0]
        case "target_is_no_local_jar_now":
            files["3rdparty/jvm/BUILD"] = lines[0] + lines[1].replace(", jar='changed.jar'", "")
        case "file_replaced":
            files["3rdparty/jvm/changed.jar"] = files["3rdparty/jvm/kept.jar"]
    rule_runner.write_files(files)

    message = _error(rule_runner, "jvm-default")

    assert "The JARs of the resolve `jvm-default` could not be fetched" in message
    assert "`3rdparty/jvm/default.lock` is out of date" in message
    assert "pants generate-lockfiles --resolve=jvm-default" in message


def test_git_library_whose_jar_was_not_fetched(rule_runner: RuleRunner) -> None:
    """One thing to do, and it is not to generate the lockfile again."""
    files = local_jar_artifacts({"lib": {"lib.clj": "(ns lib)"}}, coordinates={"lib": ("acme", "lib")})
    files["3rdparty/jvm/BUILD"] = (
        f"clojure_git_dep(name='lib', group='acme', artifact='lib', git_url='https://example.com/lib', git_sha='{'a' * 40}')\n"
    )
    rule_runner.write_files(files)

    message = _error(rule_runner, "jvm-default")

    assert "Run `pants fetch-git-deps 3rdparty/jvm:lib`" in message
    assert "generate-lockfiles" not in message


def test_name_that_is_no_jvm_resolve_is_left_to_the_goal(rule_runner: RuleRunner) -> None:
    """And no target is looked at for it: a BUILD file that cannot be read does not matter."""
    rule_runner.write_files({**_PROJECT, "broken/BUILD": "this is not Python"})

    with pytest.raises(ExecutionError) as raised:
        _export(rule_runner, "some-python-resolve")

    assert "Unrecognized resolve name" in str(raised.value)
    assert "broken/BUILD" not in str(raised.value)


def test_the_backend_registers_the_exporter() -> None:
    """Without its union rule, Pants leaves an exporter out and says nothing of it."""
    assert UnionRule(ExportRequest, ExportJvmClasspathsRequest) in register.rules()
