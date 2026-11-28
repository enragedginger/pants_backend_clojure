from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from pants.core.goals.repl import ReplImplementation, ReplRequest
from pants.core.util_rules.source_files import SourceFilesRequest, determine_source_files
from pants.core.util_rules.system_binaries import BashBinary
from pants.engine.addresses import Address, Addresses
from pants.engine.fs import MergeDigests
from pants.engine.internals.graph import find_all_targets, transitive_targets
from pants.engine.intrinsics import merge_digests
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.engine.target import AllTargets, Target, TransitiveTargets, TransitiveTargetsRequest
from pants.engine.unions import UnionRule
from pants.jvm.classpath import Classpath
from pants.jvm.classpath import classpath as classpath_get
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, prepare_jdk_environment
from pants.jvm.resolve.common import ArtifactRequirement, ArtifactRequirements, Coordinate
from pants.jvm.resolve.coursier_fetch import ToolClasspathRequest, materialize_classpath_for_tool
from pants.jvm.subsystems import JvmSubsystem
from pants.jvm.target_types import JvmJdkField, JvmResolveField
from pants.option.option_types import BoolOption, IntOption, StrOption
from pants.option.subsystem import Subsystem
from pants.util.logging import LogLevel

from pants_backend_clojure.namespace_analysis import (
    ClojureNamespaceAnalysisRequest,
    analyze_clojure_namespaces,
)
from pants_backend_clojure.target_types import (
    ClojureSourceField,
    ClojureSourceTarget,
    ClojureTestSourceField,
    ClojureTestTarget,
)
from pants_backend_clojure.utils.source_roots import determine_source_root


def _prepare_repl_for_workspace(argv: Iterable[str], env: dict[str, str], jdk: JdkEnvironment) -> tuple[tuple[str, ...], dict[str, str]]:
    """Prepare argv and env for run_in_workspace=True by prefixing paths with {chroot}/.

    When run_in_workspace=True, the REPL runs in the user's workspace directory,
    but JDK files are materialized via immutable_input_digests in a sandbox.
    Prefixing JDK and coursier paths with {chroot}/ tells the engine to substitute
    the sandbox path.

    This follows the pattern from pants.jvm.run._post_process_jvm_process.
    """

    def prefixed(arg: str, prefixes: Iterable[str]) -> str:
        # Check if any component of a colon-separated path starts with a prefix
        # (e.g., classpath entries in -cp argument)
        if ":" in arg:
            parts = arg.split(":")
            prefixed_parts = []
            for part in parts:
                # "." refers to workspace directory, don't prefix it
                if part == ".":
                    prefixed_parts.append(part)
                # Prefix JDK/coursier paths and JAR files from digest
                elif any(part.startswith(prefix) for prefix in prefixes) or part.endswith(".jar"):
                    prefixed_parts.append(f"{{chroot}}/{part}")
                else:
                    prefixed_parts.append(part)
            return ":".join(prefixed_parts)
        elif any(arg.startswith(prefix) for prefix in prefixes):
            return f"{{chroot}}/{arg}"
        else:
            return arg

    # Prefix JDK paths in argv
    jdk_prefixes = (jdk.bin_dir, jdk.jdk_preparation_script, jdk.java_home)
    prefixed_argv = tuple(prefixed(arg, jdk_prefixes) for arg in argv)

    # Prefix coursier cache paths in environment variables
    prefixed_env = {
        **env,
        "PANTS_INTERNAL_ABSOLUTE_PREFIX": "{chroot}/",
    }
    for key in list(prefixed_env.keys()):
        if key.startswith("COURSIER"):
            prefixed_env[key] = prefixed(prefixed_env[key], (jdk.coursier.cache_dir,))

    return prefixed_argv, prefixed_env


