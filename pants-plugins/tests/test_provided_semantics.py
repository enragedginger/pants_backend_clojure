"""Tests for the rule that decides what `provided` leaves out of a deploy jar.

The jar holds what is reachable from the deploy jar without passing through a provided target;
the rest is left out. These tests ask the rule directly what it leaves out, with dependency
inference registered, so that every Clojure target depends on the Clojure runtime as it does
for a user. The artifacts are tiny local jars with a hand-made lockfile, so the lockfile's
dependency edges are whatever a test says.
"""

from __future__ import annotations

import logging
from textwrap import dedent

import pytest
from pants.core.target_types import GenericTarget
from pants.core.util_rules import external_tool
from pants.engine.addresses import Address
from pants.engine.rules import QueryRule
from pants.jvm import jdk_rules
from pants.jvm.dependency_inference import artifact_mapper
from pants.jvm.dependency_inference import symbol_mapper as jvm_symbol_mapper
from pants.jvm.resolve import jvm_tool
from pants.jvm.resolve.coordinate import Coordinate, Coordinates
from pants.jvm.resolve.coursier_fetch import CoursierLockfileEntry, CoursierResolvedLockfile
from pants.jvm.target_types import JvmArtifactTarget
from pants.testutil.rule_runner import PYTHON_BOOTSTRAP_ENV, RuleRunner
from pants_backend_clojure.clojure_symbol_mapping import rules as clojure_symbol_mapping_rules
from pants_backend_clojure.dependency_inference import rules as dependency_inference_rules
from pants_backend_clojure.namespace_analysis import rules as namespace_analysis_rules
from pants_backend_clojure.provided_dependencies import (
    ProvidedDependencies,
    ResolveProvidedDependenciesRequest,
    lockfile_coordinates_left_out,
    lockfile_entries_with_missing_links,
)
from pants_backend_clojure.provided_dependencies import rules as provided_dependencies_rules
from pants_backend_clojure.target_types import (
    ClojureDeployJarTarget,
    ClojureProvidedDependenciesField,
    ClojureSourcesGeneratorTarget,
    ClojureSourceTarget,
)
from tests.clojure_test_fixtures import CLOJURE_LOCKFILE, JVM_BASE_RULES, LOCKFILE_WITH_DATA_JSON, LOCKFILE_WITH_JSR305, local_jar_artifacts


@pytest.fixture
def rule_runner() -> RuleRunner:
    rule_runner = RuleRunner(
        target_types=[ClojureSourceTarget, ClojureSourcesGeneratorTarget, ClojureDeployJarTarget, JvmArtifactTarget, GenericTarget],
        rules=[
            *JVM_BASE_RULES,
            *external_tool.rules(),
            *jvm_tool.rules(),
            *provided_dependencies_rules(),
            *dependency_inference_rules(),
            *clojure_symbol_mapping_rules(),
            *namespace_analysis_rules(),
            *jdk_rules.rules(),
            *artifact_mapper.rules(),
            *jvm_symbol_mapper.rules(),
            QueryRule(ProvidedDependencies, [ResolveProvidedDependenciesRequest]),
        ],
    )
    rule_runner.set_options(args=[], env_inherit=PYTHON_BOOTSTRAP_ENV)
    return rule_runner


# The Clojure runtime as Coursier locks it: clojure, spec.alpha and core.specs.alpha, which
# depend on each other in a circle.
_CLOJURE_JARS = {
    "clojure": ["clojure/core.clj"],
    "spec.alpha": ["clojure/spec/alpha.clj"],
    "core.specs.alpha": ["clojure/core/specs/alpha.clj"],
}
_CLOJURE_COORDINATES = {name: ("org.clojure", name) for name in _CLOJURE_JARS}
_CLOJURE_DEPENDS_ON = {"clojure": ["spec.alpha", "core.specs.alpha"], "spec.alpha": ["clojure"], "core.specs.alpha": ["clojure"]}
_CLOJURE = ("org.clojure", "clojure")
_SPEC = ("org.clojure", "spec.alpha")
_CORE_SPECS = ("org.clojure", "core.specs.alpha")


