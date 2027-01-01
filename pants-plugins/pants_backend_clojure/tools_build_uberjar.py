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

from pants_backend_clojure.scripts import read_script, script_namespaces, settings_edn
from pants_backend_clojure.subsystems import tools_build
from pants_backend_clojure.subsystems.tools_build import ToolsBuildClasspathRequest, ToolsBuildSubsystem, get_tools_build_classpath
from pants_backend_clojure.utils.namespace_parser import munge_namespace

logger = logging.getLogger(__name__)


def jars_in_precedence_order(classpath_filenames: Iterable[str], third_party_jars: Collection[str]) -> tuple[str, ...]:
    """The JARs of a classpath in the order in which a deploy jar takes files from them.

    When several JARs have a file at one path, the jar gets the copy of the JAR that comes
    first here (files that are merged, such as service registrations, aside). The order is:

    1. JARs built from this repository's own targets (resources, compiled Java and the like),
    2. then third-party JARs: those named in `third_party_jars`, the lockfile's file names,

    and within each of the two, that of the classpath. So a file of yours always beats a
    library's, and between libraries the winner is the same on every machine.

    `classpath_filenames` is `Classpath.args()`. It also names loose files (Clojure sources),
    which are not JARs and are left out, and may name a JAR more than once.
    """
    jars = [name for name in dict.fromkeys(classpath_filenames) if name.endswith(".jar")]
    return (
        *(jar for jar in jars if jar not in third_party_jars),
        *(jar for jar in jars if jar in third_party_jars),
    )


# The namespaces to compile besides the main one, for the build script and the JVM that compiles.
# They are in a file and not in the code: thousands of them would be more than the JVM allows a
# method or a string to have.
AOT_NAMESPACES_FILE = "aot-namespaces.edn"
# A namespace that requires them, and is compiled after the main one. The file says why.
AOT_ENTRY_DIRECTORY = "aot-entry"
AOT_ENTRY = "pants-aot-entry"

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


# Directories of the build's sandbox, beside `src/`, `classes/` and the rest.
_SCRIPTS = "__scripts"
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
    jdk: JvmJdkField
    aot: bool  # False for a source-only jar: nothing is compiled
    # The file names of the resolve's third-party JARs (the lockfile's). Every other JAR on the
    # classpaths was built from this repository's targets and takes precedence over these.
    third_party_jars: frozenset[str]
    jar_name: str  # The file name to give the jar. A name only, with no directory.
    # Compile with Clojure's `:direct-linking`, every namespace that the compile reaches.
    direct_linking: bool = False
    # The file names of the JARs on the runtime classpath that `provided` leaves out of the jar.
    left_out_jars: frozenset[str] = frozenset()
    reproducible: bool = False  # Whether the entries have to be sorted and to have fixed times
    aot_namespaces: tuple[str, ...] = ()  # Namespaces to compile besides the main one and what that requires
    manifest: tuple[tuple[str, str], ...] = ()  # More attributes for the jar's manifest


