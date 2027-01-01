"""Tests of the classpath entry that Clojure sources have for Pants' own JVM goals."""

from __future__ import annotations

import pytest
from pants.build_graph.address import Address
from pants.core.goals.package import BuiltPackage
from pants.engine.internals.scheduler import ExecutionError
from pants.jvm.package import deploy_jar
from pants.jvm.package.deploy_jar import DeployJarFieldSet
from pants.testutil.rule_runner import QueryRule
from tests.clojure_test_fixtures import clojure_rule_runner, write_clojure_project


def test_deploy_jar_of_pants_does_not_leave_out_clojure_code_without_a_word() -> None:
    """It cannot package Clojure sources, which is what `clojure_deploy_jar` is for. To stop is all it can do."""
    rule_runner = clojure_rule_runner(*deploy_jar.rules(), QueryRule(BuiltPackage, [DeployJarFieldSet]))
    write_clojure_project(
        rule_runner,
        {
            "app/BUILD": 'clojure_source(source="code.clj")\ndeploy_jar(name="jar", main="app.Main", dependencies=[":app"])\n',
            "app/code.clj": "(ns app.code)\n",
        },
    )
    target = rule_runner.get_target(Address("app", target_name="jar"))
    with pytest.raises(ExecutionError, match="code.clj"):
        rule_runner.request(BuiltPackage, [DeployJarFieldSet.create(target)])