def third_party(
    jars: dict[str, list[str]] | None = None,
    *,
    depends_on: dict[str, list[str]] | None = None,
    listed_dependencies: dict[str, list[str]] | None = None,
    undeclared: tuple[str, ...] = ("spec.alpha", "core.specs.alpha"),
) -> dict[str, str | bytes]:
    """The Clojure runtime plus `jars`, as local artifacts under `3rdparty/jvm`."""
    return local_jar_artifacts(
        {**_CLOJURE_JARS, **(jars or {})},
        coordinates=_CLOJURE_COORDINATES,
        depends_on={**_CLOJURE_DEPENDS_ON, **(depends_on or {})},
        listed_dependencies=listed_dependencies,
        undeclared=undeclared,
    )


def left_out(rule_runner: RuleRunner, files: dict[str, str | bytes]) -> ProvidedDependencies:
    """What `provided` leaves out of the deploy jar `src:jar` that `files` define."""
    rule_runner.write_files(files)
    target = rule_runner.get_target(Address("src", target_name="jar"))
    return rule_runner.request(
        ProvidedDependencies,
        [ResolveProvidedDependenciesRequest(target.address, target[ClojureProvidedDependenciesField], "jvm-default")],
    )


def src(name: str) -> Address:
    return Address("src", target_name=name)


def artifact(name: str) -> Address:
    return Address("3rdparty/jvm", target_name=name)


def lib(name: str) -> tuple[str, str]:
    return ("com.example", name)


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


# ===== First-party provided targets =====


