"""End-to-end tests for source-only deploy jars: `clojure_deploy_jar(main="clojure.main")`.

Such a jar holds the application's sources and its dependencies, with nothing compiled, and is
started with `java -jar app.jar -m my.namespace`. These tests are about what the dependencies'
JARs contribute beyond their classes and sources: service registrations, data readers,
multi-release classes, notices. The libraries are JARs built here, so each test says exactly
what a dependency ships.
"""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    built_jar_entries,
    deploy_jar_rule_runner,
    local_jar_artifacts,
    open_built_jar,
    package_deploy_jar,
    run_built_jar,
)


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner()


def _project(
    jars: dict[str, dict[str, str]],
    core: str,
    *,
    build: str | None = None,
    more: dict[str, str] | None = None,
    depends_on: dict[str, list[str]] | None = None,
) -> dict:
    """An application `src/myapp:jar` (source-only) whose `core.clj` is `core`, with the libraries `jars`."""
    return {
        "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
        **local_jar_artifacts(
            jars,
            resolve="java17",
            directory="3rdparty/local",
            lockfile="locks/jvm/java17.lock.jsonc",
            extra_lockfile=CLOJURE_LOCKFILE,
            depends_on=depends_on,
        ),
        "src/myapp/BUILD": build
        or dedent(
            f"""\
            clojure_source(name="core", source="core.clj", dependencies={[f"3rdparty/local:{name}" for name in jars]!r})
            clojure_deploy_jar(name="jar", main="clojure.main", dependencies=[":core"])
            """
        ),
        "src/myapp/core.clj": core,
        **(more or {}),
    }


_JAR = Address("src/myapp", target_name="jar")


def test_manifest_and_contents_of_a_source_only_jar_and_it_runs(rule_runner: RuleRunner) -> None:
    """Sources, not classes, for the application and for a library that ships source."""
    rule_runner.write_files(
        _project(
            {"greeter": {"greeter/core.clj": '(ns greeter.core)\n\n(defn greeting [] "hello from source")\n'}},
            dedent(
                """\
                (ns myapp.core
                  (:require [greeter.core :as greeter]))

                (defn -main [& args]
                  (println (greeter/greeting)))
                """
            ),
        )
    )

    built = package_deploy_jar(rule_runner, _JAR)

    with open_built_jar(rule_runner, built) as jar:
        entries = set(jar.namelist())
        manifest = jar.read("META-INF/MANIFEST.MF").decode()
    assert {"myapp/core.clj", "greeter/core.clj", "clojure/lang/RT.class"} <= entries
    assert sorted(entry for entry in entries if entry.startswith(("myapp/", "greeter/")) and entry.endswith(".class")) == []
    assert "Main-Class: clojure.main" in manifest
    assert "X-Source-Only: true" in manifest
    assert "Created-By: Pants Build System" in manifest

    result = run_built_jar(rule_runner, built, ["clojure.main", "-m", "myapp.core"])

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "hello from source"


def test_service_registrations_of_dependencies_are_kept_and_merged(rule_runner: RuleRunner) -> None:
    """`META-INF/services/<interface>` is how a JAR announces a JDBC driver, a logging provider and the like.

    Everything under `META-INF` in a dependency used to be dropped, so no service was found at
    run time. Two libraries registering for one interface share the file: both lines are needed.
    """
    rule_runner.write_files(
        _project(
            {
                "driver-a": {"a/Driver.clj": "", "META-INF/services/java.sql.Driver": "a.Driver\n"},
                "driver-b": {"b/Driver.clj": "", "META-INF/services/java.sql.Driver": "b.Driver\n"},
            },
            "(ns myapp.core)\n",
        )
    )

    built = package_deploy_jar(rule_runner, _JAR)

    with open_built_jar(rule_runner, built) as jar:
        services = jar.read("META-INF/services/java.sql.Driver").decode()
    assert sorted(services.split()) == ["a.Driver", "b.Driver"]


