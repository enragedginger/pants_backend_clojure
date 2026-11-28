"""End-to-end tests for `provided` on `clojure_deploy_jar`: what the jar holds, and that it starts.

Dependency inference is registered here, as it is for a user, so every Clojure target depends on
the Clojure runtime without saying so. That is what made a provided first-party target take
Clojure out of the jar.
"""

from __future__ import annotations

from textwrap import dedent

import pytest
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.core.util_rules import external_tool
from pants.engine.fs import Digest, MergeDigests
from pants.engine.process import FallibleProcessResult, Process
from pants.engine.rules import QueryRule
from pants.jvm import jdk_rules
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess
from pants.jvm.resolve import jvm_tool
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.clojure_symbol_mapping import rules as clojure_symbol_mapping_rules
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.goals.package import ClojureDeployJarFieldSet
from pants_backend_clojure.goals.package import rules as package_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.provided_dependencies import rules as provided_dependencies_rules
from pants_backend_clojure.subsystems.tools_build import rules as tools_build_rules
from pants_backend_clojure.target_types import ClojureDeployJarTarget, ClojureSourcesGeneratorTarget, ClojureSourceTarget
from pants_backend_clojure.tools_build_uberjar import rules as tools_build_uberjar_rules
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, JVM_BASE_RULES, local_jar_artifacts, open_built_jar


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget, ClojureDeployJarTarget, JvmArtifactTarget],
        rules=[
            *JVM_BASE_RULES,
            *package_rules(),
            *tools_build_rules(),
            *tools_build_uberjar_rules(),
            *namespace_analysis_rules(),
            *provided_dependencies_rules(),
            *dependency_inference_rules(),
            *clojure_symbol_mapping_rules(),
            *external_tool.rules(),
            *jvm_tool.rules(),
            *jdk_rules.rules(),
            *artifact_mapper.rules(),
            *jvm_symbol_mapper.rules(),
            QueryRule(BuiltPackage, [ClojureDeployJarFieldSet]),
            QueryRule(JdkEnvironment, [JdkRequest]),
            QueryRule(Process, [JvmProcess]),
            QueryRule(FallibleProcessResult, [Process]),
            QueryRule(Digest, [MergeDigests]),
        ],
    )
    rule_runner.set_options(
        ["--jvm-resolves={'java17': 'locks/jvm/java17.lock.jsonc'}", "--jvm-default-resolve=java17"],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )
    return rule_runner


def package(rule_runner: RuleRunner, address: Address) -> BuiltPackage:
    return rule_runner.request(BuiltPackage, [ClojureDeployJarFieldSet.create(rule_runner.get_target(address))])


def run_jar(rule_runner: RuleRunner, built: BuiltPackage, main_class: str, provided_at_runtime: dict[str, str]) -> FallibleProcessResult:
    """Run `java -cp <jar>:provided <main class>`, with `provided_at_runtime` as the files in `provided/`.

    That directory stands for what the place the jar is deployed to supplies: the things the
    jar was told to leave out.
    """
    supplied = rule_runner.make_snapshot({f"provided/{path}": content for path, content in provided_at_runtime.items()})
    digest = rule_runner.request(Digest, [MergeDigests([built.digest, supplied.digest])])
    jdk = rule_runner.request(JdkEnvironment, [JdkRequest.SOURCE_DEFAULT])
    process = rule_runner.request(
        Process,
        [
            JvmProcess(
                jdk=jdk,
                classpath_entries=[built.artifacts[0].relpath, "provided"],
                argv=[main_class],
                input_digest=digest,
                description="Run the built jar",
                use_nailgun=False,
            )
        ],
    )
    return rule_runner.request(FallibleProcessResult, [process])


_API = "(ns platform.api (:require [platform.internal :as internal]))\n\n(defn greeting [] (internal/words))\n"
_INTERNAL = '(ns platform.internal)\n\n(defn words [] "hello from the platform")\n'


def entries_of(rule_runner: RuleRunner, built: BuiltPackage) -> set[str]:
    with open_built_jar(rule_runner, built) as jar:
        return set(jar.namelist())


