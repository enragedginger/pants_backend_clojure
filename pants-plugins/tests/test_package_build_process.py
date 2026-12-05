"""End-to-end tests for how the tools.build process that makes a deploy jar is run.

Not what goes into the jar, but the process around it: where it keeps its working files, how
long it may take, and where the jar ends up.
"""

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


def _write(rule_runner: RuleRunner, core: str, deploy_jar_fields: str = 'main="myapp.core"') -> None:
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_sources(name="lib")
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


def test_failed_compile_leaves_its_working_directory_inside_the_sandbox(rule_runner: RuleRunner) -> None:
    """tools.build keeps the working directory of a compile that failed, and says where.

    That used to be the system's temporary directory: a path the user could relate to nothing,
    and a directory nobody ever removed. Now it is `__tmp` in the build's sandbox, which Pants
    removes, or keeps for inspection with `--keep-sandboxes=on_failure`. The path in the
    message is relative, which it can only be for a directory under the process's own.
    """
    _write(rule_runner, "(ns myapp.core (:gen-class))\n\n(defn -main [& args] (undefined-function))\n")

    message = _error(rule_runner)

    assert "undefined-function" in message
    assert "working dir preserved: __tmp/compile-clj" in message


def test_build_that_takes_too_long_is_stopped_and_says_which_option_to_raise(rule_runner: RuleRunner) -> None:
    """Compiling loads the namespace, and a top-level form that does not return holds the build up for ever."""
    _write(rule_runner, "(ns myapp.core (:gen-class))\n\n(Thread/sleep 45000)\n\n(defn -main [& args])\n")
    set_deploy_jar_options(rule_runner, ["--clojure-tools-build-timeout=4"])

    message = _error(rule_runner)

    assert "did not finish within 4 seconds" in message
    assert "myapp.core" in message
    assert "[clojure-tools-build].timeout" in message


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
