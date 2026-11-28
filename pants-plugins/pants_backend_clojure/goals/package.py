from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass

from pants.core.environments.target_types import EnvironmentField
from pants.core.goals.package import (
    BuiltPackage,
    BuiltPackageArtifact,
    OutputPathField,
    PackageFieldSet,
)
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.core.util_rules.stripped_source_files import strip_source_roots
from pants.engine.addresses import Address, Addresses
from pants.engine.fs import (
    EMPTY_DIGEST,
    CreateDigest,
    FileContent,
)
from pants.engine.internals.graph import resolve_coarsened_targets, transitive_targets
from pants.engine.intrinsics import create_digest, get_digest_contents
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import CoarsenedTargets, TransitiveTargetsRequest
from pants.engine.unions import UnionRule
from pants.jvm.classpath import Classpath
from pants.jvm.classpath import classpath as classpath_get
from pants.jvm.compile import ClasspathEntryRequestFactory
from pants.jvm.resolve.coursier_fetch import coursier_fetch_one_coord, get_coursier_lockfile_for_resolve
from pants.jvm.strip_jar import strip_jar as strip_jar_rules
from pants.jvm.strip_jar.strip_jar import StripJarRequest, strip_jar
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmJdkField, JvmResolveField
from pants.util.logging import LogLevel

from pants_backend_clojure import jar_entries
from pants_backend_clojure.jar_entries import JarEntriesRequest, list_jar_entries
from pants_backend_clojure.namespace_analysis import (
    ClojureNamespaceAnalysisRequest,
    analyze_clojure_namespaces,
)
from pants_backend_clojure.provided_dependencies import (
    ResolveProvidedDependenciesRequest,
    resolve_provided_dependencies,
)
from pants_backend_clojure.target_types import (
    ClojureMainNamespaceField,
    ClojureProvidedDependenciesField,
    ClojureSourceField,
    ClojureTestSourceField,
)
from pants_backend_clojure.tools_build_uberjar import (
    ToolsBuildUberjarRequest,
    ToolsBuildUberjarResult,
    build_uberjar_with_tools_build,
)
from pants_backend_clojure.utils.jar_analyzer import namespaces_for_jar_entries

logger = logging.getLogger(__name__)


def extract_main_class(main_namespace: str, source_content: str) -> str:
    """Extract the main class name from a Clojure source file.

    If the namespace has (:gen-class :name com.example.MyClass), returns "com.example.MyClass".
    Otherwise, returns the munged namespace name (hyphens -> underscores).

    Args:
        main_namespace: The namespace name (e.g., "my-app.core")
        source_content: The source file content

    Returns:
        The main class name for the manifest
    """
    # Look for :name in gen-class declaration
    # Match patterns like:
    #   (:gen-class :name com.example.MyClass)
    #   (:gen-class :init init :name com.example.MyClass :methods [...])
    gen_class_name_match = re.search(
        r"\(:gen-class[^)]*:name\s+([\w.-]+)",
        source_content,
        re.DOTALL,
    )

    if gen_class_name_match:
        return gen_class_name_match.group(1)
    else:
        # Default: munge namespace name (hyphens -> underscores)
        return main_namespace.replace("-", "_")


