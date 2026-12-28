"""Tests for the `aot_namespaces` field of `clojure_deploy_jar`: compiling more than `main` leads to."""

from __future__ import annotations

import logging
from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.target import InvalidFieldException
from pants.testutil.rule_runner import RuleRunner
from pants_backend_clojure.target_types import ClojureAotNamespacesField
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    built_jar_entries,
    deploy_jar_rule_runner,
    local_jar_artifacts,
    open_built_jar,
    package_deploy_jar,
    run_built_jar,
    set_deploy_jar_options,
)

_ADDRESS = Address("src/my_app", target_name="jar")

# The main namespace requires `my-app.shapes` and looks the rest up as it runs.
_APP = {
    "src/my_app/core.clj": dedent(
        """\
        (ns my-app.core
          (:require [my-app.shapes :as shapes])
          (:gen-class))

        (defn -main [& handlers]
          (println "main" (shapes/area (shapes/->Square 2)))
          (doseq [handler handlers]
            (println handler ((requiring-resolve (symbol handler "handle"))))))
        """
    ),
    # Loading it says so. When it is loaded twice in one JVM, the squares of the first time are none of the second.
    "src/my_app/shapes.clj": dedent(
        """\
        (ns my-app.shapes)

        (println "LOADED shapes")
        (defprotocol Shape (area [this]))
        (defrecord Square [side] Shape (area [_] (* side side)))
        """
    ),
    "src/my_app/handlers.clj": "(ns my-app.handlers)\n\n(defn handle [] :root)\n",
    "src/my_app/handlers/squares.clj": dedent(
        """\
        (ns my-app.handlers.squares
          (:require [my-app.shapes :as shapes]))

        (def square (shapes/->Square 3))
        (defn handle [] (shapes/area square))
        """
    ),
    "src/my_app/handlers/dev_tools.clj": "(ns my-app.handlers.dev-tools)\n\n(defn handle [] :dev)\n",
    "src/my_app/handlers_of_others.clj": "(ns my-app.handlers-of-others)\n\n(defn handle [] :others)\n",
}
_LIBRARY = {"plugin": {"some_lib/plugin.clj": "(ns some-lib.plugin)\n\n(defn handle [] :library)\n"}}


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


def _write(
    rule_runner: RuleRunner, fields: str, *, files: dict[str, str] | None = None, dependencies: str = '":app", ":dev", *PLUGIN'
) -> None:
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            **local_jar_artifacts(
                _LIBRARY,
                resolve="java17",
                directory="3rdparty/local",
                lockfile="locks/jvm/java17.lock.jsonc",
                extra_lockfile=CLOJURE_LOCKFILE,
            ),
            **_APP,
            **(files or {}),
            "src/my_app/BUILD": dedent(
                f"""\
                PLUGIN = ["3rdparty/local:plugin"]
                clojure_sources(name="app", sources=["**/*.clj", "!handlers/dev_tools.clj"])
                clojure_source(name="dev", source="handlers/dev_tools.clj")
                clojure_deploy_jar(name="jar", dependencies=[{dependencies}], {fields})
                """
            ),
        }
    )


def _compiled(entries: set[str]) -> set[str]:
    """The namespaces of the application and the library that have a loader class in the jar."""
    suffix = "__init.class"
    return {
        entry.removesuffix(suffix) for entry in entries if entry.endswith(suffix) and entry.startswith(("my_app/", "some_lib/", "pants"))
    }


def _error(rule_runner: RuleRunner) -> str:
    with pytest.raises(ExecutionError) as raised:
        package_deploy_jar(rule_runner, _ADDRESS)
    return str(raised.value.wrapped_exceptions[0])


_REQUIRED = {"my_app/core", "my_app/shapes"}