def build_settings(request: ToolsBuildUberjarRequest, compile_jvm_options: Iterable[str]) -> str:
    """What the script in `scripts/deploy_jar/` is told, as the text of the file that it reads.

    `compile_jvm_options` are for the JVM that tools.build starts to compile in. It inherits none of the script's.
    """
    jars = jars_in_precedence_order(request.compile_classpath.args(), request.third_party_jars)
    # Which JARs go into the jar is decided here, by file name: a JAR's name says exactly which
    # artifact or target it is. A JAR that kept code depends on is on the runtime classpath
    # whether or not it is provided, so the classpath alone does not decide it.
    packaged = set(request.runtime_classpath.args()) - request.left_out_jars
    uber_jars = [jar for jar in jars if jar in packaged]
    # A JAR that is only on the compile classpath is not always provided: a lockfile can lack a link, and then the classes
    # compiled from the JAR are all that the jar has of it. A first-party one is: only provided targets lead to it.
    compile_jars = jars if request.aot else ()
    left_out_jars = [
        jar for jar in compile_jars if jar in request.left_out_jars or not (jar in packaged or jar in request.third_party_jars)
    ]
    # A source-only jar says what it is in its manifest. A compiled one has tools.build's own.
    # What was asked for replaces either.
    about_itself = () if request.aot else (("Created-By", "Pants Build System"), ("X-Source-Only", "true"))
    return settings_edn(
        main_ns=request.main_namespace,
        # tools.build starts a JVM to compile in.
        java_cmd=f"{JdkEnvironment.java_home}/bin/java",
        class_dir="classes",
        uber_file=f"{_OUTPUT_DIRECTORY}/{request.jar_name}",
        aot=request.aot,
        direct_linking=request.direct_linking,
        reproducible=request.reproducible,
        compile_jvm_options=tuple(compile_jvm_options),
        manifest=dict((*about_itself, *request.manifest)),
        compile_jars=tuple(f"compile-libs/{jar}" for jar in compile_jars),
        # Of a file that several have, the copy of the first is kept.
        uber_jars=tuple(f"uber-libs/{jar}" for jar in uber_jars),
        left_out_jars=tuple(f"compile-libs/{jar}" for jar in left_out_jars),
        # How many of `uber_jars`, from the first, are built from this repository.
        own_jars_count=sum(jar not in request.third_party_jars for jar in uber_jars),
        warning_marker=SCRIPT_WARNING,
        error_marker=SCRIPT_ERROR,
    )


@rule(desc="Build uberjar with tools.build", level=LogLevel.DEBUG)
async def build_uberjar_with_tools_build(
    request: ToolsBuildUberjarRequest,
    tools_build: ToolsBuildSubsystem,
) -> Digest:
    """Build an uberjar using tools.build with Pants-provided classpaths. The digest has it at its root.

    This rule:
    1. Fetches the tools.build classpath (tools.build + Clojure + tools.deps)
    2. Sets up a working directory with:
       - __scripts/: The namespaces of the build script
       - src/: Source files with stripped roots
       - compile-libs/: All JARs including provided (for AOT)
       - uber-libs/: The runtime classpath's JARs (for packaging; the script is told which)
    3. Invokes tools.build via clojure.main to compile and package

    Key insight: tools.build forks a new JVM for AOT compilation with only the
    application's classpath. The tools.build execution classpath is completely
    separate from the application's classpath.
    """
    # 1. Get tools.build classpath and JDK in parallel
    jdk_request = JdkRequest.from_field(request.jdk)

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

    # 2. Create working directory structure
    # Structure:
    #   __scripts/, build-settings.edn  <- The build script, and what it is told
    #   src/                <- Runtime source files (to be compiled and packaged)
    #   provided-src/       <- Provided source files (available for compilation, not packaged)
    #   aot-namespaces.edn, aot-entry/  <- More namespaces to compile, and one that requires them
    #   compile-libs/       <- All JARs including provided (for AOT)
    #   uber-libs/          <- The runtime classpath's JARs (for packaging; the script is told which)

    aot_files = (
        [
            FileContent(AOT_NAMESPACES_FILE, f"[{'\n '.join(request.aot_namespaces)}]\n".encode()),
            FileContent(f"{AOT_ENTRY_DIRECTORY}/{munge_namespace(AOT_ENTRY)}.clj", read_script("pants_aot_entry.clj")),
        ]
        if request.aot_namespaces
        else []
    )
    scripts_digest = await create_digest(script_namespaces("deploy_jar"))
    build_script_digest = await create_digest(
        CreateDigest(
            [
                FileContent(BUILD_SETTINGS_FILE, build_settings(request, compile_jvm_options).encode()),
                *aot_files,
                Directory(_TEMPORARY_DIRECTORY),
            ]
        ),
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

    # 3. Run tools.build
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
        _SCRIPTS: scripts_digest,
    }

    process = JvmProcess(
        jdk=jdk,
        classpath_entries=[_SCRIPTS, *tools_classpath.classpath_entries(toolcp_relpath)],
        argv=["clojure.main", "-m", "deploy-jar.build"],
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
    return await remove_prefix(RemovePrefix(result.output_digest, _OUTPUT_DIRECTORY))


def rules():
    return [*collect_rules(), *tools_build.rules()]