def test_data_readers_of_dependencies_are_merged_and_clojure_sees_them(rule_runner: RuleRunner) -> None:
    """Each library's `data_readers.clj` declares its tagged literals; Clojure reads one file per classpath root.

    In one jar there is one root, so the files have to be merged into one. The first used to
    win and the others' readers were lost.
    """
    rule_runner.write_files(
        _project(
            {
                "lib-a": {
                    "lib_a/core.clj": "(ns lib-a.core)\n(defn read-a [x] x)\n",
                    "data_readers.clj": "{lib-a/tag lib-a.core/read-a}\n",
                },
                "lib-b": {
                    "lib_b/core.clj": "(ns lib-b.core)\n(defn read-b [x] x)\n",
                    "data_readers.clj": "{lib-b/tag lib-b.core/read-b}\n",
                },
            },
            dedent(
                """\
                (ns myapp.core
                  (:require [lib-a.core] [lib-b.core]))

                (defn -main [& args]
                  (println (sort (filter #(#{"lib-a" "lib-b"} (namespace %)) (keys *data-readers*)))))
                """
            ),
        )
    )

    built = package_deploy_jar(rule_runner, _JAR)

    with open_built_jar(rule_runner, built) as jar:
        data_readers = jar.read("data_readers.clj").decode()
    assert "lib-a/tag" in data_readers
    assert "lib-b/tag" in data_readers

    result = run_built_jar(rule_runner, built, ["clojure.main", "-m", "myapp.core"])

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "(lib-a/tag lib-b/tag)"


def test_multi_release_classes_notices_and_signatures_of_dependencies(rule_runner: RuleRunner) -> None:
    """What else lives under `META-INF` in real JARs, and what becomes of it.

    - `META-INF/versions/<n>/...` holds the classes of a multi-release JAR for newer JVMs. They
      are kept, and the manifest says `Multi-Release: true`, without which the JVM ignores them.
    - `META-INF/NOTICE` is kept, and so are licence files. Licences ask for that.
    - Signature files are dropped: they sign the JAR they came in, not this one, and a jar with
      a stale signature will not load.
    """
    rule_runner.write_files(
        _project(
            {
                "modern": {
                    "modern/Thing.class": "",
                    "META-INF/versions/11/modern/Thing.class": "",
                    "META-INF/NOTICE": "modern, copyright its authors\n",
                    "LICENSE": "root licence\n",
                    "LICENSE.txt": "root licence text\n",
                    "META-INF/LICENSE": "meta-inf licence\n",
                    "META-INF/LICENSE.txt": "meta-inf licence text\n",
                    "META-INF/MODERN.SF": "signature\n",
                    "META-INF/MODERN.RSA": "signature\n",
                }
            },
            "(ns myapp.core)\n",
        )
    )

    built = package_deploy_jar(rule_runner, _JAR)

    with open_built_jar(rule_runner, built) as jar:
        entries = set(jar.namelist())
        manifest = jar.read("META-INF/MANIFEST.MF").decode()
    assert {"modern/Thing.class", "META-INF/versions/11/modern/Thing.class", "META-INF/NOTICE"} <= entries
    assert "Multi-Release: true" in manifest
    assert not {"META-INF/MODERN.SF", "META-INF/MODERN.RSA"} & entries
    # Licence files with an extension come through. The two bare names do not: this backend
    # leaves `LICENSE` and `META-INF/LICENSE` out of every jar it builds, compiled or not.
    assert sorted(entry for entry in entries if "LICENSE" in entry.upper()) == ["LICENSE.txt", "META-INF/LICENSE.txt"]


def test_provided_is_honoured_in_a_source_only_jar(rule_runner: RuleRunner) -> None:
    """The same rule as for a compiled jar: the provided things, and what only they lead to, are left out."""
    rule_runner.write_files(
        _project(
            {
                "platform": {"platform/core.clj": "(ns platform.core)\n"},
                "only-platform": {"only_platform/core.clj": "(ns only-platform.core)\n"},
                "kept": {"kept/core.clj": "(ns kept.core)\n"},
            },
            "(ns myapp.core (:require [platform.core] [kept.core] [myapp.api]))\n",
            build=dedent(
                """\
                clojure_source(name="core", source="core.clj")
                clojure_source(name="api", source="api.clj")
                clojure_source(name="api_only", source="api_only.clj")
                clojure_deploy_jar(
                    name="jar", main="clojure.main", dependencies=[":core"], provided=[":api", "3rdparty/local:platform"]
                )
                """
            ),
            more={
                "src/myapp/api.clj": "(ns myapp.api (:require [myapp.api-only]))\n",
                "src/myapp/api_only.clj": "(ns myapp.api-only)\n",
            },
            # `only-platform` is a dependency of `platform` in the lockfile, and of nothing else.
            depends_on={"platform": ["only-platform"]},
        )
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert {"myapp/core.clj", "kept/core.clj", "clojure/lang/RT.class"} <= entries
    left_out = {"myapp/api.clj", "myapp/api_only.clj", "platform/core.clj", "only_platform/core.clj"}
    assert not (left_out & entries), sorted(left_out & entries)