class ClojureReplSubsystem(Subsystem):
    """Configuration for Clojure REPL behavior."""

    options_scope = "clojure-repl"
    name = "Clojure REPL"
    help = "Configuration for Clojure REPL behavior."

    load_resolve_sources = BoolOption(
        default=True,
        help=(
            "Load all Clojure sources in the same resolve, not just transitive dependencies.\n\n"
            "When enabled (default), the REPL includes dependencies for ALL Clojure targets "
            "in the same resolve as the target you're running the REPL for. This allows you "
            "to require any namespace in the resolve without having to add explicit dependencies.\n\n"
            "When disabled (hermetic mode), only transitive dependencies of the specified "
            "target are loaded. This is faster but requires explicit dependencies in BUILD files.\n\n"
            "Example:\n"
            "  pants repl projects/foo/src/foo.clj  # All java21 sources available\n"
            "  pants repl --no-clojure-repl-load-resolve-sources projects/foo/src/foo.clj  # Only foo's deps"
        ),
    )


class NReplSubsystem(Subsystem):
    """Configuration for nREPL server."""

    options_scope = "nrepl"
    name = "nREPL"
    help = "nREPL server configuration for Clojure REPL."

    version = StrOption(
        default="1.4.0",
        help="nREPL version to use.",
    )

    port = IntOption(
        default=7888,
        help=(
            "Port for nREPL server to bind to. Use 0 to let the OS pick a free ephemeral port.\n\n"
            "The port in use is printed on startup and written to `.nrepl-port` in the build root, which is where "
            "editors look for it. The file is removed when the server ends."
        ),
    )

    host = StrOption(
        default="127.0.0.1",
        help=(
            "Host for nREPL server to bind to.\n\n"
            "nREPL runs whatever code it is sent and asks nobody who is sending it. Bound to anything but the "
            "loopback address, it lets every machine that can reach this one run code as you."
        ),
    )


class RebelSubsystem(Subsystem):
    """Configuration for Rebel Readline REPL."""

    options_scope = "rebel-repl"
    name = "Rebel Readline"
    help = "Rebel Readline REPL configuration for enhanced Clojure REPL experience."

    version = StrOption(
        default="0.1.4",
        help="Rebel Readline version to use.",
    )


async def _get_all_clojure_targets_in_resolve(all_targets: AllTargets, jvm: JvmSubsystem, resolve_name: str) -> tuple[Address, ...]:
    """Get all Clojure source and test targets in a specific resolve.

    This is used to load all sources in a resolve, enabling you to require any
    namespace without having to add explicit dependencies.
    """
    targets_in_resolve = []

    for target in all_targets:
        # Check if target has a resolve field and is a Clojure target
        if not target.has_field(JvmResolveField):
            continue

        target_resolve = target[JvmResolveField].normalized_value(jvm)
        if target_resolve != resolve_name:
            continue

        # Include both source and test targets
        if isinstance(target, (ClojureSourceTarget, ClojureTestTarget)):
            targets_in_resolve.append(target.address)

    return tuple(targets_in_resolve)


async def _gather_source_roots(addresses: Addresses) -> set[str]:
    """Gather all source root directories for the given addresses.

    Returns a set of source root paths that should be added to the classpath.
    """

    trans_targets = await transitive_targets(TransitiveTargetsRequest(addresses), **implicitly())
    source_roots = set()

    # Gather source files for all Clojure targets
    source_files_requests = []
    clojure_targets = []

    for tgt in trans_targets.closure:
        if isinstance(tgt, ClojureSourceTarget) and tgt.has_field(ClojureSourceField):
            source_files_requests.append(SourceFilesRequest([tgt[ClojureSourceField]]))
            clojure_targets.append(tgt)
        elif isinstance(tgt, ClojureTestTarget) and tgt.has_field(ClojureTestSourceField):
            source_files_requests.append(SourceFilesRequest([tgt[ClojureTestSourceField]]))
            clojure_targets.append(tgt)

    if not source_files_requests:
        return set()

    all_source_files = await concurrently(determine_source_files(req) for req in source_files_requests)

    # Use clj-kondo analysis to extract namespaces
    all_analyses = await concurrently(
        analyze_clojure_namespaces(ClojureNamespaceAnalysisRequest(sf.snapshot), **implicitly()) for sf in all_source_files
    )

    # Determine source roots from namespaces
    for i, source_files in enumerate(all_source_files):
        analysis = all_analyses[i]

        if not source_files.files:
            # Fallback: use target directory
            source_roots.add(clojure_targets[i].address.spec_path or ".")
            continue

        # Get namespace from analysis
        file_path = source_files.files[0]
        namespace = analysis.namespaces.get(file_path)

        if namespace:
            source_root = determine_source_root(file_path, namespace)
            if source_root:
                source_roots.add(source_root)
        else:
            # Fallback: use target directory
            source_roots.add(clojure_targets[i].address.spec_path or ".")

    return source_roots


