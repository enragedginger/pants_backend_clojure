from __future__ import annotations

import logging
import os
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass

from pants.core.environments.target_types import EnvironmentField
from pants.core.goals.package import (
    BuiltPackage,
    BuiltPackageArtifact,
    OutputPathField,
    PackageFieldSet,
)
from pants.core.goals.run import RunFieldSet, RunInSandboxBehavior
from pants.core.target_types import (
    FilesGeneratingSourcesField,
    FileSourceField,
    RelocatedFilesOriginalTargetsField,
    ResourcesGeneratingSourcesField,
)
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.core.util_rules.stripped_source_files import strip_source_roots
from pants.engine.addresses import Address, Addresses
from pants.engine.fs import AddPrefix, Digest
from pants.engine.internals.graph import resolve_coarsened_targets, transitive_targets
from pants.engine.intrinsics import add_prefix
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import CoarsenedTarget, CoarsenedTargets, Target, TransitiveTargetsRequest
from pants.engine.unions import UnionRule
from pants.jvm.classpath import Classpath
from pants.jvm.classpath import classpath as classpath_get
from pants.jvm.compile import (
    ClasspathEntry,
    ClasspathEntryRequest,
    ClasspathEntryRequestFactory,
    ClasspathRootOnlyWasInner,
    ClasspathSourceAmbiguity,
    ClasspathSourceMissing,
    get_fallible_classpath_entry,
)
from pants.jvm.resolve.coursier_fetch import coursier_fetch_one_coord, get_coursier_lockfile_for_resolve
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmJdkField, JvmResolveField
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

from pants_backend_clojure import first_party_namespaces, jar_entries
from pants_backend_clojure.first_party_namespaces import NamespacesOfFilesRequest, find_namespaces_of_files
from pants_backend_clojure.jar_entries import JarEntriesRequest, list_jar_entries
from pants_backend_clojure.provided_dependencies import (
    ProvidedDependencies,
    ResolveProvidedDependenciesRequest,
    resolve_provided_dependencies,
)
from pants_backend_clojure.target_types import (
    ClojureAotNamespacesField,
    ClojureDirectLinkingField,
    ClojureMainNamespaceField,
    ClojureManifestField,
    ClojureProvidedDependenciesField,
    ClojureSourceField,
)
from pants_backend_clojure.tools_build_uberjar import (
    ToolsBuildUberjarRequest,
    ToolsBuildUberjarResult,
    build_uberjar_with_tools_build,
)
from pants_backend_clojure.utils.jar_analyzer import namespaces_for_jar_entries
from pants_backend_clojure.utils.namespace_parser import munge_namespace, namespace_to_paths, provides_namespace

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ClojureDeployJarFieldSet(PackageFieldSet, RunFieldSet):
    """FieldSet for packaging a clojure_deploy_jar target, and for running it (see goals/run.py)."""

    # Not as a tool in a sandbox (`runnable` or `runnable_dependencies` of another target). Pants'
    # script that sets up the JDK (pants.jvm.jdk_rules) can run only once in a sandbox. When a build
    # step starts the jar a second time, the script leaves a stray link in the JDK itself, which is
    # in a cache that all builds share. From then on, every second start in a sandbox fails.
    run_in_sandbox_behavior = RunInSandboxBehavior.NOT_SUPPORTED

    required_fields = (
        ClojureMainNamespaceField,
        JvmResolveField,
    )

    main: ClojureMainNamespaceField
    aot_namespaces: ClojureAotNamespacesField
    provided: ClojureProvidedDependenciesField
    direct_linking: ClojureDirectLinkingField
    manifest: ClojureManifestField
    jdk: JvmJdkField
    resolve: JvmResolveField
    output_path: OutputPathField
    # Surfaced so Pants's `_compute_env_field` (pants.core.environments.rules), invoked by
    # the `package` goal via EnvironmentNameRequest.from_field_set, picks up the target's
    # `environment=` setting. Without this attribute, packaging silently falls back to
    # `__local__` even when the target sets `environment="..."`.
    environment: EnvironmentField


# These helpers must stay above the rule that awaits them. Pants reads a rule's awaited calls
# when the rule is declared; a helper defined further down is not there yet, and is then taken
# for a rule of its own that nothing provides ("No source of dependency ...").
async def _third_party_jars(classpath: Classpath) -> frozenset[str]:
    """The file names of the JARs that the lockfile of a classpath's resolve pins: the third-party ones.

    Every other JAR on the classpath was built from targets of this repository (resources,
    compiled Java and so on).
    """
    lockfile = await get_coursier_lockfile_for_resolve(classpath.resolve)
    return frozenset(entry.file_name for entry in lockfile.entries)


