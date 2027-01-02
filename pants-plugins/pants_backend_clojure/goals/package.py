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
from pants.jvm.resolve.coursier_fetch import get_coursier_lockfile_for_resolve
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmArtifactGroupField, JvmJdkField, JvmResolveField
from pants.util.frozendict import FrozenDict
from pants.util.logging import LogLevel

from pants_backend_clojure import deploy_jar, first_party_namespaces, provided_dependencies
from pants_backend_clojure.deploy_jar import ClojureJarRequest, build_clojure_jar
from pants_backend_clojure.first_party_namespaces import NamespacesOfFilesRequest, find_namespaces_of_files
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
async def _third_party_jars(classpath: Classpath) -> tuple[frozenset[str], frozenset[str]]:
    """The file names of the JARs that the lockfile of a classpath's resolve pins: the third-party ones. And those of
    them that are Clojure itself, if the resolve has it.

    Every other JAR on the classpath was built from targets of this repository (resources,
    compiled Java and so on).
    """
    lockfile = await get_coursier_lockfile_for_resolve(classpath.resolve)
    of_clojure = {entry.coord.artifact: entry.file_name for entry in lockfile.entries if entry.coord.group == "org.clojure"}
    clojure = {of_clojure[name] for name in ("clojure", "spec.alpha", "core.specs.alpha") if name in of_clojure}
    return frozenset(entry.file_name for entry in lockfile.entries), frozenset(clojure if "clojure" in of_clojure else ())


async def _classpath_of(addresses: Iterable[Address], targets_in_order: Iterable[Address]) -> tuple[Classpath, CoarsenedTargets]:
    """The classpath of many targets at once, and its roots: it has one entry for each, in step.

    Its JARs are in the order of the classpath that `test`, `check` and `repl` give one target that
    depends on these: breadth-first, a target's dependencies by address, and an artifact followed by its
    own dependencies from the lockfile. That order is the one of `targets_in_order`, from
    `transitive_targets`. Pants would put the roots in an order of its convenience.
    """
    position = {address: index for index, address in enumerate(targets_in_order)}

    def first_of(root: CoarsenedTarget) -> int:
        # A target generator can be in a cycle with what it generates, and is not in `targets_in_order`.
        return min(position[member.address] for member in root.members if member.address in position)

    unordered = await resolve_coarsened_targets(**implicitly({Addresses(addresses): Addresses}))
    roots = CoarsenedTargets(sorted(unordered, key=first_of))
    return await classpath_get(roots, **implicitly()), roots


def _is_file_only(component: CoarsenedTarget) -> bool:
    """Whether Pants leaves this dependency off a classpath: `file`, `files` and `relocated_files` targets."""
    return all(
        member.has_field(FileSourceField)
        or member.has_field(FilesGeneratingSourcesField)
        or member.has_field(RelocatedFilesOriginalTargetsField)
        for member in component.members
    )


async def _classpath_entries(
    roots: CoarsenedTargets, classpath: Classpath, factory: ClasspathEntryRequestFactory
) -> dict[CoarsenedTarget, ClasspathEntry]:
    """The classpath entries of the roots of `classpath` and of everything they depend on.

    `classpath` has one entry per root, in step with `roots`. The entries of what the roots
    depend on are asked for here in the way Pants asked for them when it built the classpath
    (see `classpath_dependency_requests` in pants.jvm.compile), so they are already made.

    A target that belongs on the classpath but whose entry could not be had here is not in the
    result. What its JARs are called is then not known, and nothing is concluded from it.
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

    requests = []
    for component in others:
        try:
            requests.append((component, factory.for_targets(component=component, resolve=classpath.resolve)))
        except (ClasspathSourceMissing, ClasspathSourceAmbiguity, ClasspathRootOnlyWasInner):
            continue
    results = await concurrently(get_fallible_classpath_entry(**implicitly({request: ClasspathEntryRequest})) for _, request in requests)
    for (component, _), result in zip(requests, results, strict=True):
        if result.output is not None:
            entry_of[component] = result.output
    return entry_of


def _own_jars(entry_of: Mapping[CoarsenedTarget, ClasspathEntry]) -> dict[CoarsenedTarget, tuple[str, ...]]:
    """For each target with a classpath entry, the JARs that are that target's own.

    The entry of a target can name more than the JAR built from it: a `resources` target's
    names its dependencies' JARs as well, and a `java_sources` generator's names those of the
    files it generates targets for. Those are other targets' JARs, and are taken off here, so
    that leaving a target out does not leave out what it depends on.

    A target with a dependency that has no entry here is not in the result: which of the JARs
    it names are its own cannot be told.
    """
    own: dict[CoarsenedTarget, tuple[str, ...]] = {}
    for component, entry in entry_of.items():
        dependencies = [dependency for dependency in component.dependencies if not _is_file_only(dependency)]
        if any(dependency not in entry_of for dependency in dependencies):
            continue
        brought = {name for dependency in dependencies for name in entry_of[dependency].filenames}
        own[component] = tuple(name for name in entry.filenames if name.endswith(".jar") and name not in brought)
    return own


@dataclass(frozen=True)
class _CompiledTogether:
    """Provided targets that share a JAR with kept ones, so that `provided` cannot take effect."""

    provided: tuple[Address, ...]
    kept: tuple[Address, ...]
    jars: tuple[str, ...]


def _left_out_jars(
    entry_of: Mapping[CoarsenedTarget, ClasspathEntry], provided: ProvidedDependencies, third_party_jars: frozenset[str]
) -> tuple[frozenset[str], tuple[_CompiledTogether, ...]]:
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

    `entry_of` has those of the classpath of the targets the jar keeps. A provided target that
    kept code depends on is on that classpath too, which is why this is needed at all.
    """
    left_out = {entry.file_name for entry in provided.lockfile_entries}
    compiled_together = []
    for component, jars in _own_jars(entry_of).items():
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
    return frozenset(left_out), tuple(compiled_together)


