"""Tests for inferring dependencies on third-party Clojure libraries.

A required namespace that no first-party file provides is looked for among the `jvm_artifact`
targets of the resolve: in their `packages` fields first, then in their JARs. These tests run
the real rules, on JARs fetched from a fixture lockfile or built in the test.
"""

from __future__ import annotations

import logging

import pytest
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.fs import Digest, DigestSubset, PathGlobs
from pants.engine.internals.scheduler import ExecutionError
from pants.engine.rules import QueryRule
from pants.engine.target import InferredDependencies
from pants.jvm import jdk_rules
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.resolve import jvm_tool
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.clojure_symbol_mapping import ClojureNamespaceProviders, ClojureNamespaceProvidersRequest
from pants_backend_clojure.clojure_symbol_mapping import rules as clojure_symbol_mapping_rules
from pants_backend_clojure.dependency_inference import ClojureSourceDependenciesInferenceFieldSet, InferClojureSourceDependencies
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.jar_entries import JarEntries, JarEntriesRequest
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.target_types import ClojureSourceTarget
from tests.clojure_test_fixtures import (
    CLOJURE_3RDPARTY_BUILD,
    CLOJURE_AND_DATA_JSON_3RDPARTY_BUILD,
    EMPTY_LOCKFILE,
    JVM_BASE_RULES,
    LOCKFILE_WITH_DATA_JSON,
    local_jar_artifacts,
)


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
            QueryRule(InferredDependencies, [InferClojureSourceDependencies]),
            QueryRule(ClojureNamespaceProviders, [ClojureNamespaceProvidersRequest]),
            QueryRule(JarEntries, [JarEntriesRequest]),
            QueryRule(Digest, [DigestSubset]),
        ],
        target_types=[ClojureSourceTarget, JvmArtifactTarget],
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


_TWO_RESOLVES = ["--jvm-resolves={'one': '3rdparty/jvm/one.lock', 'two': '3rdparty/jvm/two.lock'}", "--jvm-default-resolve=one"]


def _source(name: str, source: str) -> str:
    return f"clojure_source(name={name!r}, source={source!r})\n"


def _infer_source_dependencies(rule_runner: RuleRunner, address: Address) -> InferredDependencies:
    return rule_runner.request(
        InferredDependencies,
        [InferClojureSourceDependencies(ClojureSourceDependenciesInferenceFieldSet.create(rule_runner.get_target(address)))],
    )


def _ambiguity_warnings(caplog, namespace: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and f"`{namespace}`" in r.getMessage()]


# -----------------------------------------------------------------------------------------------
# What a JAR provides
#
# A jar provides a namespace if it has an entry at that namespace's path, as source or as an
# AOT-compiled class. The first test fetches real jars from the fixture lockfile.
# -----------------------------------------------------------------------------------------------