def _jar_order(targets_in_order: Iterable[Address], roots: CoarsenedTargets, classpath: Classpath) -> tuple[str, ...]:
    """JAR file names in the order of the classpath that `test`, `check` and `repl` give one target.

    That order is breadth-first from the target, a target's dependencies by address, and an
    artifact followed by its own dependencies from the lockfile. It is the order in which a
    deploy jar takes files from JARs: see `jars_in_precedence_order`.

    `classpath` cannot say it by itself. It was asked for with `roots`, many targets of the
    deploy jar at once, and the roots of a classpath come in an order of Pants' convenience. But its
    entries are one per root, in step with `roots`, so each target's own JARs can be picked
    out; and `targets_in_order`, from `transitive_targets`, is breadth-first with dependencies
    by address. Each target's JARs in that order is the order wanted.
    """
    own_jars: dict[Address, tuple[str, ...]] = {}
    for component, entry in zip(roots, classpath.entries, strict=True):
        for member in component.members:
            own_jars[member.address] = entry.filenames
    return tuple(dict.fromkeys(name for address in targets_in_order for name in own_jars.get(address, ()) if name.endswith(".jar")))


def _is_file_only(component: CoarsenedTarget) -> bool:
    """Whether Pants leaves this dependency off a classpath: `file`, `files` and `relocated_files` targets."""
    return all(
        member.has_field(FileSourceField)
        or member.has_field(FilesGeneratingSourcesField)
        or member.has_field(RelocatedFilesOriginalTargetsField)
        for member in component.members
    )


@dataclass(frozen=True)
class _ClasspathEntries:
    """The classpath entry of every target that a classpath reaches, by target.

    `unknown` are the targets that belong on the classpath but whose entry could not be had
    here. What their JARs are called is then not known, and nothing is concluded from it.
    """

    entry_of: Mapping[CoarsenedTarget, ClasspathEntry]
    unknown: frozenset[CoarsenedTarget]


async def _classpath_entries(roots: CoarsenedTargets, classpath: Classpath, factory: ClasspathEntryRequestFactory) -> _ClasspathEntries:
    """The classpath entries of the roots of `classpath` and of everything they depend on.

    `classpath` has one entry per root, in step with `roots`. The entries of what the roots
    depend on are asked for here in the way Pants asked for them when it built the classpath
    (see `classpath_dependency_requests` in pants.jvm.compile), so they are already made.
    """
    entry_of = dict(zip(roots, classpath.entries, strict=True))
    others: list[CoarsenedTarget] = []
    seen = set(entry_of)
    pending = [dependency for component in roots for dependency in component.dependencies]
    while pending:
        component = pending.pop()
        if component in seen or _is_file_only(component):
            continue
        seen.add(component)
        others.append(component)
        pending.extend(component.dependencies)

    unknown: set[CoarsenedTarget] = set()
    requests = []
    for component in others:
        try:
            requests.append((component, factory.for_targets(component=component, resolve=classpath.resolve)))
        except (ClasspathSourceMissing, ClasspathSourceAmbiguity, ClasspathRootOnlyWasInner):
            unknown.add(component)
    results = await concurrently(get_fallible_classpath_entry(**implicitly({request: ClasspathEntryRequest})) for _, request in requests)
    for (component, _), result in zip(requests, results, strict=True):
        if result.output is None:
            unknown.add(component)
        else:
            entry_of[component] = result.output
    return _ClasspathEntries(entry_of, frozenset(unknown))


def _own_jars(entries: _ClasspathEntries) -> dict[CoarsenedTarget, tuple[str, ...]]:
    """For each target with a classpath entry, the JARs that are that target's own.

    The entry of a target can name more than the JAR built from it: a `resources` target's
    names its dependencies' JARs as well, and a `java_sources` generator's names those of the
    files it generates targets for. Those are other targets' JARs, and are taken off here, so
    that leaving a target out does not leave out what it depends on.

    A target with a dependency whose entry is unknown is not in the result: which of the JARs
    it names are its own cannot be told.
    """
    own: dict[CoarsenedTarget, tuple[str, ...]] = {}
    for component, entry in entries.entry_of.items():
        dependencies = [dependency for dependency in component.dependencies if not _is_file_only(dependency)]
        if any(dependency not in entries.entry_of for dependency in dependencies):
            continue
        brought = {name for dependency in dependencies for name in entries.entry_of[dependency].filenames}
        own[component] = tuple(name for name in entry.filenames if name.endswith(".jar") and name not in brought)
    return own