def test_provided_first_party_target_does_not_take_clojure_with_it(rule_runner: RuleRunner, caplog) -> None:
    """Case (a). The application depends on Clojure too, so Clojure stays.

    Everything a provided target depended on used to be left out, and every Clojure target
    depends on the Clojure runtime.
    """
    result = left_out(
        rule_runner,
        {
            **third_party(),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_source(name="api", source="platform/api.clj")
                clojure_source(name="api_client", source="platform/api_client.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=[":api"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [platform.api :as api] [platform.api-client :as client]) (:gen-class))\n",
            "src/platform/api.clj": "(ns platform.api)\n",
            "src/platform/api_client.clj": "(ns platform.api-client)\n",
        },
    )

    assert tuple(result.roots) == (src("api"),)
    assert tuple(result.addresses) == (src("api"),)
    assert tuple(result.coordinates) == ()
    assert result.lockfile_entries == ()
    assert _warnings(caplog) == []


def test_what_only_a_provided_target_uses_goes_with_it(rule_runner: RuleRunner) -> None:
    """Cases (c) and (e): a library and a first-party target used by a provided target.

    `shared` and `my.shared` are used by the application as well and stay. `only` (with its own
    dependency `under-only`) and `platform.internal` are used by nothing else and go.
    """
    result = left_out(
        rule_runner,
        {
            **third_party(
                {"shared": ["shared/core.clj"], "only": ["only/core.clj"], "under-only": ["under_only/core.clj"]},
                depends_on={"only": ["under-only"]},
                undeclared=("spec.alpha", "core.specs.alpha", "under-only"),
            ),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_source(name="my_shared", source="myapp/shared.clj")
                clojure_source(name="api", source="platform/api.clj")
                clojure_source(name="internal", source="platform/internal.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=[":api"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [platform.api] [shared.core] [myapp.shared]) (:gen-class))\n",
            "src/myapp/shared.clj": "(ns myapp.shared)\n",
            "src/platform/api.clj": "(ns platform.api (:require [platform.internal] [shared.core] [only.core] [myapp.shared]))\n",
            "src/platform/internal.clj": "(ns platform.internal)\n",
        },
    )

    assert tuple(result.roots) == (src("api"),)
    assert set(result.addresses) == {src("api"), src("internal"), artifact("only")}
    assert set(result.coordinates) == {lib("only"), lib("under-only")}
    assert {entry.file_name for entry in result.lockfile_entries} == {"com.example_only_1.0.jar", "com.example_under-only_1.0.jar"}


def test_provided_generator_stands_for_the_targets_it_generates(rule_runner: RuleRunner) -> None:
    """`provided=[":platform"]` naming a `clojure_sources`: other targets depend on its files."""
    result = left_out(
        rule_runner,
        {
            **third_party(),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_sources(name="platform", sources=["platform/*.clj"])
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=[":platform"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [platform.api]) (:gen-class))\n",
            "src/platform/api.clj": "(ns platform.api (:require [platform.impl]))\n",
            "src/platform/impl.clj": "(ns platform.impl)\n",
        },
    )

    generated = {Address("src", target_name="platform", relative_file_path=f"platform/{name}.clj") for name in ("api", "impl")}
    assert set(result.roots) == generated
    assert set(result.addresses) == generated
    assert tuple(result.coordinates) == ()


# ===== Provided artifacts =====


def test_provided_artifact_is_left_out_though_a_kept_library_depends_on_it(rule_runner: RuleRunner, caplog) -> None:
    """Case (b). Naming an artifact in `provided` settles it, as an explicit provided scope does in Maven.

    `http` is kept and depends on `servlet-api` in the lockfile. `servlet-api` goes all the
    same, and so does `under-servlet`, which nothing else leads to. `both` is under
    `servlet-api` and directly under `http` as well, so it stays.
    """
    result = left_out(
        rule_runner,
        {
            **third_party(
                {name: [f"{name.replace('-', '_')}/core.clj"] for name in ("http", "servlet-api", "under-servlet", "both")},
                depends_on={"http": ["servlet-api", "both"], "servlet-api": ["under-servlet", "both"]},
                undeclared=("spec.alpha", "core.specs.alpha", "under-servlet", "both"),
            ),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=["3rdparty/jvm:servlet-api"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [http.core]) (:gen-class))\n",
        },
    )

    assert tuple(result.roots) == (artifact("servlet-api"),)
    assert set(result.coordinates) == {lib("servlet-api"), lib("under-servlet")}
    # It is in no target's dependencies, but `http` would have brought it in: it has an effect.
    assert _warnings(caplog) == []


def test_provided_clojure_leaves_the_runtime_out(rule_runner: RuleRunner, caplog) -> None:
    """Case (d): a jar meant to run where Clojure already is. Every target depends on Clojure,
    and it still goes, with the two libraries only it brings in."""
    result = left_out(
        rule_runner,
        {
            **third_party(),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=["3rdparty/jvm:clojure"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n",
        },
    )

    assert set(result.addresses) == {artifact("clojure")}
    assert set(result.coordinates) == {_CLOJURE, _SPEC, _CORE_SPECS}
    assert _warnings(caplog) == []


def test_provided_clojure_keeps_what_a_kept_library_needs_of_it(rule_runner: RuleRunner) -> None:
    """The nuance of case (d): a kept library that depends on spec.alpha keeps spec.alpha.

    Clojure itself still goes: spec.alpha depends on it, but the walk does not pass a root.
    """
    result = left_out(
        rule_runner,
        {
            **third_party({"speccy": ["speccy/core.clj"]}, depends_on={"speccy": ["spec.alpha"]}),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=["3rdparty/jvm:clojure"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [speccy.core]) (:gen-class))\n",
        },
    )

    assert set(result.coordinates) == {_CLOJURE, _CORE_SPECS}


# ===== A provided target the jar would not hold anyway =====