@pytest.mark.parametrize(
    ("aot_namespaces", "compiled"),
    [
        (None, set()),
        ([], set()),
        (["my-app.core"], set()),
        (["my-app.handlers"], {"my_app/handlers"}),
        (["my-app.handlers.**"], {"my_app/handlers", "my_app/handlers/squares", "my_app/handlers/dev_tools"}),
        (["!my-app.handlers.dev-tools", "my-app.handlers.**"], {"my_app/handlers", "my_app/handlers/squares"}),
        (["my-app.handlers.**", "!my-app.handlers.**", "some-lib.plugin"], {"some_lib/plugin"}),
        # Names as the files have them. `require` would take `my_app.shapes` for one that is not loaded yet.
        (
            ["my_app.core", "my_app.shapes", "my_app.handlers.**", "!my_app.handlers.dev_tools"],
            {"my_app/handlers", "my_app/handlers/squares"},
        ),
        # What another namespace requires is compiled, whatever is taken out.
        (
            ["my-app.**", "!my-app.shapes", "!my-app.handlers.dev-tools"],
            {"my_app/handlers", "my_app/handlers/squares", "my_app/handlers_of_others"},
        ),
    ],
)
def test_namespaces_that_are_compiled(rule_runner: RuleRunner, aot_namespaces: list[str] | None, compiled: set[str]) -> None:
    _write(rule_runner, f'main="my-app.core", aot_namespaces={aot_namespaces!r}')

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _ADDRESS))

    assert _compiled(entries) == _REQUIRED | compiled
    # Nothing is left of the namespace that had the others compiled.
    assert not [entry for entry in entries if "aot" in entry and entry.startswith("pants")]


@pytest.mark.parametrize(("direct_linking", "reproducible"), [(False, False), (True, False), (True, True)])
def test_jar_with_more_namespaces_compiled_runs(rule_runner: RuleRunner, caplog, direct_linking: bool, reproducible: bool) -> None:
    """The record and protocol that `main` and another namespace use are compiled once, and are the same for both."""
    caplog.set_level(logging.DEBUG)
    _write(
        rule_runner,
        f'main="my-app.core", aot_namespaces=["my-app.handlers.**", "my-app.shapes", "some-lib.plugin"], direct_linking={direct_linking}',
    )

    set_deploy_jar_options(rule_runner, [f"--jvm-reproducible-jars={reproducible}"])

    built = package_deploy_jar(rule_runner, _ADDRESS)

    # `requiring-resolve` finds them either way, and would compile them as the jar runs. So it would with a class that is no newer.
    with open_built_jar(rule_runner, built) as jar:
        for path in ("my_app/handlers/squares", "some_lib/plugin"):
            assert jar.getinfo(f"{path}__init.class").date_time > jar.getinfo(f"{path}.clj").date_time
    assert {"my_app/handlers/squares", "some_lib/plugin"} <= _compiled(built_jar_entries(rule_runner, built))
    [output] = [record.getMessage() for record in caplog.records if record.getMessage().startswith("Output of the tools.build process")]
    assert output.count("LOADED shapes") == 1
    result = run_built_jar(rule_runner, built, ["my_app.core", "my-app.handlers.squares", "some-lib.plugin"])
    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().splitlines() == ["LOADED shapes", "main 4", "my-app.handlers.squares 9", "some-lib.plugin :library"]


@pytest.mark.parametrize(
    ("fields", "problem"),
    [
        (
            'aot_namespaces=["my-app.nothing.**"]',
            "`my-app.nothing.**` in the `aot_namespaces` field of src/my_app:jar matches no namespace",
        ),
        ('aot_namespaces=["my-app.missing", "some-lib.missing"]', "names `my-app.missing`, `some-lib.missing`, and neither the code nor"),
        ('aot_namespaces=["some_lib.plugin"]', "names `some_lib.plugin`, and the file that has it declares another namespace"),
        ('aot_namespaces=["some-lib.plugin"], provided=PLUGIN', "`some-lib.plugin`, which the `provided` field leaves out of the jar"),
        (
            'aot_namespaces=["my-app.handlers.dev-tools"], provided=[":dev"]',
            "is a namespace that the `provided` field leaves out of the jar",
        ),
        (
            'aot_namespaces=["my-app.handlers.dev-tools.**"], provided=[":dev"]',
            "It does match some that the `provided` field leaves out",
        ),
    ],
)
def test_namespaces_that_the_jar_cannot_have(rule_runner: RuleRunner, fields: str, problem: str) -> None:
    _write(rule_runner, f'main="my-app.core", {fields}')
    assert problem in _error(rule_runner)