@dataclass(frozen=True)
class _CompiledTogether:
    """Provided targets that share a JAR with kept ones, so that `provided` cannot take effect."""

    provided: tuple[Address, ...]
    kept: tuple[Address, ...]
    jars: tuple[str, ...]


def _left_out_jars(
    entries: _ClasspathEntries, provided: ProvidedDependencies, third_party_jars: frozenset[str]
) -> tuple[frozenset[str], tuple[_CompiledTogether, ...], tuple[tuple[Digest, str], ...]]:
    """The file names of the JARs that are left out of a deploy jar, each named exactly.

    - Third-party: the JARs of the lockfile entries that `provided` leaves out.
    - First-party (compiled Java, resources, anything else that puts a JAR on the classpath):
      the own JARs of the provided targets.
    - The JAR of a `resources(...)` target generator. Pants builds one, with all the files in
      it, for a dependency on the generator's name, besides the one it builds for each file.
      The files' JARs are what the deploy jar is made of, each kept or provided for itself;
      the generator's holds the same files again, the provided ones among them.

    Targets that depend on each other are compiled as one unit into one JAR. When some of a
    unit are provided and some are kept, the JAR cannot be split: it stays, and the second
    value says so, for a warning. Keeping too much is the safe direction, and for the same
    reason a JAR that none of the above accounts for stays.

    The third value is the first-party JARs of the provided targets again, each with a digest
    that holds it, for looking inside: a `resources` target can hold Clojure source.

    `entries` are those of the classpath of the targets the jar keeps. A provided target that
    kept code depends on is on that classpath too, which is why this is needed at all.
    """
    left_out = {entry.file_name for entry in provided.lockfile_entries}
    compiled_together = []
    provided_first_party: list[tuple[Digest, str]] = []
    for component, jars in _own_jars(entries).items():
        # A third-party JAR is the lockfile's business, above: an artifact's entry names its
        # dependencies' JARs too, and whether those go is not decided by who names them.
        first_party = tuple(jar for jar in jars if jar not in third_party_jars)
        if not first_party:
            continue
        if all(member.has_field(ResourcesGeneratingSourcesField) for member in component.members):
            left_out.update(first_party)
            continue
        addresses = sorted(member.address for member in component.members)
        provided_members = tuple(address for address in addresses if address in provided.addresses)
        kept_members = tuple(address for address in addresses if address not in provided.addresses)
        if provided_members and kept_members:
            compiled_together.append(_CompiledTogether(provided_members, kept_members, first_party))
        elif provided_members:
            left_out.update(first_party)
            provided_first_party.extend((entries.entry_of[component].digest, jar) for jar in first_party)
    return frozenset(left_out), tuple(compiled_together), tuple(provided_first_party)


def _namespaces_to_compile(field_set: ClojureDeployJarFieldSet, kept: Collection[str], provided: Collection[str]) -> tuple[str, ...]:
    """The namespaces that `aot_namespaces` names, but for the main one.

    `kept` and `provided` are the first-party namespaces that the jar contains and those that it
    leaves out. A pattern is about the first. A plain name can be any, a library's too: whether
    there is such a namespace, the build finds out.

    `my_app.core` in the field is the `my-app.core` that a file declares: `require` finds the same
    file for both, but does not know that they are one, and would load it a second time.
    """

    def matches(namespace: str, entry: str) -> bool:
        name, prefix = munge_namespace(namespace), munge_namespace(entry.removesuffix(".**"))
        return name == prefix or (entry.endswith(".**") and name.startswith(f"{prefix}."))

    field = f"the `{field_set.aot_namespaces.alias}` field of {field_set.address}"
    entries = field_set.aot_namespaces.value or ()
    selected: set[str] = set()
    for entry in entries:
        if entry.startswith("!"):
            continue
        matching = {namespace for namespace in kept if matches(namespace, entry)}
        left_out = sorted(namespace for namespace in provided if matches(namespace, entry))
        if matching:
            selected |= matching
        elif entry.endswith(".**"):
            raise ValueError(
                f"`{entry}` in {field} matches no namespace of the `clojure_source` targets in the jar. "
                + (
                    "It does match some that the `provided` field leaves out."
                    if left_out
                    else "Pants infers no dependency from that field: put the code in `dependencies`, if `main` does not lead to it. "
                    "A namespace of a library, or in a `resources` target, has to be named in full."
                )
            )
        elif left_out:
            raise ValueError(
                f"`{entry}` in {field} is a namespace that the `provided` field leaves out of the jar. Take it out of one of the two."
            )
        else:
            selected.add(entry)
    for entry in entries:
        if entry.startswith("!"):
            taken_out = {namespace for namespace in selected if matches(namespace, entry[1:])}
            if not taken_out:
                logger.warning(f"`{entry}` in {field} takes nothing out: no other entry names such a namespace.")
            selected -= taken_out
    return tuple(sorted(namespace for namespace in selected if not matches(namespace, field_set.main.value or "")))