def test_provided_target_that_nothing_leads_to_is_warned_about(rule_runner: RuleRunner, caplog) -> None:
    result = left_out(
        rule_runner,
        {
            **third_party({"unused": ["unused/core.clj"]}),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_source(name="stray", source="stray/core.clj")
                clojure_deploy_jar(
                    name="jar", main="myapp.core", dependencies=[":core"], provided=[":stray", "3rdparty/jvm:unused"]
                )
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:gen-class))\n",
            "src/stray/core.clj": "(ns stray.core)\n",
        },
    )

    assert set(result.roots) == {src("stray"), artifact("unused")}
    warnings = _warnings(caplog)
    assert len(warnings) == 2
    assert any("names src:stray, which the jar would not contain anyway" in warning for warning in warnings)
    assert any("names 3rdparty/jvm:unused, which the jar would not contain anyway" in warning for warning in warnings)
    assert all("src:jar" in warning and "`dependencies`" in warning for warning in warnings)


def test_provided_generator_is_not_warned_about_file_by_file(rule_runner: RuleRunner, caplog) -> None:
    """The application uses one of the generator's two files. The entry has an effect; no warning."""
    result = left_out(
        rule_runner,
        {
            **third_party(),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_sources(name="platform", sources=["platform/*.clj"])
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=[":platform"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [platform.api]) (:gen-class))\n",
            "src/platform/api.clj": "(ns platform.api)\n",
            "src/platform/unused.clj": "(ns platform.unused)\n",
        },
    )

    assert len(result.roots) == 2
    assert _warnings(caplog) == []


def test_provided_artifact_under_another_provided_artifact_is_not_warned_about(rule_runner: RuleRunner, caplog) -> None:
    """`engine` is under `engine-sql` and nowhere else. Naming both is not a mistake."""
    result = left_out(
        rule_runner,
        {
            **third_party(
                {"engine-sql": ["engine/sql.clj"], "engine": ["engine/core.clj"]},
                depends_on={"engine-sql": ["engine"]},
            ),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_deploy_jar(
                    name="jar",
                    main="myapp.core",
                    dependencies=[":core"],
                    provided=["3rdparty/jvm:engine-sql", "3rdparty/jvm:engine"],
                )
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [engine.sql]) (:gen-class))\n",
        },
    )

    assert set(result.coordinates) == {lib("engine-sql"), lib("engine")}
    assert _warnings(caplog) == []


def test_provided_generic_target_stands_for_what_it_groups(rule_runner: RuleRunner, caplog) -> None:
    """`provided=[":platform"]` naming a `target(...)` that groups an artifact and a source file.

    Inference leads the application straight to the things grouped, never to the group, so the
    group has to stand for them.
    """
    result = left_out(
        rule_runner,
        {
            **third_party({"engine": ["engine/core.clj"]}),
            "src/BUILD": dedent(
                """\
                clojure_source(name="core", source="myapp/core.clj")
                clojure_source(name="api", source="platform/api.clj")
                target(name="platform", dependencies=[":api", "3rdparty/jvm:engine"])
                clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=[":platform"])
                """
            ),
            "src/myapp/core.clj": "(ns myapp.core (:require [platform.api] [engine.core]) (:gen-class))\n",
            "src/platform/api.clj": "(ns platform.api)\n",
        },
    )

    assert set(result.roots) == {src("platform"), src("api"), artifact("engine")}
    assert set(result.coordinates) == {lib("engine")}
    assert _warnings(caplog) == []


# ===== The lockfile walk on its own, with lockfiles that have holes =====


def _entry(name: str, direct: list[str], listed: list[str] | None = None) -> CoursierLockfileEntry:
    def coordinates(names: list[str]) -> Coordinates:
        return Coordinates(Coordinate(group="com.example", artifact=n, version="1.0") for n in names)

    return CoursierLockfileEntry(
        coord=Coordinate(group="com.example", artifact=name, version="1.0"),
        file_name=f"com.example_{name}_1.0.jar",
        direct_dependencies=coordinates(direct),
        dependencies=coordinates(direct if listed is None else listed),
        file_digest=None,  # type: ignore[arg-type]
    )