def test_infer_third_party_namespace_with_metadata_on_its_ns_form(rule_runner: RuleRunner) -> None:
    """`clojure.data.json` is found in the data.json jar, and a dashed namespace in the Clojure jar.

    data.json's `ns` form has a metadata map before the name, as most of clojure-contrib does.
    Namespaces used to be read out of the jar's source text with a pattern that wants the name
    straight after `(ns`, so this library, and many like it, provided nothing.
    `clojure.java.browse-ui` lives in `clojure/java/browse_ui.clj`: the dash is an underscore in
    the jar.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_AND_DATA_JSON_3RDPARTY_BUILD,
            "3rdparty/jvm/default.lock": LOCKFILE_WITH_DATA_JSON,
            "src/BUILD": _source("app", "my/app.clj"),
            "src/my/app.clj": "(ns my.app (:require [clojure.data.json :as json] [clojure.java.browse-ui :as ui]))\n",
        }
    )

    inferred = _infer_source_dependencies(rule_runner, Address("src", target_name="app"))

    assert inferred == InferredDependencies(
        [Address("3rdparty/jvm", target_name="org.clojure_clojure"), Address("3rdparty/jvm", target_name="org.clojure_data.json")]
    )


def test_packages_field_and_require_meet_across_dashes_and_underscores(rule_runner: RuleRunner) -> None:
    """A `packages` pattern matches a required namespace whichever of them is written with dashes.

    `my-lib.core` and `my_lib.core` are one namespace to `require`: both are `my_lib/core.clj`.
    """
    rule_runner.write_files(
        {
            "3rdparty/jvm/BUILD": CLOJURE_3RDPARTY_BUILD
            + "jvm_artifact(name='dashed', group='com.example', artifact='dashed', version='1.0', packages=['my-lib.**'])\n"
            + "jvm_artifact(name='underscored', group='com.example', artifact='underscored', version='1.0', packages=['other_lib.**'])\n",
            "3rdparty/jvm/default.lock": EMPTY_LOCKFILE,
            "src/BUILD": _source("app", "my/app.clj"),
            "src/my/app.clj": "(ns my.app (:require [my_lib.core :as lib] [other-lib.core :as other]))\n",
        }
    )

    inferred = _infer_source_dependencies(rule_runner, Address("src", target_name="app"))

    assert inferred == InferredDependencies(
        [Address("3rdparty/jvm", target_name="dashed"), Address("3rdparty/jvm", target_name="underscored")]
    )


# -----------------------------------------------------------------------------------------------
# `packages` on a jvm_artifact against what the jars hold
#
# A `packages` pattern is a claim: the artifact that makes it provides every namespace it
# matches, and what the jars hold is consulted only for namespaces no pattern matches. These
# tests declare artifacts with `jar=`, on jars built here, so they can say exactly what each ships.
# -----------------------------------------------------------------------------------------------


def _artifact(name: str, directory: str = "3rdparty/jvm") -> Address:
    return Address(directory, target_name=name)


def _third_party_providers(rule_runner: RuleRunner, namespace: str, resolve: str = "jvm-default") -> tuple[Address, ...]:
    return rule_runner.request(ClojureNamespaceProviders, [ClojureNamespaceProvidersRequest(resolve)]).addresses_for_namespace(namespace)


def _infer_requires(rule_runner: RuleRunner, *namespaces: str) -> InferredDependencies:
    """Infer the dependencies of a file that requires `namespaces`. Write the artifacts first."""
    requires = " ".join(f"[{namespace}]" for namespace in namespaces)
    rule_runner.write_files({"src/BUILD": _source("app", "my/app.clj"), "src/my/app.clj": f"(ns my.app (:require {requires}))\n"})
    return _infer_source_dependencies(rule_runner, Address("src", target_name="app"))


_READER_JAR = ["clojure/tools/reader.clj", "clojure/tools/reader/edn.clj"]


def test_packages_claim_settles_a_namespace_that_two_jars_ship(rule_runner: RuleRunner, caplog) -> None:
    """The claimed namespace and those under it come from the claiming artifact alone.

    The claim used to be added to what the jars hold: `clojure.tools.reader` stayed ambiguous,
    and `clojure.tools.reader.edn` went to the other artifact without a word.
    """
    rule_runner.write_files(
        local_jar_artifacts(
            {"bundler": [*_READER_JAR, "bundler/core.clj"], "reader": _READER_JAR},
            packages={"reader": ["clojure.tools.reader.**"]},
        )
    )

    assert _third_party_providers(rule_runner, "clojure.tools.reader") == (_artifact("reader"),)
    assert _third_party_providers(rule_runner, "clojure.tools.reader.edn") == (_artifact("reader"),)
    assert _third_party_providers(rule_runner, "bundler.core") == (_artifact("bundler"),)

    inferred = _infer_requires(rule_runner, "clojure.tools.reader", "clojure.tools.reader.edn")

    assert inferred == InferredDependencies([_artifact("reader")])
    assert _ambiguity_warnings(caplog, "clojure.tools.reader") == []
    assert _ambiguity_warnings(caplog, "clojure.tools.reader.edn") == []


def test_artifact_with_packages_still_provides_what_else_is_in_its_jar(rule_runner: RuleRunner) -> None:
    """Setting `packages` used to switch off the reading of that artifact's own jar.

    So a pattern added to settle one namespace, or for Java's sake, silently cost the artifact
    every namespace the pattern did not cover.
    """
    rule_runner.write_files(
        local_jar_artifacts({"mixed": ["mixed/core.clj", "mixed/util__init.class"]}, packages={"mixed": ["com.example.mixed.**"]})
    )

    assert _third_party_providers(rule_runner, "mixed.core") == (_artifact("mixed"),)
    assert _third_party_providers(rule_runner, "com.example.mixed.Thing") == (_artifact("mixed"),)
    assert _infer_requires(rule_runner, "mixed.core", "mixed.util") == InferredDependencies([_artifact("mixed")])


def test_packages_pattern_covers_everything_under_it(rule_runner: RuleRunner) -> None:
    """`acme.**` claims every `acme` namespace, whatever another artifact's jar holds.

    A namespace found in another jar used to win over the pattern, and a namespace on the way
    to one (`acme.util`, with `acme.util.strings` in a jar) matched nothing at all.
    """
    rule_runner.write_files(
        local_jar_artifacts(
            {"acme": ["acme/core.clj"], "other": ["acme/util/strings.clj", "other/core.clj"]},
            packages={"acme": ["acme.**"]},
        )
    )

    for namespace in ("acme", "acme.core", "acme.util", "acme.util.strings", "acme.util.strings.more", "acme.not-in-any-jar"):
        assert _third_party_providers(rule_runner, namespace) == (_artifact("acme"),), namespace
    assert _third_party_providers(rule_runner, "other.core") == (_artifact("other"),)
    assert _third_party_providers(rule_runner, "acmeish.core") == ()


def test_most_specific_packages_pattern_wins(rule_runner: RuleRunner) -> None:
    """A broad claim on one artifact and a narrower one on another: the narrower one holds."""
    rule_runner.write_files(
        local_jar_artifacts(
            {"broad": [], "narrow": [], "exact": []},
            packages={"broad": ["acme.**"], "narrow": ["acme.util.**"], "exact": ["acme.io.files"]},
        )
    )

    assert _third_party_providers(rule_runner, "acme.core") == (_artifact("broad"),)
    assert _third_party_providers(rule_runner, "acme.util") == (_artifact("narrow"),)
    assert _third_party_providers(rule_runner, "acme.util.strings") == (_artifact("narrow"),)
    assert _third_party_providers(rule_runner, "acme.io.files") == (_artifact("exact"),)
    # `acme.io.files` is claimed exactly, which says nothing about `acme.io` or about what is
    # under the exact name. Both used to match nothing.
    assert _third_party_providers(rule_runner, "acme.io") == (_artifact("broad"),)
    assert _third_party_providers(rule_runner, "acme.io.files.more") == (_artifact("broad"),)


def test_two_artifacts_claiming_one_namespace_are_ambiguous(rule_runner: RuleRunner, caplog) -> None:
    """Two explicit claims conflict, and the conflict is reported rather than settled."""
    rule_runner.write_files(
        local_jar_artifacts(
            {"one": ["shared/core.clj"], "two": [], "three": []},
            packages={"one": ["shared.**", "shared.exact.**"], "two": ["shared.**"], "three": ["shared.exact"]},
        )
    )

    assert _third_party_providers(rule_runner, "shared.core") == (_artifact("one"), _artifact("two"))
    # An exact pattern and a `.**` pattern on the same name claim that name equally.
    assert _third_party_providers(rule_runner, "shared.exact") == (_artifact("one"), _artifact("three"))
    assert _third_party_providers(rule_runner, "shared.exact.more") == (_artifact("one"),)

    inferred = _infer_requires(rule_runner, "shared.exact")

    assert inferred == InferredDependencies([])
    (warning,) = _ambiguity_warnings(caplog, "shared.exact")
    assert "3rdparty/jvm:one" in warning
    assert "3rdparty/jvm:three" in warning


def test_without_packages_the_jars_decide(rule_runner: RuleRunner, caplog) -> None:
    """No `packages` anywhere: a namespace comes from the jar that holds it, or is ambiguous."""
    rule_runner.write_files(
        local_jar_artifacts({"x": ["shared/core.clj", "x/core.clj"], "y": ["shared/core.clj", "y_lib/core__init.class"]})
    )

    assert _third_party_providers(rule_runner, "x.core") == (_artifact("x"),)
    assert _third_party_providers(rule_runner, "y-lib.core") == (_artifact("y"),)
    assert _third_party_providers(rule_runner, "shared.core") == (_artifact("x"), _artifact("y"))
    assert _third_party_providers(rule_runner, "shared") == ()
    assert _third_party_providers(rule_runner, "shared.core.more") == ()

    inferred = _infer_requires(rule_runner, "x.core", "y-lib.core", "shared.core")

    assert inferred == InferredDependencies([_artifact("x"), _artifact("y")])
    assert len(_ambiguity_warnings(caplog, "shared.core")) == 1


def test_packages_claim_stays_in_its_resolve(rule_runner: RuleRunner) -> None:
    """A claim made in one resolve settles nothing in another."""
    rule_runner.write_files(
        {
            **local_jar_artifacts(
                {"bundler": ["shared/core.clj"], "owner": ["shared/core.clj"]},
                packages={"owner": ["shared.**"]},
                resolve="one",
                directory="3rdparty/one",
                lockfile="3rdparty/jvm/one.lock",
            ),
            **local_jar_artifacts(
                {"bundler": ["shared/core.clj"], "owner": ["shared/core.clj"]},
                resolve="two",
                directory="3rdparty/two",
                lockfile="3rdparty/jvm/two.lock",
            ),
        }
    )
    rule_runner.set_options(_TWO_RESOLVES, env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert _third_party_providers(rule_runner, "shared.core", "one") == (_artifact("owner", "3rdparty/one"),)
    assert _third_party_providers(rule_runner, "shared.other", "one") == (_artifact("owner", "3rdparty/one"),)
    assert _third_party_providers(rule_runner, "shared.core", "two") == (
        _artifact("bundler", "3rdparty/two"),
        _artifact("owner", "3rdparty/two"),
    )
    assert _third_party_providers(rule_runner, "shared.other", "two") == ()


# -----------------------------------------------------------------------------------------------
# What building the mapping reads, and what it does when it cannot
#
# The mapping is built for the resolve of the target being inferred, from the JARs of that
# resolve's `jvm_artifact` targets. Nothing else is read or fetched.
# -----------------------------------------------------------------------------------------------


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def _two_resolves_with_a_library_each() -> dict[str, str | bytes]:
    return {
        **local_jar_artifacts({"lib": ["lib/core.clj"]}, resolve="one", directory="3rdparty/one", lockfile="3rdparty/jvm/one.lock"),
        **local_jar_artifacts({"other": ["other/core.clj"]}, resolve="two", directory="3rdparty/two", lockfile="3rdparty/jvm/two.lock"),
    }


def test_missing_local_jar_in_another_resolve_does_not_break_this_one(rule_runner: RuleRunner, caplog) -> None:
    """Every resolve's mapping used to be built for every inference, so this failed."""
    files = _two_resolves_with_a_library_each()
    del files["3rdparty/two/other.jar"]
    rule_runner.write_files(files)
    rule_runner.set_options(_TWO_RESOLVES, env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert _infer_requires(rule_runner, "lib.core") == InferredDependencies([_artifact("lib", "3rdparty/one")])
    assert _warnings(caplog) == []


def test_broken_lockfile_in_another_resolve_is_not_read(rule_runner: RuleRunner, caplog) -> None:
    files = _two_resolves_with_a_library_each()
    files["3rdparty/jvm/two.lock"] = "this is not a lockfile\n"
    rule_runner.write_files(files)
    rule_runner.set_options(_TWO_RESOLVES, env_inherit=PYTHON_BOOTSTRAP_ENV)

    assert _infer_requires(rule_runner, "lib.core") == InferredDependencies([_artifact("lib", "3rdparty/one")])
    assert _warnings(caplog) == []


@pytest.mark.parametrize("lockfile", ["this is not a lockfile\n", None], ids=["unparseable", "missing"])
def test_lockfile_of_the_resolve_in_use_must_be_readable(rule_runner: RuleRunner, lockfile: str | None) -> None:
    """Without the lockfile there is no telling which artifact provides a namespace.

    This used to be a warning (or nothing, for a missing file) and an empty mapping, so the
    dependencies it left out surfaced later, as a namespace that could not be loaded.
    """
    files = dict(local_jar_artifacts({"lib": ["lib/core.clj"]}))
    del files["3rdparty/jvm/default.lock"]
    if lockfile is not None:
        files["3rdparty/jvm/default.lock"] = lockfile
    rule_runner.write_files(files)

    with pytest.raises(ExecutionError) as raised:
        _infer_requires(rule_runner, "lib.core")

    message = str(raised.value)
    assert "3rdparty/jvm/default.lock" in message
    assert "`jvm-default`" in message
    assert "generate-lockfiles" in message


def test_file_that_is_not_a_jar_is_reported_and_the_rest_carry_on(rule_runner: RuleRunner, caplog) -> None:
    """One warning, naming the artifact. It used to be silence.

    The jar with no entries is here because `unzip` calls that an error too; it is not one.
    """
    rule_runner.write_files(local_jar_artifacts({"good": ["good/core.clj"], "broken": b"this is not a jar", "empty": []}))

    assert _infer_requires(rule_runner, "good.core", "broken.core", "empty.core") == InferredDependencies([_artifact("good")])
    (warning,) = _warnings(caplog)
    assert "3rdparty/jvm:broken" in warning
    assert "com.example:broken:1.0" in warning


def test_lockfile_entry_without_a_jvm_artifact_is_not_fetched(rule_runner: RuleRunner, caplog) -> None:
    """A lockfile pins the dependencies of the declared artifacts too; nothing maps to those.

    Every entry used to be fetched before the undeclared ones were set aside. Here the
    undeclared entry cannot be fetched at all, so that failed.
    """
    files = dict(local_jar_artifacts({"lib": ["lib/core.clj"], "transitive": ["transitive/core.clj"]}))
    files["3rdparty/jvm/BUILD"] = "".join(line for line in str(files["3rdparty/jvm/BUILD"]).splitlines(keepends=True) if "'lib'" in line)
    del files["3rdparty/jvm/transitive.jar"]
    rule_runner.write_files(files)

    assert _infer_requires(rule_runner, "lib.core", "transitive.core") == InferredDependencies([_artifact("lib")])
    assert _warnings(caplog) == []


def test_listing_the_entries_of_a_jar(rule_runner: RuleRunner) -> None:
    """A jar's entries are listed as they are; a jar with none is fine; a non-jar says why not."""
    jars = local_jar_artifacts(
        {"some": ["a/b_c.clj", "META-INF/MANIFEST.MF", "dir with space/x y.clj"], "none": [], "broken": b"not a jar"}
    )
    digest = rule_runner.make_snapshot({name: jars[f"3rdparty/jvm/{name}"] for name in ("some.jar", "none.jar", "broken.jar")}).digest

    def entries_of(filename: str) -> JarEntries:
        subset = rule_runner.request(Digest, [DigestSubset(digest, PathGlobs([filename]))])
        return rule_runner.request(JarEntries, [JarEntriesRequest(subset, filename)])

    assert entries_of("some.jar") == JarEntries(("a/b_c.clj", "META-INF/MANIFEST.MF", "dir with space/x y.clj"))
    assert entries_of("none.jar") == JarEntries(())
    broken = entries_of("broken.jar")
    assert broken.entries == ()
    assert broken.error