@dataclass(frozen=True)
class _Sources:
    """Clojure files of the deploy jar: those it keeps, or those that `provided` leaves out."""

    digest: Digest  # By their paths from their source roots.
    loaded_from: frozenset[str]  # Those paths.
    namespaces: FrozenDict[str, str]  # By file.

    def loadable_namespaces(self) -> set[str]:
        """Those that `require` finds: their file has to be at the namespace's path below a source root.

        A template in `src/templates/my_app/core.clj` does not provide `my-app.core`.
        """
        return {
            namespace
            for file, namespace in self.namespaces.items()
            if provides_namespace(file, namespace) and not self.loaded_from.isdisjoint(namespace_to_paths(namespace))
        }


async def _sources_of(targets: Iterable[Target], resolve: str) -> _Sources:
    sources = await determine_source_files(SourceFilesRequest(target[ClojureSourceField] for target in targets))
    stripped, found = await concurrently(
        strip_source_roots(sources),
        find_namespaces_of_files(NamespacesOfFilesRequest(resolve, sources.snapshot.files), **implicitly()),
    )
    return _Sources(stripped.snapshot.digest, frozenset(stripped.snapshot.files), found.by_file)


def _warn_about_fields_without_effect(field_set: ClojureDeployJarFieldSet) -> None:
    if field_set.direct_linking.value:
        logger.warning(
            f'`direct_linking=True` has no effect on {field_set.address}: with `main="clojure.main"` the jar is '
            "source-only and nothing is compiled, so there are no compiled calls to link. Its namespaces are "
            "compiled when the jar runs, with the compiler options of that JVM; start it with "
            "`-Dclojure.compiler.direct-linking=true` for direct linking there. Remove the field, or name a main "
            "namespace to compile."
        )
    if field_set.aot_namespaces.value:
        logger.warning(
            f'`aot_namespaces` has no effect on {field_set.address}: with `main="clojure.main"` the jar is source-only and '
            "nothing is compiled. Remove the field, or name a main namespace to compile."
        )


@dataclass(frozen=True)
class _DeployJarClasspaths:
    compile: Classpath  # Every target of the deploy jar, provided or not. The runtime one again when nothing is compiled.
    runtime: Classpath  # The targets the jar keeps. What they depend on is on it too, provided or not.
    third_party_jars: frozenset[str]
    jar_order: tuple[str, ...]
    left_out_jars: frozenset[str]
    # The JARs built from provided first-party targets, each with a digest that holds it.
    provided_first_party_jars: tuple[tuple[Digest, str], ...]


async def _deploy_jar_classpaths(
    deploy_jar: Address,
    all_addresses: Addresses,
    targets_in_order: Iterable[Address],
    provided: ProvidedDependencies,
    factory: ClasspathEntryRequestFactory,
    *,
    aot: bool,
) -> _DeployJarClasspaths:
    """The classpaths of a deploy jar, and what is known about the JARs on them.

    The compile classpath, of every target, is only asked for when something is compiled: a
    source-only jar has no use for targets that only provided ones lead to.
    """
    runtime_addresses = Addresses(address for address in all_addresses if address not in provided.addresses)
    # The roots of a classpath are asked for as well: they say which entry of the classpath is
    # which target's. (Pants has them already; the classpath is built from them.)
    runtime_classpath, runtime_roots = await concurrently(
        classpath_get(**implicitly({runtime_addresses: Addresses})),
        resolve_coarsened_targets(**implicitly({runtime_addresses: Addresses})),
    )
    if aot:
        compile_classpath, compile_roots = await concurrently(
            classpath_get(**implicitly({all_addresses: Addresses})),
            resolve_coarsened_targets(**implicitly({all_addresses: Addresses})),
        )
    else:
        compile_classpath, compile_roots = runtime_classpath, runtime_roots

    third_party_jars, entries = await concurrently(
        _third_party_jars(runtime_classpath),
        _classpath_entries(runtime_roots, runtime_classpath, factory),
    )
    left_out_jars, compiled_together, provided_first_party_jars = _left_out_jars(entries, provided, third_party_jars)
    for unit in compiled_together:
        logger.warning(
            f"`provided` cannot leave {', '.join(map(str, unit.provided))} out of {deploy_jar}'s jar. Pants compiles "
            f"{'it' if len(unit.provided) == 1 else 'them'} together with {', '.join(map(str, unit.kept))}, which the jar keeps, "
            f"into one JAR ({', '.join(unit.jars)}): targets that depend on each other are one compile unit. The whole JAR "
            "stays in the jar. To leave it out, make every target of the unit `provided`, or break the dependency cycle."
        )
    return _DeployJarClasspaths(
        compile=compile_classpath,
        runtime=runtime_classpath,
        third_party_jars=third_party_jars,
        jar_order=_jar_order(targets_in_order, compile_roots, compile_classpath),
        left_out_jars=left_out_jars,
        provided_first_party_jars=provided_first_party_jars,
    )