def _names(coordinates: set[tuple[str, str]]) -> set[str]:
    return {artifact for _, artifact in coordinates}


def test_lockfile_walk_stops_at_roots() -> None:
    """kept -> root -> under; kept -> mid -> both; root -> both."""
    entries = [
        _entry("kept", ["root", "mid"], ["root", "mid", "under", "both"]),
        _entry("root", ["under", "both"]),
        _entry("mid", ["both"]),
        _entry("under", []),
        _entry("both", []),
        _entry("elsewhere", []),
    ]

    assert _names(lockfile_coordinates_left_out(entries, kept=[lib("kept")], roots=[lib("root")])) == {"root", "under"}


def test_lockfile_closure_with_a_hole_does_not_cost_a_needed_jar() -> None:
    """Coursier 2.1.24 and older can leave a transitive dependency out of an entry's `dependencies`.

    `kept` reaches `needed` through `mid`, but its listed closure says only `mid`. `needed` is
    also under the provided `root`, so it is a candidate for leaving out. The direct edges
    still lead to it, and it stays.
    """
    entries = [
        _entry("kept", ["mid"], ["mid"]),
        _entry("mid", ["needed"]),
        _entry("root", ["needed"]),
        _entry("needed", []),
    ]

    assert _names(lockfile_coordinates_left_out(entries, kept=[lib("kept")], roots=[lib("root")])) == {"root"}


def test_lockfile_direct_edges_with_a_hole_do_not_cost_a_needed_jar() -> None:
    """The other way round: `kept` lists `needed` in its closure but no direct edge leads there.

    No provided root is anywhere under `kept`, so its whole listed closure is kept.
    """
    entries = [
        _entry("kept", [], ["mid", "needed"]),
        _entry("mid", []),
        _entry("root", ["needed"]),
        _entry("needed", []),
    ]

    assert _names(lockfile_coordinates_left_out(entries, kept=[lib("kept")], roots=[lib("root")])) == {"root"}


def test_only_what_is_under_a_provided_artifact_can_be_left_out() -> None:
    """A jar outside every root's closure is kept, whatever else the lockfile lacks.

    `orphan` is reached by nothing here (its edge is missing from both fields of `kept`), and
    it is still not left out: it is under no provided artifact.
    """
    entries = [_entry("kept", [], []), _entry("root", ["under"]), _entry("under", []), _entry("orphan", [])]

    assert _names(lockfile_coordinates_left_out(entries, kept=[lib("kept")], roots=[lib("root")])) == {"root", "under"}


def test_artifact_reached_only_through_a_provided_target_goes_with_its_dependencies() -> None:
    """`provided_only` is not a root: it is left out only because nothing kept leads to it."""
    entries = [_entry("kept", ["shared"]), _entry("only", ["under-only", "shared"]), _entry("under-only", []), _entry("shared", [])]

    left = lockfile_coordinates_left_out(entries, kept=[lib("kept")], roots=[], provided_only=[lib("only")])
    assert _names(left) == {"only", "under-only"}

    # The same artifact reached from a kept one as well stays, with everything under it.
    entries[0] = _entry("kept", ["shared", "only"], ["shared", "only", "under-only"])
    assert lockfile_coordinates_left_out(entries, kept=[lib("kept")], roots=[], provided_only=[lib("only")]) == set()


# ===== A lockfile whose dependency links do not add up =====


def test_entries_that_list_less_than_their_direct_dependencies_lead_to() -> None:
    entries = [
        _entry("complete", ["mid"], ["mid", "leaf"]),
        _entry("short", ["mid"], ["mid"]),
        _entry("mid", ["leaf"]),
        _entry("leaf", []),
        # A cycle: its members are not judged, even one whose list is short (`pong` lacks `tail`).
        _entry("ping", ["pong", "tail"], ["pong", "tail"]),
        _entry("pong", ["ping"], ["ping"]),
        _entry("tail", []),
        # Above a cycle but not in it, and short of one of its members: judged.
        _entry("above", ["ping"], ["ping", "tail"]),
    ]

    assert lockfile_entries_with_missing_links(entries) == [lib("above"), lib("short")]


