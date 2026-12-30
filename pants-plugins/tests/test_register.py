"""The backend as Pants loads it: `register.py` and nothing beside it."""

from __future__ import annotations

from pants.core.goals.run import RunRequest
from pants.engine.addresses import Address, Addresses
from pants.engine.target import DependenciesRequest
from pants.jvm.target_types import JvmDependenciesField
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, QueryRule, RuleRunner
from pants_backend_clojure import register
from pants_backend_clojure.goals.package import ClojureDeployJarFieldSet
from tests.clojure_test_fixtures import CLOJURE_3RDPARTY_BUILD, CLOJURE_LOCKFILE, JVM_RESOLVES


def test_the_backend_loads_without_another_jvm_backend() -> None:
    """With `pants_backend_clojure` alone in `backend_packages`, Pants can build its rule graph
    and the JVM targets and BUILD file names that Clojure code needs are there.

    A rule graph with a rule missing fails when the `RuleRunner` is made; it once did, until
    `pants.backend.experimental.java` was enabled as well.
    """
    rule_runner = RuleRunner(
        rules=[
            *register.rules(),
            QueryRule(Addresses, [DependenciesRequest]),
            QueryRule(RunRequest, [ClojureDeployJarFieldSet]),
        ],
        target_types=register.target_types(),
        objects=dict(register.build_file_aliases().objects),
    )
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": CLOJURE_LOCKFILE,
            "src/app/BUILD": "clojure_sources()",
            "src/app/core.clj": "(ns app.core)\n",
            "src/app/main.clj": "(ns app.main (:require [app.core :as core]))\n",
        }
    )
    rule_runner.set_options(
        [f"--jvm-resolves={repr(JVM_RESOLVES)}", "--jvm-default-resolve=jvm-default", "--source-root-patterns=['src']"],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )

    main = rule_runner.get_target(Address("src/app", relative_file_path="main.clj"))
    dependencies = rule_runner.request(Addresses, [DependenciesRequest(main[JvmDependenciesField])])

    assert Address("src/app", relative_file_path="core.clj") in dependencies
    assert {"jvm_artifact", "clojure_sources", "clojure_deploy_jar"} <= {target_type.alias for target_type in register.target_types()}
    assert "jvm_exclude" in register.build_file_aliases().objects