async def _built_package(result: ToolsBuildUberjarResult, output_filename: str) -> BuiltPackage:
    """The jar tools.build wrote, at the path the target asks for.

    tools.build wrote it under its final name; here it is moved into its directory, which is a
    matter of digests and does not bring the jar's bytes into this process.
    """
    jar_digest = result.digest
    directory = os.path.dirname(output_filename)
    if directory:
        jar_digest = await add_prefix(AddPrefix(jar_digest, directory))
    return BuiltPackage(
        digest=jar_digest,
        artifacts=(BuiltPackageArtifact(relpath=output_filename),),
    )


async def _namespaces_in_provided_jars(
    deploy_jar: Address, provided: ProvidedDependencies, first_party_jars: Iterable[tuple[Digest, str]]
) -> tuple[str, ...]:
    """The namespaces in the JARs that are left out of a deploy jar.

    A provided library that ships source is compiled along with the application: every
    namespace the application loads from it gets its classes written beside the application's
    own. The library's JAR is left out, and those classes have to be left out too. So the build is
    told which namespaces the left-out JARs hold. (The JARs are on the compile classpath, so they
    are fetched already; and a JAR's entries are listed once and cached.) The same goes for the JAR
    of a provided first-party target that holds Clojure source, as a `resources` target can.
    """
    jars = await concurrently(coursier_fetch_one_coord(entry, **implicitly()) for entry in provided.lockfile_entries)
    named = [
        *((entry.coord.to_coord_str(), jar.digest, jar.filenames[0]) for entry, jar in zip(provided.lockfile_entries, jars, strict=True)),
        *((name, digest, name) for digest, name in first_party_jars),
    ]
    listings = await concurrently(list_jar_entries(JarEntriesRequest(digest, file), **implicitly()) for _, digest, file in named)
    for (description, _, _), listing in zip(named, listings, strict=True):
        if listing.error is not None:
            logger.warning(
                f"Could not read the provided JAR {description} to find the Clojure namespaces in it: "
                f"{listing.error}. If the application loads namespaces from it, their compiled classes will be in "
                f"{deploy_jar}'s jar although the JAR itself is left out."
            )
    return tuple(sorted({namespace for listing in listings for namespace in namespaces_for_jar_entries(listing.entries)}))


