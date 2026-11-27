"""Dependency inference for Clojure targets."""

from __future__ import annotations

import os
from dataclasses import dataclass

from pants.build_graph.address import ResolveError
from pants.core.target_types import (
    FilesGeneratingSourcesField,
    FileSourceField,
    ResourcesGeneratingSourcesField,
    ResourceSourceField,
)
from pants.core.util_rules.source_files import (
    SourceFilesRequest,
    determine_source_files,
)
from pants.engine.addresses import Address, Addresses
from pants.engine.internals.graph import (
    OwnersRequest,
    determine_explicitly_provided_dependencies,
    find_owners,
    resolve_target,
    resolve_targets,
)
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import (
    ExplicitlyProvidedDependenciesRequest,
    FieldSet,
    InferDependenciesRequest,
    InferredDependencies,
    WrappedTargetRequest,
)
from pants.engine.unions import UnionRule
from pants.jvm.dependency_inference.artifact_mapper import (
    AllJvmArtifactTargets,
    UnversionedCoordinate,
    find_jvm_artifacts_or_raise,
)
from pants.jvm.dependency_inference.symbol_mapper import SymbolMapping
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmDependenciesField, JvmResolveField
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel
from pants.util.ordered_set import OrderedSet

from pants_backend_clojure.clojure_symbol_mapping import ClojureNamespaceMapping
from pants_backend_clojure.namespace_analysis import (
    ClojureNamespaceAnalysisRequest,
    analyze_clojure_namespaces,
)
from pants_backend_clojure.target_types import (
    ClojureSourceField,
    ClojureTestSourceField,
)
from pants_backend_clojure.utils.namespace_parser import namespace_to_paths


@dataclass(frozen=True)
class ClojureSourceDependenciesInferenceFieldSet(FieldSet):
    """FieldSet for inferring dependencies of Clojure source files."""

    required_fields = (ClojureSourceField, JvmDependenciesField, JvmResolveField)

    address: Address
    source: ClojureSourceField
    dependencies: JvmDependenciesField
    resolve: JvmResolveField


@dataclass(frozen=True)
class ClojureTestDependenciesInferenceFieldSet(FieldSet):
    """FieldSet for inferring dependencies of Clojure test files."""

    required_fields = (ClojureTestSourceField, JvmDependenciesField, JvmResolveField)

    address: Address
    source: ClojureTestSourceField
    dependencies: JvmDependenciesField
    resolve: JvmResolveField


class InferClojureSourceDependencies(InferDependenciesRequest):
    """Request to infer dependencies for Clojure source files."""

    infer_from = ClojureSourceDependenciesInferenceFieldSet


class InferClojureTestDependencies(InferDependenciesRequest):
    """Request to infer dependencies for Clojure test files."""

    infer_from = ClojureTestDependenciesInferenceFieldSet


@dataclass(frozen=True)
class ClojureMapping:
    """Mapping from Clojure namespaces to target addresses.

    Used for dependency inference.
    """

    # Maps (namespace, resolve) -> Address
    mapping: FrozenDict[tuple[str, str], Address]
    # Tracks namespaces with multiple providers per resolve
    ambiguous_modules: FrozenDict[tuple[str, str], tuple[Address, ...]]