def _jdk_requests_for(targets: Iterable[Target]) -> tuple[JdkRequest, ...]:
    """The distinct JDKs the given targets name, in order of first appearance.

    A target that sets no `jdk` names the default JDK. With no JVM target at all, the answer is
    the default JDK as well.
    """
    requests = dict.fromkeys(JdkRequest.from_field(tgt[JvmJdkField]) for tgt in targets if tgt.has_field(JvmJdkField))
    return tuple(requests) or (JdkRequest.SOURCE_DEFAULT,)


def _newest_jdk(jdks: Iterable[JdkEnvironment]) -> JdkEnvironment:
    """The JDK with the highest major version; the first of them if several share it."""
    return max(jdks, key=lambda jdk: jdk.jre_major_version)


@dataclass(frozen=True)
class _ReplSetup:
    """Common setup data for all REPL types.

    This encapsulates the shared setup logic for all REPL implementations,
    including address resolution, classpath gathering, and JDK configuration.
    """

    addresses_to_load: Addresses
    classpath: Classpath
    transitive_targets: TransitiveTargets
    source_roots: set[str]
    jdk: JdkEnvironment


async def _prepare_repl_setup(
    addresses: Addresses,
    load_resolve_sources: bool,
    jvm: JvmSubsystem,
) -> _ReplSetup:
    """Prepare common REPL setup for all REPL implementations.

    This function handles:
    1. Address resolution (with load_resolve_sources logic)
    2. Gathering classpath, transitive targets, and source roots
    3. Choosing the JDK, from the requested targets

    Args:
        addresses: Initial addresses to create REPL for
        load_resolve_sources: Whether to load all sources in the resolve
        jvm: JVM subsystem for resolve information

    Returns:
        _ReplSetup containing all common setup data
    """
    # Determine addresses to load
    addresses_to_load = addresses
    # The targets the user asked for, as opposed to everything that is loaded along with them.
    requested_targets: tuple[Target, ...] | None = None

    # If load_resolve_sources is enabled, expand to all targets in the resolve
    if load_resolve_sources and addresses:
        # Get transitive targets to determine the resolve
        initial_transitive = await transitive_targets(TransitiveTargetsRequest(addresses), **implicitly())
        requested_targets = initial_transitive.roots

        # Find the resolve from the first root target. Requested targets from two resolves do
        # not get this far in one piece: building their classpath below fails, with a Pants
        # error that names both resolves.
        resolve_name = None
        for tgt in initial_transitive.roots:
            if tgt.has_field(JvmResolveField):
                resolve_name = tgt[JvmResolveField].normalized_value(jvm)
                break

        # If we found a resolve, get all Clojure targets in that resolve
        if resolve_name:
            all_tgts = await find_all_targets(**implicitly())
            resolve_addresses = await _get_all_clojure_targets_in_resolve(all_tgts, jvm, resolve_name)
            # Merge with original addresses to ensure they're included
            addresses_to_load = Addresses(sorted(set(addresses) | set(resolve_addresses)))

    # Get classpath, transitive targets, and source roots using the (possibly expanded) addresses
    classpath, trans_targets, source_roots = await concurrently(
        classpath_get(**implicitly({addresses_to_load: Addresses})),
        transitive_targets(TransitiveTargetsRequest(addresses_to_load), **implicitly()),
        _gather_source_roots(addresses_to_load),
    )

    # The JDK comes from the requested targets only. With load_resolve_sources, the roots of
    # `trans_targets` are the requested targets plus every Clojure target in the resolve, in
    # address order, and the alphabetically first of those has no say in which JDK the user
    # wants.
    if requested_targets is None:
        requested_targets = trans_targets.roots
    # If the requested targets name different JDKs, use the newest, as Pants' Scala REPL does.
    jdks = await concurrently(
        prepare_jdk_environment(**implicitly({jdk_request: JdkRequest})) for jdk_request in _jdk_requests_for(requested_targets)
    )
    jdk = _newest_jdk(jdks)

    return _ReplSetup(
        addresses_to_load=addresses_to_load,
        classpath=classpath,
        transitive_targets=trans_targets,
        source_roots=source_roots,
        jdk=jdk,
    )


