"""Build uberjars using Clojure tools.build.

This module provides the rule that builds a deploy jar with tools.build, the official Clojure
build library: compiled ahead of time, or source-only (nothing compiled).

Pants/Coursier already resolves all dependencies, so tools.deps is not used for that. We:
1. Lay out compile-time JARs in one directory (includes provided deps)
2. Lay out runtime JARs in another directory: those of the classpath of what the jar keeps
3. Tell tools.build which of those JARs go into the jar (a provided JAR that kept code
   depends on is on that classpath too, and is left out by name) and in what order: see
   `jars_in_precedence_order`
"""

from __future__ import annotations

import json
import logging
import signal
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from pants.engine.fs import EMPTY_DIGEST, AddPrefix, CreateDigest, Digest, Directory, FileContent, MergeDigests, RemovePrefix
from pants.engine.intrinsics import add_prefix, create_digest, execute_process, merge_digests, remove_prefix
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.jvm.classpath import Classpath
from pants.jvm.jdk_rules import JdkEnvironment, JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.target_types import JvmJdkField
from pants.util.logging import LogLevel

from pants_backend_clojure.scripts import read_script, settings_edn
from pants_backend_clojure.subsystems.tools_build import ToolsBuildClasspathRequest, ToolsBuildSubsystem, get_tools_build_classpath
from pants_backend_clojure.utils.namespace_parser import munge_namespace

logger = logging.getLogger(__name__)


def jars_in_precedence_order(
    classpath_filenames: Iterable[str], third_party_jars: Collection[str], jar_order: Iterable[str] = ()
) -> tuple[str, ...]:
    """The JARs of a classpath in the order in which a deploy jar takes files from them.

    When several JARs have a file at one path, the jar gets the copy of the JAR that comes
    first here (files that are merged, such as service registrations, aside). The order is:

    1. JARs built from this repository's own targets (resources, compiled Java and the like),
    2. then third-party JARs: those named in `third_party_jars`, the lockfile's file names,

    and within each of the two, the order of `jar_order`. So a file of yours always beats a
    library's, and between libraries the winner is the same on every machine.

    `classpath_filenames` is `Classpath.args()`, and says which JARs there are. It also names
    loose files (Clojure sources), which are not JARs and are left out, and may name a JAR more
    than once. Its own order is not used when `jar_order` knows better: for a classpath asked
    for with many roots, as a deploy jar's is, it is not the order any other goal would see.
    A JAR that `jar_order` does not name comes after those it does.
    """
    rank = {name: index for index, name in enumerate(dict.fromkeys(jar_order))}
    jars = [name for name in dict.fromkeys(classpath_filenames) if name.endswith(".jar")]
    jars.sort(key=lambda name: rank.get(name, len(rank)))  # A stable sort: the rest keep their order.
    return (
        *(jar for jar in jars if jar not in third_party_jars),
        *(jar for jar in jars if jar in third_party_jars),
    )


# The namespaces to compile besides the main one, for the build script and the JVM that compiles.
# They are in a file and not in the code: thousands of them would be more than the JVM allows a
# method or a string to have.
_AOT_NAMESPACES_FILE = "aot-namespaces.edn"
# A namespace that requires them, and is compiled after the main one. To name them all to
# `compile` would load each again that is loaded already, which defines its protocols and records
# anew under those that were compiled against them. `require` loads what is not loaded yet, and
# what is loaded while `compile` runs is compiled.
_AOT_ENTRY_DIRECTORY = "aot-entry"
_AOT_ENTRY = "pants-aot-entry"

# What the build script is told. It reads this file.
BUILD_SETTINGS_FILE = "build-settings.edn"

# Lines the build script prints for the rule to pass on: a message for the user, as a Clojure
# string on the rest of the line. A warning is logged as one. An error is why the build stopped,
# and is the whole of what the user is told.
SCRIPT_WARNING = "PANTS-CLOJURE-WARNING: "
SCRIPT_ERROR = "PANTS-CLOJURE-ERROR: "


def script_messages(stdout: str, marker: str) -> list[str]:
    """The messages that the build script printed after `marker`, one per line of `stdout`."""
    messages = []
    for line in stdout.split("\n"):  # Not splitlines: a message may hold other line separators.
        if line.startswith(marker):
            text = line[len(marker) :]
            try:
                # What `pr-str` writes for a string reads as JSON: quotes, backslashes and
                # newlines escaped the same way.
                message = json.loads(text, strict=False)
            except ValueError:
                message = text
            messages.append(message if isinstance(message, str) else text)
    return messages