@dataclass(frozen=True)
class ClojureDeployJarFieldSet(PackageFieldSet):
    """FieldSet for packaging a clojure_deploy_jar target."""

    required_fields = (
        ClojureMainNamespaceField,
        JvmResolveField,
    )

    main: ClojureMainNamespaceField
    provided: ClojureProvidedDependenciesField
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

    `classpath` cannot say it by itself. It was asked for with `roots`, every target of the
    deploy jar, and the roots of a classpath come in an order of Pants' convenience. But its
    entries are one per root, in step with `roots`, so each target's own JARs can be picked
    out; and `targets_in_order`, from `transitive_targets`, is breadth-first with dependencies
    by address. Each target's JARs in that order is the order wanted.
    """
    own_jars: dict[Address, tuple[str, ...]] = {}
    for component, entry in zip(roots, classpath.entries, strict=True):
        for member in component.members:
            own_jars[member.address] = entry.filenames
    return tuple(dict.fromkeys(name for address in targets_in_order for name in own_jars.get(address, ()) if name.endswith(".jar")))


async def _built_package(result: ToolsBuildUberjarResult, output_filename: str, reproducible: bool) -> BuiltPackage:
    """The jar tools.build wrote, under the name the target asks for.

    With `[jvm].reproducible_jars` it is first put through Pants' `strip_jar`, as Pants' own
    `deploy_jar` is: entries sorted by name, their times set to one fixed moment, and the
    manifest's attributes sorted and `Created-By` taken out. tools.build stamps entries with
    the time of the build.
    """
    jar_digest = result.digest
    if reproducible:
        jar_digest = await strip_jar(
            **implicitly(StripJarRequest(digest=jar_digest, filenames=(result.jar_path,), remote_cache_eligible=False))
        )
    if result.jar_path == output_filename:
        final_digest = jar_digest
    else:
        # Read the JAR contents and write with new name
        jar_contents = await get_digest_contents(jar_digest)
        if not jar_contents:
            raise Exception("tools.build produced no output")
        final_digest = await create_digest(
            CreateDigest([FileContent(output_filename, jar_contents[0].content)]),
        )

    return BuiltPackage(
        digest=final_digest,
        artifacts=(BuiltPackageArtifact(relpath=output_filename),),
    )


@rule(desc="Package Clojure deploy jar", level=LogLevel.DEBUG)
async def package_clojure_deploy_jar(
    field_set: ClojureDeployJarFieldSet,
    jvm: JvmSubsystem,
    classpath_entry_request_factory: ClasspathEntryRequestFactory,
) -> BuiltPackage:
    """Package a Clojure application into an executable JAR.

    This rule handles two modes, both built by tools.build:
    1. Source-only JAR (main="clojure.main"): sources and dependencies, nothing compiled
    2. AOT-compiled JAR: the main namespace is compiled first

    tools.build handles the complexity of AOT compilation correctly, including:
    - Protocol classes
    - Macro-generated classes
    - Transitive namespace compilation
    """
    main_namespace = field_set.main.value
    skip_aot = main_namespace == "clojure.main"

    # Get transitive targets to find all Clojure sources
    trans_targets = await transitive_targets(TransitiveTargetsRequest([field_set.address]), **implicitly())

    # Find all Clojure source targets in dependencies
    clojure_source_targets = [
        tgt for tgt in trans_targets.dependencies if tgt.has_field(ClojureSourceField) or tgt.has_field(ClojureTestSourceField)
    ]

    # Find non-Clojure targets that register a ClasspathEntryRequest (e.g., tailwind_css).
    # These must be explicit root addresses because Pants resource generators use
    # moved_fields which hides dependencies from the CoarsenedTarget graph.
    clojure_addresses = {tgt.address for tgt in clojure_source_targets}
    extra_classpath_addresses = []
    for tgt in trans_targets.dependencies:
        if tgt.address in clojure_addresses or tgt.address == field_set.address:
            continue
        if any(
            any(fs.is_applicable(tgt) for fs in impl.field_sets) for impl in classpath_entry_request_factory.impls if not impl.root_only
        ):
            extra_classpath_addresses.append(tgt.address)

    # Get provided dependencies to exclude from the JAR
    resolve_name = field_set.resolve.normalized_value(jvm)
    provided_deps = await resolve_provided_dependencies(
        ResolveProvidedDependenciesRequest(field_set.address, field_set.provided, resolve_name), **implicitly()
    )
    targets_in_order = [tgt.address for tgt in trans_targets.dependencies]

    # Determine output filename
    output_filename = field_set.output_path.value_or_default(file_ending="jar")

    # =========================================================================
    # Source-only JAR path (main="clojure.main")
    # =========================================================================
    if skip_aot:
        # Nothing is compiled. The jar is the kept sources and the kept dependencies' JARs, put
        # together by the same tools.build `uber` call as a compiled jar, which merges what
        # several JARs have a file for (META-INF/services, data_readers, notices) and drops
        # what must not be carried over (signatures).
        runtime_source_addresses = Addresses(
            [tgt.address for tgt in clojure_source_targets if tgt.address not in provided_deps.addresses]
            + [address for address in extra_classpath_addresses if address not in provided_deps.addresses]
        )
        runtime_classpath, runtime_roots = await concurrently(
            classpath_get(**implicitly({runtime_source_addresses: Addresses})),
            resolve_coarsened_targets(**implicitly({runtime_source_addresses: Addresses})),
        )
        third_party_jars = await _third_party_jars(runtime_classpath)

        first_party_source_fields = [
            tgt[ClojureSourceField] if tgt.has_field(ClojureSourceField) else tgt[ClojureTestSourceField]
            for tgt in clojure_source_targets
            if tgt.address not in provided_deps.addresses
        ]
        if first_party_source_fields:
            first_party_sources = await determine_source_files(
                SourceFilesRequest(
                    first_party_source_fields,
                    for_sources_types=(ClojureSourceField, ClojureTestSourceField),
                ),
            )
            stripped_sources = await strip_source_roots(first_party_sources)
            source_digest = stripped_sources.snapshot.digest
        else:
            source_digest = EMPTY_DIGEST

        source_only_result = await build_uberjar_with_tools_build(
            ToolsBuildUberjarRequest(
                main_namespace="clojure.main",
                main_class="clojure.main",
                compile_classpath=runtime_classpath,
                runtime_classpath=runtime_classpath,
                source_digest=source_digest,
                provided_source_digest=EMPTY_DIGEST,
                provided_namespaces=(),
                provided_jar_prefixes=tuple(f"{group}_{artifact}_" for group, artifact in provided_deps.coordinates),
                jdk=field_set.jdk,
                aot=False,
                third_party_jars=third_party_jars,
                jar_order=_jar_order(targets_in_order, runtime_roots, runtime_classpath),
            ),
            **implicitly(),
        )
        return await _built_package(source_only_result, output_filename, jvm.reproducible_jars)

    # =========================================================================
    # AOT-compiled JAR path (delegate to tools.build)
    # =========================================================================

    # Get source files for validation
    source_fields = []
    for tgt in clojure_source_targets:
        if tgt.has_field(ClojureSourceField):
            source_fields.append(tgt[ClojureSourceField])
        elif tgt.has_field(ClojureTestSourceField):
            source_fields.append(tgt[ClojureTestSourceField])

    if not source_fields:
        raise ValueError(
            f"No Clojure source files found for deploy jar at {field_set.address}.\n\n"
            f"Ensure the target has dependencies on clojure_source targets."
        )

    source_files = await determine_source_files(
        SourceFilesRequest(source_fields),
    )

    # Analyze source files to validate main namespace has (:gen-class)
    namespace_analysis = await analyze_clojure_namespaces(ClojureNamespaceAnalysisRequest(source_files.snapshot), **implicitly())
    digest_contents = await get_digest_contents(source_files.snapshot.digest)

    # Validate main namespace has (:gen-class)
    # Build reverse mapping: namespace -> file path
    namespace_to_file = {ns: path for path, ns in namespace_analysis.namespaces.items()}
    main_source_path = namespace_to_file.get(main_namespace)
    main_source_file = None

    if main_source_path:
        for file_content in digest_contents:
            if file_content.path == main_source_path:
                main_source_file = file_content.content.decode("utf-8")
                break

    if not main_source_file:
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

    # Check for (:gen-class) in the namespace declaration
    ns_with_gen_class = re.search(
        r"\(ns\s+[\w.-]+.*?\(:gen-class",
        main_source_file,
        re.DOTALL,
    )

    if not ns_with_gen_class:
        raise ValueError(
            f"Main namespace '{main_namespace}' must include (:gen-class) in its ns declaration "
            f"to be used as an entry point for an executable JAR.\n\n"
            f"Example:\n"
            f"(ns {main_namespace}\n"
            f"  (:gen-class))\n\n"
            f"(defn -main [& args]\n"
            f'  (println "Hello, World!"))'
        )

    # Build address sets for classpaths, including non-Clojure classpath targets
    all_source_addresses = Addresses([tgt.address for tgt in clojure_source_targets] + extra_classpath_addresses)
    runtime_source_addresses = Addresses([addr for addr in all_source_addresses if addr not in provided_deps.addresses])

    # Get both classpaths:
    # - compile_classpath: ALL deps including provided (for AOT compilation)
    # - runtime_classpath: Only runtime deps excluding provided (for packaging)
    # The roots of the compile classpath are asked for as well: they tell `_jar_order` which
    # entry of that classpath is which target's. (Pants has them already; the classpath is
    # built from them.) Everything on the runtime classpath is on the compile classpath too.
    compile_classpath, runtime_classpath, compile_roots = await concurrently(
        classpath_get(**implicitly({all_source_addresses: Addresses})),
        classpath_get(**implicitly({runtime_source_addresses: Addresses})),
        resolve_coarsened_targets(**implicitly({all_source_addresses: Addresses})),
    )
    third_party_jars = await _third_party_jars(compile_classpath)

    # Get stripped source files for RUNTIME first-party code (excluding provided)
    runtime_source_fields = [
        tgt[ClojureSourceField] if tgt.has_field(ClojureSourceField) else tgt[ClojureTestSourceField]
        for tgt in clojure_source_targets
        if tgt.address not in provided_deps.addresses
    ]

    # Get stripped source files for PROVIDED first-party code
    # These are needed for compilation but should not be packaged
    provided_source_fields = [
        tgt[ClojureSourceField] if tgt.has_field(ClojureSourceField) else tgt[ClojureTestSourceField]
        for tgt in clojure_source_targets
        if tgt.address in provided_deps.addresses
    ]

    # Get both sets of stripped sources
    if runtime_source_fields:
        runtime_sources = await determine_source_files(
            SourceFilesRequest(
                runtime_source_fields,
                for_sources_types=(ClojureSourceField, ClojureTestSourceField),
            ),
        )
        stripped_runtime_sources = await strip_source_roots(runtime_sources)
        runtime_source_digest = stripped_runtime_sources.snapshot.digest
    else:
        runtime_source_digest = EMPTY_DIGEST

    provided_namespaces: tuple[str, ...] = ()
    if provided_source_fields:
        # Get stripped sources for provided deps
        provided_sources = await determine_source_files(
            SourceFilesRequest(
                provided_source_fields,
                for_sources_types=(ClojureSourceField, ClojureTestSourceField),
            ),
        )
        stripped_provided_sources = await strip_source_roots(provided_sources)
        provided_source_digest = stripped_provided_sources.snapshot.digest

        # Analyze provided sources to get their namespace names (for exclusion patterns)
        provided_source_files = await determine_source_files(
            SourceFilesRequest(provided_source_fields),
        )
        provided_ns_analysis = await analyze_clojure_namespaces(
            ClojureNamespaceAnalysisRequest(provided_source_files.snapshot), **implicitly()
        )
        provided_namespaces = tuple(provided_ns_analysis.namespaces.values())
    else:
        provided_source_digest = EMPTY_DIGEST

    # Extract main class (handles :gen-class :name if present)
    main_class = extract_main_class(main_namespace, main_source_file)

    # A provided library that ships source is compiled along with the application: every
    # namespace the application loads from it gets its classes written beside the application's
    # own. The library's JAR is left out below, and those classes have to be left out too. So
    # the build is told which namespaces the left-out JARs hold. (The JARs are on the compile
    # classpath, so they are fetched already; and a JAR's entries are listed once and cached.)
    provided_jars = await concurrently(coursier_fetch_one_coord(entry, **implicitly()) for entry in provided_deps.lockfile_entries)
    provided_jar_listings = await concurrently(
        list_jar_entries(JarEntriesRequest(jar.digest, jar.filenames[0]), **implicitly()) for jar in provided_jars
    )
    for entry, listing in zip(provided_deps.lockfile_entries, provided_jar_listings):
        if listing.error is not None:
            logger.warning(
                f"Could not read the provided JAR {entry.coord.to_coord_str()} to find the Clojure namespaces in it: "
                f"{listing.error}. If the application loads namespaces from it, their compiled classes will be in "
                f"{field_set.address}'s jar although the JAR itself is left out."
            )
    provided_jar_namespaces = tuple(
        sorted({namespace for listing in provided_jar_listings for namespace in namespaces_for_jar_entries(listing.entries)})
    )

    # Compute JAR prefixes for provided third-party dependencies
    # Format: "groupId_artifactId_" (matches Coursier JAR naming)
    provided_jar_prefixes = tuple(f"{group}_{artifact}_" for group, artifact in provided_deps.coordinates)

    # Build uberjar with tools.build
    result = await build_uberjar_with_tools_build(
        ToolsBuildUberjarRequest(
            main_namespace=main_namespace,
            main_class=main_class,
            compile_classpath=compile_classpath,
            runtime_classpath=runtime_classpath,
            source_digest=runtime_source_digest,
            provided_source_digest=provided_source_digest,
            provided_namespaces=provided_namespaces,
            provided_jar_namespaces=provided_jar_namespaces,
            provided_jar_prefixes=provided_jar_prefixes,
            jdk=field_set.jdk,
            third_party_jars=third_party_jars,
            jar_order=_jar_order(targets_in_order, compile_roots, compile_classpath),
        ),
        **implicitly(),
    )

    return await _built_package(result, output_filename, jvm.reproducible_jars)


def rules():
    return [
        *collect_rules(),
        *jar_entries.rules(),
        *strip_jar_rules.rules(),
        UnionRule(PackageFieldSet, ClojureDeployJarFieldSet),
    ]