class ClojureRepl(ReplImplementation):
    """Standard clojure.main REPL."""

    name = "clojure"
    supports_args = True


@rule(desc="Create Clojure REPL", level=LogLevel.DEBUG)
async def create_clojure_repl_request(
    repl: ClojureRepl,
    bash: BashBinary,
    clojure_repl_subsystem: ClojureReplSubsystem,
    jvm: JvmSubsystem,
) -> ReplRequest:
    """Create ReplRequest for standard Clojure REPL."""
    # Use shared setup logic
    setup = await _prepare_repl_setup(
        repl.addresses,
        clojure_repl_subsystem.load_resolve_sources,
        jvm,
    )

    # For run_in_workspace=True, don't include source files in digest - they'll be
    # loaded from the workspace. Only include classpath JARs.
    input_digest = await merge_digests(
        MergeDigests(setup.classpath.digests()),
    )

    # Build command for clojure.main REPL
    # Source roots are added to classpath so Clojure can find source files
    classpath_entries = [*sorted(setup.source_roots), *setup.classpath.args()]
    argv = [
        *setup.jdk.args(bash, classpath_entries),
        "clojure.main",
        "--repl",
    ]

    # Prepare for run_in_workspace=True by prefixing JDK/coursier paths with {chroot}/
    argv, extra_env = _prepare_repl_for_workspace(argv, setup.jdk.env, setup.jdk)

    return ReplRequest(
        digest=input_digest,
        args=argv,
        extra_env=extra_env,
        immutable_input_digests=setup.jdk.immutable_input_digests,
        append_only_caches=setup.jdk.append_only_caches,
        # run_in_workspace=True allows the REPL to see live file changes in the workspace.
        # Source files are loaded from workspace via "." in classpath.
        run_in_workspace=True,
    )


class ClojureNRepl(ReplImplementation):
    """nREPL server for editor integration."""

    name = "nrepl"
    supports_args = True


@rule(desc="Create nREPL server", level=LogLevel.DEBUG)
async def create_nrepl_request(
    repl: ClojureNRepl,
    bash: BashBinary,
    clojure_repl_subsystem: ClojureReplSubsystem,
    nrepl_subsystem: NReplSubsystem,
    jvm: JvmSubsystem,
) -> ReplRequest:
    """Create ReplRequest for nREPL server."""
    # Use shared setup logic
    setup = await _prepare_repl_setup(
        repl.addresses,
        clojure_repl_subsystem.load_resolve_sources,
        jvm,
    )

    # Get nREPL artifact requirement
    nrepl_artifact = ArtifactRequirement(
        coordinate=Coordinate(
            group="nrepl",
            artifact="nrepl",
            version=nrepl_subsystem.version,
        )
    )

    # Get nREPL classpath
    nrepl_classpath = await materialize_classpath_for_tool(
        ToolClasspathRequest(
            artifact_requirements=ArtifactRequirements([nrepl_artifact]),
        ),
    )

    # For run_in_workspace=True, don't include source files in digest - they'll be
    # loaded from the workspace. Only include classpath JARs and nREPL.
    input_digest = await merge_digests(
        MergeDigests(
            [
                *setup.classpath.digests(),
                nrepl_classpath.digest,
            ]
        ),
    )

    # Source roots are added to classpath so Clojure can find source files
    classpath_entries = [
        *sorted(setup.source_roots),
        *setup.classpath.args(),
        *nrepl_classpath.classpath_entries(),
    ]

    # The server is started by nREPL's own command line. Unlike `nrepl.server/start-server`, it
    # writes the port to `.nrepl-port` in the directory it runs in, which is the build root and
    # where editors look for it, and removes the file when it ends. It prints one line, in the
    # form editors read the port from; with port 0 that line and the file have the port nREPL
    # was given. Host and port are arguments to it, and not text in a Clojure form.
    argv = [
        *setup.jdk.args(bash, classpath_entries),
        "clojure.main",
        "-m",
        "nrepl.cmdline",
        "--bind",
        nrepl_subsystem.host,
        "--port",
        str(nrepl_subsystem.port),
    ]

    # Prepare for run_in_workspace=True by prefixing JDK/coursier paths with {chroot}/
    argv, extra_env = _prepare_repl_for_workspace(argv, setup.jdk.env, setup.jdk)

    return ReplRequest(
        digest=input_digest,
        args=argv,
        extra_env=extra_env,
        immutable_input_digests=setup.jdk.immutable_input_digests,
        append_only_caches=setup.jdk.append_only_caches,
        # run_in_workspace=True allows the REPL to see live file changes in the workspace.
        # Source files are loaded from workspace via "." in classpath.
        run_in_workspace=True,
    )