@rule(desc="Package Clojure deploy jar", level=LogLevel.DEBUG)
async def package_clojure_deploy_jar(
    field_set: ClojureDeployJarFieldSet,
    jvm: JvmSubsystem,
    classpath_entry_request_factory: ClasspathEntryRequestFactory,
) -> BuiltPackage:
    """Package a Clojure application into an executable JAR, with tools.build.

    With `main="clojure.main"` the jar is source-only: it has the sources and the dependencies, and
    nothing is compiled. Otherwise the main namespace is compiled first, with all that it requires.
    Either way, tools.build merges what several JARs have a file for (META-INF/services,
    data_readers, notices) and drops what must not be carried over (signatures).
    """
    main_namespace = field_set.main.value
    # `main` is a required field, so Pants has refused a target without it before this runs.
    assert main_namespace is not None
    compiles = main_namespace != "clojure.main"

    trans_targets, provided = await concurrently(
        transitive_targets(TransitiveTargetsRequest([field_set.address]), **implicitly()),
        resolve_provided_dependencies(
            ResolveProvidedDependenciesRequest(field_set.address, field_set.provided, field_set.resolve.normalized_value(jvm)),
            **implicitly(),
        ),
    )
    clojure_targets = [tgt for tgt in trans_targets.dependencies if tgt.has_field(ClojureSourceField)]
    if not compiles:
        _warn_about_fields_without_effect(field_set)
    elif not clojure_targets:
        raise ValueError(
            f"No Clojure source files found for deploy jar at {field_set.address}.\n\n"
            f"Ensure the target has dependencies on clojure_source targets."
        )

    # Non-Clojure targets that register a ClasspathEntryRequest (e.g., tailwind_css) must be explicit
    # root addresses, because Pants resource generators use moved_fields, which hides dependencies
    # from the CoarsenedTarget graph.
    field_sets_with_classpath = [fs for impl in classpath_entry_request_factory.impls if not impl.root_only for fs in impl.field_sets]
    others_with_classpath = [
        tgt
        for tgt in trans_targets.dependencies
        if not tgt.has_field(ClojureSourceField) and any(fs.is_applicable(tgt) for fs in field_sets_with_classpath)
    ]
    # Pants says here if the targets are not all in one resolve.
    classpaths = await _deploy_jar_classpaths(
        field_set.address,
        Addresses(tgt.address for tgt in (*clojure_targets, *others_with_classpath)),
        [tgt.address for tgt in trans_targets.dependencies],
        provided,
        classpath_entry_request_factory,
        aot=compiles,
    )
    # The resolve of the code, which need not be the deploy jar's own.
    code_resolve = classpaths.compile.resolve.name
    # What is provided is compiled against, but not packaged.
    kept_sources, provided_sources = await concurrently(
        _sources_of((tgt for tgt in clojure_targets if tgt.address not in provided.addresses), code_resolve),
        _sources_of((tgt for tgt in clojure_targets if compiles and tgt.address in provided.addresses), code_resolve),
    )

    aot_namespaces: tuple[str, ...] = ()
    provided_jar_namespaces: tuple[str, ...] = ()
    if compiles:
        # Whether the main namespace has a `:gen-class`, which class that makes and whether the class
        # can be started is for the build to say, after compiling: it has Clojure's reader to read
        # the source with.
        if main_namespace not in {*kept_sources.namespaces.values(), *provided_sources.namespaces.values()}:
            raise ValueError(
                f"Could not find source file for main namespace '{main_namespace}'.\n\n"
                f"Common causes:\n"
                f"  - Main namespace is not in the dependencies of this target\n"
                f"  - Namespace name doesn't match the file path\n"
                f"  - Missing (ns {main_namespace}) declaration in source file\n\n"
                f"Troubleshooting:\n"
                f"  1. Verify dependencies: pants dependencies {field_set.address}\n"
                f"  2. Check file contains (ns {main_namespace}) declaration\n"
                f"  3. Ensure the namespace follows Clojure naming conventions\n"
            )
        aot_namespaces = _namespaces_to_compile(
            field_set, kept=kept_sources.loadable_namespaces(), provided=provided_sources.loadable_namespaces()
        )
        provided_jar_namespaces = await _namespaces_in_provided_jars(field_set.address, provided, classpaths.provided_first_party_jars)

    output_filename = field_set.output_path.value_or_default(file_ending="jar")
    result = await build_uberjar_with_tools_build(
        ToolsBuildUberjarRequest(
            main_namespace=main_namespace,
            aot=compiles,
            aot_namespaces=aot_namespaces,
            compile_classpath=classpaths.compile,
            runtime_classpath=classpaths.runtime,
            source_digest=kept_sources.digest,
            provided_source_digest=provided_sources.digest,
            provided_namespaces=tuple(sorted(provided_sources.namespaces.values())),
            provided_jar_namespaces=provided_jar_namespaces,
            direct_linking=compiles and field_set.direct_linking.value,
            jar_name=os.path.basename(output_filename),
            jdk=field_set.jdk,
            third_party_jars=classpaths.third_party_jars,
            jar_order=classpaths.jar_order,
            left_out_jars=classpaths.left_out_jars,
            reproducible=jvm.reproducible_jars,
            manifest=tuple((field_set.manifest.value or {}).items()),
        ),
        **implicitly(),
    )
    return await _built_package(result, output_filename)


def rules():
    return [
        *collect_rules(),
        *first_party_namespaces.rules(),
        *jar_entries.rules(),
        UnionRule(PackageFieldSet, ClojureDeployJarFieldSet),
    ]