def build_settings(
    main_ns: str,
    java_cmd: str,
    provided_namespaces: tuple[str, ...] = (),
    provided_jar_namespaces: tuple[str, ...] = (),
    class_dir: str = "classes",
    uber_file: str = "app.jar",
    aot: bool = True,
    compile_jars: tuple[str, ...] = (),
    uber_jars: tuple[str, ...] = (),
    own_jars_count: int = 0,
    direct_linking: bool = False,
    compile_jvm_options: tuple[str, ...] = (),
    reproducible: bool = False,
    manifest: tuple[tuple[str, str], ...] = (),
) -> str:
    """What `scripts/build.clj` is told, as the text of the file that it reads.

    The script:
    1. Compiles with `compile_jars` on the classpath (all deps including provided), unless `aot` is off
    2. Packages `uber_jars`: exactly those, chosen by the caller
    3. Compiles the main namespace and those of `aot-namespaces.edn`, if there is one. Clojure
       compiles what they require along with them
    4. Finds the class to start from the main namespace's `:gen-class`, read with Clojure's
       reader, and checks that it can be started (see "The main class" in the script)
    5. No tools.deps resolution needed - Pants already resolved everything

    The script is self-contained and only depends on tools.build being on the classpath.

    Args:
        main_ns: The main namespace to compile (e.g., my.app.core)
        java_cmd: Path to the Java executable (tools.build forks a subprocess for AOT)
        provided_namespaces: Namespaces whose classes are left out of the final JAR, by name
            (e.g., ("api.interface",)). Dashes or underscores, either is taken.
        provided_jar_namespaces: Namespaces found in the JARs that are left out. The classes of
            one of these are left out too, unless something the jar keeps provides it as well.
        aot: Whether to compile. Without it the jar holds the sources and the dependencies'
            JARs and nothing compiled here: a source-only jar, started through `clojure.main`.
        compile_jars: Paths of the JARs to compile against, in classpath order.
        uber_jars: Paths of the JARs whose contents go into the jar (those that `provided`
            leaves out are not among them), in order of precedence:
            of a file that several have, the first one's copy is kept. The application's own
            sources and compiled classes come before all of them.
        own_jars_count: How many of `uber_jars`, from the first, are built from this repository.
        direct_linking: Whether to compile with Clojure's `:direct-linking`. It holds for every
            namespace the compile reaches, not the main one alone.
        compile_jvm_options: JVM options for the JVM that tools.build starts to compile in. That
            JVM is not this script's, and inherits none of its options.
        reproducible: Whether to write the jar with sorted entries and fixed times.
        manifest: Attributes for the jar's manifest, as names and values.
        class_dir: Directory for compiled classes
        uber_file: Output uberjar filename

    """
    # A source-only jar says what it is in its manifest. A compiled one has tools.build's own.
    # What was asked for replaces either.
    own_manifest = {} if aot else {"Created-By": "Pants Build System", "X-Source-Only": "true"}
    return settings_edn(
        main_ns=main_ns,
        java_cmd=java_cmd,
        class_dir=class_dir,
        uber_file=uber_file,
        aot=aot,
        direct_linking=direct_linking,
        reproducible=reproducible,
        compile_jvm_options=compile_jvm_options,
        provided_namespaces=provided_namespaces,
        provided_jar_namespaces=provided_jar_namespaces,
        manifest={**own_manifest, **dict(manifest)},
        compile_jars=compile_jars,
        uber_jars=uber_jars,
        own_jars_count=own_jars_count,
        warning_marker=SCRIPT_WARNING,
        error_marker=SCRIPT_ERROR,
    )


# Directories of the build's sandbox, beside `src/`, `classes/` and the rest.
_OUTPUT_DIRECTORY = "__out"
_TEMPORARY_DIRECTORY = "__tmp"