class ClojureRebelRepl(ReplImplementation):
    """Rebel Readline enhanced REPL."""

    name = "rebel"
    supports_args = True


@rule(desc="Create Rebel Readline REPL", level=LogLevel.DEBUG)
async def create_rebel_repl_request(
    repl: ClojureRebelRepl,
    bash: BashBinary,
    clojure_repl_subsystem: ClojureReplSubsystem,
    rebel_subsystem: RebelSubsystem,
    jvm: JvmSubsystem,
) -> ReplRequest:
    """Create ReplRequest for Rebel Readline REPL."""
    # Use shared setup logic
    setup = await _prepare_repl_setup(
        repl.addresses,
        clojure_repl_subsystem.load_resolve_sources,
        jvm,
    )

    # Get Rebel Readline artifact requirement
    rebel_artifact = ArtifactRequirement(
        coordinate=Coordinate(
            group="com.bhauman",
            artifact="rebel-readline",
            version=rebel_subsystem.version,
        )
    )

    # Get Rebel classpath
    rebel_classpath = await materialize_classpath_for_tool(
        ToolClasspathRequest(
            artifact_requirements=ArtifactRequirements([rebel_artifact]),
        ),
    )

    # For run_in_workspace=True, don't include source files in digest - they'll be
    # loaded from the workspace. Only include classpath JARs and Rebel Readline.
    input_digest = await merge_digests(
        MergeDigests(
            [
                *setup.classpath.digests(),
                rebel_classpath.digest,
            ]
        ),
    )

    # Build Rebel Readline REPL startup command
    # Source roots are added to classpath so Clojure can find source files
    classpath_entries = [
        *sorted(setup.source_roots),
        *setup.classpath.args(),
        *rebel_classpath.classpath_entries(),
    ]

    # Rebel Readline is a Clojure namespace, invoked via clojure.main -m
    argv = [
        *setup.jdk.args(bash, classpath_entries),
        "clojure.main",
        "-m",
        "rebel-readline.main",
    ]

    # Prepare for run_in_workspace=True by prefixing JDK/coursier paths with {chroot}/
    argv, extra_env = _prepare_repl_for_workspace(argv, setup.jdk.env, setup.jdk)

    return ReplRequest(
        digest=input_digest,
        args=argv,
        extra_env=extra_env,
        immutable_input_digests=setup.jdk.immutable_input_digests,
        append_only_caches=setup.jdk.append_only_caches,
        # run_in_workspace=True allows the REPL to see live file changes in the workspace.
        # Source files are loaded from workspace via "." in classpath.
        run_in_workspace=True,
    )


def rules():
    return [
        *collect_rules(),
        UnionRule(ReplImplementation, ClojureRepl),
        UnionRule(ReplImplementation, ClojureNRepl),
        UnionRule(ReplImplementation, ClojureRebelRepl),
    ]