def test_provided_first_party_target_leaves_clojure_in_the_jar_and_the_jar_starts(rule_runner: RuleRunner) -> None:
    """The reported failures, in the reported setup: `provided=[":api"]` with `platform.api-client` kept.

    First, the Clojure runtime went: every Clojure target depends on it, the provided one
    included, and everything a provided target depended on used to be left out. The jar was
    built without complaint and died on start with `NoClassDefFoundError: clojure/lang/Var`.

    Second, the compiled classes of `platform.api-client` went: classes were left out by a
    pattern on the provided namespace's path, `platform/api.*`, which is also how the path of
    `platform.api-client` begins.

    `platform.internal` is used by the provided namespace alone, so it goes too, classes and all.
    """
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/platform/BUILD": dedent(
                """\
                clojure_source(name="api", source="api.clj")
                clojure_source(name="api_client", source="api_client.clj")
                clojure_source(name="internal", source="internal.clj")
                """
            ),
            "src/platform/api.clj": _API,
            "src/platform/internal.clj": _INTERNAL,
            "src/platform/api_client.clj": (
                "(ns platform.api-client (:require [clojure.string :as str]))\n\n(defn shout [s] (str/upper-case s))\n"
            ),
            "src/myapp/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")

                clojure_deploy_jar(
                    name="jar",
                    main="myapp.core",
                    dependencies=[":core"],
                    provided=["src/platform:api"],
                )
                """
            ),
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core
                  (:require [platform.api :as api]
                            [platform.api-client :as client])
                  (:gen-class))

                (defn -main [& args]
                  (println (client/shout (api/greeting))))
                """
            ),
        }
    )

    built = package(rule_runner, Address("src/myapp", target_name="jar"))

    with open_built_jar(rule_runner, built) as jar:
        entries = set(jar.namelist())
        manifest = jar.read("META-INF/MANIFEST.MF").decode()

    assert "clojure/lang/RT.class" in entries
    assert "clojure/core__init.class" in entries
    assert "myapp/core__init.class" in entries
    assert "Main-Class: myapp.core" in manifest
    # The kept namespace whose name begins like the provided one: source and classes.
    assert {"platform/api_client.clj", "platform/api_client__init.class", "platform/api_client$shout.class"} <= entries
    # The provided namespace and the one only it uses: nothing of either.
    assert (
        sorted(entry for entry in entries if entry.startswith(("platform/api.", "platform/api$", "platform/api__", "platform/internal")))
        == []
    )

    result = run_jar(rule_runner, built, "myapp.core", {"platform/api.clj": _API, "platform/internal.clj": _INTERNAL})

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "HELLO FROM THE PLATFORM"


