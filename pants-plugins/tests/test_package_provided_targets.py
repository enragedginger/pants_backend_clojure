"""End-to-end tests for `provided` targets that are not Clojure sources or plain artifacts.

A provided Java target or `resources` target reaches a deploy jar the way a library does: as a
JAR on the classpath (`...javac.jar`, `...resources.jar`), pulled in by the kept code that
depends on it. Leaving it out means leaving that JAR out, and it has to be exactly that JAR:
not one whose name merely starts the same way.

Most cases are built both compiled and source-only. Compiling still sees everything that is
provided; only the jar's contents change.
"""

from __future__ import annotations

import logging
import re
from textwrap import dedent

import pytest
from pants.backend.java.compile.javac import rules as javac_rules
from pants.backend.java.target_types import JavaSourcesGeneratorTarget, JavaSourceTarget
from pants.backend.java.target_types import rules as java_target_types_rules
from pants.build_graph.address import Address
from pants.testutil.rule_runner import RuleRunner
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_LOCKFILE,
    built_jar_entries,
    deploy_jar_libraries,
    deploy_jar_rule_runner,
    open_built_jar,
    package_deploy_jar,
    set_deploy_jar_options,
)

_JAR = Address("src/myapp", target_name="jar")
_MODES = pytest.mark.parametrize("main", ["myapp.core", "clojure.main"], ids=["compiled", "source_only"])


@pytest.fixture
def rule_runner() -> RuleRunner:
    return deploy_jar_rule_runner(
        *javac_rules(),
        *java_target_types_rules(),
        extra_target_types=[JavaSourceTarget, JavaSourcesGeneratorTarget],
    )


def _warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


_USES_THE_PLATFORM_CLASS = dedent(
    """\
    (ns myapp.core
      (:import (plat Api))
      (:gen-class))

    (defn -main [& args]
      (println (Api/greet)))
    """
)