async def _infer_clojure_dependencies_impl(
    field_set: ClojureSourceDependenciesInferenceFieldSet | ClojureTestDependenciesInferenceFieldSet,
    jvm: JvmSubsystem,
    symbol_mapping: SymbolMapping,
    clojure_mapping: ClojureNamespaceMapping,
) -> InferredDependencies:
    """Shared implementation for inferring dependencies of Clojure files.

    This function handles both source and test files, extracting required namespaces
    and imported Java classes, then resolving them to target dependencies.

    Args:
        field_set: The field set for the target being analyzed (source or test)
        jvm: JVM subsystem for resolve information
        symbol_mapping: Mapping for resolving Java class dependencies
        clojure_mapping: Mapping for resolving third-party Clojure namespace dependencies

    Returns:
        InferredDependencies containing all resolved dependencies
    """
    # Get explicitly provided dependencies for disambiguation and source file
    explicitly_provided_deps, source_files = await concurrently(
        determine_explicitly_provided_dependencies(
            ExplicitlyProvidedDependenciesRequest(field_set.dependencies),
            **implicitly(),
        ),
        determine_source_files(SourceFilesRequest([field_set.source])),
    )

    if not source_files.files:
        return InferredDependencies([])

    # Analyze source file using clj-kondo to extract requires and imports
    # Pants will memoize this by Snapshot digest for incremental builds
    namespace_analysis = await analyze_clojure_namespaces(
        ClojureNamespaceAnalysisRequest(source_files.snapshot),
        **implicitly(),
    )

    # Get the file path to look up in analysis results
    file_path = source_files.files[0]

    # Get required Clojure namespaces and imported Java classes from analysis
    required_namespaces = set(namespace_analysis.requires.get(file_path, ()))
    imported_classes = set(namespace_analysis.imports.get(file_path, ()))

    # Convert namespaces to potential file paths and find owners
    dependencies: OrderedSet[Address] = OrderedSet()
    my_resolve = field_set.resolve.normalized_value(jvm)

    for namespace in required_namespaces:
        # Strategy: Try first-party sources first, then fall back to third-party mapping
        # This ensures that local code takes precedence over third-party libraries

        # FIRST: Try first-party sources using OwnersRequest
        # Convert namespace to expected file path
        # e.g., "example.project-a.core" -> "example/project_a/core.clj"
        candidate_paths = namespace_to_paths(namespace)

        # Try to find owners with different path variations
        # Since we don't know the source root, try with just the namespace path
        # and also try **/path (glob pattern)
        possible_paths = [
            *candidate_paths,  # Direct paths (.clj, .cljc)
            *(f"**/{p}" for p in candidate_paths),  # Glob to find anywhere in project
        ]

        found_first_party = False
        for path in possible_paths:
            owners = await find_owners(OwnersRequest((path,)), **implicitly())
            if owners:
                # Filter owners to only those with matching resolve
                # This handles cases where the same file has multiple targets with different resolves
                # Get actual targets to check their resolve fields
                owner_targets = await resolve_targets(**implicitly({Addresses(owners): Addresses}))

                matching_owners = []
                for target in owner_targets:
                    # Check if target has a resolve field and if it matches our resolve
                    if target.has_field(JvmResolveField):
                        target_resolve = target[JvmResolveField].normalized_value(jvm)
                        if target_resolve == my_resolve:
                            matching_owners.append(target.address)

                # If we found matching owners, use those; otherwise fall back to all owners
                candidates = tuple(matching_owners) if matching_owners else owners

                # Use disambiguated to handle remaining ambiguity
                explicitly_provided_deps.maybe_warn_of_ambiguous_dependency_inference(
                    candidates,
                    field_set.address,
                    import_reference="namespace",
                    context=f"The target {field_set.address} requires `{namespace}`",
                )
                maybe_disambiguated = explicitly_provided_deps.disambiguated(candidates)
                if maybe_disambiguated:
                    dependencies.add(maybe_disambiguated)
                found_first_party = True
                break  # Found owners, no need to try other paths

        # SECOND: If no first-party source found, check third-party mapping
        if not found_first_party:
            third_party_addrs = clojure_mapping.addresses_for_namespace(namespace, my_resolve)
            if third_party_addrs:
                # Found in third-party mapping - apply same disambiguation logic
                explicitly_provided_deps.maybe_warn_of_ambiguous_dependency_inference(
                    third_party_addrs,
                    field_set.address,
                    import_reference="namespace",
                    context=f"The target {field_set.address} requires `{namespace}`",
                )
                maybe_disambiguated = explicitly_provided_deps.disambiguated(third_party_addrs)
                if maybe_disambiguated:
                    dependencies.add(maybe_disambiguated)

    # Handle Java class imports using SymbolMapping
    for class_name in imported_classes:
        # Query symbol mapping for this class
        # This handles both first-party Java sources and third-party artifacts.
        # JDK classes are looked up like any other, as in the Java backend. They normally have no
        # owner; an artifact whose packages cover a JDK package (group `javax`, say) will own
        # them. They must not be skipped by package prefix, because `javax.` is also home to
        # third-party artifacts (servlet, inject, annotation, ...).
        symbol_matches = symbol_mapping.addresses_for_symbol(class_name, my_resolve)

        # Flatten matches from all namespaces and add to dependencies
        for matches in symbol_matches.values():
            explicitly_provided_deps.maybe_warn_of_ambiguous_dependency_inference(
                matches,
                field_set.address,
                import_reference="class",
                context=f"The target {field_set.address} imports `{class_name}`",
            )
            maybe_disambiguated = explicitly_provided_deps.disambiguated(matches)
            if maybe_disambiguated:
                dependencies.add(maybe_disambiguated)

    return InferredDependencies(sorted(dependencies))


@rule(desc="Infer Clojure source dependencies", level=LogLevel.DEBUG)
async def infer_clojure_source_dependencies(
    request: InferClojureSourceDependencies,
    jvm: JvmSubsystem,
    symbol_mapping: SymbolMapping,
    clojure_mapping: ClojureNamespaceMapping,
) -> InferredDependencies:
    """Infer dependencies for a Clojure source file by analyzing its :require and :import forms."""
    return await _infer_clojure_dependencies_impl(request.field_set, jvm, symbol_mapping, clojure_mapping)


@rule(desc="Infer Clojure test dependencies", level=LogLevel.DEBUG)
async def infer_clojure_test_dependencies(
    request: InferClojureTestDependencies,
    jvm: JvmSubsystem,
    symbol_mapping: SymbolMapping,
    clojure_mapping: ClojureNamespaceMapping,
) -> InferredDependencies:
    """Infer dependencies for a Clojure test file by analyzing its :require and :import forms."""
    return await _infer_clojure_dependencies_impl(request.field_set, jvm, symbol_mapping, clojure_mapping)