def test_classes_are_left_out_by_the_namespace_they_belong_to(rule_runner: RuleRunner) -> None:
    """`a.b` is provided. `a.b-c` and `a.b.c` are not, and neither is a class another namespace puts under `a/b/`.

    A class file is left out when it belongs to a provided namespace, which is not the same as
    its path starting like that namespace's:

    - `a/b_c...` and `a/b/c...` belong to `a.b-c` and `a.b.c`.
    - `a/b/Rec.class` is a record of `a.b` and goes, with the rest of `a.b`.
    - `a/b/Generated.class` is the `:gen-class :name` of `gen.under`, a kept namespace, and stays.
      So does `a/b/IGenerated.class`, from a `gen-interface` further down that file, past a
      `::alias/keyword` that a reader without the file's aliases would stop at.
    - `elsewhere/Named.class` is the `:gen-class :name` of `a.b` itself, and goes.
    - `a/b/extra__init.class` is a file `a.b` brings in with `load`. Nothing else uses it, so it
      is left out with `a.b`, and its loader class goes although no namespace is named `a.b.extra`.
    """
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_source(name="a_b", source="a/b.clj", dependencies=[":a_b_extra"])
                clojure_source(name="a_b_extra", source="a/b/extra.clj")
                clojure_source(name="a_b_c_dash", source="a/b_c.clj")
                clojure_source(name="a_b_c_dot", source="a/b/c.clj")
                clojure_source(name="gen_under", source="gen/under.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=[":a_b"])
                """
            ),
            "src/a/b.clj": dedent(
                """\
                (ns a.b
                  (:gen-class :name elsewhere.Named))

                (defrecord Rec [x])
                (defn f [] 1)
                (defn -main [& args] nil)
                (load "b/extra")
                """
            ),
            "src/a/b/extra.clj": "(in-ns 'a.b)\n\n(defn from-extra [] 4)\n",
            "src/a/b_c.clj": "(ns a.b-c)\n\n(defrecord DashRec [x])\n(defn f [] 2)\n",
            "src/a/b/c.clj": "(ns a.b.c)\n\n(defn f [] 3)\n",
            "src/gen/under.clj": dedent(
                """\
                (ns gen.under
                  (:require [clojure.string :as str])
                  (:gen-class :name a.b.Generated))

                (def tagged ::str/keyword)
                (gen-interface :name a.b.IGenerated :methods [[go [] void]])
                (defn -main [& args] nil)
                """
            ),
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core
                  (:require [a.b] [a.b-c] [a.b.c] [gen.under])
                  (:gen-class))

                (defn -main [& args]
                  (println (+ (a.b-c/f) (a.b.c/f))))
                """
            ),
        }
    )

    entries = entries_of(rule_runner, package(rule_runner, Address("src", target_name="jar")))

    kept = {
        "a/b_c__init.class",
        "a/b_c$f.class",
        "a/b_c/DashRec.class",
        "a/b/c__init.class",
        "a/b/c$f.class",
        "a/b/Generated.class",
        "a/b/IGenerated.class",
        "gen/under__init.class",
        "myapp/core__init.class",
    }
    assert kept <= entries, sorted(kept - entries)
    left_out = {
        "a/b__init.class",
        "a/b$f.class",
        "a/b$from_extra.class",
        "a/b/Rec.class",
        "a/b.clj",
        "a/b/extra.clj",
        "a/b/extra__init.class",
        "elsewhere/Named.class",
    }
    assert not (left_out & entries), sorted(left_out & entries)
    assert sorted(entry for entry in entries if entry.startswith(("a/b$", "a/b/Rec"))) == []


def test_provided_namespace_above_the_main_namespace(rule_runner: RuleRunner) -> None:
    """`my.app` is provided and the main namespace is `my.app.main`.

    The pattern on `my/app.*` used to remove every class of the main namespace as well, and
    the jar could not find its main class.
    """
    app = '(ns my.app)\n\n(defn banner [] "my app")\n'
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/BUILD": dedent(
                """\
                clojure_source(name="app", source="my/app.clj")
                clojure_source(name="main", source="my/app/main.clj")
                clojure_deploy_jar(name="jar", main="my.app.main", dependencies=[":main"], provided=[":app"])
                """
            ),
            "src/my/app.clj": app,
            "src/my/app/main.clj": (
                "(ns my.app.main\n  (:require [my.app :as app])\n  (:gen-class))\n\n(defn -main [& args]\n  (println (app/banner)))\n"
            ),
        }
    )

    built = package(rule_runner, Address("src", target_name="jar"))
    entries = entries_of(rule_runner, built)

    assert {"my/app/main.class", "my/app/main__init.class", "my/app/main$_main.class"} <= entries
    assert sorted(entry for entry in entries if entry.startswith(("my/app__", "my/app$", "my/app."))) == []

    result = run_jar(rule_runner, built, "my.app.main", {"my/app.clj": app})

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "my app"


# -----------------------------------------------------------------------------------------------
# Provided third-party libraries that ship source
#
# Most Clojure libraries are JARs of `.clj` files. Compiling the application compiles every
# namespace it loads from one, into the same directory as the application's own classes. When
# the library is provided, its JAR is left out; those classes have to be left out as well.
# -----------------------------------------------------------------------------------------------


def _with_local_libraries(jars: dict[str, dict[str, str]]) -> dict[str, str | bytes]:
    """The Clojure runtime from Maven plus `jars`, source libraries built here, in the `java17` resolve."""
    return {
        "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
        **local_jar_artifacts(
            jars,
            resolve="java17",
            directory="3rdparty/local",
            lockfile="locks/jvm/java17.lock.jsonc",
            extra_lockfile=CLOJURE_LOCKFILE,
        ),
    }


_SRCLIB = '(ns acme.srclib)\n\n(defrecord Greeting [text])\n(defn hello [] (:text (->Greeting "hello from srclib")))\n'


