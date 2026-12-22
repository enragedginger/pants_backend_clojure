"""Tests for inferring dependencies from the Java classes a Clojure file names.

A class may be named in an `:import`, or by its full name where it is used, with no import at
all. Either way the file needs whatever provides the class: a third-party artifact or a
first-party Java target. Classes are looked up through Pants' own JVM symbol mapping, so the
third-party artifacts here need only `jvm_artifact` targets, and the lockfile pins nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from textwrap import dedent

import pytest
from pants.backend.java.compile.javac import rules as javac_rules
from pants.backend.java.dependency_inference.rules import rules as java_dependency_inference_rules
from pants.backend.java.target_types import JavaSourcesGeneratorTarget, JavaSourceTarget
from pants.backend.java.target_types import rules as java_target_rules
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.rules import QueryRule
from pants.engine.target import InferredDependencies
from pants.jvm import jdk_rules
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.resolve import jvm_tool
from pants.jvm.strip_jar import strip_jar
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.clojure_symbol_mapping import rules as clojure_symbol_mapping_rules
from pants_backend_clojure.dependency_inference import ClojureSourceDependenciesInferenceFieldSet, InferClojureSourceDependencies
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourceTarget
from tests.clojure_test_fixtures import EMPTY_LOCKFILE, JVM_BASE_RULES, local_jar_artifacts


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *jvm_tool.rules(),
            *dependency_inference_rules(),
            *clojure_symbol_mapping_rules(),
            *namespace_analysis_rules(),
            *jdk_rules.rules(),
            *artifact_mapper.rules(),
            *jvm_symbol_mapper.rules(),
            # First-party Java: its targets, and the rules that find the types they declare.
            *java_target_rules(),
            *java_dependency_inference_rules(),
            *javac_rules(),
            *strip_jar.rules(),
            QueryRule(InferredDependencies, [InferClojureSourceDependencies]),
        ],
        target_types=[ClojureSourceTarget, JvmArtifactTarget, JavaSourceTarget, JavaSourcesGeneratorTarget],
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


def _artifact(name: str, group: str) -> str:
    """An artifact with no `packages`: Pants maps every class under its group to it."""
    return f"jvm_artifact(name={name!r}, group={group!r}, artifact={name!r}, version='1.0')\n"


_THIRD_PARTY = {
    "3rdparty/jvm/BUILD": _artifact("slf4j", "org.slf4j") + _artifact("acme", "org.acme") + _artifact("clojure", "org.clojure"),
    "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
}
_SLF4J = Address("3rdparty/jvm", target_name="slf4j")
_ACME = Address("3rdparty/jvm", target_name="acme")


def _infer(rule_runner: RuleRunner, source: str, *, extra_files: Mapping[str, str | bytes] | None = None) -> InferredDependencies:
    """Infer the dependencies of `src/my/app.clj` holding `source`."""
    rule_runner.write_files(
        {
            **_THIRD_PARTY,
            "src/BUILD": "clojure_source(name='app', source='my/app.clj')\n",
            "src/my/app.clj": source,
            **(extra_files or {}),
        }
    )
    target = rule_runner.get_target(Address("src", target_name="app"))
    return rule_runner.request(
        InferredDependencies, [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(target))]
    )


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# ===== Classes named in full, with no import =====


@pytest.mark.parametrize(
    ("form", "artifact"),
    [
        ('(def log (org.slf4j.LoggerFactory/getLogger "my.app"))', _SLF4J),
        ("(def thing (org.acme.Thing.))", _ACME),
        ("(def thing (new org.acme.Thing 1))", _ACME),
        ("(def limit org.acme.Constants/MAX)", _ACME),
        ("(defn f [^org.acme.Thing thing] thing)", _ACME),
        ("(defn thing? [x] (instance? org.acme.Thing x))", _ACME),
        ("(def handler (reify org.acme.Handler (handle [_ x] x)))", _ACME),
    ],
    ids=["static call", "constructor", "new", "static field", "type hint", "instance?", "reify"],
)
def test_class_named_in_full_without_an_import(rule_runner: RuleRunner, caplog, form: str, artifact: Address) -> None:
    """Only classes in an `:import` used to be looked up, so these inferred nothing."""
    inferred = _infer(rule_runner, f"(ns my.app)\n\n{form}\n")

    assert inferred == InferredDependencies([artifact])
    assert _warnings(caplog) == []


def test_class_used_many_times_is_looked_up_once(rule_runner: RuleRunner, caplog) -> None:
    """Two artifacts share the group, so the class is ambiguous: that is said once.

    Not once per use, and not once per nested class: `Outer`, `Outer$A` and `Outer$B` are one
    lookup, of `Outer`. The warning also gives the names as the file wrote them.
    """
    source = dedent(
        """\
        (ns my.app
          (:import (org.acme Outer)))

        (def a (Outer/make 1))
        (def b (org.acme.Outer/make 2))
        (def c org.acme.Outer$A/VALUE)
        (def d (org.acme.Outer$B.))
        (def e (org.acme.Outer$B.))
        """
    )

    inferred = _infer(rule_runner, source, extra_files={"3rdparty/more/BUILD": _artifact("acme-extras", "org.acme")})

    assert inferred == InferredDependencies([])
    (warning,) = _warnings(caplog)
    assert "uses the class `org.acme.Outer` (as `org.acme.Outer$A`, `org.acme.Outer$B`)" in warning
    assert "3rdparty/jvm:acme" in warning
    assert "3rdparty/more:acme-extras" in warning


# ===== Artifacts that share a group =====


def _jars_of_one_group(packages: dict[str, list[str]] | None = None) -> dict[str, str | bytes]:
    """Two artifacts of the group `org.acme`, which Pants takes for owners of all of `org.acme`."""
    return local_jar_artifacts(
        {
            "one": ["org/acme/one/Thing.class", "org/acme/one/Outer$Inner.class", "org/acme/both/Shared.class"],
            "two": ["org/acme/two/Thing.class", "org/acme/both/Shared.class"],
        },
        coordinates={"one": ("org.acme", "one"), "two": ("org.acme", "two")},
        packages=packages,
    )


_ONE = Address("3rdparty/jvm", target_name="one")
_TWO = Address("3rdparty/jvm", target_name="two")


def test_jars_say_which_artifact_of_a_group_has_a_class(rule_runner: RuleRunner, caplog) -> None:
    source = "(ns my.app (:import (org.acme.one Thing)))\n\n(def x org.acme.two.Thing/VALUE)\n"
    assert _infer(rule_runner, source, extra_files=_jars_of_one_group()) == InferredDependencies([_ONE, _TWO])

    nested = "(ns my.app (:import (org.acme.one Outer$Inner)))\n"
    assert _infer(rule_runner, nested, extra_files=_jars_of_one_group()) == InferredDependencies([_ONE])
    assert _warnings(caplog) == []


@pytest.mark.parametrize("name", ["org.acme.both.Shared", "org.acme.elsewhere.Thing"], ids=["in both", "in neither"])
def test_class_that_the_jars_do_not_settle_is_ambiguous(rule_runner: RuleRunner, caplog, name: str) -> None:
    """In neither, it may be in a JAR that one of them depends on, and which one is not known."""
    assert _infer(rule_runner, f"(ns my.app)\n\n(def x {name}/VALUE)\n", extra_files=_jars_of_one_group()) == InferredDependencies([])

    (warning,) = _warnings(caplog)
    assert f"uses the class `{name}`" in warning
    assert "3rdparty/jvm:one" in warning
    assert "3rdparty/jvm:two" in warning


def test_what_an_artifact_claims_with_packages_is_not_judged_by_its_jar(rule_runner: RuleRunner, caplog) -> None:
    """`packages` may name classes of a JAR that the artifact brings along."""
    files = _jars_of_one_group(packages={"two": ["org.acme.elsewhere.**"]})

    assert _infer(rule_runner, "(ns my.app)\n\n(def x org.acme.elsewhere.Thing/VALUE)\n", extra_files=files) == InferredDependencies([_TWO])
    assert _warnings(caplog) == []


@pytest.mark.parametrize("jars", [["one"], ["one", "two"]], ids=["one artifact", "two artifacts"])
def test_first_party_type_is_not_taken_for_a_class_of_an_artifact(rule_runner: RuleRunner, caplog, jars: list[str]) -> None:
    """An organisation that names its code and its published libraries alike has artifacts whose
    group is the start of its own namespaces, and so of the classes of its records."""
    files = {
        **local_jar_artifacts({jar: [f"org/acme/{jar}/Thing.class"] for jar in jars}, coordinates={jar: ("org.acme", jar) for jar in jars}),
        "src/org/acme/BUILD": "clojure_source(name='shapes', source='my_shapes.clj')\n",
        "src/org/acme/my_shapes.clj": "(ns org.acme.my-shapes)\n\n(defrecord Circle [radius])\n",
    }
    source = "(ns my.app\n  (:require [org.acme.my-shapes])\n  (:import (org.acme.my_shapes Circle)))\n"

    assert _infer(rule_runner, source, extra_files=files) == InferredDependencies([Address("src/org/acme", target_name="shapes")])
    assert _warnings(caplog) == []


@pytest.mark.parametrize(
    ("name", "artifact"),
    [("org.acme.my_shapes.Widget", "widgets"), ("org.acme.my_shapes.Elsewhere", "one")],
    ids=["in the JAR of another group", "in no JAR of a declared artifact"],
)
def test_java_class_in_a_package_named_as_a_first_party_namespace(rule_runner: RuleRunner, caplog, name: str, artifact: str) -> None:
    """The file does not require the namespace, so the class is no record or type of it.

    In no JAR, it may be in one that the only artifact of the group brings along.
    """
    files = {
        **local_jar_artifacts(
            {"one": ["org/acme/one/Thing.class"], "widgets": ["org/acme/my_shapes/Widget.class"]},
            coordinates={"one": ("org.acme", "one"), "widgets": ("com.acme-libs", "widgets")},
        ),
        "src/org/acme/BUILD": "clojure_source(name='shapes', source='my_shapes.clj')\n",
        "src/org/acme/my_shapes.clj": "(ns org.acme.my-shapes)\n",
    }

    inferred = _infer(rule_runner, f"(ns my.app)\n\n(def x {name}/VALUE)\n", extra_files=files)

    assert inferred == InferredDependencies([Address("3rdparty/jvm", target_name=artifact)])
    assert _warnings(caplog) == []


def test_first_party_type_named_in_full_without_a_require_is_quiet(rule_runner: RuleRunner, caplog) -> None:
    """The file relies on other code having loaded the namespace. That several artifacts share a
    group with it is no reason to ask which of them has the class."""
    files = {
        **local_jar_artifacts(
            {"one": ["org/acme/one/Thing.class"], "two": ["org/acme/two/Thing.class"]},
            coordinates={"one": ("org.acme", "one"), "two": ("org.acme", "two")},
        ),
        "src/org/acme/BUILD": "clojure_source(name='shapes', source='my_shapes.clj')\n",
        "src/org/acme/my_shapes.clj": "(ns org.acme.my-shapes)\n(defrecord Circle [radius])\n",
    }

    inferred = _infer(rule_runner, "(ns my.app)\n\n(defn circle? [x] (instance? org.acme.my_shapes.Circle x))\n", extra_files=files)

    assert inferred == InferredDependencies([])
    assert _warnings(caplog) == []


def test_a_files_own_type_is_not_taken_for_a_class_of_an_artifact(rule_runner: RuleRunner, caplog) -> None:
    """clj-kondo names it after the namespace as written, `org.acme.my-app.Circle`, dashes and all."""
    files = {
        **_jars_of_one_group(),
        "src/BUILD": "clojure_source(name='app', source='org/acme/my_app.clj')\n",
        "src/org/acme/my_app.clj": "(ns org.acme.my-app)\n\n(defrecord Circle [r])\n\n(defn circle? [x] (instance? Circle x))\n",
    }

    assert _infer(rule_runner, "", extra_files=files) == InferredDependencies([])
    assert _warnings(caplog) == []


# ===== Artifacts whose packages are not under their group =====


def _jars_of_other_groups(packages: dict[str, list[str]] | None = None) -> dict[str, str | bytes]:
    return local_jar_artifacts(
        {
            "quartz": ["org/quartz/Job.class", "javax/servlet/Servlet.class", "org/w3c/dom/Node.class"],
            "io": ["org/apache/commons/io/FileUtils.class"],
            "text": ["org/apache/commons/text/Case.class"],
        },
        coordinates={"quartz": ("org.quartz-scheduler", "quartz"), "io": ("commons-io", "io"), "text": ("org.apache.commons", "text")},
        packages=packages,
    )


@pytest.mark.parametrize(
    ("name", "artifact"),
    [
        ("org.quartz.Job", "quartz"),
        ("javax.servlet.Servlet", "quartz"),
        # Of the group `org.apache.commons` by its name, but not in the JAR of that group's artifact.
        ("org.apache.commons.io.FileUtils", "io"),
        # The JDK's own, whatever JAR has a copy.
        ("org.w3c.dom.Node", None),
    ],
)
def test_class_is_found_in_the_jar_of_an_artifact_of_another_group(
    rule_runner: RuleRunner, caplog, name: str, artifact: str | None
) -> None:
    """Nothing used to be inferred for the first two, without a word; the third was a wrong guess."""
    inferred = _infer(rule_runner, f"(ns my.app)\n\n(def x {name}/VALUE)\n", extra_files=_jars_of_other_groups())

    assert inferred == InferredDependencies([Address("3rdparty/jvm", target_name=artifact)] if artifact else [])
    assert _warnings(caplog) == []


def test_packages_do_not_hide_the_other_classes_of_a_jar(rule_runner: RuleRunner, caplog) -> None:
    """`packages` is often set for one contested package, and is no full list of what is there."""
    files = _jars_of_other_groups(packages={"quartz": ["org.quartz.impl.**"]})

    inferred = _infer(rule_runner, "(ns my.app)\n\n(def x org.quartz.Job/VALUE)\n", extra_files=files)

    assert inferred == InferredDependencies([Address("3rdparty/jvm", target_name="quartz")])
    assert _warnings(caplog) == []


# ===== Nested classes =====


_OUTER_JAVA = dedent(
    """\
    package com.example;

    public class Outer {
        public static class Inner {
            public static final int MAX = 1;

            public static class Deeper {}
        }
    }
    """
)
_FIRST_PARTY_JAVA = {"java/com/example/BUILD": "java_sources(name='lib')\n", "java/com/example/Outer.java": _OUTER_JAVA}
_OUTER = Address("java/com/example", target_name="lib", relative_file_path="Outer.java")


@pytest.mark.parametrize(
    "source",
    [
        "(ns my.app (:import [com.example Outer$Inner]))\n\n(def inner (Outer$Inner.))\n",
        "(ns my.app)\n\n(def limit com.example.Outer$Inner/MAX)\n",
        "(ns my.app (:import (com.example Outer$Inner$Deeper)))\n",
    ],
    ids=["import", "named in full", "nested twice"],
)
def test_nested_class_of_a_first_party_java_class(rule_runner: RuleRunner, caplog, source: str) -> None:
    """`Outer$Inner` lives in the file that declares `Outer`.

    Pants maps a first-party Java file by its top-level types, so a lookup of `Outer$Inner` as
    written found nothing.
    """
    inferred = _infer(rule_runner, source, extra_files=_FIRST_PARTY_JAVA)

    assert inferred == InferredDependencies([_OUTER])
    assert _warnings(caplog) == []


def test_top_level_first_party_java_class(rule_runner: RuleRunner, caplog) -> None:
    """A control for the test above: imported, and named in full with no import."""
    for source in ("(ns my.app (:import [com.example Outer]))\n", "(ns my.app)\n\n(def outer (com.example.Outer.))\n"):
        assert _infer(rule_runner, source, extra_files=_FIRST_PARTY_JAVA) == InferredDependencies([_OUTER]), source
    assert _warnings(caplog) == []


def test_nested_class_of_a_third_party_class(rule_runner: RuleRunner, caplog) -> None:
    inferred = _infer(rule_runner, "(ns my.app (:import [org.acme Outer$Inner]))\n\n(def x org.slf4j.Outer$Inner/VALUE)\n")

    assert inferred == InferredDependencies([_ACME, _SLF4J])
    assert _warnings(caplog) == []


# ===== Classes that nothing provides =====


def test_jdk_and_clojure_classes_infer_nothing_and_stay_quiet(rule_runner: RuleRunner, caplog) -> None:
    """Most classes a Clojure file names are the JDK's or Clojure's own, and have no owner."""
    source = dedent(
        """\
        (ns my.app
          (:import (java.util Map$Entry UUID)))

        (defn f [^String s ^java.util.List xs]
          (Thread/sleep 1)
          (try
            (java.util.UUID/randomUUID)
            (catch Exception e (Math/abs (.length s)))))

        (def callable? (partial instance? clojure.lang.IFn))
        (def now (System/currentTimeMillis))
        (def entry? (partial instance? java.util.Map$Entry))
        """
    )

    assert _infer(rule_runner, source) == InferredDependencies([])
    assert _warnings(caplog) == []


def test_class_names_of_first_party_clojure_types_infer_nothing_and_stay_quiet(rule_runner: RuleRunner, caplog) -> None:
    """Records, types and `gen-class` classes are classes of the namespace that defines them.

    Nothing maps them (the dependency comes from requiring that namespace), so they are quiet,
    in the file that defines them and in one that names them.
    """
    shapes = dedent(
        """\
        (ns my.shapes)

        (defrecord Circle [radius])
        (deftype Square [side])
        (definterface Shape (area []))
        (gen-class :name my.shapes.Generated)

        (def unit (Circle. 1))
        (def also-unit (my.shapes.Square. 1))
        """
    )
    app = dedent(
        """\
        (ns my.app
          (:require [my.shapes :as shapes])
          (:import (my.shapes Circle)))

        (defn area [^my.shapes.Shape shape] (.area shape))
        (def circle (Circle. 2))
        (def square (my.shapes.Square. 2))
        (def generated (my.shapes.Generated.))
        """
    )
    rule_runner.write_files(
        {
            **_THIRD_PARTY,
            "src/BUILD": "clojure_source(name='app', source='my/app.clj')\nclojure_source(name='shapes', source='my/shapes.clj')\n",
            "src/my/app.clj": app,
            "src/my/shapes.clj": shapes,
        }
    )

    def infer(name: str) -> InferredDependencies:
        target = rule_runner.get_target(Address("src", target_name=name))
        request = InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(target))
        return rule_runner.request(InferredDependencies, [request])

    assert infer("app") == InferredDependencies([Address("src", target_name="shapes")])
    assert infer("shapes") == InferredDependencies([])
    assert _warnings(caplog) == []
