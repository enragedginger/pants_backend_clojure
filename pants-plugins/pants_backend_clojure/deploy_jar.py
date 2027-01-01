"""Builds a deploy jar: compiled ahead of time, or source-only (nothing compiled).

One JVM does it, with the application's own classpath and Clojure. The script in `scripts/pants_deploy_jar/` compiles in it and
then writes the jar. Here it is told which JARs go into the jar, and in what order: see `jars_in_precedence_order`.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import signal
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from pants.engine.fs import EMPTY_DIGEST, AddPrefix, CreateDigest, Digest, Directory, FileContent, MergeDigests, RemovePrefix
from pants.engine.intrinsics import add_prefix, create_digest, execute_process, merge_digests, remove_prefix
from pants.engine.process import Process
from pants.engine.rules import collect_rules, concurrently, implicitly, rule
from pants.jvm.classpath import Classpath
from pants.jvm.jdk_rules import JdkRequest, JvmProcess, jvm_process, prepare_jdk_environment
from pants.jvm.target_types import JvmJdkField
from pants.util.logging import LogLevel

from pants_backend_clojure.scripts import script_namespaces, settings_edn
from pants_backend_clojure.subsystems.clojure_package import ClojurePackageSubsystem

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


# What the build script is told. It reads this file.
BUILD_SETTINGS_FILE = "build-settings.edn"

# The classpath and what to run, for `java` to read.
_ARGUMENTS_FILE = "__arguments"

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


# Directories of the build's sandbox. `scripts/pants_deploy_jar/build.clj` says what the others are for.
_SCRIPTS = "__scripts"
_JARS = "__jars"
_OUTPUT_DIRECTORY = "__out"
_TEMPORARY_DIRECTORY = "__tmp"
_CODE_DIRECTORIES = ("classes", "provided-classes", "src", "provided-src")


@dataclass(frozen=True)
class ClojureJarRequest:
    """What goes into a deploy jar, and what it is compiled against.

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
    clojure_jars: frozenset[str]  # Those of them that are Clojure itself. None if the resolve has a fork of it.
    jar_name: str  # The file name to give the jar. A name only, with no directory.
    # Compile with Clojure's `:direct-linking`, every namespace that the compile reaches.
    direct_linking: bool = False
    # The file names of the JARs on the runtime classpath that `provided` leaves out of the jar.
    left_out_jars: frozenset[str] = frozenset()
    reproducible: bool = False  # Whether the jar has to have fixed times
    aot_namespaces: tuple[str, ...] = ()  # Namespaces to compile besides the main one and what that requires
    manifest: tuple[tuple[str, str], ...] = ()  # More attributes for the jar's manifest

    @property
    def classpath(self) -> Classpath:
        """What the build needs. A source-only jar compiles nothing."""
        return self.compile_classpath if self.aot else self.runtime_classpath

    @property
    def jars(self) -> tuple[str, ...]:
        return jars_in_precedence_order(self.classpath.args(), self.third_party_jars)


def build_settings(request: ClojureJarRequest) -> str:
    """What the script in `scripts/pants_deploy_jar/` is told, as the text of the file that it reads."""
    # Which JARs go into the jar is decided here, by file name: a JAR's name says exactly which
    # artifact or target it is. A JAR that kept code depends on is on the runtime classpath
    # whether or not it is provided, so the classpath alone does not decide it.
    packaged = set(request.runtime_classpath.args()) - request.left_out_jars
    uber_jars = [jar for jar in request.jars if jar in packaged]
    # A JAR that is only on the compile classpath is not always provided: a lockfile can lack a link, and then the classes
    # compiled from the JAR are all that the jar has of it. A first-party one is: only provided targets lead to it.
    left_out_jars = [
        jar for jar in request.jars if jar in request.left_out_jars or not (jar in packaged or jar in request.third_party_jars)
    ]
    about_itself = {"Created-By": "Pants Build System"}
    if not request.aot:
        about_itself["X-Source-Only"] = "true"
    return settings_edn(
        main_ns=request.main_namespace,
        aot_namespaces=request.aot_namespaces,
        uber_file=f"{_OUTPUT_DIRECTORY}/{request.jar_name}",
        aot=request.aot,
        direct_linking=request.direct_linking,
        reproducible=request.reproducible,
        manifest=about_itself | dict(request.manifest),
        # Of a file that several have, the copy of the first is kept.
        uber_jars=tuple(f"{_JARS}/{jar}" for jar in uber_jars),
        left_out_jars=tuple(f"{_JARS}/{jar}" for jar in left_out_jars),
        # How many of `uber_jars`, from the first, are built from this repository.
        own_jars_count=sum(jar not in request.third_party_jars for jar in uber_jars),
        warning_marker=SCRIPT_WARNING,
        error_marker=SCRIPT_ERROR,
    )


def _classpath_of_the_build(request: ClojureJarRequest) -> tuple[str, ...]:
    """Compiling takes the application's classpath. Writing a source-only jar takes Clojure alone, so nothing of the
    application is loaded: no `user.clj`, and no two `data_readers.clj` that contradict each other, with which Clojure
    would not start."""
    only_clojure = () if request.aot else tuple(jar for jar in request.jars if jar in request.clojure_jars)
    return (_SCRIPTS, *(_CODE_DIRECTORIES if request.aot else ()), *(f"{_JARS}/{jar}" for jar in only_clojure or request.jars))


def _arguments_file(arguments: Iterable[str]) -> bytes:
    """In the form that `java @file` reads."""
    return "".join('"{}"\n'.format(argument.replace("\\", "\\\\").replace('"', '\\"')) for argument in arguments).encode()


