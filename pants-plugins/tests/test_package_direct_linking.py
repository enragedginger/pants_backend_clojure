"""End-to-end tests for `direct_linking` on `clojure_deploy_jar`.

With direct linking the compiler turns a call to a function into a static call on that
function's class. Without it, every call fetches the function from its var first, which is
what lets a var be given a new function while the program runs. So the two differ in the
bytecode, and in what a program sees after it redefines a var.
"""

from __future__ import annotations

import logging
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    deploy_jar_rule_runner,
    jar_path,
    open_built_jar,
    package_deploy_jar,
    run_built_jar,
)

_JAR = Address("src/myapp", target_name="jar")

_CORE = dedent(
    """\
    (ns myapp.core
      (:require [myapp.util :as util])
      (:gen-class))

    (defn greeting [] "original")

    (defn ^:redef flexible [] "original")

    (defn -main [& args]
      (alter-var-root #'greeting (constantly (fn [] "redefined")))
      (alter-var-root #'flexible (constantly (fn [] "redefined")))
      (println "greeting:" (greeting))
      (println "flexible:" (flexible))
      (println "util:" (util/outer)))
    """
)
# A namespace that is compiled because the main one requires it, as a library shipped as
# source would be.
_UTIL = dedent(
    """\
    (ns myapp.util)

    (defn inner [] "inner")

    (defn outer [] (inner))
    """
)


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


def _package(rule_runner: RuleRunner, deploy_jar_fields: str) -> BuiltPackage:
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
            "src/myapp/core.clj": _CORE,
            "src/myapp/util.clj": _UTIL,
        }
    )
    return package_deploy_jar(rule_runner, _JAR)


def _class(rule_runner: RuleRunner, built: BuiltPackage, path: str) -> bytes:
    with open_built_jar(rule_runner, built) as jar:
        return jar.read(path)


def _run(rule_runner: RuleRunner, built: BuiltPackage) -> list[str]:
    result = run_built_jar(rule_runner, built, ["-jar", jar_path(built)])
    assert result.exit_code == 0, result.stderr.decode()
    return result.stdout.decode().splitlines()


def test_direct_linking_makes_calls_static(rule_runner: RuleRunner) -> None:
    built = _package(rule_runner, 'main="myapp.core", direct_linking=True')

    # The class of `-main` names the class of the function it calls, to call it directly. (It
    # still fetches `flexible` from its var: that one is marked ^:redef.)
    assert b"myapp/core$greeting" in _class(rule_runner, built, "myapp/core$_main.class")
    # So does a namespace compiled along with the main one, and there no var is gone through.
    outer_class = _class(rule_runner, built, "myapp/util$outer.class")
    assert b"myapp/util$inner" in outer_class
    assert b"getRawRoot" not in outer_class

    # A compiled caller keeps calling the function it was compiled against, except where the
    # var is marked ^:redef.
    assert _run(rule_runner, built) == ["greeting: original", "flexible: redefined", "util: inner"]


@pytest.mark.parametrize("fields", ['main="myapp.core"', 'main="myapp.core", direct_linking=False'], ids=["by_default", "set_to_false"])
def test_without_direct_linking_calls_go_through_vars(rule_runner: RuleRunner, fields: str) -> None:
    built = _package(rule_runner, fields)

    # Each function is fetched from its var when called, and a caller's class does not name
    # the class of what it calls.
    assert b"myapp/core$greeting" not in _class(rule_runner, built, "myapp/core$_main.class")
    outer_class = _class(rule_runner, built, "myapp/util$outer.class")
    assert b"getRawRoot" in outer_class
    assert b"myapp/util$inner" not in outer_class

    # Redefining a var changes what its callers get.
    assert _run(rule_runner, built) == ["greeting: redefined", "flexible: redefined", "util: inner"]


def test_direct_linking_on_a_source_only_jar_is_warned_about(rule_runner: RuleRunner, caplog) -> None:
    """Nothing is compiled for such a jar, so there is nothing to link. Whoever set the field expected an effect."""
    built = _package(rule_runner, 'main="clojure.main", direct_linking=True')

    with open_built_jar(rule_runner, built) as jar:
        assert "myapp/core.clj" in jar.namelist()
        assert "myapp/core$_main.class" not in jar.namelist()
    [warning] = _warnings(caplog)
    assert "direct_linking" in warning
    assert "src/myapp:jar" in warning
    assert 'main="clojure.main"' in warning


def test_no_warning_about_direct_linking_when_it_is_not_set_on_a_source_only_jar(rule_runner: RuleRunner, caplog) -> None:
    _package(rule_runner, 'main="clojure.main"')

    assert _warnings(caplog) == []


_PLATFORM_API = '(ns platform.api)\n\n(defn greet [] "hello from the platform")\n'


@pytest.mark.parametrize("direct_linking", [True, False], ids=["direct_linking", "without"])
def test_direct_linking_ties_the_jar_to_the_classes_of_a_provided_namespace(rule_runner: RuleRunner, caplog, direct_linking: bool) -> None:
    """A provided namespace is compiled against and left out; where the jar runs, it is supplied as source.

    Without direct linking the jar's code looks the function up by name when it runs, and
    finds it. With it, the jar's code calls a class that is nowhere: the source is loaded, but
    into a class loader the jar's classes do not look in. Pants cannot know how the namespace
    will be supplied, so it warns.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "src/platform/BUILD": "clojure_sources(name='api')\n",
            "src/platform/api.clj": _PLATFORM_API,
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_sources(name="lib")
                clojure_deploy_jar(
                    name="jar", main="myapp.core", dependencies=[":lib"], provided=["src/platform:api"], direct_linking={direct_linking}
                )
                """
            ),
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core
                  (:require [platform.api :as api])
                  (:gen-class))

                (defn -main [& args]
                  (println (api/greet)))
                """
            ),
        }
    )

    built = package_deploy_jar(rule_runner, _JAR)
    result = run_built_jar(rule_runner, built, "myapp.core", {"platform/api.clj": _PLATFORM_API})

    if direct_linking:
        [warning] = _warnings(caplog)
        assert "`direct_linking` is on" in warning
        assert "provided namespaces" in warning
        assert result.exit_code != 0
        assert "NoClassDefFoundError: platform/api$greet" in result.stderr.decode()
    else:
        assert _warnings(caplog) == []
        assert result.exit_code == 0, result.stderr.decode()
        assert result.stdout.decode().strip() == "hello from the platform"