def test_pattern_leaves_provided_namespaces_out(rule_runner: RuleRunner) -> None:
    _write(rule_runner, 'main="my-app.core", aot_namespaces=["my-app.**"], provided=[":dev"]')

    compiled = _compiled(built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _ADDRESS)))

    assert compiled == _REQUIRED | {"my_app/handlers", "my_app/handlers/squares", "my_app/handlers_of_others"}


def test_direct_linking_with_provided_namespaces(rule_runner: RuleRunner, caplog) -> None:
    """A provided library that only the additional namespaces use is left out too, and the calls to it are warned about."""
    _write(
        rule_runner,
        'main="my-app.core", aot_namespaces=["my-app.handlers.**"], provided=PLUGIN, direct_linking=True',
        files={
            "src/my_app/handlers/squares.clj": dedent(
                """\
                (ns my-app.handlers.squares
                  (:require [some-lib.plugin :as plugin]))

                (defn handle [] [:squares (plugin/handle)])
                """
            )
        },
    )

    built = package_deploy_jar(rule_runner, _ADDRESS)

    assert _compiled(built_jar_entries(rule_runner, built)) == _REQUIRED | {
        "my_app/handlers",
        "my_app/handlers/squares",
        "my_app/handlers/dev_tools",
    }
    [warning] = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert "`direct_linking` is on, and" in warning


def test_taking_out_what_nothing_names_is_warned_about(rule_runner: RuleRunner, caplog) -> None:
    _write(rule_runner, 'main="my-app.core", aot_namespaces=["my-app.handlers.**", "!my-app.handler.dev-tools"]')

    assert "my_app/handlers/dev_tools" in _compiled(built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _ADDRESS)))
    [warning] = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert "`!my-app.handler.dev-tools` in the `aot_namespaces` field of src/my_app:jar takes nothing out" in warning


@pytest.mark.parametrize("file", ["src/my_app/script.clj", "src/my_app/templates/my_app/other_name.clj"])
def test_pattern_and_a_file_that_is_not_at_the_path_of_its_namespace(rule_runner: RuleRunner, file: str) -> None:
    """`require` would not find it. In the second case the path does end like the namespace, but not from the source root."""
    _write(rule_runner, 'main="my-app.core", aot_namespaces=["my-app.**"]', files={file: "(ns my-app.other-name)\n"})

    assert "my_app/other_name" not in _compiled(built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _ADDRESS)))


def test_namespace_that_is_loaded_before_the_compile(rule_runner: RuleRunner) -> None:
    _write(
        rule_runner,
        'main="my-app.core", aot_namespaces=["my-app.handlers"]',
        files={"src/user.clj": "(ns user (:require [my-app.handlers]))\n", "src/BUILD": 'clojure_source(name="user", source="user.clj")\n'},
        dependencies='":app", ":dev", "src:user"',
    )

    assert "`my-app.handlers`, for which the compile wrote no classes" in _error(rule_runner)


def test_source_only_jar(rule_runner: RuleRunner, caplog) -> None:
    _write(rule_runner, 'main="clojure.main", aot_namespaces=["my-app.handlers.**"]')

    assert not _compiled(built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _ADDRESS)))
    [warning] = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert "`aot_namespaces` has no effect on src/my_app:jar" in warning


@pytest.mark.parametrize("entry", ["my-app.*", "**", ".**", "my-app/core", "my-app.**.x", "!", "", "a b", 'a"b', "my-app**"])
def test_entries_that_are_refused(entry: str) -> None:
    with pytest.raises(InvalidFieldException, match="has the entry"):
        ClojureAotNamespacesField([entry], _ADDRESS)


def test_only_taking_out_is_refused() -> None:
    with pytest.raises(InvalidFieldException, match="only takes namespaces out"):
        ClojureAotNamespacesField(["!my-app.core"], _ADDRESS)