def test_provided_source_library_leaves_no_compiled_classes_behind(rule_runner: RuleRunner) -> None:
    """A provided library that ships source: its JAR was left out, its compiled classes were not.

    The jar held `acme/srclib__init.class` and the rest, compiled from the provided JAR's
    source, although the library was meant to be supplied where the jar runs.
    """
    rule_runner.write_files(
        {
            **_with_local_libraries({"srclib": {"acme/srclib.clj": _SRCLIB}}),
            "src/myapp/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=["3rdparty/local:srclib"])
                """
            ),
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core
                  (:require [acme.srclib :as srclib])
                  (:gen-class))

                (defn -main [& args]
                  (println (srclib/hello)))
                """
            ),
        }
    )

    built = package(rule_runner, Address("src/myapp", target_name="jar"))
    entries = entries_of(rule_runner, built)

    assert "myapp/core__init.class" in entries
    assert "clojure/lang/RT.class" in entries
    assert sorted(entry for entry in entries if entry.startswith("acme/")) == []

    result = run_jar(rule_runner, built, "myapp.core", {"acme/srclib.clj": _SRCLIB})

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "hello from srclib"


def test_namespace_in_a_provided_jar_and_a_kept_jar_keeps_its_classes(rule_runner: RuleRunner) -> None:
    """Some JARs bundle other libraries. `bundler` is provided and ships a copy of `shared.util`;
    the kept `shared` ships it too, and that copy is what the application runs with.

    So the classes compiled for `shared.util` stay, and those for `bundler.core`, which only the
    provided JAR has, go. `myapp.own` is in the provided JAR too, and in the application's own
    sources: its classes stay as well.
    """
    shared = "(ns shared.util)\n\n(defn twice [x] (* 2 x))\n"
    bundler = "(ns bundler.core (:require [shared.util :as util]))\n\n(defn four [] (util/twice 2))\n"
    own = "(ns myapp.own)\n\n(defn zero [] 0)\n"
    rule_runner.write_files(
        {
            **_with_local_libraries(
                {
                    "shared": {"shared/util.clj": shared},
                    "bundler": {"bundler/core.clj": bundler, "shared/util.clj": shared, "myapp/own.clj": own},
                }
            ),
            "src/myapp/own.clj": own,
            "src/myapp/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj", dependencies=["3rdparty/local:shared", "3rdparty/local:bundler"])
                clojure_source(name="own", source="own.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=["3rdparty/local:bundler"])
                """
            ),
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core
                  (:require [bundler.core :as bundler]
                            [myapp.own :as own]
                            [shared.util :as util])
                  (:gen-class))

                (defn -main [& args]
                  (println (+ (bundler/four) (util/twice 1) (own/zero))))
                """
            ),
        }
    )

    built = package(rule_runner, Address("src/myapp", target_name="jar"))
    entries = entries_of(rule_runner, built)

    assert {"shared/util__init.class", "shared/util$twice.class", "shared/util.clj"} <= entries
    assert {"myapp/own__init.class", "myapp/own$zero.class", "myapp/own.clj"} <= entries
    assert sorted(entry for entry in entries if entry.startswith("bundler/")) == []

    result = run_jar(rule_runner, built, "myapp.core", {"bundler/core.clj": bundler})

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "6"


def test_provided_precompiled_jar_is_simply_left_out(rule_runner: RuleRunner) -> None:
    """Clojure's own JAR ships compiled classes, so nothing of it is compiled again.

    Providing it leaves the jar with the application alone, and the jar runs where Clojure is.
    """
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/myapp/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")
                clojure_deploy_jar(
                    name="jar", main="myapp.core", dependencies=[":core"], provided=["3rdparty/jvm:org.clojure_clojure"]
                )
                """
            ),
            "src/myapp/core.clj": '(ns myapp.core\n  (:gen-class))\n\n(defn -main [& args]\n  (println "no clojure inside"))\n',
        }
    )

    entries = entries_of(rule_runner, package(rule_runner, Address("src/myapp", target_name="jar")))

    assert {"myapp/core.class", "myapp/core__init.class", "myapp/core$_main.class"} <= entries
    assert sorted(entry for entry in entries if entry.startswith("clojure/")) == []