def _with_heap_of(process: Process, jvm_options: Iterable[str]) -> Process:
    """The same JVM with the `-Xmx` of these options, or without one.

    Pants gives every JVM the heap of `[GLOBAL].process_per_child_memory_usage`, far too little to compile a large
    application, and refuses an option that says otherwise.
    """
    heap = tuple(option for option in jvm_options if option.startswith("-Xmx"))
    at = next(index for index, arg in enumerate(process.argv) if arg.startswith("-Xmx"))
    return dataclasses.replace(process, argv=(*process.argv[:at], *heap, *process.argv[at + 1 :]))


@rule(desc="Build Clojure deploy jar", level=LogLevel.DEBUG)
async def build_clojure_jar(request: ClojureJarRequest, options: ClojurePackageSubsystem) -> Digest:
    """Compile the application, if asked to, and put the jar together. The digest has it at its root."""
    arguments = ("-cp", ":".join(_classpath_of_the_build(request)), "clojure.main", "-m", "pants-deploy-jar.build")
    jdk, scripts, settings, sources, provided_sources, jars = await concurrently(
        prepare_jdk_environment(**implicitly({JdkRequest.from_field(request.jdk): JdkRequest})),
        create_digest(script_namespaces("pants_deploy_jar")),
        create_digest(
            CreateDigest(
                [
                    FileContent(BUILD_SETTINGS_FILE, build_settings(request).encode()),
                    FileContent(_ARGUMENTS_FILE, _arguments_file(arguments)),
                    # The JVM ignores a directory on its classpath that is not there when it starts.
                    *(Directory(directory) for directory in (*_CODE_DIRECTORIES, _OUTPUT_DIRECTORY, _TEMPORARY_DIRECTORY)),
                ]
            )
        ),
        add_prefix(AddPrefix(request.source_digest, "src")),
        add_prefix(AddPrefix(request.provided_source_digest, "provided-src")),
        merge_digests(MergeDigests(request.classpath.digests())),
    )
    process = await jvm_process(
        **implicitly(
            JvmProcess(
                jdk=jdk,
                # With a thousand JARs, the command line would be too long for the system. Java 8 cannot read a file.
                # Of two classpaths, Java takes the last: here, the first is the one that Pants adds.
                classpath_entries=(),
                argv=arguments if jdk.jre_major_version < 9 else (f"@{_ARGUMENTS_FILE}",),
                input_digest=await merge_digests(MergeDigests([settings, sources, provided_sources])),
                extra_immutable_input_digests={_SCRIPTS: scripts, _JARS: jars},
                description=f"Build deploy jar for {request.main_namespace}",
                timeout_seconds=options.timeout,
                level=LogLevel.DEBUG,
                extra_jvm_options=(
                    "-Dclojure.main.report=stderr",
                    *(option for option in options.jvm_options if not option.startswith("-Xmx")),
                    # Most times in a JAR are those of a clock on the wall, without a time zone, and some have one.
                    # Which of two is later must not depend on where the jar is built.
                    *(("-Duser.timezone=UTC",) if request.reproducible else ()),
                    # In the sandbox, so that temporary files go when that goes. Last, where no other setting can undo it.
                    f"-Djava.io.tmpdir={_TEMPORARY_DIRECTORY}",
                ),
                output_directories=(_OUTPUT_DIRECTORY,),
                use_nailgun=False,
            )
        )
    )
    result = await execute_process(_with_heap_of(process, options.jvm_options), **implicitly())

    stdout = result.stdout.decode("utf-8", errors="replace")
    logger.debug(f"Output of the build of the jar for {request.main_namespace}:\n{stdout}")
    for warning in script_messages(stdout, SCRIPT_WARNING):
        logger.warning(warning)

    if result.exit_code != 0:
        # What the script found wrong and has put into words is all there is to say.
        errors = script_messages(stdout, SCRIPT_ERROR)
        if errors:
            raise ValueError("\n\n".join(errors))
        output = f"Stdout:\n{stdout}\n\nStderr:\n{result.stderr.decode('utf-8', errors='replace')}\n"
        if "Could not find or load main class clojure.main" in output:
            raise ValueError(
                f"The jar for {request.main_namespace} would have no Clojure: nothing that the target depends on leads to it. Add "
                "your `jvm_artifact` of `org.clojure:clojure` to the `dependencies` of the target."
            )
        # A process that runs out of time is killed, and comes back with the exit code of a
        # SIGTERM. (A JVM that exits by itself never has a negative exit code.)
        if options.timeout > 0 and result.exit_code == -signal.SIGTERM:
            raise Exception(
                f"Building the jar for {request.main_namespace} did not finish within {options.timeout} seconds and was stopped.\n\n"
                + (
                    "Compiling loads the main namespace, those of `aot_namespaces` and every namespace they require. A form at "
                    "the top level of one of them probably never returns: one that starts a server, waits for input or sleeps. Such a "
                    "form belongs inside a function that `-main` calls. "
                    if request.aot
                    else ""
                )
                + f"If the build is only slow, raise `[{options.options_scope}].timeout`.\n\n{output}"
            )
        raise Exception(
            f"Building the jar for {request.main_namespace} failed.\n\n"
            + (
                "Common causes:\n  - Syntax errors in namespace code\n  - Missing dependencies\n  - Circular namespace dependencies\n\n"
                if request.aot
                else ""
            )
            + output
        )

    jar = await remove_prefix(RemovePrefix(result.output_digest, _OUTPUT_DIRECTORY))
    if jar == EMPTY_DIGEST:
        raise Exception(
            f"The build of the jar for {request.main_namespace} ended without an error, and without writing a jar. Code that is "
            f"loaded to be compiled may have ended it, with `(System/exit 0)`.\n\nStdout:\n{stdout}\n"
        )
    return jar


def rules():
    return collect_rules()