@dataclass(frozen=True)
class ClojureRuntimeDependencyInferenceFieldSet(FieldSet):
    """FieldSet for injecting the Clojure runtime dependency."""

    required_fields = (ClojureSourceField, JvmDependenciesField, JvmResolveField)

    dependencies: JvmDependenciesField
    resolve: JvmResolveField


class InferClojureRuntimeDependencyRequest(InferDependenciesRequest):
    """Request to infer the Clojure runtime dependency for Clojure targets."""

    infer_from = ClojureRuntimeDependencyInferenceFieldSet


@dataclass(frozen=True)
class ClojureRuntimeForResolveRequest:
    resolve_name: str


@dataclass(frozen=True)
class ClojureRuntimeForResolve:
    addresses: frozenset[Address]


@rule
async def resolve_clojure_runtime_for_resolve(
    request: ClojureRuntimeForResolveRequest,
    jvm_artifact_targets: AllJvmArtifactTargets,
    jvm: JvmSubsystem,
) -> ClojureRuntimeForResolve:
    addresses = find_jvm_artifacts_or_raise(
        required_coordinates=[
            UnversionedCoordinate(
                group="org.clojure",
                artifact="clojure",
            ),
        ],
        resolve=request.resolve_name,
        jvm_artifact_targets=jvm_artifact_targets,
        jvm=jvm,
        subsystem="the Clojure runtime",
        target_type="clojure_sources",
        requirement_source="Clojure source targets require a `jvm_artifact` for `org.clojure:clojure` in their resolve",
    )
    return ClojureRuntimeForResolve(addresses)


@rule(desc="Infer dependency on Clojure runtime for Clojure targets.")
async def infer_clojure_runtime_dependency(
    request: InferClojureRuntimeDependencyRequest,
    jvm: JvmSubsystem,
) -> InferredDependencies:
    resolve = request.field_set.resolve.normalized_value(jvm)
    clojure_runtime = await resolve_clojure_runtime_for_resolve(ClojureRuntimeForResolveRequest(resolve), **implicitly())
    return InferredDependencies(clojure_runtime.addresses)


@dataclass(frozen=True)
class ClojureResourceDependencyInferenceFieldSet(FieldSet):
    """FieldSet for inferring sibling resources dependency."""

    required_fields = (ClojureSourceField, JvmDependenciesField)

    address: Address
    dependencies: JvmDependenciesField


class InferClojureResourceDependencyRequest(InferDependenciesRequest):
    """Infer dependency on sibling resources directory.

    A `resources/` directory next to `src/` and `test/` should always be on the classpath
    alongside the source code, as with deps.edn's {:paths ["src" "resources"]}. The layout may
    be at the root of the repo or, Polylith-style, repeated in each brick.
    """

    infer_from = ClojureResourceDependencyInferenceFieldSet


# The source fields of the target types a sibling `resources` target may be.
_SIBLING_RESOURCES_FIELDS = (
    ResourcesGeneratingSourcesField,
    ResourceSourceField,
    FilesGeneratingSourcesField,
    FileSourceField,
)


@rule(desc="Infer dependency on sibling resources for Clojure targets.")
async def infer_clojure_resource_dependency(
    request: InferClojureResourceDependencyRequest,
) -> InferredDependencies:
    """A Clojure target defined in `src` or `test` depends on the `resources` target next door.

    That is, `[<dir>/]src:lib` and `[<dir>/]test:tests` depend on `[<dir>/]resources:resources`,
    when such a target exists and holds resources or files (`resources`, `resource`, `files` or
    `file`). This mirrors deps.edn's `{:paths ["src" "resources"]}`, at the root of the repo or
    in each brick of a Polylith-style layout. Resources go on the classpath; files do not, but
    the test goal copies them into the sandbox for tests that read them by path.
    """
    parent_dir, dir_name = os.path.split(request.field_set.address.spec_path)
    if dir_name not in ("src", "test"):
        return InferredDependencies([])

    # Convention: the target is named "resources", which is also the name a `resources()` target
    # gets by default in a directory of that name.
    resources_address = Address(os.path.join(parent_dir, "resources"), target_name="resources")
    try:
        wrapped_target = await resolve_target(
            WrappedTargetRequest(
                resources_address,
                description_of_origin=f"the sibling resources directory of {request.field_set.address}",
            ),
            **implicitly(),
        )
    except ResolveError:
        # Raised when the directory has no BUILD file, and when its BUILD files define no target
        # of that name. Anything else, such as a BUILD file that does not parse, is a real error.
        return InferredDependencies([])

    # A target of another kind that merely happens to be named "resources" is not a dependency.
    target = wrapped_target.target
    if not any(target.has_field(field) for field in _SIBLING_RESOURCES_FIELDS):
        return InferredDependencies([])
    return InferredDependencies([resources_address])


def rules():
    return [
        *collect_rules(),
        UnionRule(InferDependenciesRequest, InferClojureSourceDependencies),
        UnionRule(InferDependenciesRequest, InferClojureTestDependencies),
        UnionRule(InferDependenciesRequest, InferClojureRuntimeDependencyRequest),
        UnionRule(InferDependenciesRequest, InferClojureResourceDependencyRequest),
    ]
