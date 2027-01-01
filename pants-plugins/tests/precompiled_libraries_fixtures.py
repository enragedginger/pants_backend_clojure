"""What the tests of precompiled libraries share."""

from __future__ import annotations

import io
import logging
import zipfile
from collections.abc import Mapping

from pants.core.goals.package import rules as package_rules
from pants.core.goals.test import TestResult
from pants.core.goals.test import rules as core_test_rules
from pants.core.target_types import ResourceTarget
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.fs import DigestContents
from pants.engine.rules import QueryRule
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.jdk_rules import JdkRequest
from pants.jvm.resolve.key import CoursierResolveKey
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.goals.test import ClojureTestFieldSet, ClojureTestRequest
from pants_backend_clojure.goals.test import rules as clojure_test_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.precompiled_libraries import PrecompiledLibraries, PrecompiledLibrariesRequest
from pants_backend_clojure.target_types import (
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
    ClojureTestsGeneratorTarget,
    ClojureTestTarget,
)
from tests.clojure_test_fixtures import CLOJURE_LOCKFILE, JVM_BASE_RULES, JVM_RESOLVES, local_jar_artifacts, write_clojure_project

LOCKFILE = JVM_RESOLVES["jvm-default"]


def libraries_rule_runner() -> RuleRunner:
    return RuleRunner(
        rules=[
            *JVM_BASE_RULES,
            *artifact_mapper.rules(),
            *clojure_test_rules(),
            *external_tool.rules(),
            *namespace_analysis_rules(),
            *core_test_rules(),
            *package_rules(),
            QueryRule(TestResult, [ClojureTestRequest.Batch]),
            QueryRule(PrecompiledLibraries, [PrecompiledLibrariesRequest]),
        ],
        target_types=[
            ClojureSourceTarget,
            ClojureSourcesGeneratorTarget,
            ClojureTestTarget,
            ClojureTestsGeneratorTarget,
            JvmArtifactTarget,
            ResourceTarget,
        ],
    )


# Each test file below asserts, as it runs, where it got the code of its libraries. What Clojure
# compiles as it runs has a class loader of Clojure's own.
LOADED_FROM = """\
(defn loaded-from [f]
  (if (instance? clojure.lang.DynamicClassLoader (.getClassLoader (class f))) :source :classes))
"""

# A protocol, code that extends it, and code that calls it: all three compiled, or none.
SHAPES = {
    "shapes": {"shapes/core.clj": "(ns shapes.core)\n(defprotocol Shape (area [this]))\n(defn describe [s] (str (area s)))\n"},
    "squares": {
        "squares/core.clj": "(ns squares.core (:require [shapes.core :as shapes]))\n"
        "(defrecord Square [side] shapes/Shape (area [_] (* side side)))\n(defn square [side] (->Square side))\n"
    },
}

THROWS_WHEN_COMPILED = '(when *compile-files* (throw (Exception. "not ahead of time")))\n'


def write_libraries(
    rule_runner: RuleRunner,
    libraries: Mapping[str, Mapping[str, str] | bytes],
    first_party: Mapping[str, str],
    *,
    uses: Mapping[str, list[str]] | None = None,
    depends_on: Mapping[str, list[str]] | None = None,
) -> None:
    """Write `libraries`, one JAR each, and first-party files that depend on all of them, or on those in `uses`.

    `depends_on` says for a library which others it always comes with.
    """
    build = []
    for path in first_party:
        dependencies = [f"3rdparty/local:{name}" for name in (uses or {}).get(path, libraries)]
        target = "clojure_test" if path.endswith("_test.clj") else "clojure_source"
        name = path.removesuffix(".clj").replace("/", ".")
        others = [f":{other.removesuffix('.clj').replace('/', '.')}" for other in first_party if not other.endswith("_test.clj")]
        dependencies += [other for other in others if other != f":{name}"]
        build.append(f"{target}(name={name!r}, source={path!r}, dependencies={['3rdparty/jvm:org.clojure_clojure', *dependencies]!r})\n")
    write_clojure_project(
        rule_runner,
        {
            **local_jar_artifacts(
                libraries, directory="3rdparty/local", lockfile=LOCKFILE, extra_lockfile=CLOJURE_LOCKFILE, depends_on=depends_on
            ),  # type: ignore[dict-item]
            "BUILD": "".join(build),
            **first_party,
        },
    )


def set_jvm_options(rule_runner: RuleRunner, *options: str) -> None:
    rule_runner.set_options(
        [f"--jvm-resolves={JVM_RESOLVES!r}", "--jvm-default-resolve=jvm-default", *options],
        env_inherit=PYTHON_BOOTSTRAP_ENV,
    )


def run_test_file(rule_runner: RuleRunner, name: str, *options: str) -> None:
    """Run the test file of the target `name`, which has to pass."""
    set_jvm_options(rule_runner, *options)
    target = rule_runner.get_target(Address("", target_name=name))
    result = rule_runner.request(TestResult, [ClojureTestRequest.Batch("", (ClojureTestFieldSet.create(target),), None)])
    assert result.exit_code == 0, (result.stdout_bytes + result.stderr_bytes).decode()


def precompile(
    rule_runner: RuleRunner, *options: str, exclude: tuple[str, ...] = (), jvm_options: tuple[str, ...] = ()
) -> PrecompiledLibraries:
    set_jvm_options(rule_runner, *options)
    with open(f"{rule_runner.build_root}/{LOCKFILE}") as lockfile:
        digest = rule_runner.make_snapshot({LOCKFILE: lockfile.read()}).digest
    key = CoursierResolveKey("jvm-default", LOCKFILE, digest)
    return rule_runner.request(PrecompiledLibraries, [PrecompiledLibrariesRequest(key, JdkRequest.SOURCE_DEFAULT, jvm_options, exclude)])


def with_classes(rule_runner: RuleRunner, name: str, sources: Mapping[str, str], *, but_not: str | None = None) -> bytes:
    """A JAR that ships the classes of `sources` as well, taken from the library `name` as it is precompiled now.

    It lacks those with `but_not` in their path.
    """
    classes = precompile(rule_runner).libraries[f"com.example_{name}_1.0.jar"].digest
    [jar_of_classes] = rule_runner.request(DigestContents, [classes])
    # Dated as a library's are: its classes later than its source, and both before the project's own files.
    jar = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(jar_of_classes.content)) as classes_only, zipfile.ZipFile(jar, "w") as shipped:
        for path, source in sources.items():
            shipped.writestr(zipfile.ZipInfo(path, (2019, 1, 1, 0, 0, 0)), source)
        for path in classes_only.namelist():
            if but_not and but_not in path:
                continue
            shipped.writestr(zipfile.ZipInfo(path, (2020, 1, 1, 0, 0, 0)), classes_only.read(path))
    return jar.getvalue()


def names_of(precompiled: PrecompiledLibraries) -> set[str]:
    return {jar.removeprefix("com.example_").removesuffix("_1.0.jar") for jar in precompiled.libraries}


def warnings_in(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "precompile" in r.getMessage()]