@_MODES
def test_provided_java_target_is_left_out_though_kept_clojure_code_uses_it(rule_runner: RuleRunner, main: str) -> None:
    """The platform's Java API: compiled against, not shipped."""
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/plat/BUILD": "java_sources(name='plat')\n",
            "src/plat/Api.java": 'package plat;\n\npublic class Api {\n  public static String greet() { return "hello"; }\n}\n',
            "src/kept/BUILD": "java_sources(name='kept')\n",
            "src/kept/Helper.java": "package kept;\n\npublic class Helper {}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/plat", "src/kept"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"], provided=["src/plat"])
                """
            ),
            "src/myapp/core.clj": _USES_THE_PLATFORM_CLASS,
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert {"myapp/core.clj", "kept/Helper.class"} <= entries
    assert "plat/Api.class" not in entries


@_MODES
def test_provided_resources_target_is_left_out_though_kept_code_depends_on_it(rule_runner: RuleRunner, main: str) -> None:
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/platform_config/BUILD": "resources(name='res', sources=['*.edn'])\n",
            "src/platform_config/platform.edn": "{:from :platform}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                resources(name="config", sources=["config.edn"])
                clojure_source(name="core", source="core.clj", dependencies=[":config", "src/platform_config:res"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"], provided=["src/platform_config:res"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn -main [& args])\n",
            "src/myapp/config.edn": "{:from :application}\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert {"myapp/core.clj", "myapp/config.edn"} <= entries
    assert "platform_config/platform.edn" not in entries


@_MODES
def test_provided_artifact_does_not_take_one_whose_name_starts_the_same_way(rule_runner: RuleRunner, main: str) -> None:
    """`com.x:lib` is provided. `com.x:lib_2.13` is another artifact, and stays.

    Their JARs are `com.x_lib_1.0.jar` and `com.x_lib_2.13_1.0.jar`: the first one's name up to
    the version is how the second one's begins.
    """
    rule_runner.write_files(
        {
            **deploy_jar_libraries(
                {"lib": {"lib/plain.txt": "plain"}, "lib-scala": {"lib/scala.txt": "scala"}},
                coordinates={"lib": ("com.x", "lib"), "lib-scala": ("com.x", "lib_2.13")},
            ),
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["3rdparty/local:lib", "3rdparty/local:lib-scala"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"], provided=["3rdparty/local:lib"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn -main [& args])\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "lib/scala.txt" in entries
    assert "lib/plain.txt" not in entries


@_MODES
def test_provided_resources_do_not_take_a_kept_target_they_depend_on(rule_runner: RuleRunner, main: str) -> None:
    """A provided `resources` target depends on a Java target that the application also uses itself.

    Pants lists a resources target's dependencies' JARs with its own, so "the JARs of the
    provided target" has to mean the one it builds and not the ones it brings.
    """
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/kept/BUILD": "java_sources(name='kept')\n",
            "src/kept/Helper.java": "package kept;\n\npublic class Helper {}\n",
            "src/platform_config/BUILD": "resources(name='res', sources=['*.edn'], dependencies=['src/kept'])\n",
            "src/platform_config/platform.edn": "{:from :platform}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/kept", "src/platform_config:res"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"], provided=["src/platform_config:res"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn -main [& args])\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "kept/Helper.class" in entries
    assert "platform_config/platform.edn" not in entries


@_MODES
def test_one_provided_file_of_a_resources_target_is_left_out_and_the_rest_stay(rule_runner: RuleRunner, main: str) -> None:
    """The code depends on `resources(name="res")` by that name, and one of its two files is provided.

    Pants builds a JAR for each file and, for a dependency on the name, one more with all the
    files in it. That one would bring the provided file back; the deploy jar is made from the
    files' own JARs.
    """
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/conf/BUILD": "resources(name='res', sources=['*.edn'])\n",
            "src/conf/platform.edn": "{:from :platform}\n",
            "src/conf/app.edn": "{:from :application}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/conf:res"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"], provided=["src/conf/platform.edn:res"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn -main [& args])\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "conf/app.edn" in entries
    assert "conf/platform.edn" not in entries


@_MODES
def test_resources_target_depended_on_by_name_with_nothing_provided_keeps_every_file(rule_runner: RuleRunner, main: str) -> None:
    """The guard for leaving the generator's own JAR out: the files' JARs carry everything."""
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/conf/BUILD": "resources(name='res', sources=['*.edn'])\n",
            "src/conf/platform.edn": "{:from :platform}\n",
            "src/conf/app.edn": "{:from :application}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/conf:res"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn -main [& args])\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert {"conf/app.edn", "conf/platform.edn"} <= entries


@_MODES
def test_one_provided_file_of_a_java_target_is_left_out_and_the_rest_stay(rule_runner: RuleRunner, main: str) -> None:
    """The code depends on `java_sources(name="plat")` by that name, and one of its two files is provided."""
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/plat/BUILD": "java_sources(name='plat')\n",
            "src/plat/Api.java": 'package plat;\n\npublic class Api {\n  public static String greet() { return "hello"; }\n}\n',
            "src/plat/Other.java": "package plat;\n\npublic class Other {}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/plat"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"], provided=["src/plat/Api.java"])
                """
            ),
            "src/myapp/core.clj": _USES_THE_PLATFORM_CLASS,
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "plat/Other.class" in entries
    assert "plat/Api.class" not in entries


@_MODES
def test_java_target_that_only_the_deploy_jar_depends_on_is_in_the_jar(rule_runner: RuleRunner, main: str) -> None:
    """No Clojure code leads to it. Such a target used to be missing from the jar, without a word."""
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/extra/BUILD": "java_sources(name='extra')\n",
            "src/extra/Helper.java": "package extra;\n\npublic class Helper {}\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj")
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core", "src/extra"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n\n(defn -main [& args])\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert {"myapp/core.clj", "extra/Helper.class"} <= entries


