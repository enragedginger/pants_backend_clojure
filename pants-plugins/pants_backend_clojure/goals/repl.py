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
from pants.option.option_types import BoolOption, IntOption, StrListOption, StrOption
from pants.option.subsystem import Subsystem
from pants.util.logging import LogLevel
from pants.util.strutil import softwrap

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

# A REPL runs in the workspace (`run_in_workspace=True`), so that it sees the source files as
# they are edited. What Pants provides for it (the JDK, the JARs of the classpath) is in another
# directory, which Pants names when it starts the process: until then it is written `{chroot}`.
_CHROOT = "{chroot}"


def _repl_env(jdk: JdkEnvironment) -> dict[str, str]:
    """The environment of a REPL: the JDK's, with what it says of Pants' directory made to fit.

    This follows `pants.jvm.run._post_process_jvm_process`.
    """
    env = {**jdk.env, "PANTS_INTERNAL_ABSOLUTE_PREFIX": f"{_CHROOT}/"}
    for key, value in env.items():
        # Only the variables that name a place in Coursier's cache: `COURSIER_MAVEN_SETTINGS=false`
        # is no path.
        if key.startswith("COURSIER") and value.startswith(jdk.coursier.cache_dir):
            env[key] = f"{_CHROOT}/{value}"
    return env


def _repl_argv(
    setup: _ReplSetup,
    bash: BashBinary,
    tool_classpath: Iterable[str],
    jvm_options: Iterable[str],
    main: Iterable[str],
) -> tuple[str, ...]:
    """The command line of a REPL: the JVM, its classpath, its options, and what it is to run.

    Each part is put where it belongs as it is made. The source roots are in the workspace; the
    JARs, of the targets and of the tool (`tool_classpath`, already under `{chroot}`), and the JDK
    are Pants' to provide. Nothing is rewritten afterwards, so a JVM option is passed on as the
    user wrote it, whatever is in it.

    The options are those of `[jvm].global_options`, then the one that has `clojure.main` print
    what it knows of an exception it ends on (left alone it puts that in a temporary file, and
    prints the file's name), then `jvm_options`: a JVM takes the last of two settings of one thing.
    """
    jdk = setup.jdk
    # Pants' classpath for a Clojure target has its source files as entries, which is how they
    # reach the goals that run in a sandbox. Here they are read from the source roots, as they
    # are in the workspace, and a source file is no entry of a JVM's classpath: only the JARs are.
    jars = [entry for entry in setup.classpath.args(prefix=_CHROOT) if entry.endswith(".jar")]
    classpath = [*sorted(setup.source_roots), *jars, *tool_classpath]
    return (
        bash.path,
        f"{_CHROOT}/{jdk.jdk_preparation_script}",
        f"{_CHROOT}/{jdk.java_home}/bin/java",
        "-cp",
        ":".join(classpath),
        *jdk.global_jvm_options,
        "-Dclojure.main.report=stderr",
        *jvm_options,
        *main,
    )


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

    jvm_options = StrListOption(
        help=softwrap(
            """
            List of JVM options to pass to the JVM of a REPL, of whichever shell, such as
            `-Djdk.attach.allowAttachSelf` or `-Xmx4g`.

            Options set here will be added to those set in `[jvm].global_options`. Pants does not
            set the heap size of a REPL, so `-Xmx` belongs here (it is not accepted in
            `[jvm].global_options`).
            """
        ),
        advanced=True,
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
            "loopback address, it lets every machine that can reach this one run code as you. (A `--bind` "
            "given after `--` on the command line is what holds, whatever is set here.)"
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
    """Standard clojure.main REPL.

    Arguments after `--` on the command line are the session's `*command-line-args*`.
    """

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

    return ReplRequest(
        digest=input_digest,
        args=_repl_argv(setup, bash, (), clojure_repl_subsystem.jvm_options, ("clojure.main", "--repl")),
        extra_env=_repl_env(setup.jdk),
        immutable_input_digests=setup.jdk.immutable_input_digests,
        append_only_caches=setup.jdk.append_only_caches,
        # run_in_workspace=True allows the REPL to see live file changes in the workspace.
        # Source files are loaded from workspace via "." in classpath.
        run_in_workspace=True,
    )


class ClojureNRepl(ReplImplementation):
    """nREPL server for editor integration.

    Arguments after `--` on the command line are more options for `nrepl.cmdline`, such as
    `--middleware`. They come after the options that Pants gives, and nREPL takes the last of two:
    `-- --port 7999` is the port, and `-- --bind 0.0.0.0` the address, whatever `[nrepl]` says.
    """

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

    # The server is started by nREPL's own command line. Unlike `nrepl.server/start-server`, it
    # writes the port to `.nrepl-port` in the directory it runs in, which is the build root and
    # where editors look for it, and removes the file when it ends. It prints one line, in the
    # form editors read the port from; with port 0 that line and the file have the port nREPL
    # was given. Host and port are arguments to it, and not text in a Clojure form.
    main = ("clojure.main", "-m", "nrepl.cmdline", "--bind", nrepl_subsystem.host, "--port", str(nrepl_subsystem.port))

    return ReplRequest(
        digest=input_digest,
        args=_repl_argv(setup, bash, nrepl_classpath.classpath_entries(_CHROOT), clojure_repl_subsystem.jvm_options, main),
        extra_env=_repl_env(setup.jdk),
        immutable_input_digests=setup.jdk.immutable_input_digests,
        append_only_caches=setup.jdk.append_only_caches,
        # run_in_workspace=True allows the REPL to see live file changes in the workspace.
        # Source files are loaded from workspace via "." in classpath.
        run_in_workspace=True,
    )


class ClojureRebelRepl(ReplImplementation):
    """Rebel Readline enhanced REPL.

    Arguments after `--` on the command line are the session's `*command-line-args*`, as they are
    for the plain REPL: Rebel Readline's main does nothing with them, and `clojure.main -m`, which
    runs it, has set them by then.
    """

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

    # Rebel Readline is a Clojure namespace, invoked via clojure.main -m
    main = ("clojure.main", "-m", "rebel-readline.main")

    return ReplRequest(
        digest=input_digest,
        args=_repl_argv(setup, bash, rebel_classpath.classpath_entries(_CHROOT), clojure_repl_subsystem.jvm_options, main),
        extra_env=_repl_env(setup.jdk),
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