@dataclass(frozen=True)
class ToolsBuildUberjarRequest:
    """Request to build an uberjar using tools.build.

    There are two classpaths because what is compiled against is more than what is packaged:
    provided dependencies are compiled against and left out. The runtime classpath is that of
    the targets the jar keeps; a provided JAR that one of them depends on is on it all the
    same, and `left_out_jars` names those.
    """

    main_namespace: str  # Namespace to compile (e.g., my.app.core). Its `:gen-class` says which class starts the jar.
    compile_classpath: Classpath  # All deps including provided (for AOT)
    runtime_classpath: Classpath  # The classpath of what the jar keeps (see `left_out_jars`)
    source_digest: Digest  # Runtime source files to compile (stripped roots)
    provided_source_digest: Digest  # Provided source files (available for compilation, not packaged)
    provided_namespaces: tuple[str, ...]  # Namespaces to exclude from the final JAR
    jdk: JvmJdkField | None = None
    provided_jar_namespaces: tuple[str, ...] = ()  # Namespaces found in the JARs that are left out
    aot: bool = True  # False for a source-only jar: nothing is compiled
    # The file names of the resolve's third-party JARs (the lockfile's). Every other JAR on the
    # classpaths was built from this repository's targets and takes precedence over these.
    third_party_jars: frozenset[str] = frozenset()
    direct_linking: bool = False  # Compile with Clojure's `:direct-linking`
    jar_name: str = "app.jar"  # The file name to give the jar. A name only, with no directory.
    # JAR file names in the order of the classpath that other goals would run this code with.
    # See `jars_in_precedence_order`.
    jar_order: tuple[str, ...] = ()
    # The file names of the JARs on the runtime classpath that `provided` leaves out of the jar.
    left_out_jars: frozenset[str] = frozenset()
    reproducible: bool = False  # Whether the entries have to be sorted and to have fixed times
    aot_namespaces: tuple[str, ...] = ()  # Namespaces to compile besides the main one and what that requires
    manifest: tuple[tuple[str, str], ...] = ()  # More attributes for the jar's manifest


@dataclass(frozen=True)
class ToolsBuildUberjarResult:
    """Result of building an uberjar with tools.build."""

    digest: Digest  # Contains the uberjar, at its root
    jar_path: str  # The JAR's file name in the digest