def _namespaces_to_compile(field_set: ClojureDeployJarFieldSet, kept: Collection[str]) -> tuple[str, ...]:
    """The namespaces that `aot_namespaces` names, but for the main one.

    `kept` are the first-party namespaces that the jar contains, which a pattern is about. A plain
    name can be any, a library's too: whether the jar can have it, the build finds out.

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
        if not matching and entry.endswith(".**"):
            raise ValueError(
                f"`{entry}` in {field} matches no namespace of the `clojure_source` targets in the jar. Pants infers no "
                "dependency from that field: put the code in `dependencies`, if `main` does not lead to it. What the `provided` "
                "field leaves out is not in the jar. A namespace of a library, or in a `resources` target, has to be named in full."
            )
        selected |= matching or {entry}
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
    build: Classpath  # What the JVM that builds the jar needs: to compile, every target, provided or not.
    runtime: Classpath  # The targets the jar keeps. What they depend on is on it too, provided or not.
    third_party_jars: frozenset[str]
    clojure_jars: frozenset[str]
    left_out_jars: frozenset[str]


async def _deploy_jar_classpaths(
    deploy_jar: Address,
    all_addresses: Collection[Address],
    targets_in_order: Collection[Address],
    provided: ProvidedDependencies,
    factory: ClasspathEntryRequestFactory,
    *,
    provided_artifacts: Collection[Address],
    aot: bool,
) -> _DeployJarClasspaths:
    """The classpaths of a deploy jar, and what is known about the JARs on them.

    The classpath of every target is only asked for when something is compiled: a source-only jar has no
    use for targets that only provided ones lead to. But Clojure writes that jar too. If nothing that the jar
    keeps leads to Clojure, the third-party artifacts among the provided targets are added, which may have it. They
    come last, so that the jar gets what it would get without them, and no provided code is compiled.
    """
    kept = [address for address in all_addresses if address not in provided.addresses]
    runtime_classpath, runtime_roots = await _classpath_of(kept, targets_in_order)
    (third_party_jars, clojure_jars), entries = await concurrently(
        _third_party_jars(runtime_classpath),
        _classpath_entries(runtime_roots, runtime_classpath, factory),
    )
    build_classpath = runtime_classpath
    if aot:
        build_classpath = (await _classpath_of(all_addresses, targets_in_order))[0]
    elif provided_artifacts and not (clojure_jars and clojure_jars.issubset(runtime_classpath.args())):
        artifacts = (await _classpath_of(provided_artifacts, targets_in_order))[0]
        build_classpath = Classpath((*runtime_classpath.entries, *artifacts.entries), artifacts.resolve)
        # These can be of another resolve than what the jar keeps. Resources are in none, and count for the default one.
        third_party_artifacts, clojure_jars = await _third_party_jars(build_classpath)
        third_party_jars |= third_party_artifacts

    left_out_jars, compiled_together = _left_out_jars(entries, provided, third_party_jars)
    for unit in compiled_together:
        logger.warning(
            f"`provided` cannot leave {', '.join(map(str, unit.provided))} out of {deploy_jar}'s jar. Pants compiles "
            f"{'it' if len(unit.provided) == 1 else 'them'} together with {', '.join(map(str, unit.kept))}, which the jar keeps, "
            f"into one JAR ({', '.join(unit.jars)}): targets that depend on each other are one compile unit. The whole JAR "
            "stays in the jar. To leave it out, make every target of the unit `provided`, or break the dependency cycle."
        )
    return _DeployJarClasspaths(
        build=build_classpath,
        runtime=runtime_classpath,
        third_party_jars=third_party_jars,
        clojure_jars=clojure_jars,
        left_out_jars=left_out_jars,
    )


async def _built_package(jar_digest: Digest, output_filename: str) -> BuiltPackage:
    """The jar, which has its final name already, at the path the target asks for."""
    directory = os.path.dirname(output_filename)
    if directory:
        jar_digest = await add_prefix(AddPrefix(jar_digest, directory))
    return BuiltPackage(
        digest=jar_digest,
        artifacts=(BuiltPackageArtifact(relpath=output_filename),),
    )


@rule(desc="Package Clojure deploy jar", level=LogLevel.DEBUG)
async def package_clojure_deploy_jar(
    field_set: ClojureDeployJarFieldSet,
    jvm: JvmSubsystem,
    classpath_entry_request_factory: ClasspathEntryRequestFactory,
) -> BuiltPackage:
    """Package a Clojure application into an executable JAR.

    With `main="clojure.main"` the jar is source-only: it has the sources and the dependencies, and
    nothing is compiled. Otherwise the main namespace is compiled first, with all that it requires.
    Either way, what several JARs have a file for is merged (META-INF/services, data_readers,
    notices), and what must not be carried over is dropped (signatures).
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
    # from the CoarsenedTarget graph. This has to hold for the target types of any plugin. The tests only
    # have those of Pants.
    field_sets_with_classpath = [fs for impl in classpath_entry_request_factory.impls if not impl.root_only for fs in impl.field_sets]
    others_with_classpath = [
        tgt
        for tgt in trans_targets.dependencies
        if not tgt.has_field(ClojureSourceField) and any(fs.is_applicable(tgt) for fs in field_sets_with_classpath)
    ]
    # Pants says here if the targets are not all in one resolve.
    classpaths = await _deploy_jar_classpaths(
        field_set.address,
        [tgt.address for tgt in (*clojure_targets, *others_with_classpath)],
        [tgt.address for tgt in trans_targets.dependencies],
        provided,
        classpath_entry_request_factory,
        provided_artifacts=[
            tgt.address for tgt in others_with_classpath if tgt.has_field(JvmArtifactGroupField) and tgt.address in provided.addresses
        ],
        aot=compiles,
    )
    # The resolve of the code, which need not be the deploy jar's own.
    code_resolve = classpaths.build.resolve.name
    # What is provided is compiled against, but not packaged.
    kept_sources, provided_sources = await concurrently(
        _sources_of((tgt for tgt in clojure_targets if tgt.address not in provided.addresses), code_resolve),
        _sources_of((tgt for tgt in clojure_targets if compiles and tgt.address in provided.addresses), code_resolve),
    )

    aot_namespaces: tuple[str, ...] = ()
    if compiles:
        # Whether the main namespace has a `:gen-class`, which class that makes and whether the class
        # can be started is for the build to say: it sees each class that Clojure makes as it compiles.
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
        aot_namespaces = _namespaces_to_compile(field_set, kept_sources.loadable_namespaces())

    output_filename = field_set.output_path.value_or_default(file_ending="jar")
    jar = await build_clojure_jar(
        ClojureJarRequest(
            main_namespace=main_namespace,
            aot=compiles,
            aot_namespaces=aot_namespaces,
            build_classpath=classpaths.build,
            runtime_classpath=classpaths.runtime,
            source_digest=kept_sources.digest,
            provided_source_digest=provided_sources.digest,
            direct_linking=compiles and field_set.direct_linking.value,
            jar_name=os.path.basename(output_filename),
            jdk=field_set.jdk,
            third_party_jars=classpaths.third_party_jars,
            clojure_jars=classpaths.clojure_jars,
            left_out_jars=classpaths.left_out_jars,
            reproducible=jvm.reproducible_jars,
            manifest=tuple((field_set.manifest.value or {}).items()),
        ),
        **implicitly(),
    )
    return await _built_package(jar, output_filename)


def rules():
    return [
        *collect_rules(),
        *deploy_jar.rules(),
        *first_party_namespaces.rules(),
        *provided_dependencies.rules(),
        UnionRule(PackageFieldSet, ClojureDeployJarFieldSet),
    ]