def _entries_of(lockfile: str):
    return CoursierResolvedLockfile.from_serialized(lockfile.encode()).entries


def test_lockfile_written_by_a_fixed_coursier_has_no_missing_links() -> None:
    """This fixture was generated with Coursier 2.1.27. The check must not fire on it, Clojure's cycle and all."""
    assert lockfile_entries_with_missing_links(_entries_of(LOCKFILE_WITH_DATA_JSON)) == []


@pytest.mark.parametrize("lockfile", [CLOJURE_LOCKFILE, LOCKFILE_WITH_JSR305], ids=["clojure", "jsr305"])
def test_lockfile_whose_only_short_lists_are_in_a_cycle_is_not_warned_about(lockfile: str) -> None:
    """These fixtures are older, and were written by a Coursier with the fault.

    `spec.alpha` depends on `clojure`, which depends on `core.specs.alpha`; yet the entry for
    `spec.alpha` lists `clojure` alone, and `core.specs.alpha` is short of `spec.alpha` likewise.
    The three depend on each other in a circle, and members of a cycle are not judged: what one
    lacks is another member, which the direct links reach all the same. Otherwise nearly every
    Clojure lockfile from such a Coursier would be warned about.
    """
    entries = _entries_of(lockfile)
    listed = {entry.coord.artifact: {dependency.artifact for dependency in entry.dependencies} for entry in entries}
    assert listed["spec.alpha"] == {"clojure"}

    assert lockfile_entries_with_missing_links(entries) == []


_APP_USING_KEPT_LIBRARY = {
    "src/BUILD": dedent(
        """\
        clojure_source(name="core", source="myapp/core.clj")
        clojure_deploy_jar(name="jar", main="myapp.core", dependencies=[":core"], provided=["3rdparty/jvm:engine"])
        """
    ),
    "src/myapp/core.clj": "(ns myapp.core (:require [kept.core] [engine.core]) (:gen-class))\n",
}
_JARS_WITH_A_CHAIN = {"kept": ["kept/core.clj"], "mid": ["mid/core.clj"], "needed": ["needed/core.clj"], "engine": ["engine/core.clj"]}
_CHAIN = {"kept": ["mid"], "mid": ["needed"], "engine": ["needed"]}


def test_lockfile_with_missing_dependency_links_is_warned_about(rule_runner: RuleRunner, caplog) -> None:
    """Coursier 2.1.24 and older write such lockfiles, and `provided` reads the links.

    `kept` leads to `needed` through `mid`, but its entry lists only `mid`. `needed` is under
    the provided `engine` too. It is kept all the same, and the lockfile is warned about, once.
    """
    result = left_out(
        rule_runner,
        {
            **third_party(_JARS_WITH_A_CHAIN, depends_on=_CHAIN, listed_dependencies={"kept": ["mid"]}),
            **_APP_USING_KEPT_LIBRARY,
        },
    )

    assert set(result.coordinates) == {lib("engine")}
    (warning,) = _warnings(caplog)
    assert "3rdparty/jvm/default.lock" in warning
    assert "com.example:kept" in warning
    assert "`provided`" in warning
    assert "v2.1.25" in warning


def test_consistent_lockfile_is_not_warned_about(rule_runner: RuleRunner, caplog) -> None:
    """The same project with a lockfile whose links add up, the Clojure cycle included."""
    result = left_out(rule_runner, {**third_party(_JARS_WITH_A_CHAIN, depends_on=_CHAIN), **_APP_USING_KEPT_LIBRARY})

    assert set(result.coordinates) == {lib("engine")}
    assert _warnings(caplog) == []