@_MODES
def test_provided_java_target_compiled_together_with_a_kept_one_stays_with_a_warning(rule_runner: RuleRunner, main: str, caplog) -> None:
    """Two Java files that depend on each other are compiled as one unit, into one JAR.

    If one is provided and the other is not, the JAR cannot be split. It stays, since leaving
    out a class the application needs is worse than shipping one it does not, and a warning
    names the targets.
    """
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            # File-level targets, as dependency inference makes them: Pants allows a cycle
            # between those, and Java files in one package commonly have one.
            # Each file's target depends on both files: `Api.java` on `Impl.java` and the other
            # way round, which is the cycle.
            "src/plat/BUILD": 'java_sources(name="plat", dependencies=["./Api.java:plat", "./Impl.java:plat"])\n',
            "src/plat/Api.java": "package plat;\n\npublic class Api {\n  public static String greet() { return Impl.text(); }\n}\n",
            "src/plat/Impl.java": dedent(
                """\
                package plat;

                public class Impl {
                  public static String text() { return "hello"; }
                  static Class<?> api() { return Api.class; }
                }
                """
            ),
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_source(name="core", source="core.clj", dependencies=["src/plat/Impl.java:plat"])
                clojure_deploy_jar(name="jar", main={main!r}, dependencies=[":core"], provided=["src/plat/Api.java:plat"])
                """
            ),
            "src/myapp/core.clj": _USES_THE_PLATFORM_CLASS,
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert {"plat/Api.class", "plat/Impl.class"} <= entries
    [warning] = [w for w in _warnings(caplog) if "cannot leave src/plat/Api.java out" in w]
    assert "together with src/plat/Impl.java" in warning
    assert "src/myapp:jar" in warning


def test_provided_resources_holding_clojure_source_take_their_compiled_classes_with_them(rule_runner: RuleRunner) -> None:
    """A namespace can be on the classpath as a resource: a `.clj` file in a `resources` target.

    Compiling the application compiles such a namespace too, when the application requires
    it. If the resources are provided, the classes made from them have to go as the file goes.
    """
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/platform/BUILD": "resources(name='api', sources=['*.clj'])\n",
            "src/platform/api.clj": '(ns platform.api)\n\n(defn greet [] "hello")\n',
            "src/myapp/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj", dependencies=["src/platform:api"])
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=["src/platform:api"])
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

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "myapp/core__init.class" in entries
    assert sorted(entry for entry in entries if entry.startswith("platform/")) == []


# In those below, nothing that a source-only jar keeps leads to Clojure, which has to write it all the same.


def test_provided_java_is_not_compiled_to_find_clojure(rule_runner: RuleRunner) -> None:
    rule_runner.write_files(
        {
            **deploy_jar_libraries(),
            "src/plat/BUILD": "java_sources(name='plat')\n",
            "src/plat/Api.java": "package plat;\n\npublic class Api extends OfThePlatform {}\n",
            "src/myapp/BUILD": dedent(
                """\
                resource(name="config", source="config.edn")
                clojure_deploy_jar(
                    name="jar",
                    main="clojure.main",
                    dependencies=[":config", "src/plat", "3rdparty/jvm:org.clojure_clojure"],
                    provided=["src/plat", "3rdparty/jvm:org.clojure_clojure"],
                )
                """
            ),
            "src/myapp/config.edn": "{}\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "myapp/config.edn" in entries
    assert not [entry for entry in entries if entry.startswith(("plat/", "clojure/"))]


def test_provided_library_does_not_change_whose_file_the_jar_gets(rule_runner: RuleRunner) -> None:
    """`another` comes first by its name and leads to `b`, but the jar only has what `kept` leads to."""
    rule_runner.write_files(
        {
            **deploy_jar_libraries(
                {"a": {"whose.txt": "a"}, "b": {"whose.txt": "b"}, "kept": {"kept.txt": ""}, "another": {"another.txt": ""}},
                depends_on={"kept": ["a", "b"], "another": ["b"]},
            ),
            "src/myapp/BUILD": dedent(
                """\
                clojure_deploy_jar(
                    name="jar",
                    main="clojure.main",
                    dependencies=["3rdparty/local:kept", "3rdparty/local:another", "3rdparty/jvm:org.clojure_clojure"],
                    provided=["3rdparty/local:another", "3rdparty/jvm:org.clojure_clojure"],
                )
                """
            ),
        }
    )

    with open_built_jar(rule_runner, package_deploy_jar(rule_runner, _JAR)) as jar:
        assert jar.read("whose.txt") == b"a"
        assert "kept.txt" in jar.namelist()
        assert "another.txt" not in jar.namelist()


def test_provided_clojure_of_another_resolve_than_the_default_one(rule_runner: RuleRunner) -> None:
    """A resource does not say which resolve it is for. The default one has another Clojure, with the same specs."""
    set_deploy_jar_options(rule_runner, ["--jvm-resolves={'java17': 'locks/jvm/java17.lock.jsonc', 'other': 'locks/jvm/other.lock.jsonc'}"])
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE.replace("1.12.3", "1.12.0"),
            "locks/jvm/other.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/other/BUILD": CLOJURE_3RDPARTY_BUILD.replace("jvm_artifact(", 'jvm_artifact(\n    resolve="other",'),
            "src/myapp/BUILD": dedent(
                """\
                resource(name="config", source="config.edn")
                clojure_deploy_jar(
                    name="jar",
                    main="clojure.main",
                    resolve="other",
                    dependencies=[":config", "3rdparty/other:org.clojure_clojure"],
                    provided=["3rdparty/other:org.clojure_clojure"],
                )
                """
            ),
            "src/myapp/config.edn": "{}\n",
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "myapp/config.edn" in entries
    assert not [entry for entry in entries if entry.startswith("clojure/")]


def test_your_file_beats_that_of_a_library_if_the_provided_clojure_is_of_another_resolve(rule_runner: RuleRunner) -> None:
    set_deploy_jar_options(rule_runner, ["--jvm-resolves={'java17': 'locks/jvm/java17.lock.jsonc', 'other': 'locks/jvm/other.lock.jsonc'}"])
    rule_runner.write_files(
        {
            **deploy_jar_libraries({"kept": {"myapp/whose.txt": "a library's"}}),
            "locks/jvm/other.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/other/BUILD": CLOJURE_3RDPARTY_BUILD.replace("jvm_artifact(", 'jvm_artifact(\n    resolve="other",'),
            "src/myapp/BUILD": dedent(
                """\
                resource(name="text", source="whose.txt")
                clojure_deploy_jar(
                    name="jar",
                    main="clojure.main",
                    dependencies=["3rdparty/local:kept", ":text", "3rdparty/other:org.clojure_clojure"],
                    provided=["3rdparty/other:org.clojure_clojure"],
                )
                """
            ),
            "src/myapp/whose.txt": "yours",
        }
    )

    with open_built_jar(rule_runner, package_deploy_jar(rule_runner, _JAR)) as jar:
        assert jar.read("myapp/whose.txt") == b"yours"


def test_library_that_leads_to_the_specs_of_clojure_and_not_to_clojure(rule_runner: RuleRunner) -> None:
    """Coursier 2.1.24 and older can leave a dependency out of a lockfile."""
    required = '#     "org.clojure:clojure:1.12.3,url=not_provided,jar=not_provided"'
    specs = r'(file_name = "org\.clojure_spec\.alpha_[^\n]*\n).*?(?=\[entries\.coord\])'
    lockfile, changes = re.subn(specs, r"\1directDependencies = []\ndependencies = []\n", CLOJURE_LOCKFILE, flags=re.DOTALL)
    assert changes == 1
    assert required in lockfile
    clojure = "3rdparty/jvm:org.clojure_clojure"
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": lockfile.replace(
                required, f'{required},\n#     "org.clojure:spec.alpha:0.5.238,url=not_provided,jar=not_provided"'
            ),
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/specs/BUILD": "jvm_artifact(name='specs', group='org.clojure', artifact='spec.alpha', version='0.5.238')\n",
            "src/myapp/BUILD": dedent(
                f"""\
                clojure_deploy_jar(
                    name="jar", main="clojure.main", dependencies=["3rdparty/specs", {clojure!r}], provided=[{clojure!r}]
                )
                """
            ),
        }
    )

    entries = built_jar_entries(rule_runner, package_deploy_jar(rule_runner, _JAR))

    assert "clojure/spec/alpha.clj" in entries
    assert "clojure/core.clj" not in entries
