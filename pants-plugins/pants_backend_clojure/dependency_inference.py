"""Dependency inference for Clojure targets."""

from __future__ import annotations

import os
from collections import defaultdict
from dataclasses import dataclass

from pants.build_graph.address import ResolveError
from pants.core.target_types import (
    FilesGeneratingSourcesField,
    FileSourceField,
    GenericTarget,
    ResourcesGeneratingSourcesField,
    ResourceSourceField,
)
from pants.core.util_rules.source_files import (
    SourceFilesRequest,
    determine_source_files,
)
from pants.engine.addresses import Address
from pants.engine.internals.graph import (
    determine_explicitly_provided_dependencies,
    resolve_target,
    resolve_unexpanded_targets,
)
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import (
    Dependencies,
    DependenciesRequest,
    ExplicitlyProvidedDependenciesRequest,
    FieldSet,
    InferDependenciesRequest,
    InferredDependencies,
    Target,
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
from pants.util.logging import LogLevel
from pants.util.ordered_set import OrderedSet

from pants_backend_clojure import clojure_symbol_mapping, first_party_namespaces, git_dependencies
from pants_backend_clojure.clojure_symbol_mapping import ClojureNamespaceProvidersRequest, map_third_party_clojure_namespaces
from pants_backend_clojure.first_party_namespaces import (
    FirstPartyClojureNamespacesRequest,
    analyze_first_party_clojure_files,
    map_first_party_clojure_namespaces,
)
from pants_backend_clojure.git_dependencies import GitLibraryNeedsRequest, find_needs_of_git_libraries
from pants_backend_clojure.target_types import ClojureSourceField


@dataclass(frozen=True)
class ClojureSourceDependenciesInferenceFieldSet(FieldSet):
    """FieldSet for inferring dependencies of Clojure source and test files.

    `clojure_test`'s source field subclasses ClojureSourceField, so this applies to test targets
    too. A second, test-only field set would make every test target be inferred twice.
    """

    required_fields = (ClojureSourceField, JvmDependenciesField, JvmResolveField)

    address: Address
    source: ClojureSourceField
    dependencies: JvmDependenciesField
    resolve: JvmResolveField


class InferClojureSourceDependencies(InferDependenciesRequest):
    """Request to infer dependencies for Clojure source and test files."""

    infer_from = ClojureSourceDependenciesInferenceFieldSet


@rule(desc="Infer Clojure dependencies", level=LogLevel.DEBUG)
async def infer_clojure_source_dependencies(
    request: InferClojureSourceDependencies,
    jvm: JvmSubsystem,
    symbol_mapping: SymbolMapping,
) -> InferredDependencies:
    """Infer dependencies for a Clojure source or test file from what it requires and names.

    Required namespaces and the Java classes the file names, imported or not, are extracted with
    clj-kondo, then resolved to target dependencies.
    """
    field_set = request.field_set

    my_resolve = field_set.resolve.normalized_value(jvm)

    # Get explicitly provided dependencies for disambiguation, the source file, and the maps of
    # namespaces this resolve's first-party files and third-party artifacts provide. There is no
    # looking in another resolve's maps: such a dependency could not be built.
    explicitly_provided_deps, source_files, first_party, third_party = await concurrently(
        determine_explicitly_provided_dependencies(
            ExplicitlyProvidedDependenciesRequest(field_set.dependencies),
            **implicitly(),
        ),
        determine_source_files(SourceFilesRequest([field_set.source])),
        map_first_party_clojure_namespaces(FirstPartyClojureNamespacesRequest(my_resolve), **implicitly()),
        map_third_party_clojure_namespaces(ClojureNamespaceProvidersRequest(my_resolve), **implicitly()),
    )

    if not source_files.files:
        return InferredDependencies([])

    # What clj-kondo found in the file is part of what it found in all files of the resolve, which
    # the map of first-party namespaces was made from.
    first_party_analysis = await analyze_first_party_clojure_files(FirstPartyClojureNamespacesRequest(my_resolve), **implicitly())
    namespace_analysis = first_party_analysis.analysis

    # Get the file path to look up in analysis results
    file_path = source_files.files[0]

    # Get required Clojure namespaces and Java classes from analysis.
    #
    # A nested class is looked up as the class that encloses it, `com.acme.Outer` for
    # `com.acme.Outer$Inner`: Pants maps a first-party Java file by its top-level types, and the
    # nested class is in the same file (and the same JAR) as its outer class.
    required_namespaces = set(namespace_analysis.requires.get(file_path, ()))
    # Class to look up -> the names the file gave for it or for classes nested in it.
    java_classes: defaultdict[str, set[str]] = defaultdict(set)
    for written in namespace_analysis.java_classes.get(file_path, ()):
        java_classes[written.split("$", 1)[0]].add(written)

    dependencies: OrderedSet[Address] = OrderedSet()

    for namespace in sorted(required_namespaces):
        # First-party code wins over a third-party library that provides the same namespace.
        providers = first_party.addresses_for_namespace(namespace)
        if providers:
            # A file may require its own namespace; that is not a dependency.
            candidates = tuple(address for address in providers if address != field_set.address)
        else:
            candidates = third_party.addresses_for_namespace(namespace)
        if not candidates:
            continue

        # More than one candidate is an ambiguity: warn, unless the target's own `dependencies`
        # settle it by naming one candidate or ignoring the others.
        explicitly_provided_deps.maybe_warn_of_ambiguous_dependency_inference(
            candidates,
            field_set.address,
            import_reference="namespace",
            context=f"The target {field_set.address} requires `{namespace}`",
        )
        maybe_disambiguated = explicitly_provided_deps.disambiguated(candidates)
        if maybe_disambiguated:
            dependencies.add(maybe_disambiguated)

    namespaces_of_file = required_namespaces.union(namespace_analysis.namespace_definitions.get(file_path, ()))

    # Handle Java classes using SymbolMapping
    for class_name in sorted(java_classes):
        # Query symbol mapping for this class
        # This handles both first-party Java sources and third-party artifacts.
        # Most classes a file names have no owner and match nothing: the JDK's, Clojure's own,
        # and the records and types of first-party Clojure namespaces. They are looked up like
        # any other, as in the Java backend; an artifact whose packages cover a JDK package
        # (group `javax`, say) will own them. They must not be skipped by package prefix, because
        # `javax.` is also home to third-party artifacts (servlet, inject, annotation, ...).
        symbol_matches = symbol_mapping.addresses_for_symbol(class_name, my_resolve)

        # Pants knows an artifact by its `packages`, or else takes it for the provider of what is
        # under its Maven group. Where that finds nothing, or only artifacts whose JARs lack the
        # class, the JARs of the others may have it: `org.quartz.Job` is in an artifact of the
        # group `org.quartz-scheduler`.
        for matches in symbol_matches.values() or [()]:
            candidates = third_party.without_those_that_lack_class(class_name, matches) or third_party.addresses_with_class(class_name)
            perhaps_first_party = False
            if not candidates:
                if first_party.may_define_class(class_name, used_in=namespaces_of_file):
                    # A record or type of first-party Clojure code, and not of the artifact whose
                    # group happens to be the start of its name. The file requires its namespace.
                    continue
                # In no JAR of a declared artifact, it is perhaps in one that a match brings along.
                # There is no telling which, so this is as if nothing were known of the JARs.
                candidates = tuple(matches)
                perhaps_first_party = first_party.may_define_class(class_name)
            if not candidates:
                continue
            nested = sorted(java_classes[class_name] - {class_name})
            as_written = f" (as {', '.join(f'`{name}`' for name in nested)})" if nested else ""
            # A file can name a first-party type and leave it to other code to load its namespace.
            # That is likelier than a class from who knows where, so there is nothing to ask.
            if not perhaps_first_party:
                explicitly_provided_deps.maybe_warn_of_ambiguous_dependency_inference(
                    candidates,
                    field_set.address,
                    import_reference="class",
                    context=f"The target {field_set.address} uses the class `{class_name}`{as_written}",
                )
            maybe_disambiguated = explicitly_provided_deps.disambiguated(candidates)
            if maybe_disambiguated:
                dependencies.add(maybe_disambiguated)

    # The lockfile does not say what a git library needs, whether the file uses it, or a library that it uses does.
    needs = await find_needs_of_git_libraries(GitLibraryNeedsRequest(my_resolve), **implicitly())
    dependencies.update(needs.of([*dependencies, *explicitly_provided_deps.includes]))

    return InferredDependencies(sorted(dependencies))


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
    needs = await find_needs_of_git_libraries(GitLibraryNeedsRequest(resolve), **implicitly())
    return InferredDependencies(clojure_runtime.addresses | needs.of(clojure_runtime.addresses))


@dataclass(frozen=True)
class ClojureResourceDependencyInferenceFieldSet(FieldSet):
    """FieldSet for inferring sibling resources dependency."""

    required_fields = (ClojureSourceField, JvmDependenciesField)

    address: Address
    dependencies: JvmDependenciesField


class InferClojureResourceDependencyRequest(InferDependenciesRequest):
    """Infer dependency on sibling resources directory.

    A `resources/` directory next to `src/` and `test/` should always come along with the
    source code, as with deps.edn's {:paths ["src" "resources"]}. The layout may be at the root
    of the repo or, Polylith-style, repeated in each brick.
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
    `file`). If it is a generic `target`, they depend on the resources and files that it groups,
    and not on it: Pants has no way to put a generic target on a JVM classpath, and fails. This
    mirrors deps.edn's `{:paths ["src" "resources"]}`, at the root of the repo or in each brick of
    a Polylith-style layout. Resources go on the classpath; files do not, but the test goal copies
    them into the sandbox for tests that read them by path.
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

    # A target of another kind that merely happens to be named "resources" is not a dependency,
    # and nor is one that a generic `target` groups with resources. One that is ignored in the
    # `dependencies` of the Clojure target is left out with all that it groups. Pants would leave
    # out only the very address that is named.
    ignored = (
        await determine_explicitly_provided_dependencies(
            ExplicitlyProvidedDependenciesRequest(request.field_set.dependencies), **implicitly()
        )
    ).ignores
    found: set[Address] = set()
    seen: set[Address] = set()
    pending: list[Target] = [wrapped_target.target]
    while pending:
        target = pending.pop()
        if target.address in seen or target.address in ignored:
            continue
        seen.add(target.address)
        if isinstance(target, GenericTarget):
            pending.extend(await resolve_unexpanded_targets(**implicitly(DependenciesRequest(target[Dependencies]))))
        elif any(target.has_field(field) for field in _SIBLING_RESOURCES_FIELDS):
            found.add(target.address)
    return InferredDependencies(sorted(found))


def rules():
    return [
        *collect_rules(),
        *first_party_namespaces.rules(),
        *clojure_symbol_mapping.rules(),
        *git_dependencies.rules(),
        UnionRule(InferDependenciesRequest, InferClojureSourceDependencies),
        UnionRule(InferDependenciesRequest, InferClojureRuntimeDependencyRequest),
        UnionRule(InferDependenciesRequest, InferClojureResourceDependencyRequest),
    ]