@rule(desc="Build uberjar with tools.build", level=LogLevel.DEBUG)
async def build_uberjar_with_tools_build(
    request: ToolsBuildUberjarRequest,
    tools_build: ToolsBuildSubsystem,
) -> ToolsBuildUberjarResult:
    """Build an uberjar using tools.build with Pants-provided classpaths.

    This rule:
    1. Fetches the tools.build classpath (tools.build + Clojure + tools.deps)
    2. Sets up a working directory with:
       - build.clj: Generated build script
       - src/: Source files with stripped roots
       - compile-libs/: All JARs including provided (for AOT)
       - uber-libs/: The runtime classpath's JARs (for packaging; the script is told which)
    3. Invokes tools.build via clojure.main to compile and package

    Key insight: tools.build forks a new JVM for AOT compilation with only the
    application's classpath. The tools.build execution classpath is completely
    separate from the application's classpath.
    """
    # 1. Get tools.build classpath and JDK in parallel
    jdk_request = JdkRequest.from_field(request.jdk) if request.jdk else JdkRequest.SOURCE_DEFAULT

    tools_classpath, jdk = await concurrently(
        get_tools_build_classpath(ToolsBuildClasspathRequest(), **implicitly()),
        prepare_jdk_environment(**implicitly({jdk_request: JdkRequest})),
    )

    # tools.build makes its working directories, and the forked compiler any temporary files,
    # under the JVM's temporary directory. That is put inside the sandbox, so that they go when
    # the sandbox goes, and so that the directory tools.build leaves behind and names when a
    # compile fails is one the user can find: under the sandbox, with `--keep-sandboxes`.
    #
    # JVM options have two places to go, for there are two JVMs.
    #
    # `tools_jvm_options` are for the one that runs tools.build and puts the jar together. Pants
    # starts it, and gives it `[jvm].global_options` and a heap of its own choosing, as it does
    # every JVM it starts; `[clojure-tools-build].jvm_options` are added to those.
    #
    # `compile_jvm_options` are for the one tools.build starts to compile in. It inherits nothing,
    # so `[jvm].global_options` are given to it here, and then
    # `[clojure-tools-build].compile_jvm_options`, where `-Xmx` is the user's to set: Pants
    # refuses it for a JVM whose heap it sets, and sets none for this one.
    #
    # The temporary directory comes last in both, where no other setting of it can undo it.
    temporary_directory_option = f"-Djava.io.tmpdir={_TEMPORARY_DIRECTORY}"
    # Most times in a JAR are those of a clock on the wall, without a time zone, and some have one.
    # Which of two is later must not depend on where the jar is built. Both JVMs need the option:
    # the first sets times of files that the second compares with those in the JARs.
    time_zone_option = ("-Duser.timezone=UTC",) if request.reproducible else ()
    tools_jvm_options = (*tools_build.jvm_options, *time_zone_option, temporary_directory_option)
    compile_jvm_options = (*jdk.global_jvm_options, *tools_build.compile_jvm_options, *time_zone_option, temporary_directory_option)
    timeout = tools_build.timeout

    # 2. Generate build script
    # tools.build's compile-clj forks a subprocess, so we need to provide the path
    # to the Java executable. In the Pants sandbox, Coursier sets up the JDK at
    # __java_home via a symlink created by the jdk preparation script.
    java_cmd = f"{JdkEnvironment.java_home}/bin/java"
    compile_jars = (
        jars_in_precedence_order(request.compile_classpath.args(), request.third_party_jars, request.jar_order) if request.aot else ()
    )
    # Which JARs go into the jar is decided here, by file name: a JAR's name says exactly which
    # artifact or target it is. A JAR that kept code depends on is on the runtime classpath
    # whether or not it is provided, so the classpath alone does not decide it.
    uber_jars = tuple(
        jar
        for jar in jars_in_precedence_order(request.runtime_classpath.args(), request.third_party_jars, request.jar_order)
        if jar not in request.left_out_jars
    )
    settings = build_settings(
        main_ns=request.main_namespace,
        java_cmd=java_cmd,
        provided_namespaces=request.provided_namespaces,
        provided_jar_namespaces=request.provided_jar_namespaces,
        class_dir="classes",
        uber_file=f"{_OUTPUT_DIRECTORY}/{request.jar_name}",
        compile_jvm_options=compile_jvm_options,
        aot=request.aot,
        direct_linking=request.direct_linking,
        reproducible=request.reproducible,
        manifest=request.manifest,
        compile_jars=tuple(f"compile-libs/{jar}" for jar in compile_jars),
        uber_jars=tuple(f"uber-libs/{jar}" for jar in uber_jars),
        own_jars_count=sum(jar not in request.third_party_jars for jar in uber_jars),
    )

    # 3. Create working directory structure
    # Structure:
    #   build.clj, build-settings.edn   <- The build script, and what it is told
    #   src/                <- Runtime source files (to be compiled and packaged)
    #   provided-src/       <- Provided source files (available for compilation, not packaged)
    #   aot-namespaces.edn, aot-entry/  <- More namespaces to compile, and one that requires them
    #   compile-libs/       <- All JARs including provided (for AOT)
    #   uber-libs/          <- The runtime classpath's JARs (for packaging; the script is told which)

    aot_files = (
        [
            FileContent(_AOT_NAMESPACES_FILE, f"[{'\n '.join(request.aot_namespaces)}]\n".encode()),
            FileContent(f"{_AOT_ENTRY_DIRECTORY}/{munge_namespace(_AOT_ENTRY)}.clj", read_script("pants_aot_entry.clj")),
        ]
        if request.aot_namespaces
        else []
    )
    build_script_digest = await create_digest(
        CreateDigest([FileContent("build.clj", read_script("build.clj")), FileContent(BUILD_SETTINGS_FILE, settings.encode()), *aot_files, Directory(_TEMPORARY_DIRECTORY)]),
    )

    # Put runtime sources under src/ (these get compiled and packaged)
    src_digest = await add_prefix(AddPrefix(request.source_digest, "src"))

    # Put provided sources under provided-src/ (on classpath for compilation, not packaged)
    provided_src_digest = await add_prefix(AddPrefix(request.provided_source_digest, "provided-src"))

    # Put compile-time JARs under compile-libs/. A source-only jar compiles nothing.
    if request.aot:
        compile_jars_digest = await merge_digests(MergeDigests(request.compile_classpath.digests()))
        compile_libs_digest = await add_prefix(AddPrefix(compile_jars_digest, "compile-libs"))
    else:
        compile_libs_digest = EMPTY_DIGEST

    # Put runtime JARs under uber-libs/
    runtime_jars_digest = await merge_digests(MergeDigests(request.runtime_classpath.digests()))
    uber_libs_digest = await add_prefix(AddPrefix(runtime_jars_digest, "uber-libs"))

    # Merge everything
    input_digest = await merge_digests(
        MergeDigests(
            [
                build_script_digest,
                src_digest,
                provided_src_digest,
                compile_libs_digest,
                uber_libs_digest,
            ]
        ),
    )

    # 4. Run tools.build
    # NOTE: tools_classpath contains tools.build + ALL its transitive deps:
    #   - org.clojure:clojure (provides clojure.main entry point)
    #   - org.clojure:tools.deps
    #   - org.clojure:tools.namespace
    #   - org.slf4j:slf4j-nop
    # These are resolved automatically by Coursier.
    # This is SEPARATE from the application classpath (compile-libs/uber-libs).
    #
    # We mount the tools classpath digest at a prefix and use classpath_entries(prefix)
    # to get the properly prefixed paths.
    toolcp_relpath = "__toolcp"
    extra_immutable_input_digests = {
        toolcp_relpath: tools_classpath.digest,
    }

    process = JvmProcess(
        jdk=jdk,
        classpath_entries=tools_classpath.classpath_entries(toolcp_relpath),
        argv=["clojure.main", "build.clj"],
        input_digest=input_digest,
        extra_immutable_input_digests=extra_immutable_input_digests,
        output_files=(),
        description=f"Build uberjar for {request.main_namespace}",
        timeout_seconds=timeout,
        level=LogLevel.DEBUG,
        extra_env={},
        extra_jvm_options=tools_jvm_options,
        extra_nailgun_keys=(),
        output_directories=(_OUTPUT_DIRECTORY,),
        cache_scope=None,
        use_nailgun=False,
    )

    process_obj = await jvm_process(**implicitly({process: JvmProcess}))
    result = await execute_process(process_obj, **implicitly())

    stdout = result.stdout.decode("utf-8", errors="replace")
    logger.debug(f"Output of the tools.build process for {request.main_namespace}:\n{stdout}")
    for warning in script_messages(stdout, SCRIPT_WARNING):
        logger.warning(warning)

    if result.exit_code != 0:
        # What the script found wrong and has put into words is all there is to say.
        errors = script_messages(stdout, SCRIPT_ERROR)
        if errors:
            raise ValueError("\n\n".join(errors))
        stderr = result.stderr.decode("utf-8", errors="replace")
        # A process that runs out of time is killed, and comes back with the exit code of a
        # SIGTERM. (A JVM that exits by itself never has a negative exit code.)
        if timeout is not None and timeout > 0 and result.exit_code == -signal.SIGTERM:
            raise Exception(
                f"Building the jar for {request.main_namespace} did not finish within {timeout} seconds and was stopped.\n\n"
                + (
                    "Compiling loads the main namespace, those of `aot_namespaces` and every namespace they require. A form at "
                    "the top level of one of them probably never returns: one that starts a server, waits for input or sleeps. Such a "
                    "form belongs inside a function that `-main` calls. "
                    if request.aot
                    else ""
                )
                + "If the build is only slow, raise `[clojure-tools-build].timeout`.\n\n"
                f"Stdout:\n{stdout}\n\n"
                f"Stderr:\n{stderr}\n"
            )
        raise Exception(
            f"tools.build failed for {request.main_namespace}.\n\n"
            + (
                "Common causes:\n  - Syntax errors in namespace code\n  - Missing dependencies\n  - Circular namespace dependencies\n\n"
                if request.aot
                else ""
            )
            + f"Stdout:\n{stdout}\n\n"
            f"Stderr:\n{stderr}\n"
        )

    if result.output_digest == EMPTY_DIGEST:
        raise Exception(
            f"tools.build finished without an error for {request.main_namespace}, and without writing a jar.\n\nStdout:\n{stdout}\n"
        )
    return ToolsBuildUberjarResult(
        digest=await remove_prefix(RemovePrefix(result.output_digest, _OUTPUT_DIRECTORY)),
        jar_path=request.jar_name,
    )


def rules():
    return collect_rules()
