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
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, JVM_BASE_RULES, open_built_jar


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


_API = '(ns platform.api)\n\n(defn greeting [] "hello from the platform")\n'


def test_provided_first_party_target_leaves_clojure_in_the_jar_and_the_jar_starts(rule_runner: RuleRunner) -> None:
    """The reported failure: `provided=[":api"]` took the Clojure runtime out of the jar.

    Every Clojure target depends on Clojure, the provided one included, and everything a
    provided target depends on used to be left out. The jar was built without complaint and
    died on start with `NoClassDefFoundError: clojure/lang/Var`.
    """
    rule_runner.write_files(
        {
            "locks/jvm/java17.lock.jsonc": CLOJURE_LOCKFILE,
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "src/platform/BUILD": "clojure_source(name='api', source='api.clj')\n",
            "src/platform/api.clj": _API,
            "src/myapp/BUILD": dedent(
                """\
                clojure_source(name="core", source="core.clj")
                clojure_source(name="text", source="text.clj")

                clojure_deploy_jar(
                    name="jar",
                    main="myapp.core",
                    dependencies=[":core"],
                    provided=["src/platform:api"],
                )
                """
            ),
            "src/myapp/text.clj": "(ns myapp.text (:require [clojure.string :as str]))\n\n(defn shout [s] (str/upper-case s))\n",
            "src/myapp/core.clj": dedent(
                """\
                (ns myapp.core
                  (:require [myapp.text :as text]
                            [platform.api :as api])
                  (:gen-class))

                (defn -main [& args]
                  (println (text/shout (api/greeting))))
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
    assert "myapp/text__init.class" in entries
    assert [entry for entry in entries if entry.startswith("platform/")] == []
    assert "Main-Class: myapp.core" in manifest

    result = run_jar(rule_runner, built, "myapp.core", {"platform/api.clj": _API})

    assert result.exit_code == 0, result.stderr.decode()
    assert result.stdout.decode().strip() == "HELLO FROM THE PLATFORM"
